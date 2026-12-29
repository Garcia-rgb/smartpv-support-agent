"""Managed local PostgreSQL 16 + pgvector lifecycle for desktop runtime (PG04-B2.1)."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import sqlalchemy as sa
from sqlalchemy import pool
from sqlalchemy.ext.asyncio import create_async_engine

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PG_IMAGE = "pgvector/pgvector:pg16"
LABEL_MANAGED = "smartpv.desktop_managed"
LABEL_INSTANCE_ID = "smartpv.desktop_instance_id"
LABEL_VOLUME_NAME = "smartpv.desktop_volume"
LABEL_DATABASE_NAME = "smartpv.desktop_db"

MANIFEST_FILENAME = "postgres-instance.json"
CREDENTIALS_FILENAME = "postgres-credentials.json"


class DesktopPostgresError(RuntimeError):
    """Sanitized desktop PostgreSQL startup, ownership, or verification failure."""

    def __init__(self, code: str, user_message: str) -> None:
        self.code = code
        self.user_message = user_message
        super().__init__(f"{code}: {user_message}")


class DesktopCleanupError(RuntimeError):
    """Raised when managed test instance cleanup cannot be verified."""

    def __init__(
        self,
        report: dict[str, Any],
        message: str = "DESKTOP_CLEANUP_UNVERIFIED: 测试桌面资源清理无法核实或存在残留",
        *,
        original_error: BaseException | None = None,
    ) -> None:
        self.report = dict(report)
        self.original_error = original_error
        super().__init__(message)


class DesktopPostgresEndpoint:
    """Redacted endpoint handle; password and DSN never appear in repr or str."""

    def __init__(
        self,
        *,
        instance_id: str,
        container_id: str,
        container_name: str,
        volume_name: str,
        database_name: str,
        username: str,
        password: str,
        port: int,
        embedding_backend: str,
        embedding_dimension: int,
    ) -> None:
        self.instance_id = instance_id
        self.container_id = container_id
        self.container_name = container_name
        self.volume_name = volume_name
        self.database_name = database_name
        self.username = username
        self._password = password
        self.host = "127.0.0.1"
        self.port = port
        self.embedding_backend = embedding_backend
        self.embedding_dimension = embedding_dimension

    def render_url(self) -> str:
        """Return the asyncpg URL only at explicit connection or child-env injection sites."""
        return (
            f"postgresql+asyncpg://{self.username}:{self._password}"
            f"@{self.host}:{self.port}/{self.database_name}"
        )

    @property
    def redacted_url(self) -> str:
        return f"postgresql+asyncpg://***:***@{self.host}:{self.port}/{self.database_name}"

    def __repr__(self) -> str:
        return (
            f"DesktopPostgresEndpoint(instance_id={self.instance_id!r}, "
            f"container={self.container_name!r}, db={self.database_name!r}, "
            f"host={self.host!r}, port={self.port})"
        )

    def __str__(self) -> str:
        return self.redacted_url


CommandRunner = Callable[..., subprocess.CompletedProcess[str]]
DesktopStarter = Callable[[str], None]


def _default_runner(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    timeout: float = 120.0,
) -> subprocess.CompletedProcess[str]:
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        env=env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        text=True,
        timeout=timeout,
        check=False,
        creationflags=creationflags,
    )


def resolve_docker_executable() -> str:
    """Locate local Docker CLI without relying solely on an interactive shell PATH."""
    found = shutil.which("docker")
    if found:
        return found
    candidates: list[Path] = []
    if sys.platform == "win32":
        for env_key in ("ProgramFiles", "ProgramFiles(x86)"):
            base = os.environ.get(env_key)
            if base:
                candidates.append(
                    Path(base) / "Docker" / "Docker" / "resources" / "bin" / "docker.exe"
                )
        local_app = os.environ.get("LocalAppData")
        if local_app:
            candidates.append(
                Path(local_app)
                / "Programs"
                / "DockerDesktop"
                / "resources"
                / "bin"
                / "docker.exe"
            )
            candidates.append(
                Path(local_app)
                / "Programs"
                / "Docker"
                / "Docker"
                / "resources"
                / "bin"
                / "docker.exe"
            )
        candidates.append(Path(r"C:\Program Files\Docker\Docker\resources\bin\docker.exe"))
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    raise DesktopPostgresError(
        "DESKTOP_PG_DOCKER_NOT_FOUND",
        "未找到本机 Docker CLI，请先安装并启用 Docker Desktop 后重试。",
    )


def resolve_docker_desktop_executable(docker_exe: str) -> Path | None:
    """Locate Docker Desktop GUI/launcher executable relative to docker.exe or standard dirs."""
    candidates: list[Path] = []
    docker_path = Path(docker_exe)
    # Typical Windows layout: <root>/resources/bin/docker.exe -> <root>/Docker Desktop.exe
    if (
        docker_path.parent.name.lower() == "bin"
        and docker_path.parent.parent.name.lower() == "resources"
    ):
        candidates.append(docker_path.parent.parent.parent / "Docker Desktop.exe")
    if sys.platform == "win32":
        for env_key in ("ProgramFiles", "ProgramFiles(x86)"):
            base = os.environ.get(env_key)
            if base:
                candidates.append(Path(base) / "Docker" / "Docker" / "Docker Desktop.exe")
        local_app = os.environ.get("LocalAppData")
        if local_app:
            candidates.append(
                Path(local_app) / "Programs" / "DockerDesktop" / "Docker Desktop.exe"
            )
            candidates.append(
                Path(local_app) / "Programs" / "Docker" / "Docker" / "Docker Desktop.exe"
            )
        candidates.append(Path(r"C:\Program Files\Docker\Docker\Docker Desktop.exe"))
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _is_local_docker_host(raw_host: str, *, allow_empty: bool = False) -> bool:
    host_val = (raw_host or "").strip()
    if not host_val:
        return allow_empty
    if host_val == "<no value>":
        return False
    lower = host_val.lower()
    if lower.startswith(("npipe://", "unix://")):
        return True
    parsed = urlsplit(host_val)
    return parsed.scheme in {"tcp", "http", "https", ""} and (
        (parsed.hostname or "").lower() in {"127.0.0.1", "localhost", "::1"}
    )


def _validate_context_endpoint(
    docker_exe: str,
    context_name: str,
    runner: CommandRunner,
) -> None:
    if context_name in {"default", "desktop-linux"}:
        return
    inspect_res = runner(
        [docker_exe, "context", "inspect", context_name, "--format", "{{.Endpoints.docker.Host}}"],
        timeout=10.0,
    )
    endpoint = (inspect_res.stdout or "").strip()
    if inspect_res.returncode != 0 or not endpoint or endpoint == "<no value>":
        raise DesktopPostgresError(
            "DESKTOP_PG_CONTEXT_QUERY_FAILED",
            "无法确认当前 Docker 上下文端点地址，拒绝继续操作以避免误触远端引擎。",
        )
    if not _is_local_docker_host(endpoint):
        raise DesktopPostgresError(
            "DESKTOP_PG_REMOTE_DOCKER_REJECTED",
            "安全限制：当前 Docker 上下文未指向本机回环或本地管道，拒绝继续操作。",
        )


def _validate_local_docker_environment(
    docker_exe: str,
    runner: CommandRunner,
) -> None:
    env_host = os.environ.get("DOCKER_HOST", "")
    if env_host and not _is_local_docker_host(env_host, allow_empty=True):
        raise DesktopPostgresError(
            "DESKTOP_PG_REMOTE_DOCKER_REJECTED",
            "安全限制：检测到非本机 DOCKER_HOST，桌面数据库仅允许连接本机 Docker 引擎。",
        )
    ctx_env = os.environ.get("DOCKER_CONTEXT", "").strip()
    if ctx_env:
        _validate_context_endpoint(docker_exe, ctx_env, runner)
    else:
        show_res = runner([docker_exe, "context", "show"], timeout=10.0)
        if show_res.returncode != 0 or not (show_res.stdout or "").strip():
            raise DesktopPostgresError(
                "DESKTOP_PG_CONTEXT_QUERY_FAILED",
                "无法确认当前 Docker 上下文归属，拒绝继续操作以避免误触远端引擎。",
            )
        active_ctx = (show_res.stdout or "").strip()
        _validate_context_endpoint(docker_exe, active_ctx, runner)


def _default_desktop_starter(docker_exe: str, runner: CommandRunner) -> None:
    res = runner([docker_exe, "desktop", "start", "--detach"], timeout=30.0)
    if res.returncode == 0:
        return
    desktop_exe = resolve_docker_desktop_executable(docker_exe)
    if desktop_exe is None:
        raise DesktopPostgresError(
            "DESKTOP_PG_DOCKER_START_FAILED",
            "无法自动拉起 Docker Desktop，请手动打开 Docker Desktop 后点击重试。",
        )
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    subprocess.Popen([str(desktop_exe)], creationflags=creationflags)


def _parse_loopback_port(port_output: str) -> int:
    lines = [line.strip() for line in (port_output or "").splitlines() if line.strip()]
    for line in lines:
        if ":" not in line:
            continue
        host_part, port_part = line.rsplit(":", 1)
        clean_host = host_part.strip("[]")
        if clean_host in {"127.0.0.1", "localhost", "::1"}:
            try:
                port = int(port_part)
            except ValueError:
                continue
            if 1 <= port <= 65535:
                return port
    raise DesktopPostgresError(
        "DESKTOP_PG_NON_LOOPBACK_ENDPOINT",
        "桌面数据库端口未绑定在本机回环地址，已拒绝连接。",
    )


def _build_child_python_env(
    *,
    database_url: str,
    embedding_backend: str,
    embedding_dimension: int,
) -> dict[str, str]:
    env = {
        k: os.environ[k]
        for k in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATH", "PATHEXT", "TEMP", "TMP")
        if k in os.environ
    }
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONNOUSERSITE"] = "1"
    env["DISABLE_SQLALCHEMY_CEXT"] = "1"
    env["PYTHONPATH"] = os.pathsep.join(
        [
            str(ROOT / "src"),
            str(ROOT / ".localdeps"),
            str(ROOT / ".localdeps" / "win32"),
            str(ROOT / ".localdeps" / "win32" / "lib"),
        ]
    )
    env["DATABASE_URL"] = database_url
    env["EMBEDDING_BACKEND"] = embedding_backend
    env["EMBEDDING_DIMENSION"] = str(embedding_dimension)
    return env


def _python_executable() -> str:
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        candidate = exe.with_name("python.exe")
        if candidate.is_file():
            return str(candidate)
    return str(exe)


class InitStage(StrEnum):
    """Explicit lifecycle stages for desktop PostgreSQL initialization."""

    NOT_STARTED = "not_started"
    LOCAL_REGISTRY_WRITING = "local_registry_writing"
    DOCKER_RESOURCES_CREATING = "docker_resources_creating"
    MIGRATING = "migrating"
    COMPLETED = "completed"


class DesktopPostgresManager:
    """Manages one dedicated persistent PostgreSQL 16 + pgvector instance per data root."""

    def __init__(
        self,
        data_root: Path,
        *,
        image: str = DEFAULT_PG_IMAGE,
        runner: CommandRunner | None = None,
        desktop_starter: DesktopStarter | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.data_root = Path(data_root).resolve()
        self.desktop_dir = self.data_root / ".desktop"
        self.manifest_path = self.desktop_dir / MANIFEST_FILENAME
        self.credentials_path = self.desktop_dir / CREDENTIALS_FILENAME
        self.image = image
        self._runner = runner or _default_runner
        self._desktop_starter = desktop_starter
        self._clock = clock or time.monotonic

    def _run(
        self,
        cmd: list[str],
        *,
        env: dict[str, str] | None = None,
        cwd: Path | None = None,
        timeout: float = 120.0,
    ) -> subprocess.CompletedProcess[str]:
        try:
            return self._runner(cmd, env=env, cwd=cwd, timeout=timeout)
        except FileNotFoundError as exc:
            raise DesktopPostgresError(
                "DESKTOP_PG_DOCKER_NOT_FOUND",
                "本机 Docker 命令不可用，请确认 Docker Desktop 已正确安装。",
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise DesktopPostgresError(
                "DESKTOP_PG_COMMAND_TIMEOUT",
                "等待本机数据库命令响应超时，请确认 Docker Desktop 状态后重试。",
            ) from exc

    def _check_cancelled(self, cancel_event: threading.Event | None) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise DesktopPostgresError(
                "DESKTOP_PG_CANCELLED",
                "已取消桌面数据库启动。",
            )

    def ensure_docker_engine_ready(
        self,
        *,
        cancel_event: threading.Event | None = None,
        timeout_seconds: float = 120.0,
        poll_interval: float = 1.0,
    ) -> str:
        """Ensure local Docker Engine is running; auto-start Docker Desktop if stopped."""
        self._check_cancelled(cancel_event)
        docker_exe = resolve_docker_executable()
        _validate_local_docker_environment(docker_exe, self._run)

        probe = self._run([docker_exe, "info", "--format", "{{.ServerVersion}}"], timeout=10.0)
        if probe.returncode == 0 and (probe.stdout or "").strip():
            return docker_exe

        if self._desktop_starter is not None:
            self._desktop_starter(docker_exe)
        else:
            _default_desktop_starter(docker_exe, self._run)

        deadline = self._clock() + timeout_seconds
        while True:
            self._check_cancelled(cancel_event)
            probe = self._run([docker_exe, "info", "--format", "{{.ServerVersion}}"], timeout=10.0)
            if probe.returncode == 0 and (probe.stdout or "").strip():
                return docker_exe
            if self._clock() >= deadline:
                raise DesktopPostgresError(
                    "DESKTOP_PG_DOCKER_TIMEOUT",
                    "Docker Desktop 在规定时间内未就绪，请检查本机 Docker Desktop 后重试。",
                )
            if cancel_event is not None:
                if cancel_event.wait(poll_interval):
                    raise DesktopPostgresError(
                        "DESKTOP_PG_CANCELLED",
                        "已取消桌面数据库启动。",
                    )
            else:
                time.sleep(poll_interval)

    def _write_json_atomic(
        self, path: Path, payload: dict[str, Any], *, secret: bool = False
    ) -> None:
        tmp_path: Path | None = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=path.parent,
                prefix=f".{path.name}.",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = Path(tmp_file.name)
                tmp_file.write(json.dumps(payload, ensure_ascii=False, indent=2))
            if secret and os.name == "posix":
                os.chmod(tmp_path, 0o600)
            tmp_path.replace(path)
        except OSError as exc:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
            raise DesktopPostgresError(
                "DESKTOP_PG_REGISTRY_WRITE_FAILED",
                "写入桌面数据库本地登记文件失败，请检查数据目录权限或磁盘空间后重试。",
            ) from exc

    def _rollback_local_files(self, paths: list[Path]) -> tuple[bool, list[str]]:
        errors: list[str] = []
        for file_path in reversed(paths):
            try:
                file_path.unlink(missing_ok=True)
            except OSError:
                errors.append(f"LOCAL_FILE_ROLLBACK_FAILED:{file_path.name}")
                continue
            if file_path.exists():
                errors.append(f"LOCAL_FILE_RESIDUAL:{file_path.name}")
        return (len(errors) == 0, errors)

    def _read_manifest_and_credentials(self) -> tuple[dict[str, Any], dict[str, Any]]:
        if not self.manifest_path.is_file():
            raise DesktopPostgresError(
                "DESKTOP_PG_INSTANCE_NOT_INITIALIZED",
                "桌面专用 PostgreSQL 实例尚未初始化，请先完成首次数据初始化。",
            )
        try:
            manifest = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise DesktopPostgresError(
                "DESKTOP_PG_MANIFEST_CORRUPTED",
                "桌面数据库实例清单损坏，为保护现有数据已中止启动。",
            ) from exc
        if not manifest.get("initialized"):
            raise DesktopPostgresError(
                "DESKTOP_PG_MIGRATION_INCOMPLETE",
                "桌面数据库首次初始化或迁移尚未完成，请排查后再试。",
            )
        if not self.credentials_path.is_file():
            raise DesktopPostgresError(
                "DESKTOP_PG_CREDENTIALS_MISSING",
                "缺少桌面数据库凭据文件，请核实 .desktop 目录后重试。",
            )
        try:
            creds = json.loads(self.credentials_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise DesktopPostgresError(
                "DESKTOP_PG_CREDENTIALS_CORRUPTED",
                "桌面数据库凭据文件损坏，无法安全连接。",
            ) from exc
        if creds.get("instance_id") != manifest.get("instance_id") or not creds.get("password"):
            raise DesktopPostgresError(
                "DESKTOP_PG_CREDENTIALS_MISMATCH",
                "桌面数据库凭据与实例标识不匹配，已拒绝连接。",
            )
        return manifest, creds

    def _wait_container_sql_ready(
        self,
        docker_exe: str,
        *,
        container_ref: str,
        username: str,
        password: str,
        database_name: str,
        cancel_event: threading.Event | None = None,
        timeout_seconds: float = 45.0,
    ) -> int:
        pg_env = os.environ.copy()
        pg_env["PGPASSWORD"] = password
        deadline = self._clock() + timeout_seconds
        while True:
            self._check_cancelled(cancel_event)
            chk = self._run(
                [
                    docker_exe,
                    "exec",
                    "-e",
                    "PGPASSWORD",
                    container_ref,
                    "pg_isready",
                    "-U",
                    username,
                    "-d",
                    database_name,
                ],
                env=pg_env,
                timeout=10.0,
            )
            if chk.returncode == 0:
                break
            if self._clock() >= deadline:
                raise DesktopPostgresError(
                    "DESKTOP_PG_NOT_READY",
                    "桌面 PostgreSQL 容器在超时内未就绪，请稍后重试。",
                )
            if cancel_event is not None:
                if cancel_event.wait(0.5):
                    raise DesktopPostgresError("DESKTOP_PG_CANCELLED", "已取消桌面数据库启动。")
            else:
                time.sleep(0.5)

        port_res = self._run([docker_exe, "port", container_ref, "5432/tcp"], timeout=10.0)
        if port_res.returncode != 0:
            raise DesktopPostgresError(
                "DESKTOP_PG_PORT_LOOKUP_FAILED",
                "无法读取桌面 PostgreSQL 容器的回环映射端口。",
            )
        port = _parse_loopback_port(port_res.stdout)

        probe_url = (
            f"postgresql+asyncpg://{username}:{password}@127.0.0.1:{port}/{database_name}"
        )

        async def _probe_tcp() -> None:
            for _ in range(15):
                eng = create_async_engine(probe_url, poolclass=pool.NullPool)
                try:
                    async with eng.connect() as conn:
                        current_db = (
                            await conn.execute(sa.text("SELECT current_database()"))
                        ).scalar_one()
                        if current_db != database_name:
                            raise DesktopPostgresError(
                                "DESKTOP_PG_DATABASE_IDENTITY_MISMATCH",
                                "目标数据库身份与已登记的桌面实例不一致，已拒绝写入。",
                            )
                        return
                except DesktopPostgresError:
                    raise
                except Exception:
                    await asyncio.sleep(0.3)
                finally:
                    await eng.dispose()
            raise DesktopPostgresError(
                "DESKTOP_PG_TCP_UNREACHABLE",
                "本机服务无法通过回环端口连接桌面 PostgreSQL 实例，请重试。",
            )

        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if running_loop is None:
            asyncio.run(_probe_tcp())
        else:
            with ThreadPoolExecutor(max_workers=1) as pool_exec:
                pool_exec.submit(lambda: asyncio.run(_probe_tcp())).result()
        return port

    def _verify_schema_and_vector_dim(
        self,
        *,
        docker_exe: str,
        container_ref: str,
        username: str,
        password: str,
        database_name: str,
        database_url: str,
        embedding_backend: str,
        embedding_dimension: int,
    ) -> None:
        child_env = _build_child_python_env(
            database_url=database_url,
            embedding_backend=embedding_backend,
            embedding_dimension=embedding_dimension,
        )
        self.desktop_dir.mkdir(parents=True, exist_ok=True)
        chk = self._run(
            [_python_executable(), str(ROOT / "scripts" / "check_schema.py"), "--json"],
            env=child_env,
            cwd=self.desktop_dir,
            timeout=60.0,
        )
        parsed: dict[str, Any] = {}
        try:
            parsed = json.loads((chk.stdout or "").strip() or "{}")
        except Exception:
            parsed = {}

        if chk.returncode != 0 or not parsed.get("ok"):
            if parsed.get("current_revision") is None or parsed.get("legacy_unversioned"):
                raise DesktopPostgresError(
                    "DESKTOP_PG_MIGRATION_INCOMPLETE",
                    "桌面数据库迁移未完成或缺少版本记录，已中止启动以保护数据。",
                )
            raise DesktopPostgresError(
                "DESKTOP_PG_SCHEMA_INVALID",
                "桌面数据库结构校验未通过（可能存在版本或表结构漂移），已中止启动。",
            )

        pg_env = os.environ.copy()
        pg_env["PGPASSWORD"] = password
        dim_res = self._run(
            [
                docker_exe,
                "exec",
                "-e",
                "PGPASSWORD",
                container_ref,
                "psql",
                "-U",
                username,
                "-d",
                database_name,
                "-t",
                "-A",
                "-v",
                "ON_ERROR_STOP=1",
                "-c",
                "SELECT format_type(a.atttypid, a.atttypmod) "
                "FROM pg_attribute a "
                "JOIN pg_class c ON a.attrelid = c.oid "
                "JOIN pg_namespace n ON c.relnamespace = n.oid "
                "WHERE n.nspname = 'public' AND c.relname = 'document_chunks' "
                "AND a.attname = 'embedding';",
            ],
            env=pg_env,
            timeout=15.0,
        )
        expected_fmt = f"vector({embedding_dimension})"
        if dim_res.returncode != 0 or (dim_res.stdout or "").strip() != expected_fmt:
            raise DesktopPostgresError(
                "DESKTOP_PG_VECTOR_DIMENSION_MISMATCH",
                f"桌面数据库向量维度不匹配（期望 {expected_fmt}），已拒绝启动。",
            )

    def initialize_instance(
        self,
        *,
        embedding_backend: str = "onnx",
        embedding_dimension: int = 512,
        cancel_event: threading.Event | None = None,
        engine_timeout: float = 120.0,
        origin: str = "b2_1_managed",
    ) -> DesktopPostgresEndpoint:
        """Explicitly create a dedicated persistent PG16+pgvector instance and run 0001."""
        if self.manifest_path.exists() or self.credentials_path.exists():
            raise DesktopPostgresError(
                "DESKTOP_PG_ALREADY_INITIALIZED",
                "桌面数据库实例清单已存在，禁止重复初始化覆盖现有配置。",
            )

        docker_exe = self.ensure_docker_engine_ready(
            cancel_event=cancel_event,
            timeout_seconds=engine_timeout,
        )
        instance_id = secrets.token_hex(6)
        container_name = f"smartpv-desktop-pg-{instance_id}"
        volume_name = f"smartpv-desktop-pgdata-{instance_id}"
        database_name = f"smartpv_desktop_{instance_id}"
        username = f"smartpv_{instance_id}"
        password = f"Sd_{secrets.token_hex(16)}"

        existing_vol = self._run(
            [
                docker_exe,
                "volume",
                "ls",
                "--filter",
                f"name=^{volume_name}$",
                "--format",
                "{{.Name}}",
            ],
            timeout=10.0,
        )
        if existing_vol.returncode != 0:
            raise DesktopPostgresError(
                "DESKTOP_PG_PRECHECK_FAILED",
                "预检查询数据卷列表失败，已中止初始化且未创建任何资源。",
            )
        existing_ctr = self._run(
            [docker_exe, "ps", "-a", "--filter", f"name=^{container_name}$", "--format", "{{.ID}}"],
            timeout=10.0,
        )
        if existing_ctr.returncode != 0:
            raise DesktopPostgresError(
                "DESKTOP_PG_PRECHECK_FAILED",
                "预检查询容器列表失败，已中止初始化且未创建任何资源。",
            )
        if (existing_vol.stdout or "").strip() or (existing_ctr.stdout or "").strip():
            raise DesktopPostgresError(
                "DESKTOP_PG_RESOURCE_CONFLICT",
                "检测到同名受管资源冲突，已拒绝创建且不会删除已有资源。",
            )
        self._check_cancelled(cancel_event)

        manifest = {
            "schema_version": 1,
            "instance_id": instance_id,
            "container_name": container_name,
            "container_id": "",
            "volume_name": volume_name,
            "database_name": database_name,
            "username": username,
            "image": self.image,
            "embedding_backend": embedding_backend,
            "embedding_dimension": embedding_dimension,
            "origin": origin,
            "initialized": False,
        }
        stage = InitStage.NOT_STARTED
        written_local_files: list[Path] = []
        try:
            stage = InitStage.LOCAL_REGISTRY_WRITING
            self._write_json_atomic(self.manifest_path, manifest)
            written_local_files.append(self.manifest_path)
            self._write_json_atomic(
                self.credentials_path,
                {"instance_id": instance_id, "password": password},
                secret=True,
            )
            written_local_files.append(self.credentials_path)
            self._check_cancelled(cancel_event)

            stage = InitStage.DOCKER_RESOURCES_CREATING
            vol_res = self._run(
                [
                    docker_exe,
                    "volume",
                    "create",
                    "--label",
                    f"{LABEL_MANAGED}=true",
                    "--label",
                    f"{LABEL_INSTANCE_ID}={instance_id}",
                    volume_name,
                ],
                timeout=20.0,
            )
            if vol_res.returncode != 0:
                raise DesktopPostgresError(
                    "DESKTOP_PG_VOLUME_CREATE_FAILED",
                    "创建桌面持久化数据卷失败，请检查 Docker 存储状态。",
                )
            self._verify_volume_ownership(docker_exe, volume_name, instance_id)
            self._check_cancelled(cancel_event)

            run_env = os.environ.copy()
            run_env["POSTGRES_USER"] = username
            run_env["POSTGRES_PASSWORD"] = password
            run_env["POSTGRES_DB"] = database_name
            run_res = self._run(
                [
                    docker_exe,
                    "run",
                    "-d",
                    "--name",
                    container_name,
                    "--label",
                    f"{LABEL_MANAGED}=true",
                    "--label",
                    f"{LABEL_INSTANCE_ID}={instance_id}",
                    "--label",
                    f"{LABEL_VOLUME_NAME}={volume_name}",
                    "--label",
                    f"{LABEL_DATABASE_NAME}={database_name}",
                    "-v",
                    f"{volume_name}:/var/lib/postgresql/data",
                    "-p",
                    "127.0.0.1:0:5432",
                    "-e",
                    "POSTGRES_USER",
                    "-e",
                    "POSTGRES_PASSWORD",
                    "-e",
                    "POSTGRES_DB",
                    self.image,
                ],
                env=run_env,
                timeout=60.0,
            )
            if run_res.returncode != 0 or not (run_res.stdout or "").strip():
                raise DesktopPostgresError(
                    "DESKTOP_PG_CONTAINER_CREATE_FAILED",
                    "启动桌面持久化 PostgreSQL 容器失败，请确认本地镜像 pgvector:pg16 可用。",
                )

            container_id = run_res.stdout.strip().splitlines()[0].strip()
            manifest["container_id"] = container_id
            self._write_json_atomic(self.manifest_path, manifest)

            port = self._wait_container_sql_ready(
                docker_exe,
                container_ref=container_id,
                username=username,
                password=password,
                database_name=database_name,
                cancel_event=cancel_event,
            )
            self._check_cancelled(cancel_event)
            db_url = f"postgresql+asyncpg://{username}:{password}@127.0.0.1:{port}/{database_name}"
            child_env = _build_child_python_env(
                database_url=db_url,
                embedding_backend=embedding_backend,
                embedding_dimension=embedding_dimension,
            )

            stage = InitStage.MIGRATING
            mig_res = self._run(
                [_python_executable(), str(ROOT / "scripts" / "migrate.py")],
                env=child_env,
                cwd=self.desktop_dir,
                timeout=120.0,
            )
            if mig_res.returncode != 0:
                raise DesktopPostgresError(
                    "DESKTOP_PG_MIGRATION_INCOMPLETE",
                    "独立数据库迁移执行失败，桌面服务未启动。",
                )

            self._verify_schema_and_vector_dim(
                docker_exe=docker_exe,
                container_ref=container_id,
                username=username,
                password=password,
                database_name=database_name,
                database_url=db_url,
                embedding_backend=embedding_backend,
                embedding_dimension=embedding_dimension,
            )
            manifest["initialized"] = True
            self._write_json_atomic(self.manifest_path, manifest)
            stage = InitStage.COMPLETED
        except Exception as init_exc:
            if isinstance(init_exc, OSError):
                sanitized_exc: Exception = DesktopPostgresError(
                    "DESKTOP_PG_REGISTRY_WRITE_FAILED",
                    "写入桌面数据库本地登记文件失败，请检查数据目录权限或磁盘空间后重试。",
                )
            else:
                sanitized_exc = init_exc

            if stage == InitStage.LOCAL_REGISTRY_WRITING:
                local_ok, local_errors = self._rollback_local_files(written_local_files)
                if local_ok:
                    if sanitized_exc is init_exc:
                        raise
                    raise sanitized_exc from init_exc
                report = {
                    "ok": False,
                    "stage": stage.value,
                    "instance_id": instance_id,
                    "container_name": container_name,
                    "volume_name": volume_name,
                    "container_status": "not_created",
                    "volume_status": "not_created",
                    "local_files_status": "unverified",
                    "errors": local_errors,
                }
                raise DesktopCleanupError(
                    report,
                    message=(
                        "DESKTOP_CLEANUP_UNVERIFIED: 本地登记写入失败且无法核实已写入文件的"
                        "回滚清理，已保留现状供排查，请手动检查 .desktop 目录后重试"
                    ),
                    original_error=sanitized_exc,
                ) from sanitized_exc

            if stage == InitStage.DOCKER_RESOURCES_CREATING:
                try:
                    cleanup_report = destroy_managed_instance(self.data_root, runner=self._run)
                except Exception as cleanup_exc:
                    fallback = {
                        "ok": False,
                        "stage": stage.value,
                        "instance_id": instance_id,
                        "container_name": container_name,
                        "volume_name": volume_name,
                        "errors": [f"CLEANUP_EXCEPTION:{type(cleanup_exc).__name__}"],
                    }
                    raise DesktopCleanupError(
                        fallback,
                        message=(
                            "DESKTOP_CLEANUP_UNVERIFIED: 初始化失败且回滚清理异常，"
                            "已保留实例清单供排查"
                        ),
                        original_error=sanitized_exc,
                    ) from sanitized_exc
                if cleanup_report.get("ok"):
                    local_ok, local_errors = self._rollback_local_files(written_local_files)
                    if local_ok:
                        if sanitized_exc is init_exc:
                            raise
                        raise sanitized_exc from init_exc
                    cleanup_report["ok"] = False
                    cleanup_report["local_files_status"] = "unverified"
                    cleanup_report["errors"] = (
                        list(cleanup_report.get("errors") or []) + local_errors
                    )
                    raise DesktopCleanupError(
                        cleanup_report,
                        message=(
                            "DESKTOP_CLEANUP_UNVERIFIED: 初始化失败且本地登记清理无法核实，"
                            "已保留现状供排查，请手动检查 .desktop 目录后重试"
                        ),
                        original_error=sanitized_exc,
                    ) from sanitized_exc
                raise DesktopCleanupError(
                    cleanup_report,
                    message=(
                        "DESKTOP_CLEANUP_UNVERIFIED: 初始化失败且回滚清理无法核实，"
                        "已保留实例清单禁止直接覆盖"
                    ),
                    original_error=sanitized_exc,
                ) from sanitized_exc

            if sanitized_exc is init_exc:
                raise
            raise sanitized_exc from init_exc
        return DesktopPostgresEndpoint(
            instance_id=instance_id,
            container_id=container_id,
            container_name=container_name,
            volume_name=volume_name,
            database_name=database_name,
            username=username,
            password=password,
            port=port,
            embedding_backend=embedding_backend,
            embedding_dimension=embedding_dimension,
        )

    def _verify_volume_ownership(
        self, docker_exe: str, volume_name: str, instance_id: str
    ) -> None:
        vol_res = self._run(
            [docker_exe, "volume", "inspect", volume_name, "--format", "{{json .Labels}}"],
            timeout=15.0,
        )
        if vol_res.returncode != 0:
            raise DesktopPostgresError(
                "DESKTOP_PG_VOLUME_MISSING",
                "已登记的桌面持久化数据卷不存在，已阻止启动以防止数据重建或丢失。",
            )
        try:
            vol_labels = json.loads((vol_res.stdout or "").strip() or "{}") or {}
        except Exception:
            vol_labels = {}
        if (
            vol_labels.get(LABEL_MANAGED) != "true"
            or vol_labels.get(LABEL_INSTANCE_ID) != instance_id
        ):
            raise DesktopPostgresError(
                "DESKTOP_PG_VOLUME_OWNERSHIP_MISMATCH",
                "数据卷归属标签与当前桌面实例不匹配，已拒绝使用且不会修改或删除该卷。",
            )

    def _verify_ownership(
        self,
        docker_exe: str,
        manifest: dict[str, Any],
        *,
        cancel_event: threading.Event | None = None,
    ) -> str:
        instance_id = str(manifest["instance_id"])
        volume_name = str(manifest["volume_name"])
        container_ref = str(manifest.get("container_id") or manifest["container_name"])
        database_name = str(manifest["database_name"])

        self._verify_volume_ownership(docker_exe, volume_name, instance_id)

        ctr_res = self._run(
            [docker_exe, "inspect", container_ref],
            timeout=15.0,
        )
        if ctr_res.returncode != 0:
            raise DesktopPostgresError(
                "DESKTOP_PG_CONTAINER_MISSING",
                "已登记的桌面 PostgreSQL 容器不存在，请核对持久化实例状态。",
            )
        try:
            ctr_list = json.loads((ctr_res.stdout or "").strip() or "[]")
            if not isinstance(ctr_list, list) or not ctr_list:
                raise ValueError("empty inspect output")
            raw_ctr = ctr_list[0]
            ctr_info = {
                "Id": raw_ctr.get("Id"),
                "Running": (raw_ctr.get("State") or {}).get("Running"),
                "Labels": (raw_ctr.get("Config") or {}).get("Labels"),
                "Mounts": raw_ctr.get("Mounts"),
            }
        except Exception as exc:
            raise DesktopPostgresError(
                "DESKTOP_PG_CONTAINER_OWNERSHIP_MISMATCH",
                "无法解析桌面容器元数据，已拒绝连接。",
            ) from exc

        ctr_labels = ctr_info.get("Labels") or {}
        if (
            ctr_labels.get(LABEL_MANAGED) != "true"
            or ctr_labels.get(LABEL_INSTANCE_ID) != instance_id
            or ctr_labels.get(LABEL_VOLUME_NAME) != volume_name
            or ctr_labels.get(LABEL_DATABASE_NAME) != database_name
        ):
            raise DesktopPostgresError(
                "DESKTOP_PG_CONTAINER_OWNERSHIP_MISMATCH",
                "容器归属标签与已登记桌面实例不匹配，已拒绝使用且不会删除陌生容器。",
            )

        mounts = ctr_info.get("Mounts") or []
        mounted_ok = any(
            m.get("Type") == "volume"
            and m.get("Name") == volume_name
            and m.get("Destination") == "/var/lib/postgresql/data"
            for m in mounts
        )
        if not mounted_ok:
            raise DesktopPostgresError(
                "DESKTOP_PG_VOLUME_MOUNT_MISMATCH",
                "桌面容器未正确挂载已登记的数据卷，已中止启动。",
            )

        if not ctr_info.get("Running"):
            self._check_cancelled(cancel_event)
            start_res = self._run([docker_exe, "start", container_ref], timeout=45.0)
            if start_res.returncode != 0:
                raise DesktopPostgresError(
                    "DESKTOP_PG_CONTAINER_START_FAILED",
                    "无法拉起已登记的桌面 PostgreSQL 容器，请检查 Docker Desktop 日志后重试。",
                )
        return str(ctr_info.get("Id") or container_ref)

    def ensure_ready(
        self,
        *,
        embedding_backend: str | None = None,
        embedding_dimension: int | None = None,
        cancel_event: threading.Event | None = None,
        engine_timeout: float = 120.0,
    ) -> DesktopPostgresEndpoint:
        """Verify ownership, start Docker/container if stopped, resolve port, check schema."""
        manifest, creds = self._read_manifest_and_credentials()
        expected_backend = str(manifest.get("embedding_backend") or "onnx")
        expected_dim = int(manifest.get("embedding_dimension") or 512)
        if embedding_backend is not None and embedding_backend.lower() != expected_backend.lower():
            raise DesktopPostgresError(
                "DESKTOP_PG_VECTOR_DIMENSION_MISMATCH",
                f"向量后端配置冲突（实例={expected_backend}，请求={embedding_backend}），已中止启动。",
            )
        if embedding_dimension is not None and int(embedding_dimension) != expected_dim:
            raise DesktopPostgresError(
                "DESKTOP_PG_VECTOR_DIMENSION_MISMATCH",
                f"向量维度配置冲突（实例={expected_dim}，请求={embedding_dimension}），已中止启动。",
            )

        docker_exe = self.ensure_docker_engine_ready(
            cancel_event=cancel_event,
            timeout_seconds=engine_timeout,
        )
        container_id = self._verify_ownership(docker_exe, manifest, cancel_event=cancel_event)
        username = str(manifest["username"])
        password = str(creds["password"])
        database_name = str(manifest["database_name"])

        port = self._wait_container_sql_ready(
            docker_exe,
            container_ref=container_id,
            username=username,
            password=password,
            database_name=database_name,
            cancel_event=cancel_event,
        )
        db_url = f"postgresql+asyncpg://{username}:{password}@127.0.0.1:{port}/{database_name}"
        self._verify_schema_and_vector_dim(
            docker_exe=docker_exe,
            container_ref=container_id,
            username=username,
            password=password,
            database_name=database_name,
            database_url=db_url,
            embedding_backend=expected_backend,
            embedding_dimension=expected_dim,
        )
        return DesktopPostgresEndpoint(
            instance_id=str(manifest["instance_id"]),
            container_id=container_id,
            container_name=str(manifest["container_name"]),
            volume_name=str(manifest["volume_name"]),
            database_name=database_name,
            username=username,
            password=password,
            port=port,
            embedding_backend=expected_backend,
            embedding_dimension=expected_dim,
        )


def destroy_managed_instance(
    data_root: Path,
    *,
    runner: CommandRunner | None = None,
) -> dict[str, Any]:
    """Test-only helper: remove ONLY the container and volume owned by this manifest."""
    run_fn = runner or _default_runner
    desktop_dir = Path(data_root).resolve() / ".desktop"
    manifest_path = desktop_dir / MANIFEST_FILENAME
    if not manifest_path.is_file():
        return {
            "ok": True,
            "container_status": "not_created",
            "volume_status": "not_created",
            "errors": [],
        }

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    instance_id = str(manifest.get("instance_id") or "")
    container_ref = str(manifest.get("container_id") or manifest.get("container_name") or "")
    volume_name = str(manifest.get("volume_name") or "")
    docker_exe = resolve_docker_executable()
    _validate_local_docker_environment(docker_exe, run_fn)

    errors: list[str] = []
    container_status = "not_created"
    volume_status = "not_created"

    if container_ref:
        lbl_res = run_fn(
            [
                docker_exe,
                "inspect",
                container_ref,
                "--format",
                f'{{{{index .Config.Labels "{LABEL_INSTANCE_ID}"}}}}',
            ],
            timeout=10.0,
        )
        if lbl_res.returncode != 0:
            ctr_name = manifest.get("container_name")
            ps_chk = run_fn(
                [docker_exe, "ps", "-a", "--filter", f"name=^{ctr_name}$", "--format", "{{.ID}}"],
                timeout=10.0,
            )
            if ps_chk.returncode != 0:
                container_status = "unverified"
                errors.append("CONTAINER_INSPECT_FAILED")
            elif (ps_chk.stdout or "").strip():
                container_status = "unverified"
                errors.append("CONTAINER_LABEL_UNVERIFIED")
            else:
                container_status = "cleaned"
        elif (lbl_res.stdout or "").strip() != instance_id:
            container_status = "unverified"
            errors.append("CONTAINER_OWNERSHIP_MISMATCH")
        else:
            rm_res = run_fn([docker_exe, "rm", "-f", container_ref], timeout=30.0)
            ps_chk = run_fn(
                [docker_exe, "ps", "-a", "--filter", f"id={container_ref}", "--format", "{{.ID}}"],
                timeout=10.0,
            )
            if rm_res.returncode != 0 or ps_chk.returncode != 0:
                container_status = "unverified"
                errors.append("CONTAINER_CLEANUP_QUERY_FAILED")
            elif (ps_chk.stdout or "").strip():
                container_status = "residual"
                errors.append("CONTAINER_RESIDUAL")
            else:
                container_status = "cleaned"

    if volume_name:
        vlbl_res = run_fn(
            [
                docker_exe,
                "volume",
                "inspect",
                volume_name,
                "--format",
                f'{{{{index .Labels "{LABEL_INSTANCE_ID}"}}}}',
            ],
            timeout=10.0,
        )
        if vlbl_res.returncode != 0:
            vls = run_fn(
                [
                    docker_exe,
                    "volume",
                    "ls",
                    "--filter",
                    f"name=^{volume_name}$",
                    "--format",
                    "{{.Name}}",
                ],
                timeout=10.0,
            )
            if vls.returncode != 0:
                volume_status = "unverified"
                errors.append("VOLUME_INSPECT_FAILED")
            elif (vls.stdout or "").strip() == volume_name:
                volume_status = "unverified"
                errors.append("VOLUME_LABEL_UNVERIFIED")
            else:
                volume_status = "cleaned"
        elif (vlbl_res.stdout or "").strip() != instance_id:
            volume_status = "unverified"
            errors.append("VOLUME_OWNERSHIP_MISMATCH")
        else:
            vrm_res = run_fn([docker_exe, "volume", "rm", volume_name], timeout=20.0)
            vls = run_fn(
                [
                    docker_exe,
                    "volume",
                    "ls",
                    "--filter",
                    f"name=^{volume_name}$",
                    "--format",
                    "{{.Name}}",
                ],
                timeout=10.0,
            )
            if vrm_res.returncode != 0 or vls.returncode != 0:
                volume_status = "unverified"
                errors.append("VOLUME_CLEANUP_QUERY_FAILED")
            elif (vls.stdout or "").strip() == volume_name:
                volume_status = "residual"
                errors.append("VOLUME_RESIDUAL")
            else:
                volume_status = "cleaned"

    ok = (
        container_status in {"cleaned", "not_created"}
        and volume_status in {"cleaned", "not_created"}
        and not errors
    )
    return {
        "ok": ok,
        "instance_id": instance_id,
        "container_name": manifest.get("container_name"),
        "volume_name": volume_name,
        "container_status": container_status,
        "volume_status": volume_status,
        "errors": errors,
    }

"""PostgreSQL 16 + pgvector ephemeral test cluster and isolation helpers (PG04-A)."""

from __future__ import annotations

import asyncio
import atexit
import hmac
import itertools
import os
import secrets
import subprocess
import time
from dataclasses import dataclass, field
from typing import Any

import sqlalchemy as sa
from sqlalchemy import pool
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from support_agent.migrations_support import inspect_schema, upgrade_database

DEFAULT_PG_IMAGE = "pgvector/pgvector:pg16"
PG_TEST_CONTAINER_PREFIX = "smartpv-pgtest-"
RUN_ID_LABEL_KEY = "smartpv.test_run_id"


class PgTestEnvironmentError(RuntimeError):
    """Raised when the isolated Docker/PostgreSQL test environment cannot start."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"{code}: {message}")


class PgTestSafetyError(RuntimeError):
    """Raised when an operation targets an unmanaged or external database."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"{code}: {message}")


class PgCleanupVerificationError(RuntimeError):
    """Raised when container or anonymous volume cleanup cannot be verified."""

    def __init__(
        self,
        report: dict[str, Any],
        message: str = "CLEANUP_UNVERIFIED: 隔离测试容器或匿名卷清理无法核实或存在残留",
        *,
        original_error: BaseException | None = None,
        cleanup_error: BaseException | None = None,
    ) -> None:
        self.report = dict(report)
        self.original_error = original_error
        self.cleanup_error = cleanup_error
        super().__init__(message)


def _run_docker_safe(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    timeout: float = 60.0,
) -> tuple[subprocess.CompletedProcess[str] | None, str | None]:
    try:
        proc = subprocess.run(
            cmd,
            env=env,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc, None
    except FileNotFoundError:
        return None, "DOCKER_UNAVAILABLE"
    except subprocess.TimeoutExpired:
        return None, "DOCKER_TIMEOUT"
    except OSError:
        return None, "SUBPROCESS_OS_ERROR"


@dataclass
class PgTestCluster:
    """Manages one ephemeral PG16+pgvector container and migrated template DB per test process."""

    image: str = DEFAULT_PG_IMAGE
    run_id: str = field(init=False)
    container_name: str = field(init=False)
    container_id: str | None = field(default=None, init=False)
    container_owned: bool = field(default=False, init=False)
    user: str = field(init=False)
    password: str = field(init=False, repr=False)
    admin_db: str = field(init=False)
    template_db: str = field(init=False)
    host_port: int = field(default=0, init=False)
    started: bool = field(default=False, init=False)
    managed_databases: set[str] = field(default_factory=set, init=False)
    created_volume_names: list[str] = field(default_factory=list, init=False)
    container_label_verified: bool = field(default=False, init=False)
    container_status: str = field(default="not_created", init=False)
    volume_status: str = field(default="not_created", init=False)
    volume_inventory_state: str = field(default="not_applicable", init=False)
    pg_version: str = field(default="", init=False)
    vector_version: str = field(default="", init=False)
    _db_seq: Any = field(init=False)
    _cleanup_report: dict[str, Any] | None = field(default=None, init=False)
    _atexit_registered: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        suffix = secrets.token_hex(6)
        self.run_id = secrets.token_hex(8)
        self.container_name = f"{PG_TEST_CONTAINER_PREFIX}{suffix}"
        self.user = f"pgtest_{suffix}"
        self.password = f"Pt_{secrets.token_hex(12)}"
        self.admin_db = f"smartpv_adm_{suffix}"
        self.template_db = f"smartpv_tpl_{suffix}"
        self._db_seq = itertools.count(1)

    def db_url(self, db_name: str) -> str:
        if self.host_port <= 0:
            raise PgTestEnvironmentError("CLUSTER_NOT_STARTED", "隔离 PostgreSQL 容器尚未就绪")
        return (
            f"postgresql+asyncpg://{self.user}:{self.password}"
            f"@127.0.0.1:{self.host_port}/{db_name}"
        )

    def _exec_psql(self, db_name: str, sql: str) -> subprocess.CompletedProcess[str]:
        if not self.container_id:
            raise PgTestEnvironmentError("CLUSTER_NOT_STARTED", "隔离容器不存在，无法执行 SQL")
        env = os.environ.copy()
        env["PGPASSWORD"] = self.password
        proc, err = _run_docker_safe(
            [
                "docker",
                "exec",
                "-e",
                "PGPASSWORD",
                self.container_id,
                "psql",
                "-U",
                self.user,
                "-d",
                db_name,
                "-t",
                "-A",
                "-v",
                "ON_ERROR_STOP=1",
                "-c",
                sql,
            ],
            env=env,
        )
        if err is not None or proc is None:
            raise PgTestEnvironmentError(
                err or "DOCKER_UNAVAILABLE", "无法通过 docker exec 执行 psql"
            )
        if proc.returncode != 0:
            raise PgTestEnvironmentError(
                "PSQL_EXEC_FAILED",
                f"隔离库 SQL 执行失败（db={db_name}, exit={proc.returncode}）",
            )
        return proc

    def _verify_container_label(self) -> str:
        if not self.container_id:
            self.container_label_verified = False
            return "unverified"
        lbl_res, lbl_err = _run_docker_safe(
            [
                "docker",
                "inspect",
                self.container_id,
                "--format",
                f'{{{{index .Config.Labels "{RUN_ID_LABEL_KEY}"}}}}',
            ]
        )
        if lbl_err is not None or lbl_res is None or lbl_res.returncode != 0:
            self.container_label_verified = False
            return "unverified"
        observed = (lbl_res.stdout or "").strip()
        if observed == self.run_id:
            self.container_label_verified = True
            return "matched"
        self.container_label_verified = False
        return "mismatch" if observed else "unverified"

    def _inspect_container_volumes(self) -> bool:
        if not self.container_id:
            self.volume_inventory_state = "not_applicable"
            return False
        vol_res, vol_err = _run_docker_safe(
            [
                "docker",
                "inspect",
                self.container_id,
                "--format",
                '{{range .Mounts}}{{if eq .Type "volume"}}{{.Name}}\n{{end}}{{end}}',
            ]
        )
        if vol_err is not None or vol_res is None or vol_res.returncode != 0:
            self.volume_inventory_state = "query_failed"
            return False
        self.created_volume_names = [
            line.strip()
            for line in (vol_res.stdout or "").splitlines()
            if line.strip()
        ]
        self.volume_inventory_state = (
            "verified_list" if self.created_volume_names else "verified_empty"
        )
        return True

    def _atexit_cleanup(self) -> None:
        if self._cleanup_report is None and self.container_owned:
            self.cleanup()

    def start(self) -> PgTestCluster:
        if self.started:
            return self
        run_res, run_err = _run_docker_safe(
            [
                "docker",
                "run",
                "-d",
                "--rm",
                "--label",
                f"{RUN_ID_LABEL_KEY}={self.run_id}",
                "--name",
                self.container_name,
                "-e",
                f"POSTGRES_USER={self.user}",
                "-e",
                f"POSTGRES_PASSWORD={self.password}",
                "-e",
                f"POSTGRES_DB={self.admin_db}",
                "-p",
                "127.0.0.1:0:5432",
                self.image,
            ]
        )
        if run_err is not None:
            raise PgTestEnvironmentError(
                run_err, "无法调用 docker 命令，请确认本机 Docker 环境可用"
            )
        if run_res is None or run_res.returncode != 0 or not (run_res.stdout or "").strip():
            raise PgTestEnvironmentError(
                "CONTAINER_START_FAILED",
                "无法启动隔离 PostgreSQL 16 + pgvector 测试容器",
            )

        self.container_id = run_res.stdout.strip().splitlines()[0].strip()
        self.container_owned = True
        if not self._atexit_registered:
            atexit.register(self._atexit_cleanup)
            self._atexit_registered = True

        try:
            self._verify_container_label()
            self._inspect_container_volumes()

            port_res, port_err = _run_docker_safe(
                ["docker", "port", self.container_id, "5432/tcp"]
            )
            if (
                port_err is not None
                or port_res is None
                or port_res.returncode != 0
                or not (port_res.stdout or "").strip()
            ):
                raise PgTestEnvironmentError(
                    "CONTAINER_PORT_FAILED", "无法获取隔离容器回环映射端口"
                )
            self.host_port = int(port_res.stdout.strip().splitlines()[0].rsplit(":", 1)[1])

            ready = False
            for _ in range(45):
                chk, _ = _run_docker_safe(
                    [
                        "docker",
                        "exec",
                        self.container_id,
                        "pg_isready",
                        "-U",
                        self.user,
                        "-d",
                        self.admin_db,
                    ]
                )
                if chk is not None and chk.returncode == 0:
                    ready = True
                    break
                time.sleep(0.5)
            if not ready:
                raise PgTestEnvironmentError(
                    "CONTAINER_NOT_READY", "隔离 PostgreSQL 测试容器未在超时内就绪"
                )

            asyncio.run(self._probe_and_init_template())
            self.started = True
            return self
        except Exception as start_exc:
            orig_code = getattr(start_exc, "code", None) or type(start_exc).__name__
            try:
                report = self.cleanup()
            except Exception as cleanup_exc:
                fallback_report = {
                    "ok": False,
                    "run_id": self.run_id,
                    "container_name": self.container_name,
                    "container_id": self.container_id,
                    "container_label_verified": self.container_label_verified,
                    "container_status": self.container_status,
                    "volume_status": self.volume_status,
                    "volume_inventory_state": self.volume_inventory_state,
                    "created_volume_names": list(self.created_volume_names),
                    "remaining_containers": [],
                    "remaining_volumes": [],
                    "errors": [f"CLEANUP_EXCEPTION:{type(cleanup_exc).__name__}"],
                }
                self._cleanup_report = fallback_report
                raise PgCleanupVerificationError(
                    fallback_report,
                    message=(
                        f"CLEANUP_UNVERIFIED（原始启动失败={orig_code}）: "
                        "容器启动失败且清理过程发生异常"
                    ),
                    original_error=start_exc,
                    cleanup_error=cleanup_exc,
                ) from start_exc
            if not report["ok"]:
                raise PgCleanupVerificationError(
                    report,
                    message=(
                        f"CLEANUP_UNVERIFIED（原始启动失败={orig_code}）: "
                        "容器启动失败且隔离资源清理无法核实或存在残留"
                    ),
                    original_error=start_exc,
                ) from start_exc
            raise

    async def _probe_and_init_template(self) -> None:
        admin_url = self.db_url(self.admin_db)
        reachable = False
        for _ in range(20):
            eng = create_async_engine(admin_url, poolclass=pool.NullPool)
            try:
                async with eng.connect() as conn:
                    await conn.execute(sa.text("SELECT 1"))
                    reachable = True
                    break
            except Exception:
                await asyncio.sleep(0.3)
            finally:
                await eng.dispose()
        if not reachable:
            raise PgTestEnvironmentError(
                "CONTAINER_TCP_UNREACHABLE", "宿主机无法通过回环端口连接隔离 PostgreSQL 容器"
            )

        self.pg_version = self._exec_psql(self.admin_db, "SHOW server_version;").stdout.strip()
        self.vector_version = self._exec_psql(
            self.admin_db,
            "SELECT COALESCE((SELECT default_version FROM pg_available_extensions "
            "WHERE name = 'vector'), 'missing');",
        ).stdout.strip()
        if not self.pg_version.startswith("16."):
            raise PgTestEnvironmentError(
                "PG_VERSION_MISMATCH",
                f"隔离容器 PostgreSQL 版本不符（期望 16.x，实际 {self.pg_version}）",
            )
        if self.vector_version == "missing":
            raise PgTestEnvironmentError(
                "PGVECTOR_MISSING", "隔离容器中未找到 pgvector 扩展"
            )

        # 使用 template0 创建模板库，并用真实 Alembic 迁移初始化结构，绝不调用 create_all。
        self._exec_psql(
            self.admin_db,
            f'CREATE DATABASE "{self.template_db}" TEMPLATE template0 ENCODING \'UTF8\';',
        )
        template_url = self.db_url(self.template_db)
        await upgrade_database(template_url, target="head")
        schema = await inspect_schema(template_url)
        if not schema.ok:
            raise PgTestEnvironmentError(
                "TEMPLATE_SCHEMA_INVALID",
                "模板库迁移后结构校验未通过："
                + "; ".join(schema.missing_tables + schema.extra_tables + schema.diffs),
            )
        vec_installed = self._exec_psql(
            self.template_db,
            "SELECT COALESCE((SELECT extversion FROM pg_extension WHERE extname = 'vector'), '');",
        ).stdout.strip()
        if not vec_installed:
            raise PgTestEnvironmentError(
                "TEMPLATE_VECTOR_NOT_INSTALLED", "模板库迁移后未安装 vector 扩展"
            )

        # 断开模板库残留会话并禁止新连接，确保后续 CREATE DATABASE ... TEMPLATE 安全高效。
        self._exec_psql(
            self.admin_db,
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            f"WHERE datname = '{self.template_db}' AND pid <> pg_backend_pid();",
        )
        self._exec_psql(
            self.admin_db,
            f'ALTER DATABASE "{self.template_db}" '
            "WITH is_template = true ALLOW_CONNECTIONS = false;",
        )

    def create_test_database(self) -> str:
        if not self.started:
            raise PgTestEnvironmentError("CLUSTER_NOT_STARTED", "隔离集群尚未初始化模板库")
        seq = next(self._db_seq)
        db_name = f"smartpv_case_{seq}_{secrets.token_hex(4)}"
        self.managed_databases.add(db_name)
        try:
            self._exec_psql(
                self.admin_db,
                f'CREATE DATABASE "{db_name}" TEMPLATE "{self.template_db}";',
            )
        except Exception:
            self.managed_databases.discard(db_name)
            raise
        return db_name

    def drop_test_database(self, db_name: str) -> None:
        candidate = (db_name or "").strip()
        if not candidate or "://" in candidate or "/" in candidate or ":" in candidate:
            raise PgTestSafetyError(
                "UNMANAGED_DATABASE_TARGET",
                "拒绝向外部连接地址或非受管名称执行删库操作",
            )
        if candidate not in self.managed_databases:
            raise PgTestSafetyError(
                "UNMANAGED_DATABASE_TARGET",
                f"拒绝删除非本轮受管测试数据库: {candidate}",
            )
        self._exec_psql(
            self.admin_db,
            f'DROP DATABASE IF EXISTS "{candidate}" WITH (FORCE);',
        )
        self.managed_databases.discard(candidate)

    def cleanup(self) -> dict[str, Any]:
        if self._cleanup_report is not None:
            return dict(self._cleanup_report)

        remaining_containers: list[str] = []
        remaining_volumes: list[str] = []
        errors: list[str] = []
        label_mismatch = False

        if self.container_owned and self.container_id:
            if not self.container_label_verified and self._verify_container_label() == "mismatch":
                label_mismatch = True
            if label_mismatch:
                self.container_status = "unverified"
                errors.append("CONTAINER_LABEL_MISMATCH")
            else:
                if (
                    not self.created_volume_names
                    and self.volume_inventory_state in ("query_failed", "not_applicable")
                ):
                    self._inspect_container_volumes()
                rm_res, rm_err = _run_docker_safe(["docker", "rm", "-f", "-v", self.container_id])
                if rm_err is not None or rm_res is None:
                    errors.append(rm_err or "CONTAINER_RM_FAILED")
                elif rm_res.returncode != 0:
                    errors.append("CONTAINER_RM_NONZERO")

                ps_res, ps_err = _run_docker_safe(
                    [
                        "docker",
                        "ps",
                        "-a",
                        "--filter",
                        f"id={self.container_id}",
                        "--format",
                        "{{.ID}}",
                    ]
                )
                if ps_err is not None or ps_res is None or ps_res.returncode != 0:
                    self.container_status = "unverified"
                    errors.append("CONTAINER_PS_QUERY_FAILED")
                else:
                    remaining_containers = [
                        line.strip()
                        for line in (ps_res.stdout or "").splitlines()
                        if line.strip()
                    ]
                    if remaining_containers:
                        self.container_status = "residual"
                        errors.append("CONTAINER_RESIDUAL")
                    else:
                        self.container_status = "cleaned"
        else:
            self.container_status = "not_created"

        if not (self.container_owned and self.container_id):
            self.volume_status = "not_created"
        elif label_mismatch:
            self.volume_status = "unverified"
        elif self.created_volume_names:
            vol_unverified = False
            for vol_name in self.created_volume_names:
                v_res, v_err = _run_docker_safe(
                    [
                        "docker",
                        "volume",
                        "ls",
                        "--filter",
                        f"name=^{vol_name}$",
                        "--format",
                        "{{.Name}}",
                    ]
                )
                if v_err is not None or v_res is None or v_res.returncode != 0:
                    vol_unverified = True
                    errors.append(f"VOLUME_QUERY_FAILED:{vol_name}")
                else:
                    found = [
                        line.strip()
                        for line in (v_res.stdout or "").splitlines()
                        if line.strip() == vol_name
                    ]
                    remaining_volumes.extend(found)
            if vol_unverified:
                self.volume_status = "unverified"
            elif remaining_volumes:
                self.volume_status = "residual"
                errors.append("VOLUME_RESIDUAL")
            else:
                self.volume_status = "cleaned"
        elif self.volume_inventory_state == "verified_empty":
            self.volume_status = "not_created"
        else:
            self.volume_status = "unverified"
            errors.append("VOLUME_INVENTORY_UNVERIFIED")

        cleanup_ok = (
            self.container_status in ("cleaned", "not_created")
            and self.volume_status in ("cleaned", "not_created")
            and not errors
        )
        report = {
            "ok": cleanup_ok,
            "run_id": self.run_id,
            "container_name": self.container_name,
            "container_id": self.container_id,
            "container_label_verified": self.container_label_verified,
            "container_status": self.container_status,
            "volume_status": self.volume_status,
            "volume_inventory_state": self.volume_inventory_state,
            "created_volume_names": list(self.created_volume_names),
            "remaining_containers": remaining_containers,
            "remaining_volumes": remaining_volumes,
            "errors": errors,
        }
        self._cleanup_report = report
        return dict(report)

    def __enter__(self) -> PgTestCluster:
        return self.start()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        report = self.cleanup()
        if not report["ok"]:
            msg = "CLEANUP_UNVERIFIED: 隔离测试容器或匿名卷清理无法核实或存在残留"
            if exc is not None:
                orig_code = getattr(exc, "code", None) or type(exc).__name__
                msg = f"CLEANUP_UNVERIFIED（原始异常={orig_code}）: 隔离资源清理无法核实或存在残留"
            raise PgCleanupVerificationError(report, message=msg, original_error=exc) from exc
        return False


class PgTestDatabase:
    """Redacted per-test PostgreSQL database handle; secrets never appear in repr or str."""

    def __init__(self, cluster: PgTestCluster, db_name: str) -> None:
        self._cluster = cluster
        self._db_name = db_name

    @property
    def db_name(self) -> str:
        return self._db_name

    @property
    def host(self) -> str:
        return "127.0.0.1"

    @property
    def port(self) -> int:
        return self._cluster.host_port

    @property
    def redacted_url(self) -> str:
        return f"postgresql+asyncpg://***:***@{self.host}:{self.port}/{self._db_name}"

    def render_url(self) -> str:
        """Return the real asyncpg URL only at explicit connection sites."""
        return assert_managed_test_db_url(self._cluster.db_url(self._db_name), self._cluster)

    def matches_url(self, candidate_url: str) -> bool:
        """Compare a candidate connection URL without exposing credentials in assertions."""
        return hmac.compare_digest(str(candidate_url or ""), self.render_url())

    def matches_settings(self, settings_obj: Any) -> bool:
        return self.matches_url(getattr(settings_obj, "database_url", ""))

    def matches_session(self, session: Any) -> bool:
        bind = getattr(session, "bind", None)
        url_obj = getattr(bind, "url", None)
        if url_obj is None:
            return False
        return self.matches_url(url_obj.render_as_string(hide_password=False))

    def __repr__(self) -> str:
        return f"PgTestDatabase(db={self._db_name!r}, host={self.host!r}, port={self.port})"

    def __str__(self) -> str:
        return self.redacted_url


def assert_managed_test_db_url(database_url: str, cluster: PgTestCluster) -> str:
    """Validate that a database URL belongs exclusively to the active PgTestCluster."""
    if not cluster.started or cluster.host_port <= 0:
        raise PgTestSafetyError("UNMANAGED_DATABASE_TARGET", "隔离集群未启动，拒绝外部连接操作")
    try:
        parsed = make_url(database_url)
    except Exception as exc:
        raise PgTestSafetyError("UNMANAGED_DATABASE_TARGET", "无效的数据库连接串") from exc
    if (
        parsed.get_backend_name() != "postgresql"
        or parsed.host != "127.0.0.1"
        or parsed.port != cluster.host_port
        or parsed.username != cluster.user
        or (parsed.database or "") not in cluster.managed_databases
    ):
        raise PgTestSafetyError(
            "UNMANAGED_DATABASE_TARGET",
            f"拒绝操作非本轮受管测试库: {parsed.database or '<empty>'}",
        )
    return database_url

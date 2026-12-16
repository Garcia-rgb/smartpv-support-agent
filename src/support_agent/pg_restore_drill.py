"""Isolated PostgreSQL backup and restore drill utilities (Tier 2 B1-PG03)."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PG_IMAGE = "pgvector/pgvector:pg16"
PG_CONTAINER_PREFIX = "smartpv-b1pg03-"


def _ensure_orm_models_loaded() -> Any:
    """Load ORM Base and models in an isolated cwd/env without leaking .env."""
    db_mod = sys.modules.get("support_agent.db")
    if db_mod is not None:
        from . import models as _models  # noqa: F401

        return db_mod.Base

    orig_cwd = os.getcwd()
    env_keys = (
        "DATABASE_URL",
        "EMBEDDING_BACKEND",
        "EMBEDDING_DIMENSION",
        "AGENT_CONFIG_FILE",
        "AGENT_EXPERIMENT_FILE",
        "SUPPORT_AGENT_RUNTIME_MODE",
        "APP_ENV",
    )
    saved_env: dict[str, str | None] = {key: os.environ.get(key) for key in env_keys}
    empty_dir = Path(tempfile.mkdtemp(prefix="smartpv_orm_iso_"))
    try:
        os.chdir(empty_dir)
        os.environ["DATABASE_URL"] = "postgresql+asyncpg://pgdrill:placeholder@127.0.0.1:5432/pgdrill"
        os.environ["EMBEDDING_BACKEND"] = "hash"
        os.environ["EMBEDDING_DIMENSION"] = "384"
        for key in (
            "AGENT_CONFIG_FILE",
            "AGENT_EXPERIMENT_FILE",
            "SUPPORT_AGENT_RUNTIME_MODE",
            "APP_ENV",
        ):
            os.environ.pop(key, None)
        cfg_mod = sys.modules.get("support_agent.config")
        if cfg_mod is not None and hasattr(cfg_mod, "get_settings"):
            with contextlib.suppress(Exception):
                cfg_mod.get_settings.cache_clear()
        from . import db as imported_db
        from . import models as _models  # noqa: F401

        return imported_db.Base
    finally:
        with contextlib.suppress(OSError):
            os.chdir(orig_cwd)
        shutil.rmtree(empty_dir, ignore_errors=True)
        for key, prev in saved_env.items():
            if prev is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = prev
        cfg_mod = sys.modules.get("support_agent.config")
        if cfg_mod is not None and hasattr(cfg_mod, "get_settings"):
            with contextlib.suppress(Exception):
                cfg_mod.get_settings.cache_clear()


class RestoreSafetyError(RuntimeError):
    """Raised before any restore write when target/archive validation fails."""

    def __init__(self, error_category: str, message: str) -> None:
        self.error_category = error_category
        super().__init__(f"{error_category}: {message}")


class DrillStageError(RuntimeError):
    """Raised when a drill stage fails with a sanitized category."""

    def __init__(self, stage: str, error_category: str, message: str) -> None:
        self.stage = stage
        self.error_category = error_category
        super().__init__(f"[{stage}] {error_category}: {message}")


def _clean_python_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env: dict[str, str] = {}
    for key in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATH", "PATHEXT", "TEMP", "TMP"):
        if key in os.environ:
            env[key] = os.environ[key]
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["DISABLE_SQLALCHEMY_CEXT"] = "1"
    env["PYTHONPATH"] = os.pathsep.join(
        [
            str(ROOT / "src"),
            str(ROOT / ".localdeps"),
            str(ROOT / ".localdeps" / "win32"),
            str(ROOT / ".localdeps" / "win32" / "lib"),
            str(ROOT / ".testdeps"),
        ]
    )
    if extra:
        env.update(extra)
    return env


def redact_text(text: str, *secrets_to_hide: str) -> str:
    """Strip known credentials, connection strings, and non-empty sensitive markers."""
    cleaned = text
    for item in secrets_to_hide:
        if item:
            cleaned = cleaned.replace(item, "[REDACTED]")
    return cleaned


def _run_subprocess_safe(
    cmd: list[str],
    *,
    input_data: Any = None,
    env: dict[str, str] | None = None,
    text_mode: bool = True,
) -> tuple[subprocess.CompletedProcess[Any] | None, str | None]:
    try:
        if text_mode:
            proc = subprocess.run(
                cmd,
                input=input_data,
                env=env,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                text=True,
                check=False,
            )
        else:
            proc = subprocess.run(
                cmd,
                input=input_data,
                env=env,
                capture_output=True,
                text=False,
                check=False,
            )
        return proc, None
    except FileNotFoundError:
        return None, "DOCKER_UNAVAILABLE"
    except OSError:
        return None, "SUBPROCESS_OS_ERROR"


def _cleanup_temp_dir(drill_dir: Path) -> tuple[bool, str]:
    if not drill_dir.exists():
        return True, "cleaned"
    shutil.rmtree(drill_dir, ignore_errors=True)
    if not drill_dir.exists():
        return True, "cleaned"
    return False, "residual"


@dataclass
class PgDrillSession:
    """Manages an isolated, disposable PostgreSQL container and temporary drill workspace."""

    image: str = DEFAULT_PG_IMAGE
    work_dir: Path | None = None
    run_id: str = field(init=False)
    container_name: str = field(init=False)
    container_id: str | None = field(default=None, init=False)
    container_owned: bool = field(default=False, init=False)
    created_volume_names: list[str] = field(default_factory=list, init=False)
    user: str = field(init=False)
    password: str = field(init=False)
    source_db: str = field(init=False)
    restore_db: str = field(init=False)
    fault_db: str = field(init=False)
    host_port: int = field(default=0, init=False)
    drill_dir: Path = field(init=False)
    managed_restore_targets: set[str] = field(default_factory=set, init=False)
    mid_fault_databases: set[str] = field(default_factory=set, init=False)
    created_databases: set[str] = field(default_factory=set, init=False)
    _template0_baseline: dict[str, set[str]] = field(default_factory=dict, init=False)
    image_digest: str = field(default="", init=False)
    pg_version: str = field(default="", init=False)
    pg_dump_version: str = field(default="", init=False)
    pg_restore_version: str = field(default="", init=False)
    vector_version: str = field(default="", init=False)
    container_status: str = field(default="not_created", init=False)
    volume_status: str = field(default="not_created", init=False)
    volume_inventory_state: str = field(default="not_applicable", init=False)
    container_label_verified: bool = field(default=False, init=False)
    temp_dir_status: str = field(default="pending", init=False)
    container_removed: bool = field(default=False, init=False)
    temp_dir_removed: bool = field(default=False, init=False)
    _cleanup_result: dict[str, Any] | None = field(default=None, init=False)
    _entered: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        suffix = secrets.token_hex(6)
        self.run_id = secrets.token_hex(8)
        self.container_name = f"{PG_CONTAINER_PREFIX}{suffix}"
        self.user = f"drill_{suffix}"
        self.password = f"Dp_{secrets.token_hex(10)}"
        self.source_db = f"smartpv_src_{suffix}"
        self.restore_db = f"smartpv_rst_{suffix}"
        self.fault_db = f"smartpv_flt_{suffix}"
        self.managed_restore_targets = {self.restore_db, self.fault_db}
        self.mid_fault_databases = set()
        self.created_databases = {self.source_db, self.restore_db, self.fault_db}
        if self.work_dir is not None:
            base = Path(self.work_dir)
            base.mkdir(parents=True, exist_ok=True)
            self.drill_dir = base / f"drill_{suffix}"
            self.drill_dir.mkdir(parents=True, exist_ok=True)
        else:
            self.drill_dir = Path(tempfile.mkdtemp(prefix="smartpv_pg03_"))

    def db_url(self, db_name: str) -> str:
        return (
            f"postgresql+asyncpg://{self.user}:{self.password}"
            f"@127.0.0.1:{self.host_port}/{db_name}"
        )

    def exec_pg_tool(
        self,
        cmd_args: list[str],
        *,
        stdin_bytes: bytes | None = None,
        text_mode: bool = True,
    ) -> subprocess.CompletedProcess[Any]:
        """Run a PostgreSQL tool inside this session's isolated container without CLI passwords."""
        target_ref = self.container_id or self.container_name
        env = os.environ.copy()
        env["PGPASSWORD"] = self.password
        docker_cmd = ["docker", "exec"]
        if stdin_bytes is not None:
            docker_cmd.append("-i")
        docker_cmd.extend(["-e", "PGPASSWORD", target_ref, *cmd_args])
        payload: Any = (
            stdin_bytes.decode("utf-8") if (text_mode and stdin_bytes is not None) else stdin_bytes
        )
        proc, err = _run_subprocess_safe(
            docker_cmd, input_data=payload, env=env, text_mode=text_mode
        )
        if err is not None or proc is None:
            raise DrillStageError("pg_tool", err or "DOCKER_UNAVAILABLE", "容器命令执行不可用")
        return proc

    def _verify_container_label(self) -> str:
        if not self.container_id:
            self.container_label_verified = False
            return "unverified"
        lbl_res, lbl_err = _run_subprocess_safe(
            [
                "docker",
                "inspect",
                self.container_id,
                "--format",
                '{{index .Config.Labels "smartpv.drill_run_id"}}',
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
        if observed:
            return "mismatch"
        return "unverified"

    def _inspect_container_volumes(self) -> bool:
        if not self.container_id:
            self.volume_inventory_state = "not_applicable"
            return False
        vol_res, vol_err = _run_subprocess_safe(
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

    def _start_container(self) -> None:
        run_res, run_err = _run_subprocess_safe(
            [
                "docker",
                "run",
                "-d",
                "--rm",
                "--label",
                f"smartpv.drill_run_id={self.run_id}",
                "--name",
                self.container_name,
                "-e",
                f"POSTGRES_USER={self.user}",
                "-e",
                f"POSTGRES_PASSWORD={self.password}",
                "-e",
                f"POSTGRES_DB={self.source_db}",
                "-p",
                "127.0.0.1:0:5432",
                self.image,
            ]
        )
        if run_err is not None:
            raise DrillStageError(
                "env_setup",
                run_err,
                "无法调用 docker 命令，请确认本机 Docker 环境可用",
            )
        if run_res is None or run_res.returncode != 0 or not (run_res.stdout or "").strip():
            raise DrillStageError(
                "env_setup",
                "CONTAINER_START_FAILED",
                "无法启动隔离 PostgreSQL 演练容器，请确认本机 Docker Engine 与镜像可用",
            )

        self.container_id = run_res.stdout.strip().splitlines()[0].strip()
        self.container_owned = True
        self._verify_container_label()
        self._inspect_container_volumes()

        port_res, port_err = _run_subprocess_safe(
            ["docker", "port", self.container_id, "5432/tcp"]
        )
        if port_err or port_res is None or port_res.returncode != 0 or not port_res.stdout.strip():
            raise DrillStageError(
                "env_setup", "CONTAINER_PORT_FAILED", "无法获取隔离容器回环映射端口"
            )
        self.host_port = int(port_res.stdout.strip().splitlines()[0].rsplit(":", 1)[1])

        ready = False
        for _ in range(45):
            chk, _ = _run_subprocess_safe(
                [
                    "docker",
                    "exec",
                    self.container_id,
                    "pg_isready",
                    "-U",
                    self.user,
                    "-d",
                    self.source_db,
                ]
            )
            if chk is not None and chk.returncode == 0:
                ready = True
                break
            time.sleep(1)
        if not ready:
            raise DrillStageError(
                "env_setup", "CONTAINER_NOT_READY", "隔离 PostgreSQL 容器在 45 秒内未就绪"
            )

        async def _probe_tcp() -> None:
            url = self.db_url(self.source_db)
            for _ in range(15):
                eng = create_async_engine(url)
                try:
                    async with eng.connect() as conn:
                        await conn.execute(sa.text("SELECT 1"))
                        return
                except Exception:
                    await asyncio.sleep(0.5)
                finally:
                    await eng.dispose()
            raise DrillStageError(
                "env_setup", "CONTAINER_TCP_UNREACHABLE", "宿主机无法通过回环端口连接容器"
            )

        asyncio.run(_probe_tcp())

        digest_res, _ = _run_subprocess_safe(
            ["docker", "image", "inspect", self.image, "--format", "{{index .RepoDigests 0}}"]
        )
        if digest_res is not None and digest_res.returncode == 0 and digest_res.stdout.strip():
            self.image_digest = digest_res.stdout.strip()

        self.pg_version = self._scalar_sql(self.source_db, "SHOW server_version;")
        self.vector_version = self._scalar_sql(
            self.source_db,
            "SELECT COALESCE((SELECT default_version FROM pg_available_extensions "
            "WHERE name = 'vector'), 'missing');",
        )
        dump_ver = self.exec_pg_tool(["pg_dump", "--version"])
        self.pg_dump_version = (dump_ver.stdout or "").strip()
        rst_ver = self.exec_pg_tool(["pg_restore", "--version"])
        self.pg_restore_version = (rst_ver.stdout or "").strip()

        for target_db in sorted(self.managed_restore_targets):
            self.create_empty_database(target_db)
        self._template0_baseline = self._collect_database_user_objects(self.restore_db)

    def _scalar_sql(self, db_name: str, sql: str) -> str:
        res = self.exec_pg_tool(
            [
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
            ]
        )
        if res.returncode != 0:
            raise DrillStageError("sql_query", "SQL_QUERY_FAILED", "隔离库查询失败")
        return (res.stdout or "").strip()

    def create_empty_database(self, db_name: str) -> None:
        """Create a fresh template0 empty database owned by this session's role."""
        if db_name not in self.created_databases:
            raise RestoreSafetyError(
                "RESTORE_TARGET_UNMANAGED",
                f"拒绝创建不属于本轮演练的数据库: {db_name}",
            )
        sql = f'CREATE DATABASE "{db_name}" TEMPLATE template0 ENCODING \'UTF8\';'
        res = self.exec_pg_tool(
            ["psql", "-U", self.user, "-d", self.source_db, "-v", "ON_ERROR_STOP=1", "-c", sql]
        )
        if res.returncode != 0:
            raise DrillStageError(
                "env_setup", "CREATE_DATABASE_FAILED", f"创建隔离空库 {db_name} 失败"
            )

    def register_target_database(self, db_name: str) -> None:
        self.created_databases.add(db_name)
        self.managed_restore_targets.add(db_name)

    def register_mid_fault_database(self, db_name: str) -> None:
        self.register_target_database(db_name)
        self.mid_fault_databases.add(db_name)

    def drop_database_if_managed(self, db_name: str) -> None:
        if db_name not in self.managed_restore_targets:
            raise RestoreSafetyError(
                "DROP_TARGET_UNMANAGED",
                f"拒绝删除非本轮受管目标库: {db_name}",
            )
        sql = f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE);'
        res = self.exec_pg_tool(
            ["psql", "-U", self.user, "-d", self.source_db, "-v", "ON_ERROR_STOP=1", "-c", sql]
        )
        if res.returncode != 0:
            raise DrillStageError(
                "cleanup", "DROP_DATABASE_FAILED", f"丢弃失败目标库 {db_name} 失败"
            )

    def _list_sql(self, db_name: str, sql: str) -> list[str]:
        out = self._scalar_sql(db_name, sql)
        return [line.strip() for line in out.splitlines() if line.strip()]

    def _collect_database_user_objects(self, db_name: str) -> dict[str, set[str]]:
        schemas = set(
            self._list_sql(
                db_name,
                "SELECT nspname FROM pg_namespace "
                "WHERE nspname NOT IN ('public', 'pg_catalog', 'information_schema') "
                "AND nspname NOT LIKE 'pg_toast%' AND nspname NOT LIKE 'pg_temp%';",
            )
        )
        relations = set(
            self._list_sql(
                db_name,
                "SELECT n.nspname || '.' || c.relname FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') "
                "AND n.nspname NOT LIKE 'pg_toast%' AND n.nspname NOT LIKE 'pg_temp%' "
                "AND c.relkind IN ('r','p','v','m','f','S') "
                "AND NOT EXISTS ("
                "SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_class'::regclass "
                "AND d.objid = c.oid AND d.deptype = 'e');",
            )
        )
        functions = set(
            self._list_sql(
                db_name,
                "SELECT n.nspname || '.' || p.proname FROM pg_proc p "
                "JOIN pg_namespace n ON n.oid = p.pronamespace "
                "WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') "
                "AND n.nspname NOT LIKE 'pg_toast%' AND n.nspname NOT LIKE 'pg_temp%' "
                "AND NOT EXISTS ("
                "SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_proc'::regclass "
                "AND d.objid = p.oid AND d.deptype = 'e');",
            )
        )
        types = set(
            self._list_sql(
                db_name,
                "SELECT n.nspname || '.' || t.typname FROM pg_type t "
                "JOIN pg_namespace n ON n.oid = t.typnamespace "
                "WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') "
                "AND n.nspname NOT LIKE 'pg_toast%' AND n.nspname NOT LIKE 'pg_temp%' "
                "AND NOT EXISTS ("
                "SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_type'::regclass "
                "AND d.objid = t.oid AND d.deptype IN ('i', 'a', 'e'));",
            )
        )
        extensions = set(
            self._list_sql(
                db_name,
                "SELECT extname FROM pg_extension WHERE extname <> 'plpgsql';",
            )
        )
        event_triggers = set(
            self._list_sql(
                db_name,
                "SELECT evtname FROM pg_event_trigger;",
            )
        )
        other_objects = set(
            self._list_sql(
                db_name,
                "SELECT 'operator:' || n.nspname || '.' || o.oprname "
                "FROM pg_operator o "
                "JOIN pg_namespace n ON n.oid = o.oprnamespace "
                "WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') "
                "AND n.nspname NOT LIKE 'pg_toast%' AND n.nspname NOT LIKE 'pg_temp%' "
                "AND NOT EXISTS (SELECT 1 FROM pg_depend d "
                "WHERE d.classid = 'pg_operator'::regclass "
                "AND d.objid = o.oid AND d.deptype IN ('i', 'e')) "
                "UNION ALL "
                "SELECT 'collation:' || n.nspname || '.' || c.collname "
                "FROM pg_collation c "
                "JOIN pg_namespace n ON n.oid = c.collnamespace "
                "WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') "
                "AND n.nspname NOT LIKE 'pg_toast%' AND n.nspname NOT LIKE 'pg_temp%' "
                "AND NOT EXISTS (SELECT 1 FROM pg_depend d "
                "WHERE d.classid = 'pg_collation'::regclass "
                "AND d.objid = c.oid AND d.deptype IN ('i', 'e')) "
                "UNION ALL "
                "SELECT 'conversion:' || n.nspname || '.' || v.conname "
                "FROM pg_conversion v "
                "JOIN pg_namespace n ON n.oid = v.connamespace "
                "WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') "
                "AND n.nspname NOT LIKE 'pg_toast%' AND n.nspname NOT LIKE 'pg_temp%' "
                "AND NOT EXISTS (SELECT 1 FROM pg_depend d "
                "WHERE d.classid = 'pg_conversion'::regclass "
                "AND d.objid = v.oid AND d.deptype IN ('i', 'e')) "
                "UNION ALL "
                "SELECT 'ts_config:' || n.nspname || '.' || cfg.cfgname "
                "FROM pg_ts_config cfg "
                "JOIN pg_namespace n ON n.oid = cfg.cfgnamespace "
                "WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') "
                "AND n.nspname NOT LIKE 'pg_toast%' AND n.nspname NOT LIKE 'pg_temp%' "
                "AND NOT EXISTS (SELECT 1 FROM pg_depend d "
                "WHERE d.classid = 'pg_ts_config'::regclass "
                "AND d.objid = cfg.oid AND d.deptype IN ('i', 'e')) "
                "UNION ALL "
                "SELECT 'ts_dict:' || n.nspname || '.' || td.dictname "
                "FROM pg_ts_dict td "
                "JOIN pg_namespace n ON n.oid = td.dictnamespace "
                "WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') "
                "AND n.nspname NOT LIKE 'pg_toast%' AND n.nspname NOT LIKE 'pg_temp%' "
                "AND NOT EXISTS (SELECT 1 FROM pg_depend d "
                "WHERE d.classid = 'pg_ts_dict'::regclass "
                "AND d.objid = td.oid AND d.deptype IN ('i', 'e')) "
                "UNION ALL "
                "SELECT 'ts_parser:' || n.nspname || '.' || tp.prsname "
                "FROM pg_ts_parser tp "
                "JOIN pg_namespace n ON n.oid = tp.prsnamespace "
                "WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') "
                "AND n.nspname NOT LIKE 'pg_toast%' AND n.nspname NOT LIKE 'pg_temp%' "
                "AND NOT EXISTS (SELECT 1 FROM pg_depend d "
                "WHERE d.classid = 'pg_ts_parser'::regclass "
                "AND d.objid = tp.oid AND d.deptype IN ('i', 'e')) "
                "UNION ALL "
                "SELECT 'ts_template:' || n.nspname || '.' || tt.tmplname "
                "FROM pg_ts_template tt "
                "JOIN pg_namespace n ON n.oid = tt.tmplnamespace "
                "WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') "
                "AND n.nspname NOT LIKE 'pg_toast%' AND n.nspname NOT LIKE 'pg_temp%' "
                "AND NOT EXISTS (SELECT 1 FROM pg_depend d "
                "WHERE d.classid = 'pg_ts_template'::regclass "
                "AND d.objid = tt.oid AND d.deptype IN ('i', 'e')) "
                "UNION ALL "
                "SELECT 'publication:' || p.pubname "
                "FROM pg_publication p "
                "WHERE NOT EXISTS (SELECT 1 FROM pg_depend d "
                "WHERE d.classid = 'pg_publication'::regclass "
                "AND d.objid = p.oid AND d.deptype IN ('i', 'e'));",
            )
        )
        return {
            "schemas": schemas,
            "relations": relations,
            "functions": functions,
            "types": types,
            "extensions": extensions,
            "event_triggers": event_triggers,
            "other_objects": other_objects,
        }

    def inspect_database_user_objects(
        self,
        db_name: str,
        *,
        allow_mid_fault_objects: bool = False,
    ) -> dict[str, int]:
        collected = self._collect_database_user_objects(db_name)
        baseline = self._template0_baseline
        schemas = collected["schemas"] - baseline.get("schemas", set())
        relations = collected["relations"] - baseline.get("relations", set())
        functions = collected["functions"] - baseline.get("functions", set())
        types = collected["types"] - baseline.get("types", set())
        extensions = collected["extensions"] - baseline.get("extensions", set())
        event_triggers = collected["event_triggers"] - baseline.get("event_triggers", set())
        other_objects = collected["other_objects"] - baseline.get("other_objects", set())
        if allow_mid_fault_objects and db_name in self.mid_fault_databases:
            schemas -= {"_drill_fault"}
            relations -= {"_drill_fault.ddl_counter"}
            functions -= {"_drill_fault.abort_mid_restore"}
            event_triggers -= {"drill_mid_restore_abort"}
        return {
            "user_schemas": len(schemas),
            "user_relations": len(relations),
            "user_functions": len(functions),
            "user_types": len(types),
            "user_extensions": len(extensions),
            "event_triggers": len(event_triggers),
            "other_user_objects": len(other_objects),
            "total": (
                len(schemas)
                + len(relations)
                + len(functions)
                + len(types)
                + len(extensions)
                + len(event_triggers)
                + len(other_objects)
            ),
        }

    def count_public_objects(self, db_name: str) -> int:
        cnt = self._scalar_sql(
            db_name,
            "SELECT count(*) FROM pg_class c "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'public' AND c.relkind IN ('r','p','v','m','f','S');",
        )
        ext_cnt = self._scalar_sql(
            db_name,
            "SELECT count(*) FROM pg_extension WHERE extname <> 'plpgsql';",
        )
        return int(cnt) + int(ext_cnt)

    def cleanup(self) -> dict[str, Any]:
        if self._cleanup_result is not None:
            return dict(self._cleanup_result)

        remaining_containers: list[str] = []
        label_mismatch = False
        if self.container_owned and self.container_id:
            if not self.container_label_verified and self._verify_container_label() == "mismatch":
                label_mismatch = True
            if label_mismatch:
                self.container_status = "unverified"
                self.container_removed = False
            elif self.container_status != "cleaned":
                if (
                    not self.created_volume_names
                    and self.volume_inventory_state in ("query_failed", "not_applicable")
                ):
                    self._inspect_container_volumes()
                _run_subprocess_safe(["docker", "rm", "-f", "-v", self.container_id])
                ps_res, ps_err = _run_subprocess_safe(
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
                    self.container_removed = False
                else:
                    remaining_containers = [
                        line.strip()
                        for line in (ps_res.stdout or "").splitlines()
                        if line.strip()
                    ]
                    if remaining_containers:
                        self.container_status = "residual"
                        self.container_removed = False
                    else:
                        self.container_status = "cleaned"
                        self.container_removed = True
        else:
            self.container_status = "not_created"
            self.container_removed = False

        remaining_volumes: list[str] = []
        if not (self.container_owned and self.container_id):
            self.volume_status = "not_created"
        elif label_mismatch:
            self.volume_status = "unverified"
        elif self.created_volume_names:
            vol_unverified = False
            for vol_name in self.created_volume_names:
                v_res, v_err = _run_subprocess_safe(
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
            else:
                self.volume_status = "cleaned"
        elif self.volume_inventory_state == "verified_empty":
            self.volume_status = "not_created"
        else:
            self.volume_status = "unverified"

        self.temp_dir_removed, self.temp_dir_status = _cleanup_temp_dir(self.drill_dir)
        cleanup_ok = (
            self.container_status in ("cleaned", "not_created")
            and self.volume_status in ("cleaned", "not_created")
            and self.temp_dir_status == "cleaned"
        )
        result = {
            "ok": cleanup_ok,
            "container_status": self.container_status,
            "container_removed": self.container_removed,
            "container_label_verified": self.container_label_verified,
            "volume_status": self.volume_status,
            "volume_inventory_state": self.volume_inventory_state,
            "temp_dir_status": self.temp_dir_status,
            "temp_dir_removed": self.temp_dir_removed,
            "remaining_session_containers": remaining_containers,
            "remaining_volumes": remaining_volumes,
        }
        self._cleanup_result = result
        return dict(result)

    def __enter__(self) -> PgDrillSession:
        self._entered = True
        try:
            self._start_container()
        except Exception:
            self.cleanup()
            raise
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.cleanup()


def validate_restore_target(session: PgDrillSession, target: str) -> str:
    """Validate target database BEFORE any restore write; raise RestoreSafetyError on violation."""
    candidate = (target or "").strip()
    if not candidate or "://" in candidate or "/" in candidate or ":" in candidate:
        raise RestoreSafetyError(
            "RESTORE_TARGET_UNMANAGED",
            "拒绝恢复到外部连接地址或非受管目标名",
        )
    if candidate == session.source_db:
        raise RestoreSafetyError(
            "RESTORE_TARGET_IS_SOURCE",
            "禁止将源库作为恢复目标",
        )
    if candidate not in session.managed_restore_targets:
        raise RestoreSafetyError(
            "RESTORE_TARGET_UNMANAGED",
            f"目标库 {candidate} 不属于本轮演练创建的受管目标库",
        )
    allow_mid = candidate in session.mid_fault_databases
    counts = session.inspect_database_user_objects(
        candidate, allow_mid_fault_objects=allow_mid
    )
    if counts["total"] > 0:
        raise RestoreSafetyError(
            "RESTORE_TARGET_NOT_EMPTY",
            f"目标库 {candidate} 非空或存在未登记用户对象，恢复前拒绝写入",
        )
    return candidate


def run_clean_repo_script(
    cwd: Path,
    script_rel: str,
    args: list[str],
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(ROOT / script_rel), *args],
        cwd=str(cwd),
        env=_clean_python_env(extra_env),
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        text=True,
        check=False,
    )


@dataclass
class ArchiveMetadata:
    """Metadata and integrity digest for a pg_dump custom-format archive."""

    path: Path
    size_bytes: int
    sha256: str
    pg_version: str
    pg_dump_version: str
    pg_restore_version: str
    vector_version: str
    image_digest: str
    limitations: str
    elapsed_ms: int


def _utc_iso_us(dt: datetime) -> str:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC).isoformat(timespec="microseconds")
    return dt.astimezone(UTC).isoformat(timespec="microseconds")


def initialize_source_database(session: PgDrillSession, iso_cwd: Path) -> dict[str, Any]:
    """Initialize the ephemeral source DB exclusively via scripts/migrate.py."""
    t0 = time.monotonic()
    src_url = session.db_url(session.source_db)
    env = {
        "DATABASE_URL": src_url,
        "EMBEDDING_BACKEND": "hash",
        "EMBEDDING_DIMENSION": "384",
    }
    mig = run_clean_repo_script(iso_cwd, "scripts/migrate.py", [], env)
    if mig.returncode != 0:
        raise DrillStageError("init_source", "MIGRATE_FAILED", "合成源库 Alembic 迁移失败")

    chk = run_clean_repo_script(iso_cwd, "scripts/check_schema.py", ["--json"], env)
    if chk.returncode != 0:
        raise DrillStageError("init_source", "SCHEMA_CHECK_FAILED", "合成源库结构校验未通过")
    data = json.loads(chk.stdout)
    if not data.get("ok") or data.get("table_count") != 18:
        raise DrillStageError("init_source", "SCHEMA_MISMATCH", "合成源库表数量或结构不符合预期")
    return {
        "ok": True,
        "revision": data.get("current_revision"),
        "table_count": data.get("table_count"),
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
    }


def seed_synthetic_dataset(session: PgDrillSession) -> dict[str, Any]:
    """Seed synthetic multi-user relational, binary, timezone, and pgvector data into source_db."""
    _ensure_orm_models_loaded()
    from .models import (
        Conversation,
        DocumentAccessGrant,
        DocumentChunk,
        LoginSession,
        Message,
        MessageImage,
        OamPackageArtifact,
        OamSessionContext,
        SourceDocument,
        UserAccount,
    )

    t0 = time.monotonic()

    async def _seed() -> dict[str, Any]:
        eng = create_async_engine(session.db_url(session.source_db))
        factory = async_sessionmaker(eng, expire_on_commit=False)
        try:
            async with factory() as db:
                alice = UserAccount(
                    id="pg03-user-alice",
                    username="pg03_alice",
                    password_hash="scrypt$synthetic$alice",
                    role="admin",
                    active=True,
                    created_at=datetime(2026, 12, 16, 1, 2, 3, 123456, tzinfo=UTC),
                )
                bob = UserAccount(
                    id="pg03-user-bob",
                    username="pg03_bob",
                    password_hash="scrypt$synthetic$bob",
                    role="user",
                    active=True,
                    created_at=datetime(2026, 12, 16, 1, 2, 4, 234567, tzinfo=UTC),
                )
                login_sess = LoginSession(
                    token_hash="pg03_tok_" + "a" * 55,
                    user_id=alice.id,
                    expires_at=1893456000,
                    created_at=datetime(2026, 12, 16, 1, 2, 5, 345678, tzinfo=UTC),
                )
                conv_alice = Conversation(
                    id="pg03-conv-alice",
                    user_id=alice.id,
                    created_at=datetime(2026, 12, 16, 4, 5, 6, 111222, tzinfo=UTC),
                )
                conv_bob = Conversation(
                    id="pg03-conv-bob",
                    user_id=bob.id,
                    created_at=datetime(2026, 12, 16, 4, 5, 7, 333444, tzinfo=UTC),
                )
                msg_alice = Message(
                    id="pg03-msg-alice",
                    session_id=conv_alice.id,
                    role="user",
                    content="逆变器直流侧绝缘阻抗偏低，如何结合绝缘监测告警逐串排查？",
                    citations=[{"source": "pg03_public_guide.md", "page": 1}],
                    created_at=datetime(2026, 12, 16, 4, 5, 6, 789123, tzinfo=UTC),
                )
                msg_alice_2 = Message(
                    id="pg03-msg-alice-2",
                    session_id=conv_alice.id,
                    role="assistant",
                    content="建议先核对直流开关状态并逐串记录组串开路电压与对地绝缘阻值。",
                    citations=[{"source": "pg03_public_guide.md", "page": 2}],
                    created_at=datetime(2026, 12, 16, 4, 5, 6, 912345, tzinfo=UTC),
                )
                msg_bob = Message(
                    id="pg03-msg-bob",
                    session_id=conv_bob.id,
                    role="assistant",
                    content="已复核群调群控遥调定值下发日志与有功响应曲线。",
                    citations=[{"source": "pg03_private_case.md", "page": 2}],
                    created_at=datetime(2026, 12, 16, 4, 5, 7, 654321, tzinfo=UTC),
                )
                img_bytes = b"\x89PNG\r\n\x1a\nSMARTPV-PG03-IMG-" + bytes(range(32))
                msg_img = MessageImage(
                    id="pg03-img-alice",
                    message_id=msg_alice.id,
                    position=0,
                    content_type="image/png",
                    data=img_bytes,
                )
                oam_bytes = b"\x1f\x8b\x08\x00SMARTPV-PG03-OAM-" + bytes(range(48))
                oam_pkg = OamPackageArtifact(
                    id="pg03-oam-bob",
                    session_id=conv_bob.id,
                    message_id=msg_bob.id,
                    user_id=bob.id,
                    filename="OAM_backup_pg03_synthetic.tar.gz",
                    size_bytes=len(oam_bytes),
                    summary={"devices": 4, "synthetic": True},
                    data=oam_bytes,
                    created_at=datetime(2026, 12, 16, 4, 5, 8, 987654, tzinfo=UTC),
                )
                oam_ctx = OamSessionContext(
                    session_id=conv_bob.id,
                    user_id=bob.id,
                    base_backup_name="OAM_base_pg03.tar.gz",
                    base_backup_data=b"\x1f\x8b\x08\x00PG03-BASE",
                    last_plan={"north": "sgcc", "devices": 4},
                    updated_at=datetime(2026, 12, 16, 4, 5, 9, 246810, tzinfo=UTC),
                )
                doc1 = SourceDocument(
                    id="pg03-doc-1",
                    filename="pg03_public_guide.md",
                    content_type="text/markdown",
                    checksum="1" * 64,
                    created_at=datetime(2026, 12, 16, 2, 0, 0, 100001, tzinfo=UTC),
                )
                doc2 = SourceDocument(
                    id="pg03-doc-2",
                    filename="pg03_private_case.md",
                    content_type="text/markdown",
                    checksum="2" * 64,
                    created_at=datetime(2026, 12, 16, 2, 0, 1, 200002, tzinfo=UTC),
                )
                grant1 = DocumentAccessGrant(document_id=doc1.id, user_id=alice.id)
                grant2 = DocumentAccessGrant(document_id=doc2.id, user_id=bob.id)
                vec1 = [float((i % 16) - 8) / 32.0 for i in range(384)]
                vec2 = [float(((i * 3) % 16) - 7) / 32.0 for i in range(384)]
                chunk1 = DocumentChunk(
                    id="pg03-chunk-1",
                    document_id=doc1.id,
                    position=0,
                    page=1,
                    content="合成公开文档片段：直流组串绝缘阻值低于门限时分段断开汇流开关排查。",
                    chunk_metadata={"visibility": "public", "synthetic": True},
                    embedding=vec1,
                )
                chunk2 = DocumentChunk(
                    id="pg03-chunk-2",
                    document_id=doc2.id,
                    position=0,
                    page=2,
                    content="合成授权文档片段：主站 AGC/AVC 遥调点位与功率下发复核记录。",
                    chunk_metadata={"visibility": "private", "synthetic": True},
                    embedding=vec2,
                )
                db.add_all(
                    [
                        alice,
                        bob,
                        doc1,
                        doc2,
                        conv_alice,
                        conv_bob,
                    ]
                )
                await db.flush()
                db.add_all([msg_alice, msg_alice_2, msg_bob])
                await db.flush()
                db.add_all(
                    [
                        login_sess,
                        msg_img,
                        oam_pkg,
                        oam_ctx,
                        grant1,
                        grant2,
                        chunk1,
                        chunk2,
                    ]
                )
                await db.commit()
                return {
                    "user_count": 2,
                    "conversation_count": 2,
                    "message_count": 3,
                    "image_count": 1,
                    "oam_artifact_count": 1,
                    "document_count": 2,
                    "chunk_count": 2,
                    "grant_count": 2,
                    "vector_dim": 384,
                    "elapsed_ms": int((time.monotonic() - t0) * 1000),
                }
        finally:
            await eng.dispose()

    return asyncio.run(_seed())


def snapshot_dataset(session: PgDrillSession, db_name: str) -> dict[str, Any]:
    """Capture structural counts, ownership, UTC microsecond timestamps, hashes, and vectors."""
    base = _ensure_orm_models_loaded()
    from .models import (
        Conversation,
        DocumentAccessGrant,
        DocumentChunk,
        LoginSession,
        Message,
        MessageImage,
        OamPackageArtifact,
        OamSessionContext,
        SourceDocument,
        UserAccount,
    )

    async def _collect() -> dict[str, Any]:
        eng = create_async_engine(session.db_url(db_name))
        factory = async_sessionmaker(eng, expire_on_commit=False)
        try:
            table_counts: dict[str, int] = {}
            async with eng.connect() as conn:
                for tbl in sorted(base.metadata.tables):
                    stmt = sa.text(f'SELECT count(*) FROM "{tbl}"')
                    cnt = (await conn.execute(stmt)).scalar_one()
                    table_counts[tbl] = int(cnt)
                rev_rows = (
                    await conn.execute(
                        sa.text("SELECT version_num FROM alembic_version ORDER BY version_num")
                    )
                ).scalars().all()

            async with factory() as db:
                users = [
                    (u.id, u.username, u.role, bool(u.active), _utc_iso_us(u.created_at))
                    for u in (await db.scalars(sa.select(UserAccount).order_by(UserAccount.id)))
                ]
                sessions = [
                    (s.token_hash, s.user_id, int(s.expires_at), _utc_iso_us(s.created_at))
                    for s in (
                        await db.scalars(
                            sa.select(LoginSession).order_by(LoginSession.token_hash)
                        )
                    )
                ]
                conversations = [
                    (c.id, c.user_id, _utc_iso_us(c.created_at))
                    for c in (await db.scalars(sa.select(Conversation).order_by(Conversation.id)))
                ]
                messages = [
                    (
                        m.id,
                        m.session_id,
                        m.role,
                        hashlib.sha256(m.content.encode("utf-8")).hexdigest(),
                        m.citations,
                        _utc_iso_us(m.created_at),
                    )
                    for m in (await db.scalars(sa.select(Message).order_by(Message.id)))
                ]
                images = [
                    (
                        img.id,
                        img.message_id,
                        int(img.position),
                        img.content_type,
                        len(img.data),
                        hashlib.sha256(img.data).hexdigest(),
                    )
                    for img in (await db.scalars(sa.select(MessageImage).order_by(MessageImage.id)))
                ]
                oam_artifacts = [
                    (
                        pkg.id,
                        pkg.session_id,
                        pkg.message_id,
                        pkg.user_id,
                        pkg.filename,
                        int(pkg.size_bytes),
                        len(pkg.data),
                        hashlib.sha256(pkg.data).hexdigest(),
                        _utc_iso_us(pkg.created_at),
                    )
                    for pkg in (
                        await db.scalars(
                            sa.select(OamPackageArtifact).order_by(OamPackageArtifact.id)
                        )
                    )
                ]
                oam_contexts = [
                    (
                        ctx.session_id,
                        ctx.user_id,
                        ctx.base_backup_name,
                        len(ctx.base_backup_data or b""),
                        hashlib.sha256(ctx.base_backup_data or b"").hexdigest(),
                        ctx.last_plan,
                        _utc_iso_us(ctx.updated_at),
                    )
                    for ctx in (
                        await db.scalars(
                            sa.select(OamSessionContext).order_by(OamSessionContext.session_id)
                        )
                    )
                ]
                documents = [
                    (d.id, d.filename, d.checksum, _utc_iso_us(d.created_at))
                    for d in (
                        await db.scalars(sa.select(SourceDocument).order_by(SourceDocument.id))
                    )
                ]
                grants = [
                    (g.document_id, g.user_id)
                    for g in (
                        await db.scalars(
                            sa.select(DocumentAccessGrant).order_by(
                                DocumentAccessGrant.document_id, DocumentAccessGrant.user_id
                            )
                        )
                    )
                ]
                chunks = [
                    (
                        ch.id,
                        ch.document_id,
                        int(ch.position),
                        hashlib.sha256(ch.content.encode("utf-8")).hexdigest(),
                        len(ch.embedding),
                        [float(v) for v in ch.embedding],
                    )
                    for ch in (
                        await db.scalars(sa.select(DocumentChunk).order_by(DocumentChunk.id))
                    )
                ]

            return {
                "alembic_revisions": [str(r) for r in rev_rows],
                "table_counts": table_counts,
                "users": users,
                "login_sessions": sessions,
                "conversations": conversations,
                "messages": messages,
                "images": images,
                "oam_artifacts": oam_artifacts,
                "oam_contexts": oam_contexts,
                "documents": documents,
                "grants": grants,
                "chunks": chunks,
            }
        finally:
            await eng.dispose()

    return asyncio.run(_collect())


def dump_pg_archive(
    session: PgDrillSession, filename: str = "source_backup.dump"
) -> ArchiveMetadata:
    """Create a native PostgreSQL custom-format archive (-Fc) in the isolated workspace."""
    t0 = time.monotonic()
    res = session.exec_pg_tool(
        ["pg_dump", "-Fc", "-U", session.user, "-d", session.source_db],
        text_mode=False,
    )
    if res.returncode != 0 or not res.stdout:
        raise DrillStageError("dump", "PG_DUMP_FAILED", "原生 pg_dump -Fc 导出失败")
    archive_path = session.drill_dir / filename
    archive_bytes = bytes(res.stdout)
    archive_path.write_bytes(archive_bytes)
    digest = hashlib.sha256(archive_bytes).hexdigest()
    return ArchiveMetadata(
        path=archive_path,
        size_bytes=len(archive_bytes),
        sha256=digest,
        pg_version=session.pg_version,
        pg_dump_version=session.pg_dump_version,
        pg_restore_version=session.pg_restore_version,
        vector_version=session.vector_version,
        image_digest=session.image_digest,
        limitations=(
            "使用 --no-owner --no-privileges 仅恢复架构、扩展与表数据，"
            "不恢复原库所有者与 GRANT/REVOKE ACL"
        ),
        elapsed_ms=int((time.monotonic() - t0) * 1000),
    )


def restore_pg_archive(
    session: PgDrillSession,
    archive: ArchiveMetadata,
    target_db: str,
    *,
    verify_sha256: bool = True,
    archive_path_override: Path | None = None,
) -> dict[str, Any]:
    """Restore a custom-format archive into a validated empty target DB via pg_restore."""
    t0 = time.monotonic()
    validated_target = validate_restore_target(session, target_db)
    src_path = archive_path_override or archive.path
    if not src_path.is_file():
        raise RestoreSafetyError("ARCHIVE_MISSING", "归档文件不存在，拒绝恢复")
    archive_bytes = src_path.read_bytes()
    actual_sha = hashlib.sha256(archive_bytes).hexdigest()
    if verify_sha256 and actual_sha != archive.sha256:
        raise RestoreSafetyError("ARCHIVE_SHA256_MISMATCH", "归档 SHA-256 校验失败，恢复前已拒绝")

    res = session.exec_pg_tool(
        [
            "pg_restore",
            "--single-transaction",
            "--exit-on-error",
            "--no-owner",
            "--no-privileges",
            "-U",
            session.user,
            "-d",
            validated_target,
        ],
        stdin_bytes=archive_bytes,
        text_mode=False,
    )
    if res.returncode != 0:
        err_bytes = (res.stderr or b"") + b"\n" + (res.stdout or b"")
        err_text = err_bytes.decode("utf-8", errors="replace")
        if "INJECTED_MID_RESTORE_FAILURE" in err_text:
            raise DrillStageError(
                "restore",
                "RESTORE_TRANSACTION_ROLLED_BACK",
                "恢复写入中途触发异常，pg_restore 单事务已整体回滚",
            )
        raise DrillStageError(
            "restore",
            "ARCHIVE_CORRUPT_OR_TRUNCATED",
            "pg_restore 执行失败，归档可能损坏或截断",
        )
    return {
        "ok": True,
        "target_db": validated_target,
        "restored_bytes": len(archive_bytes),
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
    }


def _verify_app_layer_readback(session: PgDrillSession, db_name: str) -> dict[str, Any]:
    _ensure_orm_models_loaded()
    from .models import (
        Conversation,
        DocumentAccessGrant,
        DocumentChunk,
        Message,
        MessageImage,
        OamPackageArtifact,
        SourceDocument,
        UserAccount,
    )

    async def _readback() -> dict[str, Any]:
        eng = create_async_engine(session.db_url(db_name))
        factory = async_sessionmaker(eng, expire_on_commit=False)
        try:
            async with factory() as db:
                alice = await db.scalar(
                    sa.select(UserAccount).where(UserAccount.username == "pg03_alice")
                )
                bob = await db.scalar(
                    sa.select(UserAccount).where(UserAccount.username == "pg03_bob")
                )
                if alice is None or bob is None:
                    return {"ok": False, "reason": "ORM_USER_MISSING"}
                alice_convs = (
                    await db.scalars(
                        sa.select(Conversation).where(Conversation.user_id == alice.id)
                    )
                ).all()
                bob_convs = (
                    await db.scalars(
                        sa.select(Conversation).where(Conversation.user_id == bob.id)
                    )
                ).all()
                if len(alice_convs) != 1 or len(bob_convs) != 1:
                    return {"ok": False, "reason": "ORM_CONVERSATION_OWNERSHIP_MISMATCH"}

                alice_msgs = (
                    await db.scalars(
                        sa.select(Message).where(Message.session_id == alice_convs[0].id)
                    )
                ).all()
                bob_msgs = (
                    await db.scalars(
                        sa.select(Message).where(Message.session_id == bob_convs[0].id)
                    )
                ).all()
                if (
                    not alice_msgs
                    or not bob_msgs
                    or any(m.created_at.tzinfo is None for m in (*alice_msgs, *bob_msgs))
                ):
                    return {"ok": False, "reason": "ORM_MESSAGE_OR_TZ_INVALID"}

                img = await db.scalar(
                    sa.select(MessageImage).where(MessageImage.message_id == alice_msgs[0].id)
                )
                pkg = await db.scalar(
                    sa.select(OamPackageArtifact).where(OamPackageArtifact.user_id == bob.id)
                )
                alice_grants = (
                    await db.scalars(
                        sa.select(DocumentAccessGrant).where(
                            DocumentAccessGrant.user_id == alice.id
                        )
                    )
                ).all()
                doc = (
                    await db.get(SourceDocument, alice_grants[0].document_id)
                    if alice_grants
                    else None
                )
                chunk = (
                    await db.scalar(
                        sa.select(DocumentChunk).where(DocumentChunk.document_id == doc.id)
                    )
                    if doc is not None
                    else None
                )
                if (
                    img is None
                    or pkg is None
                    or doc is None
                    or chunk is None
                    or len(chunk.embedding) != 384
                ):
                    return {"ok": False, "reason": "ORM_RELATED_ENTITY_INCOMPLETE"}
                return {
                    "ok": True,
                    "orm_users": 2,
                    "orm_conversations": len(alice_convs) + len(bob_convs),
                    "orm_messages": len(alice_msgs) + len(bob_msgs),
                    "orm_vector_dim": len(chunk.embedding),
                }
        finally:
            await eng.dispose()

    return asyncio.run(_readback())


def verify_restored_database(
    session: PgDrillSession,
    expected_snapshot: dict[str, Any],
    target_db: str,
    iso_cwd: Path,
) -> dict[str, Any]:
    """Verify schema, Alembic revision, pgvector, rows, ownership, UTC, hashes, and ORM readback."""
    t0 = time.monotonic()
    error_categories: list[str] = []
    target_url = session.db_url(target_db)

    chk = run_clean_repo_script(
        iso_cwd,
        "scripts/check_schema.py",
        ["--database-url", target_url, "--json"],
        {"EMBEDDING_BACKEND": "hash", "EMBEDDING_DIMENSION": "384"},
    )
    schema_ok = False
    revision: str | None = None
    table_count = 0
    if chk.returncode == 0:
        try:
            chk_json = json.loads(chk.stdout)
            schema_ok = bool(chk_json.get("ok"))
            revision = chk_json.get("current_revision")
            table_count = int(chk_json.get("table_count") or 0)
        except Exception:
            schema_ok = False
    if not schema_ok:
        error_categories.append("SCHEMA_CHECK_FAILED")

    ext_ver = session._scalar_sql(
        target_db,
        "SELECT COALESCE((SELECT extversion FROM pg_extension WHERE extname = 'vector'), '');",
    )
    emb_fmt = session._scalar_sql(
        target_db,
        "SELECT format_type(a.atttypid, a.atttypmod) FROM pg_attribute a "
        "JOIN pg_class c ON a.attrelid = c.oid "
        "JOIN pg_namespace n ON c.relnamespace = n.oid "
        "WHERE n.nspname = 'public' AND c.relname = 'document_chunks' "
        "AND a.attname = 'embedding';",
    )
    if not ext_ver or emb_fmt != "vector(384)":
        error_categories.append("VECTOR_EXTENSION_OR_COLUMN_MISMATCH")

    actual = snapshot_dataset(session, target_db)
    if actual["alembic_revisions"] != expected_snapshot["alembic_revisions"]:
        error_categories.append("ALEMBIC_REVISION_MISMATCH")
    if actual["table_counts"] != expected_snapshot["table_counts"]:
        error_categories.append("ROW_COUNT_MISMATCH")

    # Compare user ownership across users, login sessions, conversations, OAM, and grants.
    if (
        actual["users"] != expected_snapshot["users"]
        or actual["login_sessions"] != expected_snapshot["login_sessions"]
        or actual["conversations"] != expected_snapshot["conversations"]
        or actual["grants"] != expected_snapshot["grants"]
        or [(x[0], x[3]) for x in actual["oam_artifacts"]]
        != [(x[0], x[3]) for x in expected_snapshot["oam_artifacts"]]
        or [(x[0], x[1]) for x in actual["oam_contexts"]]
        != [(x[0], x[1]) for x in expected_snapshot["oam_contexts"]]
    ):
        error_categories.append("OWNERSHIP_MISMATCH")

    # Compare message links, content hashes, and UTC microsecond timestamps.
    if actual["messages"] != expected_snapshot["messages"]:
        error_categories.append("MESSAGE_OR_TIMESTAMP_MISMATCH")

    # Compare source documents (ID, filename, checksum, and UTC microsecond created_at).
    act_docs = {d[0]: d for d in actual["documents"]}
    exp_docs = {d[0]: d for d in expected_snapshot["documents"]}
    if set(act_docs) != set(exp_docs):
        error_categories.append("DOCUMENT_ID_MISMATCH")
    for doc_id in sorted(set(act_docs) & set(exp_docs)):
        act_d = act_docs[doc_id]
        exp_d = exp_docs[doc_id]
        if act_d[1] != exp_d[1]:
            error_categories.append("DOCUMENT_FILENAME_MISMATCH")
        if act_d[2] != exp_d[2]:
            error_categories.append("DOCUMENT_CHECKSUM_MISMATCH")
        if act_d[3] != exp_d[3]:
            error_categories.append("TIMESTAMP_MISMATCH")

    # Compare UTC microsecond timestamps across other snapshotted entities.
    if (
        [x[4] for x in actual["users"]] != [x[4] for x in expected_snapshot["users"]]
        or [x[3] for x in actual["login_sessions"]]
        != [x[3] for x in expected_snapshot["login_sessions"]]
        or [x[2] for x in actual["conversations"]]
        != [x[2] for x in expected_snapshot["conversations"]]
        or [x[5] for x in actual["messages"]] != [x[5] for x in expected_snapshot["messages"]]
        or [x[8] for x in actual["oam_artifacts"]]
        != [x[8] for x in expected_snapshot["oam_artifacts"]]
        or [x[6] for x in actual["oam_contexts"]]
        != [x[6] for x in expected_snapshot["oam_contexts"]]
    ):
        error_categories.append("TIMESTAMP_MISMATCH")

    # Compare binary attachment byte lengths and full SHA-256 digests.
    if (
        actual["images"] != expected_snapshot["images"]
        or actual["oam_artifacts"] != expected_snapshot["oam_artifacts"]
        or actual["oam_contexts"] != expected_snapshot["oam_contexts"]
    ):
        error_categories.append("ATTACHMENT_HASH_MISMATCH")

    # Compare document chunks & 384-dim vectors element-by-element.
    chunks_ok = len(actual["chunks"]) == len(expected_snapshot["chunks"])
    vector_dim = 0
    if chunks_ok:
        for act_ch, exp_ch in zip(actual["chunks"], expected_snapshot["chunks"], strict=True):
            if act_ch[:5] != exp_ch[:5]:
                chunks_ok = False
                break
            vector_dim = act_ch[4]
            if any(abs(a - b) > 1e-6 for a, b in zip(act_ch[5], exp_ch[5], strict=True)):
                chunks_ok = False
                break
    if not chunks_ok:
        error_categories.append("VECTOR_MISMATCH")

    app_readback = _verify_app_layer_readback(session, target_db)
    if not app_readback.get("ok"):
        error_categories.append(str(app_readback.get("reason") or "APP_READBACK_FAILED"))

    dedup_errors = list(dict.fromkeys(error_categories))
    return {
        "ok": len(dedup_errors) == 0,
        "error_categories": dedup_errors,
        "schema_ok": schema_ok,
        "revision": revision,
        "table_count": table_count,
        "vector_extension_version": ext_ver,
        "vector_dim": vector_dim,
        "table_counts": actual["table_counts"],
        "utc_microseconds_verified": (
            "MESSAGE_OR_TIMESTAMP_MISMATCH" not in dedup_errors
            and "TIMESTAMP_MISMATCH" not in dedup_errors
        ),
        "attachment_sha256_verified": "ATTACHMENT_HASH_MISMATCH" not in dedup_errors,
        "ownership_verified": "OWNERSHIP_MISMATCH" not in dedup_errors,
        "app_layer_readback_ok": bool(app_readback.get("ok")),
        "orm_conversations": int(app_readback.get("orm_conversations") or 0),
        "orm_messages": int(app_readback.get("orm_messages") or 0),
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
    }


def _database_exists(session: PgDrillSession, db_name: str) -> bool:
    cnt = session._scalar_sql(
        session.source_db,
        f"SELECT count(*) FROM pg_database WHERE datname = '{db_name}';",
    )
    return int(cnt) > 0


def run_mid_restore_rollback_drill(
    session: PgDrillSession,
    archive: ArchiveMetadata,
    iso_cwd: Path,
) -> dict[str, Any]:
    """Verify --single-transaction rolls back mid-restore DDL errors, then discard target DB."""
    t0 = time.monotonic()
    mid_db = f"smartpv_mid_{secrets.token_hex(4)}"
    session.register_mid_fault_database(mid_db)
    session.create_empty_database(mid_db)

    # Install an event trigger in a private _drill_fault schema (public remains 0 objects)
    # so a valid full archive aborts mid-restore after several CREATE TABLE statements.
    setup_sql = (
        "CREATE SCHEMA _drill_fault;\n"
        "CREATE TABLE _drill_fault.ddl_counter (n INT NOT NULL);\n"
        "INSERT INTO _drill_fault.ddl_counter VALUES (0);\n"
        "CREATE FUNCTION _drill_fault.abort_mid_restore() RETURNS event_trigger "
        "LANGUAGE plpgsql AS $$\n"
        "DECLARE\n"
        "    cnt INT;\n"
        "BEGIN\n"
        "    UPDATE _drill_fault.ddl_counter SET n = n + 1 RETURNING n INTO cnt;\n"
        "    IF cnt >= 5 THEN\n"
        "        RAISE EXCEPTION 'INJECTED_MID_RESTORE_FAILURE';\n"
        "    END IF;\n"
        "END;\n"
        "$$;\n"
        "CREATE EVENT TRIGGER drill_mid_restore_abort ON ddl_command_end "
        "WHEN TAG IN ('CREATE TABLE') "
        "EXECUTE FUNCTION _drill_fault.abort_mid_restore();"
    )
    trig_res = session.exec_pg_tool(
        ["psql", "-U", session.user, "-d", mid_db, "-v", "ON_ERROR_STOP=1"],
        stdin_bytes=setup_sql.encode("utf-8"),
        text_mode=True,
    )
    if trig_res.returncode != 0:
        raise DrillStageError(
            "mid_restore_setup", "EVENT_TRIGGER_SETUP_FAILED", "故障触发器安装失败"
        )

    caught_category = ""
    try:
        restore_pg_archive(session, archive, mid_db, verify_sha256=True)
    except DrillStageError as exc:
        caught_category = exc.error_category

    if caught_category != "RESTORE_TRANSACTION_ROLLED_BACK":
        session.drop_database_if_managed(mid_db)
        raise DrillStageError(
            "mid_restore_rollback",
            "ROLLBACK_NOT_TRIGGERED",
            f"写入中途回滚未按预期触发（actual={caught_category or 'NONE'}）",
        )

    public_objs = session.count_public_objects(mid_db)
    chk = run_clean_repo_script(
        iso_cwd,
        "scripts/check_schema.py",
        ["--database-url", session.db_url(mid_db), "--json"],
        {"EMBEDDING_BACKEND": "hash", "EMBEDDING_DIMENSION": "384"},
    )
    if chk.returncode not in (0, 1):
        raise DrillStageError(
            "mid_restore_rollback",
            "SCHEMA_CHECK_EXEC_ERROR",
            f"结构检查脚本异常退出（exit_code={chk.returncode}）",
        )
    try:
        chk_data = json.loads(chk.stdout)
    except Exception as exc:
        raise DrillStageError(
            "mid_restore_rollback",
            "SCHEMA_CHECK_EXEC_ERROR",
            "结构检查脚本未返回合法 JSON",
        ) from exc
    if not isinstance(chk_data, dict) or "ok" not in chk_data:
        raise DrillStageError(
            "mid_restore_rollback",
            "SCHEMA_CHECK_EXEC_ERROR",
            "结构检查 JSON 缺少 ok 字段",
        )
    chk_ok = bool(chk_data["ok"])
    remaining_unexpected = session.inspect_database_user_objects(
        mid_db, allow_mid_fault_objects=True
    )["total"]

    session.drop_database_if_managed(mid_db)
    discarded = not _database_exists(session, mid_db)
    passed = (
        (public_objs == 0)
        and (remaining_unexpected == 0)
        and (chk.returncode == 1)
        and (not chk_ok)
        and (chk_data.get("table_count") == 0)
        and discarded
    )
    return {
        "passed": passed,
        "phase": "transaction_rollback_and_discard",
        "error_category": caught_category,
        "public_tables_after_rollback": public_objs,
        "check_schema_ok_after_rollback": chk_ok,
        "failed_db_discarded": discarded,
        "elapsed_ms": int((time.monotonic() - t0) * 1000),
    }


def _run_fault_drills(
    session: PgDrillSession,
    archive: ArchiveMetadata,
    expected_snapshot: dict[str, Any],
    iso_cwd: Path,
) -> dict[str, Any]:
    results: dict[str, Any] = {}

    # 1. Source DB target rejection
    try:
        validate_restore_target(session, session.source_db)
        results["source_target_rejected"] = {"passed": False, "phase": "pre_restore_guard"}
    except RestoreSafetyError as exc:
        results["source_target_rejected"] = {
            "passed": exc.error_category == "RESTORE_TARGET_IS_SOURCE",
            "phase": "pre_restore_guard",
            "error_category": exc.error_category,
        }

    # 2. Unmanaged target rejection
    try:
        validate_restore_target(session, "unmanaged_external_db")
        results["unmanaged_target_rejected"] = {"passed": False, "phase": "pre_restore_guard"}
    except RestoreSafetyError as exc:
        results["unmanaged_target_rejected"] = {
            "passed": exc.error_category == "RESTORE_TARGET_UNMANAGED",
            "phase": "pre_restore_guard",
            "error_category": exc.error_category,
        }

    # 3. SHA-256 mismatch BEFORE restore write
    raw_bytes = archive.path.read_bytes()
    bad_sha_path = session.drill_dir / "fault_bad_sha.dump"
    bad_sha_path.write_bytes(bytes([raw_bytes[0] ^ 0xFF]) + raw_bytes[1:])
    try:
        restore_pg_archive(
            session,
            archive,
            session.fault_db,
            verify_sha256=True,
            archive_path_override=bad_sha_path,
        )
        results["sha256_mismatch"] = {"passed": False, "phase": "pre_restore_guard"}
    except RestoreSafetyError as exc:
        results["sha256_mismatch"] = {
            "passed": (
                exc.error_category == "ARCHIVE_SHA256_MISMATCH"
                and session.count_public_objects(session.fault_db) == 0
            ),
            "phase": "pre_restore_guard",
            "error_category": exc.error_category,
            "target_public_objects": session.count_public_objects(session.fault_db),
        }

    # 4. Truncated archive (512 bytes) bypassing pre-check -> pg_restore fails
    trunc_path = session.drill_dir / "fault_truncated.dump"
    trunc_path.write_bytes(raw_bytes[:512])
    try:
        restore_pg_archive(
            session,
            archive,
            session.fault_db,
            verify_sha256=False,
            archive_path_override=trunc_path,
        )
        results["truncated_archive"] = {"passed": False, "phase": "pg_restore_truncated"}
    except DrillStageError as exc:
        results["truncated_archive"] = {
            "passed": (
                exc.error_category == "ARCHIVE_CORRUPT_OR_TRUNCATED"
                and session.count_public_objects(session.fault_db) == 0
            ),
            "phase": "pg_restore_truncated",
            "error_category": exc.error_category,
            "target_public_objects": session.count_public_objects(session.fault_db),
        }

    # 5. Mid-restore transaction rollback on valid archive + target DB discard
    results["mid_restore_rollback"] = run_mid_restore_rollback_drill(session, archive, iso_cwd)

    # 6. Non-empty target rejection BEFORE restore write
    session.exec_pg_tool(
        [
            "psql",
            "-U",
            session.user,
            "-d",
            session.fault_db,
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            "CREATE TABLE pre_existing_probe (id INT PRIMARY KEY);",
        ]
    )
    try:
        restore_pg_archive(session, archive, session.fault_db, verify_sha256=True)
        results["nonempty_target_rejected"] = {"passed": False, "phase": "pre_restore_guard"}
    except RestoreSafetyError as exc:
        results["nonempty_target_rejected"] = {
            "passed": exc.error_category == "RESTORE_TARGET_NOT_EMPTY",
            "phase": "pre_restore_guard",
            "error_category": exc.error_category,
        }

    results["source_unchanged_after_faults"] = (
        snapshot_dataset(session, session.source_db) == expected_snapshot
    )
    return results


def run_full_drill(
    *,
    include_fault_drills: bool = True,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    """Run an end-to-end isolated PostgreSQL backup/restore drill and return a sanitized report."""
    t_total = time.monotonic()
    stages: dict[str, Any] = {}
    session = PgDrillSession(work_dir=work_dir)
    secrets_to_hide: list[str] = [session.password]
    report: dict[str, Any] = {
        "ok": False,
        "error_category": None,
        "error_message": None,
        "environment": {
            "container_prefix": PG_CONTAINER_PREFIX,
            "isolated": True,
            "image": session.image,
        },
        "stages": stages,
        "archive": None,
        "verification": None,
        "fault_drills": {},
        "cleanup": {},
        "total_elapsed_ms": 0,
    }

    try:
        with session:
            secrets_to_hide.extend(
                [
                    session.db_url(session.source_db),
                    session.db_url(session.restore_db),
                    session.db_url(session.fault_db),
                ]
            )
            iso_cwd = session.drill_dir / "iso_cwd"
            iso_cwd.mkdir(parents=True, exist_ok=True)

            stages["env_setup"] = {
                "ok": True,
                "pg_version": session.pg_version,
                "vector_version": session.vector_version,
                "image_digest": session.image_digest,
            }

            init_res = initialize_source_database(session, iso_cwd)
            stages["init_source"] = init_res

            seed_res = seed_synthetic_dataset(session)
            stages["seed_synthetic"] = seed_res

            expected_snapshot = snapshot_dataset(session, session.source_db)
            archive = dump_pg_archive(session)
            stages["dump"] = {"ok": True, "elapsed_ms": archive.elapsed_ms}
            report["archive"] = {
                "format": "custom (-Fc)",
                "size_bytes": archive.size_bytes,
                "sha256": archive.sha256,
                "pg_version": archive.pg_version,
                "pg_dump_version": archive.pg_dump_version,
                "pg_restore_version": archive.pg_restore_version,
                "vector_version": archive.vector_version,
                "image_digest": archive.image_digest,
                "limitations": archive.limitations,
            }

            restore_res = restore_pg_archive(session, archive, session.restore_db)
            stages["restore"] = restore_res

            ver_res = verify_restored_database(
                session, expected_snapshot, session.restore_db, iso_cwd
            )
            stages["verify"] = {"ok": ver_res["ok"], "elapsed_ms": ver_res["elapsed_ms"]}
            report["verification"] = ver_res

            fault_ok = True
            if include_fault_drills:
                t_f = time.monotonic()
                fault_res = _run_fault_drills(session, archive, expected_snapshot, iso_cwd)
                report["fault_drills"] = fault_res
                fault_ok = bool(fault_res.get("source_unchanged_after_faults")) and all(
                    bool(v.get("passed"))
                    for v in fault_res.values()
                    if isinstance(v, dict)
                )
                stages["fault_drills"] = {
                    "ok": fault_ok,
                    "elapsed_ms": int((time.monotonic() - t_f) * 1000),
                }

            report["ok"] = bool(ver_res["ok"] and fault_ok)
    except (RestoreSafetyError, DrillStageError) as exc:
        report["ok"] = False
        report["error_category"] = exc.error_category
        report["error_message"] = redact_text(str(exc), *secrets_to_hide)
    except Exception as exc:
        report["ok"] = False
        report["error_category"] = type(exc).__name__
        report["error_message"] = redact_text(
            "隔离演练出现未预期异常，请核对诊断分类", *secrets_to_hide
        )
    finally:
        try:
            cleanup_res = session.cleanup()
        except Exception:
            dir_ok, dir_status = _cleanup_temp_dir(session.drill_dir)
            cleanup_res = {
                "ok": False,
                "container_status": "unverified",
                "container_removed": False,
                "container_label_verified": session.container_label_verified,
                "volume_status": "unverified",
                "volume_inventory_state": session.volume_inventory_state,
                "temp_dir_status": dir_status,
                "temp_dir_removed": dir_ok,
                "remaining_session_containers": [],
                "remaining_volumes": [],
            }
        report["cleanup"] = cleanup_res
        if not cleanup_res.get("ok"):
            report["ok"] = False
            if report["error_category"] is None:
                has_unverified = "unverified" in (
                    cleanup_res.get("container_status"),
                    cleanup_res.get("volume_status"),
                )
                report["error_category"] = (
                    "CLEANUP_UNVERIFIED" if has_unverified else "CLEANUP_FAILED"
                )
                report["error_message"] = "隔离演练清理阶段未确认全部资源已释放"
        report["total_elapsed_ms"] = int((time.monotonic() - t_total) * 1000)

    return report

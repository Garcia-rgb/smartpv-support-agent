"""Alembic database migration helpers, schema drift inspection, and SQLite backup/restore."""

from __future__ import annotations

import os
import re
import shutil
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import pool
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.ext.asyncio import create_async_engine

from .db import Base

ROOT = Path(__file__).resolve().parents[2]
PACKAGE_DIR = Path(__file__).resolve().parent


def locate_migration_assets() -> tuple[Path, Path]:
    """Locate alembic.ini and migrations dir across env, repo, cwd, and wheel layouts."""
    ini_candidates: list[Path] = []
    dir_candidates: list[Path] = []
    env_ini = os.environ.get("SMARTPV_ALEMBIC_INI")
    env_dir = os.environ.get("SMARTPV_MIGRATIONS_DIR")
    if env_ini:
        ini_candidates.append(Path(env_ini))
    if env_dir:
        dir_candidates.append(Path(env_dir))

    for base in (ROOT, Path.cwd(), PACKAGE_DIR / "migrations_bundle"):
        ini_candidates.append(base / "alembic.ini")
        dir_candidates.append(base / "migrations")

    resolved_ini = next((p for p in ini_candidates if p.is_file()), ini_candidates[0])
    resolved_dir = next((p for p in dir_candidates if p.is_dir()), dir_candidates[0])
    return resolved_ini, resolved_dir


ALEMBIC_INI_PATH, MIGRATIONS_DIR = locate_migration_assets()


@dataclass
class SchemaCheckResult:
    ok: bool
    dialect: str
    current_revision: str | None
    head_revision: str | None
    legacy_unversioned: bool
    missing_tables: list[str] = field(default_factory=list)
    extra_tables: list[str] = field(default_factory=list)
    diffs: list[str] = field(default_factory=list)
    table_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def build_alembic_config(database_url: str | None = None) -> Config:
    ini_path, migrations_dir = locate_migration_assets()
    cfg = Config(str(ini_path))
    cfg.set_main_option("script_location", str(migrations_dir))
    cfg.attributes["skip_logging_config"] = True
    if database_url:
        cfg.set_main_option("sqlalchemy.url", database_url)
    return cfg


def get_head_revision() -> str | None:
    script = ScriptDirectory.from_config(build_alembic_config())
    return script.get_current_head()


def sqlite_path_from_url(database_url: str) -> Path | None:
    url = make_url(database_url)
    if url.get_backend_name() != "sqlite" or not url.database or url.database == ":memory:":
        return None
    db_path = Path(url.database)
    if not db_path.is_absolute():
        db_path = Path.cwd() / db_path
    return db_path.resolve()


def backup_sqlite_file(database_url: str, backup_dir: str | Path) -> Path | None:
    db_path = sqlite_path_from_url(database_url)
    if db_path is None or not db_path.exists():
        return None
    dest_dir = Path(backup_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    backup_path = dest_dir / f"{db_path.stem}.{stamp}.bak.db"
    idx = 1
    while backup_path.exists():
        backup_path = dest_dir / f"{db_path.stem}.{stamp}.{idx}.bak.db"
        idx += 1
    shutil.copy2(db_path, backup_path)
    return backup_path


def restore_sqlite_file(backup_path: str | Path, database_url: str) -> Path:
    db_path = sqlite_path_from_url(database_url)
    if db_path is None:
        raise ValueError("仅支持从备份文件恢复文件型 SQLite 数据库")
    src = Path(backup_path)
    if not src.is_file():
        raise FileNotFoundError(f"备份文件不存在: {src}")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, db_path)
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(db_path) + suffix)
        if sidecar.exists():
            sidecar.unlink()
    return db_path


_PG_TYPE_CAST_RE = re.compile(
    r"::(?:character varying|varchar|text|integer|bigint|smallint|boolean|bool|"
    r"double precision|real|numeric|jsonb?|timestamp(?:\s+with(?:out)?\s+time\s+zone)?)"
    r"(?:\(\d+(?:,\s*\d+)?\))?$",
    re.IGNORECASE,
)


def _strip_outer_parens(text: str) -> str:
    while text.startswith("(") and text.endswith(")"):
        depth = 0
        balanced = True
        for idx, ch in enumerate(text):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and idx < len(text) - 1:
                    balanced = False
                    break
        if not balanced or depth != 0:
            break
        text = text[1:-1].strip()
    return text


def _normalize_server_default(raw: Any) -> str | None:
    """Normalize DB column server_default expressions without reading Python defaults."""
    if raw is None:
        return None
    value = raw.arg if hasattr(raw, "arg") else raw
    text = str(value).strip()
    if not text:
        return None
    text = _strip_outer_parens(text)
    text = _PG_TYPE_CAST_RE.sub("", text).strip()
    text = _strip_outer_parens(text)
    return text or None


def _is_constraint_backing_index(
    dialect: str,
    idx: dict[str, Any],
    act_uc_names: set[str],
) -> bool:
    """Return True only when an index is an internal backing index for a table constraint."""
    if idx.get("duplicates_constraint"):
        return True
    if bool(idx.get("unique")) and idx.get("name") in act_uc_names:
        return True
    if dialect == "sqlite" and (idx.get("name") or "").startswith("sqlite_autoindex_"):
        return True
    return False


def _actual_index_has_filter(idx: dict[str, Any]) -> bool:
    """Return True when the reflected database index defines a WHERE filter predicate."""
    opts = idx.get("dialect_options") or {}
    for key, value in opts.items():
        if str(key).endswith("_where") and value is not None and str(value).strip():
            return True
    return False


def _expected_index_has_filter(idx: sa.Index, dialect: str) -> bool:
    """Return True when the ORM Index explicitly declares a dialect WHERE predicate."""
    opts = getattr(idx, "dialect_options", None) or {}
    dialect_opts = opts.get(dialect) or {}
    where_clause = dialect_opts.get("where")
    return where_clause is not None and bool(str(where_clause).strip())


def _normalize_type_family(
    col_type: Any, sync_conn: Connection, table_name: str, col_name: str
) -> str:
    dialect = sync_conn.dialect.name
    effective = (
        col_type.dialect_impl(sync_conn.dialect)
        if hasattr(col_type, "dialect_impl")
        else col_type
    )
    text = str(effective).upper()
    if table_name == "document_chunks" and col_name == "embedding":
        if dialect == "postgresql":
            return text
        return "JSON" if ("JSON" in text or "TEXT" in text) else text
    if "VARCHAR" in text or "CHAR" in text:
        return text.replace("CHARACTER VARYING", "VARCHAR")
    if "TEXT" in text or "CLOB" in text:
        return "TEXT"
    if "BLOB" in text or "BYTEA" in text or "BINARY" in text:
        return "BINARY"
    if "BOOL" in text:
        return "BOOLEAN"
    if "INT" in text:
        return "INTEGER"
    if "FLOAT" in text or "DOUBLE" in text or "REAL" in text:
        return "FLOAT"
    if "DATETIME" in text or "TIMESTAMP" in text:
        return "DATETIME"
    if "JSON" in text:
        return "JSON"
    return text


def _inspect_sync(sync_conn: Connection, head_revision: str | None) -> SchemaCheckResult:
    from . import models  # noqa: F401

    dialect = sync_conn.dialect.name
    insp = sa.inspect(sync_conn)
    all_tables = set(insp.get_table_names())

    current_revision: str | None = None
    if "alembic_version" in all_tables:
        rows = sync_conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalars().all()
        if rows:
            current_revision = ",".join(str(r) for r in rows)

    actual_tables = all_tables - {"alembic_version"}
    expected_tables = set(Base.metadata.tables.keys())
    missing_tables = sorted(expected_tables - actual_tables)
    extra_tables = sorted(actual_tables - expected_tables)
    legacy_unversioned = (current_revision is None) and bool(actual_tables & expected_tables)
    diffs: list[str] = []

    for table_name in sorted(expected_tables & actual_tables):
        table = Base.metadata.tables[table_name]
        actual_cols = {col["name"]: col for col in insp.get_columns(table_name)}
        expected_cols = {col.name: col for col in table.columns}

        for col_name in sorted(set(expected_cols) - set(actual_cols)):
            diffs.append(f"{table_name}: 缺少列 {col_name}")
        for col_name in sorted(set(actual_cols) - set(expected_cols)):
            diffs.append(f"{table_name}: 多余列 {col_name}")

        for col_name in sorted(set(expected_cols) & set(actual_cols)):
            exp_col = expected_cols[col_name]
            act_col = actual_cols[col_name]
            if bool(act_col.get("nullable")) != bool(exp_col.nullable):
                diffs.append(
                    f"{table_name}.{col_name}: nullable 期望 {exp_col.nullable}，"
                    f"实际 {act_col.get('nullable')}"
                )
            exp_fam = _normalize_type_family(exp_col.type, sync_conn, table_name, col_name)
            act_fam = _normalize_type_family(act_col["type"], sync_conn, table_name, col_name)
            if exp_fam != act_fam:
                diffs.append(
                    f"{table_name}.{col_name}: 类型期望 {exp_fam}，实际 {act_fam}"
                )
            exp_default = _normalize_server_default(exp_col.server_default)
            act_default = _normalize_server_default(act_col.get("default"))
            if exp_default != act_default:
                if exp_default is None:
                    diffs.append(
                        f"{table_name}.{col_name}: 多余服务端默认值"
                        "（数据库存在未声明的默认值表达式，已脱敏）"
                    )
                elif act_default is None:
                    diffs.append(
                        f"{table_name}.{col_name}: 缺少服务端默认值"
                        "（模型声明了服务端默认值，数据库未设置）"
                    )
                else:
                    diffs.append(
                        f"{table_name}.{col_name}: 服务端默认值不匹配"
                        "（数据库表达式与模型声明不一致，已脱敏）"
                    )

        exp_pk = [c.name for c in table.primary_key.columns]
        act_pk = insp.get_pk_constraint(table_name).get("constrained_columns") or []
        if list(act_pk) != exp_pk:
            diffs.append(f"{table_name}: 主键期望 {exp_pk}，实际 {act_pk}")

        exp_fks = {
            (
                tuple(elem.parent.name for elem in fk.elements),
                fk.referred_table.name,
                tuple(elem.column.name for elem in fk.elements),
                fk.ondelete,
            )
            for fk in table.foreign_key_constraints
        }
        act_fks = {
            (
                tuple(fk["constrained_columns"]),
                fk["referred_table"],
                tuple(fk["referred_columns"]),
                (fk.get("options") or {}).get("ondelete"),
            )
            for fk in insp.get_foreign_keys(table_name)
        }
        for missing_fk in sorted(exp_fks - act_fks):
            diffs.append(f"{table_name}: 缺少外键 {missing_fk}")
        for extra_fk in sorted(act_fks - exp_fks):
            diffs.append(f"{table_name}: 多余外键 {extra_fk}")

        exp_unique_constraints = [
            uc for uc in table.constraints if isinstance(uc, sa.UniqueConstraint)
        ]
        exp_uc_counts = Counter(
            tuple(col.name for col in uc.columns) for uc in exp_unique_constraints
        )
        exp_uc_names = {uc.name for uc in exp_unique_constraints if uc.name}
        exp_uniques = set(exp_uc_counts) | {
            tuple(col.name for col in idx.columns) for idx in table.indexes if idx.unique
        }
        act_unique_constraints = insp.get_unique_constraints(table_name)
        act_uc_names = {uc.get("name") for uc in act_unique_constraints if uc.get("name")}
        raw_act_indexes = insp.get_indexes(table_name)

        act_uniques = {
            tuple(uc["column_names"]) for uc in act_unique_constraints
        } | {
            tuple(idx["column_names"]) for idx in raw_act_indexes if idx.get("unique")
        }
        for missing_uq in sorted(exp_uniques - act_uniques):
            diffs.append(f"{table_name}: 缺少唯一约束 {missing_uq}")

        act_uc_by_cols: dict[tuple[str, ...], list[dict[str, Any]]] = defaultdict(list)
        for uc in act_unique_constraints:
            act_uc_by_cols[tuple(uc["column_names"])].append(uc)
        for cols in sorted(act_uc_by_cols):
            expected_count = exp_uc_counts.get(cols, 0)
            group = act_uc_by_cols[cols]
            if len(group) <= expected_count:
                continue
            default_pg_name = f"{table_name}_{'_'.join(cols)}_key"
            ordered = sorted(
                group,
                key=lambda uc: (
                    0
                    if (
                        uc.get("name") in exp_uc_names
                        or uc.get("name") == default_pg_name
                    )
                    else 1,
                    uc.get("name") or "",
                ),
            )
            for extra_uc in ordered[expected_count:]:
                uc_name = extra_uc.get("name") or "<unnamed>"
                diffs.append(f"{table_name}: 多余唯一约束 {uc_name} {cols}")

        act_indexes = {
            (idx["name"], tuple(idx["column_names"]), bool(idx.get("unique")))
            for idx in raw_act_indexes
        }
        act_index_filters = {
            (idx["name"], tuple(idx["column_names"]), bool(idx.get("unique"))): (
                _actual_index_has_filter(idx)
            )
            for idx in raw_act_indexes
        }
        act_standalone_indexes = {
            (idx["name"], tuple(idx["column_names"]), bool(idx.get("unique")))
            for idx in raw_act_indexes
            if not _is_constraint_backing_index(dialect, idx, act_uc_names)
        }
        exp_indexes = {
            (idx.name, tuple(c.name for c in idx.columns), bool(idx.unique))
            for idx in table.indexes
        }
        for idx in sorted(table.indexes, key=lambda item: item.name or ""):
            expected_idx = (idx.name, tuple(c.name for c in idx.columns), bool(idx.unique))
            if expected_idx not in act_indexes:
                diffs.append(f"{table_name}: 缺少索引 {expected_idx}")
                continue
            exp_has_filter = _expected_index_has_filter(idx, dialect)
            act_has_filter = act_index_filters.get(expected_idx, False)
            if act_has_filter != exp_has_filter:
                cols = tuple(c.name for c in idx.columns)
                if not exp_has_filter and act_has_filter:
                    diffs.append(
                        f"{table_name}: 索引 {idx.name} {cols} 存在未声明的过滤条件"
                        "（部分索引，已脱敏）"
                    )
                else:
                    diffs.append(
                        f"{table_name}: 索引 {idx.name} {cols} 缺少预期过滤条件（已脱敏）"
                    )
        for extra_idx in sorted(act_standalone_indexes - exp_indexes):
            kind = "多余唯一索引" if extra_idx[2] else "多余索引"
            diffs.append(f"{table_name}: {kind} {extra_idx}")

    ok = (
        current_revision == head_revision
        and not missing_tables
        and not extra_tables
        and not diffs
    )
    return SchemaCheckResult(
        ok=ok,
        dialect=dialect,
        current_revision=current_revision,
        head_revision=head_revision,
        legacy_unversioned=legacy_unversioned,
        missing_tables=missing_tables,
        extra_tables=extra_tables,
        diffs=diffs,
        table_count=len(actual_tables),
    )


async def inspect_schema(database_url: str) -> SchemaCheckResult:
    head = get_head_revision()
    engine = create_async_engine(database_url, poolclass=pool.NullPool)
    try:
        async with engine.connect() as conn:
            return await conn.run_sync(_inspect_sync, head)
    finally:
        await engine.dispose()


async def verify_database_compatibility(database_url: str) -> SchemaCheckResult:
    result = await inspect_schema(database_url)
    if result.ok:
        return result
    reasons: list[str] = []
    if result.current_revision != result.head_revision:
        reasons.append(
            f"迁移版本不匹配（当前={result.current_revision or '未纳入 Alembic'}，"
            f"期望={result.head_revision}）"
        )
    if result.missing_tables:
        reasons.append(f"缺少表: {', '.join(result.missing_tables)}")
    if result.extra_tables:
        reasons.append(f"多余表: {', '.join(result.extra_tables)}")
    if result.diffs:
        reasons.append(f"结构差异: {'; '.join(result.diffs[:5])}")
    raise RuntimeError(
        "数据库版本或结构检查未通过，请先运行独立迁移脚本 scripts/migrate.py："
        + " | ".join(reasons)
    )


async def _run_alembic_with_engine(
    database_url: str, action: str, revision: str
) -> None:
    cfg = build_alembic_config(database_url)
    engine = create_async_engine(database_url, poolclass=pool.NullPool)
    try:
        async with engine.begin() as conn:
            def _invoke(sync_conn: Connection) -> None:
                cfg.attributes["connection"] = sync_conn
                if action == "upgrade":
                    command.upgrade(cfg, revision)
                elif action == "stamp":
                    command.stamp(cfg, revision)
                elif action == "downgrade":
                    command.downgrade(cfg, revision)
                else:
                    raise ValueError(f"未知 Alembic 操作: {action}")

            await conn.run_sync(_invoke)
    finally:
        await engine.dispose()


async def upgrade_database(
    database_url: str,
    *,
    target: str = "head",
    stamp_legacy_if_match: bool = False,
    backup_dir: str | Path | None = None,
) -> dict[str, Any]:
    pre = await inspect_schema(database_url)
    head = pre.head_revision

    if pre.current_revision == head and target == "head":
        if not pre.ok:
            raise RuntimeError(
                "数据库已在最新迁移版本，但检测到结构漂移："
                + "; ".join(pre.missing_tables + pre.extra_tables + pre.diffs)
            )
        return {"action": "already_at_head", "backup_path": None, "schema": pre.to_dict()}

    if pre.legacy_unversioned:
        if pre.missing_tables or pre.extra_tables or pre.diffs:
            details = pre.missing_tables + pre.extra_tables + pre.diffs
            raise RuntimeError(
                "检测到未纳入版本控制的旧库且结构与 0001_initial_schema 不一致，禁止直接 stamp："
                + "; ".join(details[:8])
            )
        if not stamp_legacy_if_match:
            raise RuntimeError(
                "检测到未纳入版本控制的旧库（结构匹配 0001_initial_schema），"
                "请显式启用 --stamp-legacy-if-match 完成受控升级"
            )

    backup_path = backup_sqlite_file(database_url, backup_dir) if backup_dir else None
    try:
        if pre.legacy_unversioned and stamp_legacy_if_match:
            await _run_alembic_with_engine(database_url, "stamp", "0001_initial_schema")
            action_name = "stamped_legacy_and_upgraded"
        else:
            action_name = "upgraded"
        await _run_alembic_with_engine(database_url, "upgrade", target)
    except Exception:
        if backup_path is not None and sqlite_path_from_url(database_url) is not None:
            restore_sqlite_file(backup_path, database_url)
        raise

    post = await inspect_schema(database_url)
    if target == "head" and not post.ok:
        if backup_path is not None and sqlite_path_from_url(database_url) is not None:
            restore_sqlite_file(backup_path, database_url)
        raise RuntimeError(
            "迁移执行完成但最终结构一致性校验失败（已回滚到备份）："
            + "; ".join(post.missing_tables + post.extra_tables + post.diffs)
        )
    return {
        "action": action_name,
        "backup_path": str(backup_path) if backup_path else None,
        "schema": post.to_dict(),
    }


async def downgrade_database(
    database_url: str,
    *,
    target: str = "base",
    backup_dir: str | Path | None = None,
) -> dict[str, Any]:
    backup_path = backup_sqlite_file(database_url, backup_dir) if backup_dir else None
    try:
        await _run_alembic_with_engine(database_url, "downgrade", target)
    except Exception:
        if backup_path is not None and sqlite_path_from_url(database_url) is not None:
            restore_sqlite_file(backup_path, database_url)
        raise
    post = await inspect_schema(database_url)
    return {
        "action": "downgraded",
        "backup_path": str(backup_path) if backup_path else None,
        "schema": post.to_dict(),
    }


def render_offline_sql(database_url: str, *, target: str = "head") -> str:
    import io
    from contextlib import redirect_stdout

    cfg = build_alembic_config(database_url)
    buf = io.StringIO()
    with redirect_stdout(buf):
        command.upgrade(cfg, target, sql=True)
    return buf.getvalue()

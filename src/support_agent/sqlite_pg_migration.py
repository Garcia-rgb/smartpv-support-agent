"""Isolated SQLite-to-PostgreSQL migration and backup/restore drill utilities (PG04-B2.2).

This module only operates on disposable test containers, databases, snapshots,
and directories managed by ``PgDrillSession``. It never touches production
databases, real desktop configs, or user backups, never depends on ``tests/``,
and avoids importing ``support_agent.db`` at module import time.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import secrets
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import zipfile
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

import sqlalchemy as sa
from sqlalchemy import pool
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from .pg_restore_drill import (
    ROOT,
    PgDrillSession,
    _clean_python_env,
    _ensure_orm_models_loaded,
    redact_text,
)

EXPECTED_TABLE_COUNT = 18
PG_INT32_MIN = -2_147_483_648
PG_INT32_MAX = 2_147_483_647
_LIST_JSON_COLUMNS: dict[str, set[str]] = {
    "messages": {"citations"},
    "evaluation_runs": {"details"},
    "service_cases": {"observations", "citations"},
}
_DICT_JSON_COLUMNS: dict[str, set[str]] = {
    "input_receipts": {"result"},
    "document_chunks": {"metadata"},
    "audit_logs": {"detail"},
    "oam_package_artifacts": {"summary"},
    "oam_session_contexts": {"last_plan"},
}
_OWNERSHIP_COLUMNS = {"user_id", "actor", "reviewer"}
_BACKUP_BLOCKED_SUFFIXES = (".dump", ".bak", ".bak.db", ".pgdump")
_QUARANTINED_RESTORE_TARGETS: dict[str, set[str]] = {}


class MigrationDrillError(RuntimeError):
    """Sanitized migration or backup/restore failure without secrets or row payloads."""

    def __init__(
        self,
        code: str,
        stage: str,
        message: str,
        *,
        original_error: BaseException | None = None,
    ) -> None:
        self.code = code
        self.stage = stage
        self.user_message = message
        self.original_error = original_error
        super().__init__(f"[{stage}] {code}: {message}")


@dataclass(frozen=True)
class SnapshotResult:
    """Result of taking a read-only SQLite snapshot without mutating the source."""

    snapshot_path: Path
    source_sha256: str
    wal_present: bool
    integrity_ok: bool
    foreign_key_ok: bool


@dataclass
class ValidatedSourceDataset:
    """Fully preflight-validated source rows ready for single-transaction PostgreSQL copy."""

    tables_rows: dict[str, list[dict[str, Any]]]
    source_row_counts: dict[str, int]
    expected_row_counts: dict[str, int]
    revoked_login_session_count: int
    expected_dimension: int
    expected_signature: str
    table_names: list[str] = field(default_factory=list)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(65536):
            digest.update(chunk)
    return digest.hexdigest()


def _sqlite_readonly_uri(db_path: Path) -> str:
    """RFC 3986 encoded file URI preserving #, %, spaces, and Unicode characters."""
    return f"{db_path.resolve().as_uri()}?mode=ro"


def _open_sqlite_readonly(db_path: Path) -> sqlite3.Connection:
    """Open SQLite read-only and verify PRAGMA database_list points to the exact file."""
    resolved = db_path.resolve()
    if db_path.is_symlink() or not resolved.is_file():
        raise MigrationDrillError(
            "SOURCE_DB_MISSING",
            "snapshot",
            "源 SQLite 数据库不存在或为非法符号链接。",
        )
    conn = sqlite3.connect(_sqlite_readonly_uri(resolved), uri=True)
    try:
        rows = conn.execute("PRAGMA database_list").fetchall()
        main_file = next((row[2] for row in rows if row[1] == "main"), "")
        if not main_file or not os.path.samefile(main_file, resolved):
            raise MigrationDrillError(
                "SOURCE_FILE_IDENTITY_MISMATCH",
                "snapshot",
                "SQLite 实际打开文件与指定源路径不一致，已拒绝读取。",
            )
    except Exception:
        conn.close()
        raise
    return conn


def _quote_ident(ident: str) -> str:
    return '"' + ident.replace('"', '""') + '"'


def _reject_json_constant(token: str) -> Any:
    raise MigrationDrillError(
        "SOURCE_INVALID_JSON",
        "preflight",
        f"检测到非法 JSON 数值常量（{token}），写前拦截。",
    )


def _validate_json_tree(value: Any, *, table_name: str, col_name: str) -> None:
    if isinstance(value, str):
        if "\x00" in value:
            raise MigrationDrillError(
                "SOURCE_INVALID_TEXT_NUL",
                "preflight",
                f"JSON 字段 {table_name}.{col_name} 包含空字符 NUL，写前拦截。",
            )
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise MigrationDrillError(
                "SOURCE_INVALID_JSON",
                "preflight",
                f"JSON 字段 {table_name}.{col_name} 包含非有限浮点，写前拦截。",
            )
        return
    if isinstance(value, list):
        for item in value:
            _validate_json_tree(item, table_name=table_name, col_name=col_name)
        return
    if isinstance(value, dict):
        for k, v in value.items():
            if isinstance(k, str) and "\x00" in k:
                raise MigrationDrillError(
                    "SOURCE_INVALID_TEXT_NUL",
                    "preflight",
                    f"JSON 字段 {table_name}.{col_name} 键名包含空字符 NUL，写前拦截。",
                )
            _validate_json_tree(v, table_name=table_name, col_name=col_name)


def _normalize_datetime_utc(raw_val: Any, *, field_label: str) -> datetime:
    if isinstance(raw_val, datetime):
        parsed = raw_val
    elif isinstance(raw_val, str):
        text = raw_val.strip()
        if not text or "\x00" in text:
            raise MigrationDrillError(
                "SOURCE_INVALID_DATETIME",
                "preflight",
                f"时间字段 {field_label} 格式非法，写前拦截。",
            )
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError as exc:
            raise MigrationDrillError(
                "SOURCE_INVALID_DATETIME",
                "preflight",
                f"时间字段 {field_label} 格式非法，写前拦截。",
            ) from exc
    else:
        raise MigrationDrillError(
            "SOURCE_INVALID_DATETIME",
            "preflight",
            f"时间字段 {field_label} 类型非法，写前拦截。",
        )
    # Historical naive SQLite timestamps follow the project UTC convention.
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _parse_json_value(
    table_name: str,
    col_name: str,
    raw_val: Any,
) -> Any:
    if isinstance(raw_val, str):
        try:
            parsed = json.loads(raw_val, parse_constant=_reject_json_constant)
        except MigrationDrillError:
            raise
        except json.JSONDecodeError as exc:
            raise MigrationDrillError(
                "SOURCE_INVALID_JSON",
                "preflight",
                f"JSON 字段 {table_name}.{col_name} 解析失败，写前拦截。",
            ) from exc
    else:
        parsed = raw_val

    if isinstance(parsed, str):
        raise MigrationDrillError(
            "SOURCE_INVALID_JSON",
            "preflight",
            f"JSON 字段 {table_name}.{col_name} 检测到重复字符串编码，写前拦截。",
        )
    if col_name in _LIST_JSON_COLUMNS.get(table_name, set()) and not isinstance(parsed, list):
        raise MigrationDrillError(
            "SOURCE_INVALID_JSON",
            "preflight",
            f"JSON 字段 {table_name}.{col_name} 结构应为数组，写前拦截。",
        )
    if col_name in _DICT_JSON_COLUMNS.get(table_name, set()) and not isinstance(parsed, dict):
        raise MigrationDrillError(
            "SOURCE_INVALID_JSON",
            "preflight",
            f"JSON 字段 {table_name}.{col_name} 结构应为对象，写前拦截。",
        )
    _validate_json_tree(parsed, table_name=table_name, col_name=col_name)
    return parsed


def _reject_vector_constant(token: str) -> Any:
    raise MigrationDrillError(
        "SOURCE_VECTOR_INVALID_VALUE",
        "preflight",
        f"向量字段 document_chunks.embedding 包含非法常量（{token}），写前拦截。",
    )


def _parse_embedding_vector(raw_val: Any, expected_dimension: int) -> list[float]:
    if isinstance(raw_val, str):
        try:
            parsed = json.loads(raw_val, parse_constant=_reject_vector_constant)
        except MigrationDrillError:
            raise
        except json.JSONDecodeError as exc:
            raise MigrationDrillError(
                "SOURCE_VECTOR_INVALID_VALUE",
                "preflight",
                "向量字段 document_chunks.embedding 存在非法 JSON，写前拦截。",
            ) from exc
    else:
        parsed = raw_val

    if not isinstance(parsed, list):
        raise MigrationDrillError(
            "SOURCE_VECTOR_INVALID_VALUE",
            "preflight",
            "向量字段 document_chunks.embedding 类型非数组，写前拦截。",
        )
    if len(parsed) != expected_dimension:
        raise MigrationDrillError(
            "SOURCE_VECTOR_DIMENSION_MISMATCH",
            "preflight",
            f"源库向量维度不匹配（期望 {expected_dimension}，实测 {len(parsed)}），写前拦截。",
        )
    out: list[float] = []
    for item in parsed:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise MigrationDrillError(
                "SOURCE_VECTOR_INVALID_VALUE",
                "preflight",
                "向量分量包含非数值类型，写前拦截。",
            )
        fval = float(item)
        if not math.isfinite(fval):
            raise MigrationDrillError(
                "SOURCE_VECTOR_INVALID_VALUE",
                "preflight",
                "向量分量包含 NaN 或无穷大，写前拦截。",
            )
        try:
            packed = struct.pack("<f", fval)
            unpacked = struct.unpack("<f", packed)[0]
        except OverflowError as exc:
            raise MigrationDrillError(
                "SOURCE_VECTOR_OUT_OF_FLOAT32_RANGE",
                "preflight",
                "向量分量超出 IEEE-754 float32 可表示范围，写前拦截。",
            ) from exc
        if not math.isfinite(unpacked):
            raise MigrationDrillError(
                "SOURCE_VECTOR_OUT_OF_FLOAT32_RANGE",
                "preflight",
                "向量分量超出 IEEE-754 float32 可表示范围，写前拦截。",
            )
        out.append(fval)
    return out


def _validate_and_convert_cell(
    table_name: str,
    col: sa.Column[Any],
    raw_val: Any,
    *,
    expected_dimension: int,
    expected_signature: str,
) -> Any:
    if raw_val is None:
        if not col.nullable:
            raise MigrationDrillError(
                "SOURCE_NULL_VIOLATION",
                "preflight",
                f"非空列 {table_name}.{col.name} 存在 NULL，写前拦截。",
            )
        return None

    if col.name == "embedding" and table_name == "document_chunks":
        return _parse_embedding_vector(raw_val, expected_dimension)

    if isinstance(col.type, sa.DateTime):
        return _normalize_datetime_utc(raw_val, field_label=f"{table_name}.{col.name}")

    if isinstance(col.type, sa.JSON):
        parsed = _parse_json_value(table_name, col.name, raw_val)
        if table_name == "document_chunks" and col.name == "metadata":
            sig = parsed.get("embedding_signature")
            if sig != expected_signature:
                raise MigrationDrillError(
                    "SOURCE_EMBEDDING_SIGNATURE_MISMATCH",
                    "preflight",
                    "片段向量签名与目标后端配置不一致，写前拦截。",
                )
        return parsed

    if isinstance(col.type, sa.Boolean):
        if isinstance(raw_val, bool):
            return raw_val
        if isinstance(raw_val, int) and raw_val in (0, 1):
            return bool(raw_val)
        raise MigrationDrillError(
            "SOURCE_TYPE_MISMATCH",
            "preflight",
            f"布尔列 {table_name}.{col.name} 存在非法取值，写前拦截。",
        )

    if isinstance(col.type, sa.Integer):
        if isinstance(raw_val, bool) or not isinstance(raw_val, int):
            raise MigrationDrillError(
                "SOURCE_TYPE_MISMATCH",
                "preflight",
                f"整数列 {table_name}.{col.name} 类型非法，写前拦截。",
            )
        if not (PG_INT32_MIN <= raw_val <= PG_INT32_MAX):
            raise MigrationDrillError(
                "SOURCE_INTEGER_OUT_OF_RANGE",
                "preflight",
                f"整数列 {table_name}.{col.name} 超出 PostgreSQL 32 位整型范围，写前拦截。",
            )
        return raw_val

    if isinstance(col.type, sa.Float):
        if isinstance(raw_val, bool) or not isinstance(raw_val, (int, float)):
            raise MigrationDrillError(
                "SOURCE_TYPE_MISMATCH",
                "preflight",
                f"浮点列 {table_name}.{col.name} 类型非法，写前拦截。",
            )
        fval = float(raw_val)
        if not math.isfinite(fval):
            raise MigrationDrillError(
                "SOURCE_TYPE_MISMATCH",
                "preflight",
                f"浮点列 {table_name}.{col.name} 非有限数值，写前拦截。",
            )
        return fval

    if isinstance(col.type, sa.LargeBinary):
        if not isinstance(raw_val, (bytes, bytearray, memoryview)):
            raise MigrationDrillError(
                "SOURCE_TYPE_MISMATCH",
                "preflight",
                f"二进制列 {table_name}.{col.name} 类型非法，写前拦截。",
            )
        return bytes(raw_val)

    if isinstance(col.type, sa.String):
        if not isinstance(raw_val, str):
            raise MigrationDrillError(
                "SOURCE_TYPE_MISMATCH",
                "preflight",
                f"文本列 {table_name}.{col.name} 类型非法，写前拦截。",
            )
        if "\x00" in raw_val:
            raise MigrationDrillError(
                "SOURCE_INVALID_TEXT_NUL",
                "preflight",
                f"文本列 {table_name}.{col.name} 包含空字符 NUL，写前拦截。",
            )
        if col.type.length is not None and len(raw_val) > col.type.length:
            raise MigrationDrillError(
                "SOURCE_VALUE_TOO_LONG",
                "preflight",
                f"字段 {table_name}.{col.name} 长度超出列定义上限（{col.type.length}），写前拦截。",
            )
        return raw_val

    return raw_val


def create_sqlite_readonly_snapshot(
    source_db_path: Path,
    snapshot_path: Path,
) -> SnapshotResult:
    """Copy a SQLite database via read-only URI backup without altering or stamping the source."""
    if source_db_path.is_symlink() or not source_db_path.is_file():
        raise MigrationDrillError(
            "SOURCE_DB_MISSING",
            "snapshot",
            "源 SQLite 数据库不存在或为非法符号链接。",
        )
    if snapshot_path.exists():
        raise MigrationDrillError(
            "SNAPSHOT_TARGET_EXISTS",
            "snapshot",
            "快照目标文件已存在，拒绝覆盖。",
        )

    source_sha_before = _sha256_file(source_db_path)
    wal_present = Path(f"{source_db_path}-wal").is_file()
    snapshot_path.parent.mkdir(parents=True, exist_ok=True)

    src_conn = _open_sqlite_readonly(source_db_path)
    dst_conn = sqlite3.connect(str(snapshot_path))
    try:
        src_conn.backup(dst_conn)
        dst_conn.commit()
    finally:
        dst_conn.close()
        src_conn.close()

    snap_ro = _open_sqlite_readonly(snapshot_path)
    try:
        integrity_rows = snap_ro.execute("PRAGMA integrity_check").fetchall()
        integrity_ok = len(integrity_rows) == 1 and integrity_rows[0][0] == "ok"
        fk_rows = snap_ro.execute("PRAGMA foreign_key_check").fetchall()
        foreign_key_ok = len(fk_rows) == 0
    finally:
        snap_ro.close()

    if not integrity_ok:
        raise MigrationDrillError(
            "SNAPSHOT_INTEGRITY_FAILED",
            "snapshot",
            "SQLite 快照完整性校验未通过。",
        )
    if not foreign_key_ok:
        raise MigrationDrillError(
            "SOURCE_ORPHAN_FOREIGN_KEY",
            "snapshot",
            "SQLite 快照外键一致性校验存在孤儿记录。",
        )

    source_sha_after = _sha256_file(source_db_path)
    if source_sha_after != source_sha_before:
        raise MigrationDrillError(
            "SOURCE_MUTATED_DURING_SNAPSHOT",
            "snapshot",
            "快照期间检测到源库主文件发生变化，未满足停写要求。",
        )

    verify_src = _open_sqlite_readonly(source_db_path)
    try:
        has_alembic = (
            verify_src.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='alembic_version'"
            ).fetchone()
            is not None
        )
    finally:
        verify_src.close()
    if has_alembic:
        raise MigrationDrillError(
            "SOURCE_STAMPED_UNEXPECTEDLY",
            "snapshot",
            "检测到源库存在 alembic_version，违反源库不 stamp 约束。",
        )

    return SnapshotResult(
        snapshot_path=snapshot_path,
        source_sha256=source_sha_after,
        wal_present=wal_present,
        integrity_ok=integrity_ok,
        foreign_key_ok=foreign_key_ok,
    )


def _validate_relational_integrity(
    sorted_tables: list[Any],
    raw_tables_rows: dict[str, list[dict[str, Any]]],
) -> None:
    """Verify PK uniqueness, unique constraints, and all FK targets regardless of SQLite DDL."""
    for table in sorted_tables:
        pk_cols = [c.name for c in table.primary_key.columns]
        seen_pks: set[tuple[Any, ...]] = set()
        for row in raw_tables_rows.get(table.name, []):
            pk_tuple = tuple(row[col] for col in pk_cols)
            if any(v is None for v in pk_tuple):
                raise MigrationDrillError(
                    "SOURCE_PRIMARY_KEY_VIOLATION",
                    "preflight",
                    f"表 {table.name} 主键存在 NULL 值，写前拦截。",
                )
            if pk_tuple in seen_pks:
                raise MigrationDrillError(
                    "SOURCE_PRIMARY_KEY_VIOLATION",
                    "preflight",
                    f"表 {table.name} 主键或复合主键重复，写前拦截。",
                )
            seen_pks.add(pk_tuple)

    _check_unique_columns(raw_tables_rows)

    for table in sorted_tables:
        rows = raw_tables_rows.get(table.name, [])
        for fk in table.foreign_key_constraints:
            ref_table = fk.referred_table.name
            local_cols = [elem.parent.name for elem in fk.elements]
            ref_cols = [elem.column.name for elem in fk.elements]
            ref_keys = {
                tuple(ref_row[rc] for rc in ref_cols)
                for ref_row in raw_tables_rows.get(ref_table, [])
            }
            for row in rows:
                fk_tuple = tuple(row[lc] for lc in local_cols)
                if any(v is None for v in fk_tuple):
                    continue
                if fk_tuple not in ref_keys:
                    raise MigrationDrillError(
                        "SOURCE_ORPHAN_FOREIGN_KEY",
                        "preflight",
                        f"表 {table.name} 存在指向 {ref_table} 的孤儿外键引用，写前拦截。",
                    )


def _check_unique_columns(tables_rows: dict[str, list[dict[str, Any]]]) -> None:
    unique_specs = (
        ("user_accounts", "username"),
        ("source_documents", "checksum"),
        ("reviewed_cases", "service_case_id"),
    )
    for table_name, col_name in unique_specs:
        seen: set[Any] = set()
        for row in tables_rows.get(table_name, []):
            val = row[col_name]
            if val in seen:
                raise MigrationDrillError(
                    "SOURCE_UNIQUE_VIOLATION",
                    "preflight",
                    f"表 {table_name}.{col_name} 存在重复唯一键，写前拦截。",
                )
            seen.add(val)


def preflight_validate_sqlite_snapshot(
    snapshot_path: Path,
    *,
    expected_dimension: int = 512,
    expected_signature: str = "synthetic-onnx-512",
) -> ValidatedSourceDataset:
    """Validate all 18 tables, keys, FKs, types, JSON, dates, and vectors before PG write."""
    base = _ensure_orm_models_loaded()
    sorted_tables = list(base.metadata.sorted_tables)
    if len(sorted_tables) != EXPECTED_TABLE_COUNT:
        raise MigrationDrillError(
            "ORM_TABLE_COUNT_MISMATCH",
            "preflight",
            f"模型表数量异常（期望 {EXPECTED_TABLE_COUNT}，实测 {len(sorted_tables)}）。",
        )
    expected_names = {t.name for t in sorted_tables}

    conn = _open_sqlite_readonly(snapshot_path)
    conn.row_factory = sqlite3.Row
    try:
        raw_tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name NOT LIKE 'sqlite_%' AND name <> 'alembic_version'"
            ).fetchall()
        }
        missing_tables = sorted(expected_names - raw_tables)
        if missing_tables:
            raise MigrationDrillError(
                "SOURCE_MISSING_TABLE",
                "preflight",
                f"源快照缺少业务表：{', '.join(missing_tables)}",
            )
        extra_tables = sorted(raw_tables - expected_names)
        if extra_tables:
            raise MigrationDrillError(
                "SOURCE_EXTRA_TABLE",
                "preflight",
                f"源快照包含未声明业务表：{', '.join(extra_tables)}",
            )
        if conn.execute("PRAGMA foreign_key_check").fetchall():
            raise MigrationDrillError(
                "SOURCE_ORPHAN_FOREIGN_KEY",
                "preflight",
                "源快照存在外键孤儿记录，写前拦截。",
            )

        raw_converted_rows: dict[str, list[dict[str, Any]]] = {}
        source_row_counts: dict[str, int] = {}
        expected_row_counts: dict[str, int] = {}
        revoked_login_sessions = 0

        for table in sorted_tables:
            actual_cols = {
                row[1]
                for row in conn.execute(f"PRAGMA table_info({_quote_ident(table.name)})").fetchall()
            }
            expected_cols = {c.name for c in table.columns}
            missing_cols = sorted(expected_cols - actual_cols)
            if missing_cols:
                raise MigrationDrillError(
                    "SOURCE_MISSING_COLUMN",
                    "preflight",
                    f"表 {table.name} 缺少列：{', '.join(missing_cols)}",
                )
            extra_cols = sorted(actual_cols - expected_cols)
            if extra_cols:
                raise MigrationDrillError(
                    "SOURCE_EXTRA_COLUMN",
                    "preflight",
                    f"表 {table.name} 包含未知列：{', '.join(extra_cols)}",
                )

            pk_order = ", ".join(_quote_ident(c.name) for c in table.primary_key.columns)
            col_select = ", ".join(_quote_ident(c.name) for c in table.columns)
            sql = f"SELECT {col_select} FROM {_quote_ident(table.name)} ORDER BY {pk_order}"
            fetched = conn.execute(sql).fetchall()
            converted_rows: list[dict[str, Any]] = []
            for db_row in fetched:
                row_dict = {
                    col.name: _validate_and_convert_cell(
                        table.name,
                        col,
                        db_row[col.name],
                        expected_dimension=expected_dimension,
                        expected_signature=expected_signature,
                    )
                    for col in table.columns
                }
                converted_rows.append(row_dict)

            raw_converted_rows[table.name] = converted_rows
            source_row_counts[table.name] = len(converted_rows)

        _validate_relational_integrity(sorted_tables, raw_converted_rows)

        tables_rows: dict[str, list[dict[str, Any]]] = {}
        for table in sorted_tables:
            if table.name == "login_sessions":
                revoked_login_sessions = len(raw_converted_rows[table.name])
                tables_rows[table.name] = []
                expected_row_counts[table.name] = 0
            else:
                tables_rows[table.name] = raw_converted_rows[table.name]
                expected_row_counts[table.name] = len(raw_converted_rows[table.name])
    finally:
        conn.close()

    return ValidatedSourceDataset(
        tables_rows=tables_rows,
        source_row_counts=source_row_counts,
        expected_row_counts=expected_row_counts,
        revoked_login_session_count=revoked_login_sessions,
        expected_dimension=expected_dimension,
        expected_signature=expected_signature,
        table_names=[t.name for t in sorted_tables],
    )


def scan_kb_directory(kb_dir: Path) -> dict[str, dict[str, Any]]:
    """Inventory knowledge files strictly, failing on walk/read errors, symlinks, or backups."""
    if kb_dir.is_symlink() or not kb_dir.is_dir():
        raise MigrationDrillError(
            "KB_DIRECTORY_INVALID",
            "kb_scan",
            "知识库目录不存在或为非法符号链接。",
        )
    root_resolved = kb_dir.resolve()
    manifest: dict[str, dict[str, Any]] = {}

    def _on_walk_error(_exc: OSError) -> None:
        raise MigrationDrillError(
            "KB_SCAN_IO_ERROR",
            "kb_scan",
            "扫描知识库目录时发生读取错误，已中止。",
        )

    for current_root, dir_names, file_names in os.walk(
        kb_dir, followlinks=False, onerror=_on_walk_error
    ):
        current_path = Path(current_root)
        for dname in sorted(dir_names):
            dir_path = current_path / dname
            if dir_path.is_symlink() or not dir_path.resolve().is_relative_to(root_resolved):
                raise MigrationDrillError(
                    "KB_PATH_ESCAPE_OR_SYMLINK",
                    "kb_scan",
                    "知识库目录包含符号链接或路径逃逸目录，已拒绝。",
                )
            if dname.lower() in {"backups", ".backups"}:
                raise MigrationDrillError(
                    "KB_BACKUP_DIR_MIXED",
                    "kb_scan",
                    "知识库目录混入备份子目录，已拒绝。",
                )
        for fname in sorted(file_names):
            file_path = current_path / fname
            if file_path.is_symlink():
                raise MigrationDrillError(
                    "KB_PATH_ESCAPE_OR_SYMLINK",
                    "kb_scan",
                    "知识库目录包含符号链接文件，已拒绝。",
                )
            resolved_file = file_path.resolve()
            if not resolved_file.is_relative_to(root_resolved):
                raise MigrationDrillError(
                    "KB_PATH_ESCAPE_OR_SYMLINK",
                    "kb_scan",
                    "知识库文件解析后逃逸根目录，已拒绝。",
                )
            lower_name = fname.lower()
            if lower_name.endswith(_BACKUP_BLOCKED_SUFFIXES):
                raise MigrationDrillError(
                    "KB_BACKUP_DIR_MIXED",
                    "kb_scan",
                    "知识库目录混入数据库备份产物，已拒绝。",
                )
            rel = file_path.relative_to(kb_dir).as_posix()
            try:
                raw = file_path.read_bytes()
            except OSError as exc:
                raise MigrationDrillError(
                    "KB_SCAN_IO_ERROR",
                    "kb_scan",
                    "读取知识库文件失败，已中止。",
                ) from exc
            manifest[rel] = {"size": len(raw), "sha256": _sha256_bytes(raw)}
    return dict(sorted(manifest.items()))


def _inspect_kb_zip_bytes(
    kb_zip_bytes: bytes,
    expected_manifest: dict[str, dict[str, Any]],
) -> None:
    try:
        zf = zipfile.ZipFile(io.BytesIO(kb_zip_bytes), "r")
    except zipfile.BadZipFile as exc:
        raise MigrationDrillError(
            "KB_ARCHIVE_HASH_MISMATCH",
            "kb_verify",
            "知识库归档格式损坏。",
        ) from exc
    with zf:
        actual_entries: dict[str, dict[str, Any]] = {}
        for info in zf.infolist():
            name = info.filename
            if not name or "\\" in name or name.startswith("/"):
                raise MigrationDrillError(
                    "KB_ARCHIVE_PATH_TRAVERSAL",
                    "kb_verify",
                    "知识库归档包含非法路径格式，拒绝使用。",
                )
            parts = Path(name).parts
            if any(p in {"", ".", ".."} for p in parts):
                raise MigrationDrillError(
                    "KB_ARCHIVE_PATH_TRAVERSAL",
                    "kb_verify",
                    "知识库归档包含路径穿越条目，拒绝使用。",
                )
            unix_mode = (info.external_attr >> 16) & 0o170000
            if unix_mode == 0o120000:
                raise MigrationDrillError(
                    "KB_ARCHIVE_PATH_TRAVERSAL",
                    "kb_verify",
                    "知识库归档包含符号链接条目，拒绝使用。",
                )
            if info.is_dir():
                continue
            payload = zf.read(info.filename)
            actual_entries[name] = {"size": len(payload), "sha256": _sha256_bytes(payload)}
    if actual_entries != expected_manifest:
        raise MigrationDrillError(
            "KB_DIRECTORY_MUTATED",
            "kb_verify",
            "知识库归档内逐文件摘要与预期清单不一致，已拒绝。",
        )


def archive_kb_directory(
    kb_dir: Path,
    archive_zip_path: Path,
    expected_manifest: dict[str, dict[str, Any]],
) -> str:
    """Verify KB before/inside/after ZIP write and atomically publish the archive."""
    current_manifest = scan_kb_directory(kb_dir)
    if current_manifest != expected_manifest:
        raise MigrationDrillError(
            "KB_DIRECTORY_MUTATED",
            "kb_archive",
            "归档前检测到知识库目录文件已变化，本次归档无效。",
        )
    archive_zip_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_zip = archive_zip_path.parent / f".kb_arch_{secrets.token_hex(6)}.tmp.zip"
    try:
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for rel in sorted(expected_manifest):
                zf.write(kb_dir / rel, arcname=rel)
        zip_bytes = tmp_zip.read_bytes()
        _inspect_kb_zip_bytes(zip_bytes, expected_manifest)
        post_manifest = scan_kb_directory(kb_dir)
        if post_manifest != expected_manifest:
            raise MigrationDrillError(
                "KB_DIRECTORY_MUTATED",
                "kb_archive",
                "归档期间检测到知识库目录发生变化，已丢弃归档。",
            )
        tmp_zip.replace(archive_zip_path)
    except Exception:
        if tmp_zip.exists():
            try:
                tmp_zip.unlink()
            except OSError:
                pass
        raise
    return _sha256_file(archive_zip_path)


def _extract_verified_kb_zip_bytes(
    kb_zip_bytes: bytes,
    expected_manifest: dict[str, dict[str, Any]],
    staging_dir: Path,
) -> dict[str, dict[str, Any]]:
    _inspect_kb_zip_bytes(kb_zip_bytes, expected_manifest)
    staging_dir.mkdir(parents=True, exist_ok=False)
    staging_resolved = staging_dir.resolve()
    with zipfile.ZipFile(io.BytesIO(kb_zip_bytes), "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            dest = (staging_dir / info.filename).resolve()
            if not dest.is_relative_to(staging_resolved):
                raise MigrationDrillError(
                    "KB_ARCHIVE_PATH_TRAVERSAL",
                    "kb_restore",
                    "知识库归档条目逃逸暂存目录，拒绝解压。",
                )
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(zf.read(info.filename))

    restored_manifest = scan_kb_directory(staging_dir)
    if restored_manifest != expected_manifest:
        raise MigrationDrillError(
            "KB_RESTORE_MISMATCH",
            "kb_restore",
            "暂存解压后知识库目录逐文件长度或 SHA-256 核对未通过。",
        )
    return restored_manifest


def restore_kb_directory(
    archive_zip_path: Path,
    expected_zip_sha256: str,
    expected_manifest: dict[str, dict[str, Any]],
    target_dir: Path,
) -> dict[str, dict[str, Any]]:
    """Verify KB archive SHA-256 and entry safety, extract to staging, and atomically publish."""
    if not archive_zip_path.is_file():
        raise MigrationDrillError(
            "KB_ARCHIVE_MISSING",
            "kb_restore",
            "知识库归档压缩包不存在。",
        )
    kb_zip_bytes = archive_zip_path.read_bytes()
    if _sha256_bytes(kb_zip_bytes) != expected_zip_sha256:
        raise MigrationDrillError(
            "KB_ARCHIVE_HASH_MISMATCH",
            "kb_restore",
            "知识库归档摘要与批次清单不一致，写前拒绝恢复。",
        )
    _validate_clean_kb_target(target_dir)

    target_dir.parent.mkdir(parents=True, exist_ok=True)
    staging_dir = target_dir.parent / f".kb_stage_{secrets.token_hex(6)}"
    try:
        restored = _extract_verified_kb_zip_bytes(kb_zip_bytes, expected_manifest, staging_dir)
        _validate_clean_kb_target(target_dir)
        if target_dir.exists():
            target_dir.rmdir()
        staging_dir.rename(target_dir)
    except Exception:
        if staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)
        raise
    return restored


def _validate_clean_kb_target(target_dir: Path) -> None:
    if target_dir.is_symlink():
        raise MigrationDrillError(
            "KB_PATH_ESCAPE_OR_SYMLINK",
            "kb_restore",
            "知识库恢复目标路径为非法符号链接，拒绝覆盖。",
        )
    if target_dir.exists():
        if not target_dir.is_dir() or any(target_dir.iterdir()):
            raise MigrationDrillError(
                "KB_RESTORE_TARGET_NOT_EMPTY",
                "kb_restore",
                "知识库恢复目标目录非空或被文件占用，拒绝覆盖。",
            )


def inspect_schema_isolated(
    db_url: str,
    *,
    embedding_backend: str = "onnx",
    embedding_dimension: int = 512,
    cwd: Path | None = None,
) -> dict[str, Any]:
    """Run check_schema.py in an isolated subprocess matching target embedding dimension."""
    child_env = _clean_python_env(
        {
            "DATABASE_URL": db_url,
            "EMBEDDING_BACKEND": embedding_backend,
            "EMBEDDING_DIMENSION": str(embedding_dimension),
        }
    )
    run_cwd = str(cwd) if cwd else tempfile.gettempdir()
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "check_schema.py"), "--json"],
        cwd=run_cwd,
        env=child_env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        text=True,
        timeout=60,
        check=False,
    )
    try:
        parsed = json.loads((proc.stdout or "").strip() or "{}")
    except json.JSONDecodeError:
        parsed = {}
    return {
        "returncode": proc.returncode,
        "ok": bool(proc.returncode == 0 and parsed.get("ok")),
        "dialect": parsed.get("dialect"),
        "current_revision": parsed.get("current_revision"),
        "head_revision": parsed.get("head_revision"),
    }


def prepare_migrated_empty_pg_db(
    session: PgDrillSession,
    db_name: str,
    *,
    embedding_backend: str = "onnx",
    embedding_dimension: int = 512,
) -> str:
    """Run scripts/migrate.py on a managed empty template0 database inside this drill session."""
    if db_name not in session.created_databases:
        raise MigrationDrillError(
            "TARGET_UNMANAGED",
            "prepare_target",
            "拒绝向未在本轮演练登记的数据库执行迁移建表。",
        )
    db_url = session.db_url(db_name)
    child_env = _clean_python_env(
        {
            "DATABASE_URL": db_url,
            "EMBEDDING_BACKEND": embedding_backend,
            "EMBEDDING_DIMENSION": str(embedding_dimension),
        }
    )
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "migrate.py")],
        cwd=str(session.drill_dir),
        env=child_env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        text=True,
        timeout=120,
        check=False,
    )
    if proc.returncode != 0:
        raise MigrationDrillError(
            "TARGET_MIGRATE_SCHEMA_FAILED",
            "prepare_target",
            "隔离 PostgreSQL 目标库执行 0001 结构初始化失败。",
        )
    return db_url


async def _verify_target_pg_ready_and_empty(
    session: PgDrillSession,
    target_db: str,
    expected_dimension: int,
) -> tuple[str, list[Any]]:
    from .migrations_support import get_head_revision

    if target_db not in session.created_databases:
        raise MigrationDrillError(
            "TARGET_UNMANAGED",
            "target_precheck",
            "目标库不属于本轮演练容器托管范围，写前拒绝。",
        )
    dim_fmt = session._scalar_sql(
        target_db,
        "SELECT COALESCE(("
        "SELECT format_type(a.atttypid, a.atttypmod) "
        "FROM pg_attribute a "
        "JOIN pg_class c ON a.attrelid = c.oid "
        "JOIN pg_namespace n ON c.relnamespace = n.oid "
        "WHERE n.nspname = 'public' AND c.relname = 'document_chunks' "
        "AND a.attname = 'embedding' AND NOT a.attisdropped"
        "), '');",
    )
    if dim_fmt and dim_fmt != f"vector({expected_dimension})":
        raise MigrationDrillError(
            "TARGET_VECTOR_DIMENSION_MISMATCH",
            "target_precheck",
            f"目标库向量列维度不匹配（期望 vector({expected_dimension})），写前拒绝。",
        )

    target_url = session.db_url(target_db)
    schema_res = inspect_schema_isolated(
        target_url,
        embedding_dimension=expected_dimension,
        cwd=session.drill_dir,
    )
    head_rev = get_head_revision()
    if (
        not schema_res["ok"]
        or schema_res["dialect"] != "postgresql"
        or schema_res["current_revision"] != head_rev
    ):
        raise MigrationDrillError(
            "TARGET_SCHEMA_INVALID",
            "target_precheck",
            "目标 PostgreSQL 未完成有效结构迁移或存在漂移，写前拒绝。",
        )
    if not dim_fmt:
        raise MigrationDrillError(
            "TARGET_VECTOR_DIMENSION_MISMATCH",
            "target_precheck",
            f"目标库向量列维度不匹配（期望 vector({expected_dimension})），写前拒绝。",
        )

    base = _ensure_orm_models_loaded()
    sorted_tables = list(base.metadata.sorted_tables)
    engine = create_async_engine(target_url, poolclass=pool.NullPool)
    try:
        async with engine.connect() as conn:
            for table in sorted_tables:
                row_count = (
                    await conn.execute(sa.select(sa.func.count()).select_from(table))
                ).scalar_one()
                if int(row_count) != 0:
                    raise MigrationDrillError(
                        "TARGET_NOT_EMPTY",
                        "target_precheck",
                        f"目标表 {table.name} 已包含数据，禁止重复迁移或清空已有数据。",
                    )
    finally:
        await engine.dispose()
    return target_url, sorted_tables


async def migrate_dataset_to_pg(
    session: PgDrillSession,
    target_db: str,
    dataset: ValidatedSourceDataset,
    *,
    batch_size: int = 50,
    fault_after_table: str | None = None,
) -> dict[str, Any]:
    """Copy all 18 validated tables in dependency order inside one rollback-safe transaction."""
    if batch_size < 1:
        raise ValueError("batch_size must be >= 1")
    target_url, sorted_tables = await _verify_target_pg_ready_and_empty(
        session, target_db, dataset.expected_dimension
    )
    checkpoints: list[str] = []
    current_table = "<init>"
    engine = create_async_engine(target_url, poolclass=pool.NullPool)
    try:
        async with engine.begin() as conn:
            for table in sorted_tables:
                current_table = table.name
                rows = dataset.tables_rows.get(table.name, [])
                for idx in range(0, len(rows), batch_size):
                    batch = rows[idx : idx + batch_size]
                    if batch:
                        await conn.execute(table.insert(), batch)
                checkpoints.append(table.name)
                if fault_after_table and table.name == fault_after_table:
                    raise MigrationDrillError(
                        "MIGRATION_INTERRUPTED",
                        "migrate",
                        f"在表 {table.name} 写入后触发受控中断，单事务已完整回滚。",
                    )
    except MigrationDrillError:
        raise
    except Exception:
        raise MigrationDrillError(
            "PG_WRITE_FAILED",
            "migrate",
            f"向目标表 {current_table} 写入数据时数据库执行失败，单事务已完整回滚。",
        ) from None
    finally:
        await engine.dispose()

    return {
        "ok": True,
        "target_db": target_db,
        "checkpoints": checkpoints,
        "table_counts": dict(dataset.expected_row_counts),
        "revoked_login_sessions": dataset.revoked_login_session_count,
    }


async def migrate_dataset_to_pg_url(
    target_url: str,
    dataset: ValidatedSourceDataset,
    *,
    batch_size: int = 50,
    fault_after_table: str | None = None,
    cwd: Path | None = None,
) -> dict[str, Any]:
    """Copy all 18 validated tables to an already-migrated empty PG URL in one transaction.

    Does NOT manage container lifecycle or perform any drop/delete operations; safe for
    persistent managed desktop instances after preflight and empty-table verification.
    """
    from .migrations_support import get_head_revision

    if batch_size < 1:
        raise ValueError("batch_size must be >= 1")
    schema_res = inspect_schema_isolated(
        target_url,
        embedding_dimension=dataset.expected_dimension,
        cwd=cwd,
    )
    head_rev = get_head_revision()
    if (
        not schema_res["ok"]
        or schema_res["dialect"] != "postgresql"
        or schema_res["current_revision"] != head_rev
    ):
        raise MigrationDrillError(
            "TARGET_SCHEMA_INVALID",
            "target_precheck",
            "目标 PostgreSQL 未完成有效结构迁移或存在漂移，写前拒绝。",
        )

    base = _ensure_orm_models_loaded()
    sorted_tables = list(base.metadata.sorted_tables)
    checkpoints: list[str] = []
    current_table = "<init>"
    engine = create_async_engine(target_url, poolclass=pool.NullPool)
    try:
        async with engine.connect() as conn:
            actual_dim = (
                await conn.execute(
                    sa.text(
                        "SELECT format_type(a.atttypid, a.atttypmod) "
                        "FROM pg_attribute a "
                        "JOIN pg_class c ON a.attrelid = c.oid "
                        "JOIN pg_namespace n ON c.relnamespace = n.oid "
                        "WHERE n.nspname = 'public' AND c.relname = 'document_chunks' "
                        "AND a.attname = 'embedding' AND NOT a.attisdropped;"
                    )
                )
            ).scalar_one_or_none()
            if actual_dim != f"vector({dataset.expected_dimension})":
                raise MigrationDrillError(
                    "TARGET_VECTOR_DIMENSION_MISMATCH",
                    "target_precheck",
                    f"目标库向量列维度不匹配（期望 vector({dataset.expected_dimension})）。",
                )
            for table in sorted_tables:
                row_count = (
                    await conn.execute(sa.select(sa.func.count()).select_from(table))
                ).scalar_one()
                if int(row_count) != 0:
                    raise MigrationDrillError(
                        "TARGET_NOT_EMPTY",
                        "target_precheck",
                        f"目标表 {table.name} 已包含数据，禁止重复迁移或清空已有数据。",
                    )

        async with engine.begin() as conn:
            for table in sorted_tables:
                current_table = table.name
                rows = dataset.tables_rows.get(table.name, [])
                for idx in range(0, len(rows), batch_size):
                    batch = rows[idx : idx + batch_size]
                    if batch:
                        await conn.execute(table.insert(), batch)
                checkpoints.append(table.name)
                if fault_after_table and table.name == fault_after_table:
                    raise MigrationDrillError(
                        "MIGRATION_INTERRUPTED",
                        "migrate",
                        f"在表 {table.name} 写入后触发受控中断，单事务已完整回滚。",
                    )
    except MigrationDrillError:
        raise
    except Exception:
        raise MigrationDrillError(
            "PG_WRITE_FAILED",
            "migrate",
            f"向目标表 {current_table} 写入数据时数据库执行失败，单事务已完整回滚。",
        ) from None
    finally:
        await engine.dispose()

    return {
        "ok": True,
        "checkpoints": checkpoints,
        "table_counts": dict(dataset.expected_row_counts),
        "revoked_login_sessions": dataset.revoked_login_session_count,
    }


def compute_canonical_content_digest(canonical: dict[str, list[dict[str, Any]]]) -> str:
    """Deterministic SHA-256 over all 18 canonicalized tables for rollback safety checks."""
    payload = json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return _sha256_bytes(payload.encode("utf-8"))


def compute_kb_manifest_sha256(kb_manifest: dict[str, dict[str, Any]]) -> str:
    """Deterministic SHA-256 over a knowledge base file manifest."""
    payload = json.dumps(kb_manifest, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return _sha256_bytes(payload.encode("utf-8"))


def _canonicalize_cell(col_name: str, val: Any, *, expected_dimension: int) -> Any:
    if val is None:
        return {"null": True}
    if isinstance(val, datetime):
        dt = val.replace(tzinfo=UTC) if val.tzinfo is None else val.astimezone(UTC)
        return dt.isoformat(timespec="microseconds")
    if isinstance(val, (bytes, bytearray, memoryview)):
        raw = bytes(val)
        return {"null": False, "len": len(raw), "sha256": _sha256_bytes(raw)}
    if col_name == "embedding":
        vec = [float(x) for x in val]
        if len(vec) != expected_dimension or not all(math.isfinite(x) for x in vec):
            raise MigrationDrillError(
                "VECTOR_MISMATCH",
                "reconcile",
                "读取向量维度或数值有限性校验失败。",
            )
        packed = struct.pack(f"<{expected_dimension}f", *vec)
        return {"dim": len(vec), "sha256": _sha256_bytes(packed)}
    if isinstance(val, (dict, list)):
        return json.dumps(val, sort_keys=True, ensure_ascii=False)
    return val


def canonicalize_dataset(
    tables_rows: dict[str, list[dict[str, Any]]],
    *,
    expected_dimension: int = 512,
) -> dict[str, list[dict[str, Any]]]:
    """Produce primary-key-sorted canonical snapshots for independent table comparison."""
    base = _ensure_orm_models_loaded()
    out: dict[str, list[dict[str, Any]]] = {}
    for table in base.metadata.sorted_tables:
        pk_cols = [c.name for c in table.primary_key.columns]
        rows = list(tables_rows.get(table.name, []))
        rows_sorted = sorted(rows, key=lambda r: tuple(str(r[pk]) for pk in pk_cols))
        out[table.name] = [
            {
                col.name: _canonicalize_cell(
                    col.name, row[col.name], expected_dimension=expected_dimension
                )
                for col in table.columns
            }
            for row in rows_sorted
        ]
    return out


async def read_pg_canonical_dataset(
    target_url: str,
    *,
    expected_dimension: int = 512,
) -> dict[str, list[dict[str, Any]]]:
    """Read all 18 business tables using an independent NullPool connection and canonicalize."""
    schema_res = inspect_schema_isolated(target_url, embedding_dimension=expected_dimension)
    if not schema_res["ok"]:
        raise MigrationDrillError(
            "TARGET_SCHEMA_INVALID",
            "reconcile",
            "对账前结构一致性校验未通过。",
        )
    base = _ensure_orm_models_loaded()
    engine = create_async_engine(target_url, poolclass=pool.NullPool)
    tables_rows: dict[str, list[dict[str, Any]]] = {}
    try:
        async with engine.connect() as conn:
            conn = await conn.execution_options(isolation_level="REPEATABLE READ")
            await conn.begin()
            try:
                await conn.execute(sa.text("SET TRANSACTION READ ONLY"))
                for table in base.metadata.sorted_tables:
                    stmt = sa.select(table).order_by(*table.primary_key.columns)
                    rows = [dict(row) for row in (await conn.execute(stmt)).mappings()]
                    tables_rows[table.name] = rows
            finally:
                await conn.rollback()
    finally:
        await engine.dispose()
    return canonicalize_dataset(tables_rows, expected_dimension=expected_dimension)


_ORIG_READ_PG_CANONICAL_DATASET = read_pg_canonical_dataset


@asynccontextmanager
async def lock_and_read_pg_canonical_dataset(
    target_url: str,
    *,
    expected_dimension: int = 512,
    lock_timeout_ms: int = 2000,
):
    """Hold deterministic SHARE locks over all 18 PG tables across final barrier & publish."""
    # Preserve compatibility when unit tests monkeypatch read_pg_canonical_dataset directly.
    if read_pg_canonical_dataset is not _ORIG_READ_PG_CANONICAL_DATASET:
        canonical = await read_pg_canonical_dataset(
            target_url, expected_dimension=expected_dimension
        )
        yield canonical, None
        return

    schema_res = inspect_schema_isolated(target_url, embedding_dimension=expected_dimension)
    if not schema_res["ok"]:
        raise MigrationDrillError(
            "TARGET_SCHEMA_INVALID",
            "reconcile",
            "对账前结构一致性校验未通过。",
        )
    base = _ensure_orm_models_loaded()
    sorted_tables = sorted(base.metadata.tables.values(), key=lambda t: t.name)
    timeout_val = max(100, int(lock_timeout_ms))
    engine = create_async_engine(target_url, poolclass=pool.NullPool)
    tables_rows: dict[str, list[dict[str, Any]]] = {}
    actual_db_name: str | None = None
    try:
        async with engine.connect() as conn:
            conn = await conn.execution_options(isolation_level="REPEATABLE READ")
            await conn.begin()
            try:
                await conn.execute(sa.text(f"SET LOCAL lock_timeout = '{timeout_val}ms'"))
                await conn.execute(sa.text("SET TRANSACTION READ ONLY"))
                for table in sorted_tables:
                    quoted = table.name.replace('"', '""')
                    try:
                        await conn.execute(sa.text(f'LOCK TABLE "{quoted}" IN SHARE MODE'))
                    except Exception as exc:
                        raise MigrationDrillError(
                            "TARGET_PG_WRITE_CONFLICT",
                            "final_barrier",
                            f"最终发布窗口锁定目标表 {table.name} 超时或发生写冲突，已中止发布。",
                        ) from exc
                actual_db_name = str(
                    (await conn.execute(sa.text("SELECT current_database()"))).scalar_one()
                )
                actual_dim = (
                    await conn.execute(
                        sa.text(
                            "SELECT format_type(a.atttypid, a.atttypmod) "
                            "FROM pg_attribute a "
                            "JOIN pg_class c ON a.attrelid = c.oid "
                            "JOIN pg_namespace n ON c.relnamespace = n.oid "
                            "WHERE n.nspname = 'public' AND c.relname = 'document_chunks' "
                            "AND a.attname = 'embedding' AND NOT a.attisdropped;"
                        )
                    )
                ).scalar_one_or_none()
                if actual_dim != f"vector({expected_dimension})":
                    raise MigrationDrillError(
                        "TARGET_VECTOR_DIMENSION_MISMATCH",
                        "final_barrier",
                        f"最终核验向量列维度不匹配（期望 vector({expected_dimension})）。",
                    )
                for table in base.metadata.sorted_tables:
                    stmt = sa.select(table).order_by(*table.primary_key.columns)
                    rows = [dict(row) for row in (await conn.execute(stmt)).mappings()]
                    tables_rows[table.name] = rows
                canonical = canonicalize_dataset(
                    tables_rows, expected_dimension=expected_dimension
                )
                yield canonical, actual_db_name
            finally:
                try:
                    await conn.rollback()
                except Exception:
                    pass
    finally:
        await engine.dispose()


def _classify_column_diff(col_name: str, expected_val: Any) -> str:
    if col_name in _OWNERSHIP_COLUMNS:
        return "OWNERSHIP_MISMATCH"
    if col_name == "embedding":
        return "VECTOR_MISMATCH"
    if isinstance(expected_val, dict) and "sha256" in expected_val and "len" in expected_val:
        return "BINARY_HASH_MISMATCH"
    return "DATA_MISMATCH"


async def verify_pg_against_expected(
    target_url: str,
    expected_canonical: dict[str, list[dict[str, Any]]],
    *,
    expected_dimension: int = 512,
) -> dict[str, Any]:
    """Compare PostgreSQL data against expected canonical state without leaking values."""
    actual = await read_pg_canonical_dataset(target_url, expected_dimension=expected_dimension)
    mismatched_tables: list[str] = []
    error_categories: set[str] = set()
    table_counts: dict[str, int] = {}

    for table_name, exp_rows in expected_canonical.items():
        act_rows = actual.get(table_name, [])
        table_counts[table_name] = len(act_rows)
        if len(act_rows) != len(exp_rows):
            mismatched_tables.append(table_name)
            error_categories.add("ROW_COUNT_MISMATCH")
            continue
        table_diff = False
        for exp_row, act_row in zip(exp_rows, act_rows, strict=True):
            for col_name, exp_val in exp_row.items():
                if act_row.get(col_name) != exp_val:
                    table_diff = True
                    error_categories.add(_classify_column_diff(col_name, exp_val))
        if table_diff:
            mismatched_tables.append(table_name)

    return {
        "ok": len(mismatched_tables) == 0,
        "mismatched_tables": mismatched_tables,
        "error_categories": sorted(error_categories),
        "table_counts": table_counts,
    }


async def verify_rag_and_permissions(
    db_url: str,
    *,
    backend: Any,
    queries: list[str],
    authorized_user_id: str,
    unauthorized_user_id: str,
    restricted_doc_id: str,
    disabled_chunk_id: str,
    embedding_dimension: int = 512,
) -> dict[str, Any]:
    """Verify Top-K retrieval, access grants, and disabled-chunk exclusion with fresh cache."""
    from .config import Settings
    from .models import UserAccount
    from .services.cache import MemoryStore, RetrievalCache, reset_store
    from .services.rag import RAGService

    reset_store()
    settings = Settings(
        auth_enabled=True,
        knowledge_access_enabled=True,
        database_url=db_url,
        embedding_backend=backend.name,
        embedding_dimension=embedding_dimension,
        retrieval_corpus_min_chunks=1,
    )
    engine = create_async_engine(db_url, poolclass=pool.NullPool)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            auth_user = await session.get(UserAccount, authorized_user_id)
            unauth_user = await session.get(UserAccount, unauthorized_user_id)
            if auth_user is None or unauth_user is None:
                raise MigrationDrillError(
                    "ACCOUNT_MISSING",
                    "rag_verify",
                    "权限回读所需的合成账号在目标库中缺失。",
                )

            admin_rag = RAGService(
                session,
                backend=backend,
                cache=RetrievalCache(MemoryStore()),
                settings=settings,
                reader=UserAccount(
                    id="probe-admin",
                    username="probe-admin",
                    password_hash="unused",
                    role="admin",
                    active=True,
                ),
            )
            top2_by_query: list[list[str]] = []
            disabled_visible = False
            for question in queries:
                hits = await admin_rag.search(question, top_k=5, min_score=0.0)
                top2_by_query.append([hit.chunk.id for hit in hits[:2]])
                if any(hit.chunk.id == disabled_chunk_id for hit in hits):
                    disabled_visible = True

            auth_rag = RAGService(
                session,
                backend=backend,
                cache=RetrievalCache(MemoryStore()),
                settings=settings,
                reader=auth_user,
            )
            unauth_rag = RAGService(
                session,
                backend=backend,
                cache=RetrievalCache(MemoryStore()),
                settings=settings,
                reader=unauth_user,
            )
            auth_docs: set[str] = set()
            unauth_docs: set[str] = set()
            for question in queries:
                for hit in await auth_rag.search(question, top_k=10, min_score=0.0):
                    auth_docs.add(hit.document.id)
                    if hit.chunk.id == disabled_chunk_id:
                        disabled_visible = True
                for hit in await unauth_rag.search(question, top_k=10, min_score=0.0):
                    unauth_docs.add(hit.document.id)
                    if hit.chunk.id == disabled_chunk_id:
                        disabled_visible = True
    finally:
        await engine.dispose()
        reset_store()

    return {
        "top2_by_query": top2_by_query,
        "authorized_sees_restricted_doc": restricted_doc_id in auth_docs,
        "unauthorized_sees_restricted_doc": restricted_doc_id in unauth_docs,
        "disabled_chunk_visible": disabled_visible,
    }


def derive_representative_chinese_queries(
    dataset: ValidatedSourceDataset,
    *,
    max_queries: int = 3,
) -> list[str]:
    """Deterministically pick short representative queries from enabled chunks (no mutation)."""
    import re

    queries: list[str] = []
    seen: set[str] = set()
    chunks = sorted(
        dataset.tables_rows.get("document_chunks", []),
        key=lambda row: (str(row.get("document_id") or ""), int(row.get("position") or 0)),
    )
    for row in chunks:
        meta = row.get("metadata") or {}
        if meta.get("enabled") is False:
            continue
        raw_text = str(row.get("content") or "").strip()
        if not raw_text:
            continue
        first_line = raw_text.splitlines()[0].strip()
        cjk_phrases = re.findall(r"[\u4e00-\u9fff]{4,16}", first_line)
        candidate = cjk_phrases[0] if cjk_phrases else first_line[:16].strip()
        if len(candidate) < 2 or candidate in seen:
            continue
        seen.add(candidate)
        queries.append(candidate)
        if len(queries) >= max_queries:
            break
    return queries


async def collect_rag_and_permissions_parity_snapshot(
    db_url: str,
    *,
    backend: Any,
    queries: list[str],
    account_ids: list[str],
    effective_settings: Any,
    top_k: int = 5,
    embedding_dimension: int = 512,
) -> dict[str, Any]:
    """Evaluate retrieval Top-K & visibility using real effective settings (zero forced flags)."""
    from .models import DocumentAccessGrant, DocumentChunk, UserAccount
    from .services.cache import MemoryStore, RetrievalCache, reset_store
    from .services.rag import RAGService

    reset_store()
    # Keep effective auth / knowledge_access / thresholds verbatim; only bind target DB & vector.
    rag_settings = effective_settings.model_copy(
        update={
            "database_url": db_url,
            "embedding_backend": backend.name,
            "embedding_dimension": embedding_dimension,
        }
    )
    engine = create_async_engine(db_url, poolclass=pool.NullPool)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            grant_count = int(
                (
                    await session.execute(
                        sa.select(sa.func.count()).select_from(DocumentAccessGrant)
                    )
                ).scalar_one()
            )
            all_chunks = (
                await session.execute(sa.select(DocumentChunk.id, DocumentChunk.chunk_metadata))
            ).all()
            disabled_ids = {
                str(cid)
                for cid, meta in all_chunks
                if isinstance(meta, dict) and meta.get("enabled") is False
            }

            per_account: dict[str, dict[str, Any]] = {}
            disabled_visible_ids: set[str] = set()
            for uid in account_ids:
                user = await session.get(UserAccount, uid)
                if user is None:
                    raise MigrationDrillError(
                        "ACCOUNT_MISSING",
                        "rag_verify",
                        "检索与权限对账所需账号在数据库中缺失。",
                    )
                rag = RAGService(
                    session,
                    backend=backend,
                    cache=RetrievalCache(MemoryStore()),
                    settings=rag_settings,
                    reader=user,
                )
                topk_by_query: list[list[list[str]]] = []
                visible_docs: set[str] = set()
                for question in queries:
                    hits = await rag.search(question, top_k=top_k, min_score=0.0)
                    topk_by_query.append([[hit.chunk.id, hit.document.id] for hit in hits])
                    for hit in hits:
                        visible_docs.add(hit.document.id)
                        if hit.chunk.id in disabled_ids:
                            disabled_visible_ids.add(hit.chunk.id)
                per_account[uid] = {
                    "role": user.role,
                    "topk_by_query": topk_by_query,
                    "visible_doc_ids": sorted(visible_docs),
                }
    finally:
        await engine.dispose()
        reset_store()

    return {
        "explicit_grant_count": grant_count,
        "disabled_chunk_count": len(disabled_ids),
        "disabled_visible_ids": sorted(disabled_visible_ids),
        "per_account": per_account,
    }


async def verify_rag_and_permissions_parity(
    source_url: str,
    target_url: str,
    *,
    backend: Any,
    queries: list[str],
    account_ids: list[str],
    effective_settings: Any,
    top_k: int = 5,
    embedding_dimension: int = 512,
    require_non_empty: bool = True,
) -> dict[str, Any]:
    """Compare source snapshot vs target PG using effective settings, real accounts & queries."""
    if not queries:
        raise MigrationDrillError(
            "RAG_QUERIES_EMPTY",
            "rag_verify",
            "缺少代表性检索查询，拒绝跳过检索一致性校验。",
        )
    if not account_ids:
        raise MigrationDrillError(
            "ACCOUNT_MISSING",
            "rag_verify",
            "缺少用于一致性核验的已有账号。",
        )
    source_snap = await collect_rag_and_permissions_parity_snapshot(
        source_url,
        backend=backend,
        queries=queries,
        account_ids=account_ids,
        effective_settings=effective_settings,
        top_k=top_k,
        embedding_dimension=embedding_dimension,
    )
    target_snap = await collect_rag_and_permissions_parity_snapshot(
        target_url,
        backend=backend,
        queries=queries,
        account_ids=account_ids,
        effective_settings=effective_settings,
        top_k=top_k,
        embedding_dimension=embedding_dimension,
    )
    non_empty_ok = True
    if require_non_empty:
        # At least one account (typically admin) must obtain non-empty Top-K hits for every query.
        for q_idx in range(len(queries)):
            has_hit = any(
                bool(acct_data["topk_by_query"][q_idx])
                for acct_data in target_snap["per_account"].values()
            )
            if not has_hit:
                non_empty_ok = False
                break
    parity_ok = (
        source_snap["explicit_grant_count"] == target_snap["explicit_grant_count"]
        and source_snap["disabled_chunk_count"] == target_snap["disabled_chunk_count"]
        and source_snap["per_account"] == target_snap["per_account"]
        and not target_snap["disabled_visible_ids"]
        and not source_snap["disabled_visible_ids"]
        and non_empty_ok
    )
    return {
        "ok": parity_ok,
        "non_empty_ok": non_empty_ok,
        "queries": list(queries),
        "source": source_snap,
        "target": target_snap,
    }


def _query_actual_pg_table_counts(
    session: PgDrillSession,
    db_name: str,
) -> dict[str, int]:
    base = _ensure_orm_models_loaded()
    counts: dict[str, int] = {}
    for table in base.metadata.sorted_tables:
        exists_flag = session._scalar_sql(
            db_name,
            f"SELECT COALESCE(to_regclass('public.{table.name}')::text, '');",
        )
        if not exists_flag:
            raise MigrationDrillError(
                "RESTORED_SCHEMA_INVALID",
                "restore_verify",
                f"目标库缺少业务表 {table.name}。",
            )
        counts[table.name] = int(
            session._scalar_sql(db_name, f"SELECT COUNT(*) FROM {_quote_ident(table.name)};")
        )
    return counts


def create_backup_batch(
    session: PgDrillSession,
    db_name: str,
    kb_dir: Path,
    kb_expected_manifest: dict[str, dict[str, Any]],
    batch_dir: Path,
    *,
    batch_id: str,
    expected_dimension: int = 512,
    expected_signature: str = "synthetic-onnx-512",
) -> dict[str, Any]:
    """Create an isolated, atomic coupled backup batch without reusing existing directories."""
    if db_name not in session.created_databases:
        raise MigrationDrillError(
            "BACKUP_SOURCE_UNMANAGED",
            "backup",
            "拒绝备份非本轮演练容器登记的数据库。",
        )
    if batch_dir.exists():
        raise MigrationDrillError(
            "BACKUP_BATCH_DIR_EXISTS",
            "backup",
            "备份批次目标目录已存在，拒绝覆盖或混入已有批次。",
        )

    batch_dir.parent.mkdir(parents=True, exist_ok=True)
    stage_dir = batch_dir.parent / f".batch_stage_{secrets.token_hex(6)}"
    stage_dir.mkdir(parents=True, exist_ok=False)
    try:
        dump_path = stage_dir / "database.dump"
        kb_zip_path = stage_dir / "kb_files.zip"
        manifest_path = stage_dir / "batch_manifest.json"

        proc = session.exec_pg_tool(
            ["pg_dump", "-Fc", "-U", session.user, "-d", db_name],
            text_mode=False,
        )
        if proc.returncode != 0 or not proc.stdout.startswith(b"PGDMP"):
            raise MigrationDrillError(
                "PG_DUMP_FAILED",
                "backup",
                "生成 PostgreSQL 原生自定义归档失败。",
            )
        dump_path.write_bytes(proc.stdout)
        kb_zip_sha256 = archive_kb_directory(kb_dir, kb_zip_path, kb_expected_manifest)

        alembic_rev = session._scalar_sql(
            db_name,
            "SELECT COALESCE((SELECT version_num FROM alembic_version LIMIT 1), '');",
        )
        table_counts = _query_actual_pg_table_counts(session, db_name)
        manifest = {
            "batch_id": batch_id,
            "alembic_revision": alembic_rev,
            "embedding_backend": "onnx",
            "embedding_dimension": expected_dimension,
            "embedding_signature": expected_signature,
            "pg_dump_bytes": dump_path.stat().st_size,
            "pg_dump_sha256": _sha256_file(dump_path),
            "kb_zip_bytes": kb_zip_path.stat().st_size,
            "kb_zip_sha256": kb_zip_sha256,
            "kb_file_count": len(kb_expected_manifest),
            "kb_files": kb_expected_manifest,
            "db_table_counts": table_counts,
        }
        manifest_bytes = json.dumps(
            manifest, ensure_ascii=False, indent=2, sort_keys=True
        ).encode("utf-8")
        manifest_path.write_bytes(manifest_bytes)
        manifest_sha256 = _sha256_bytes(manifest_bytes)
        stage_dir.rename(batch_dir)
    except Exception:
        if stage_dir.exists():
            shutil.rmtree(stage_dir, ignore_errors=True)
        raise

    return {**manifest, "manifest_sha256": manifest_sha256}


def verify_backup_batch_integrity(
    batch_dir: Path,
    *,
    expected_batch_id: str,
    expected_manifest_sha256: str,
    expected_revision: str | None = None,
    expected_backend: str = "onnx",
    expected_dimension: int = 512,
    expected_signature: str = "synthetic-onnx-512",
) -> dict[str, Any]:
    """Verify manifest hash, batch metadata, and archive bytes before any restore write."""
    from .migrations_support import get_head_revision

    manifest_path = batch_dir / "batch_manifest.json"
    dump_path = batch_dir / "database.dump"
    kb_zip_path = batch_dir / "kb_files.zip"
    if not manifest_path.is_file() or not dump_path.is_file() or not kb_zip_path.is_file():
        raise MigrationDrillError(
            "BATCH_FILES_MISSING",
            "batch_verify",
            "备份批次缺少清单、数据库归档或知识库归档。",
        )

    raw_manifest_bytes = manifest_path.read_bytes()
    if _sha256_bytes(raw_manifest_bytes) != expected_manifest_sha256:
        raise MigrationDrillError(
            "BATCH_MANIFEST_HASH_MISMATCH",
            "batch_verify",
            "备份批次清单 SHA-256 与调用方持有摘要不一致，写前拒绝恢复。",
        )

    try:
        manifest = json.loads(raw_manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MigrationDrillError(
            "BATCH_METADATA_MISMATCH",
            "batch_verify",
            "备份批次清单 JSON 损坏。",
        ) from exc

    if manifest.get("batch_id") != expected_batch_id:
        raise MigrationDrillError(
            "BATCH_ID_MISMATCH",
            "batch_verify",
            "备份批次编号与预期不匹配，写前拒绝恢复。",
        )

    exp_rev = expected_revision or get_head_revision()
    if (
        manifest.get("alembic_revision") != exp_rev
        or manifest.get("embedding_backend") != expected_backend
        or manifest.get("embedding_dimension") != expected_dimension
        or manifest.get("embedding_signature") != expected_signature
    ):
        raise MigrationDrillError(
            "BATCH_METADATA_MISMATCH",
            "batch_verify",
            "备份批次版本、向量后端、维度或签名不匹配，写前拒绝。",
        )

    base = _ensure_orm_models_loaded()
    expected_table_names = {t.name for t in base.metadata.sorted_tables}
    db_counts = manifest.get("db_table_counts")
    if (
        not isinstance(db_counts, dict)
        or set(db_counts.keys()) != expected_table_names
        or any(isinstance(v, bool) or not isinstance(v, int) or v < 0 for v in db_counts.values())
    ):
        raise MigrationDrillError(
            "BATCH_METADATA_MISMATCH",
            "batch_verify",
            "备份批次业务表行数清单结构无效，写前拒绝。",
        )

    kb_files = manifest.get("kb_files")
    if not isinstance(kb_files, dict) or manifest.get("kb_file_count") != len(kb_files):
        raise MigrationDrillError(
            "BATCH_METADATA_MISMATCH",
            "batch_verify",
            "备份批次知识库文件清单计数不匹配，写前拒绝。",
        )

    dump_bytes = dump_path.read_bytes()
    if (
        len(dump_bytes) != manifest.get("pg_dump_bytes")
        or not dump_bytes.startswith(b"PGDMP")
        or _sha256_bytes(dump_bytes) != manifest.get("pg_dump_sha256")
    ):
        raise MigrationDrillError(
            "ARCHIVE_HASH_MISMATCH",
            "batch_verify",
            "数据库归档长度、格式或 SHA-256 校验失败，写前拒绝恢复。",
        )

    kb_zip_bytes = kb_zip_path.read_bytes()
    if (
        len(kb_zip_bytes) != manifest.get("kb_zip_bytes")
        or _sha256_bytes(kb_zip_bytes) != manifest.get("kb_zip_sha256")
    ):
        raise MigrationDrillError(
            "KB_ARCHIVE_HASH_MISMATCH",
            "batch_verify",
            "知识库归档长度或 SHA-256 校验失败，写前拒绝恢复。",
        )
    _inspect_kb_zip_bytes(kb_zip_bytes, dict(kb_files))

    return {
        **manifest,
        "manifest_sha256": expected_manifest_sha256,
        "_dump_bytes": dump_bytes,
        "_kb_zip_bytes": kb_zip_bytes,
    }


class RestoreStage(StrEnum):
    """Explicit lifecycle stages and resource ownership for backup batch restoration."""

    PRECHECK = "precheck"
    STAGING = "staging"
    DB_RESTORING = "db_restoring"
    PRE_PUBLISH_VERIFY = "pre_publish_verify"
    PUBLISHED = "published"


def _cleanup_staging_dir(staging_dir: Path) -> bool:
    if not staging_dir.exists():
        return True
    shutil.rmtree(staging_dir, ignore_errors=True)
    return not staging_dir.exists()


def _verify_db_matches_baseline(
    session: PgDrillSession,
    target_db: str,
) -> tuple[bool, int | None]:
    try:
        current_objects = session._collect_database_user_objects(target_db)
        public_count = int(
            session._scalar_sql(
                target_db,
                "SELECT COUNT(*) FROM pg_tables WHERE schemaname = 'public';",
            )
        )
    except Exception:
        return False, None
    return (current_objects == session._template0_baseline and public_count == 0), public_count


def _quarantine_and_cleanup_failed_restore(
    session: PgDrillSession,
    target_db: str,
    staging_dir: Path,
    late_exc: BaseException,
    *,
    restore_empty_target: Path | None = None,
    fallback_code: str = "RESTORE_PUBLISH_FAILED",
    fallback_message: str = "恢复晚期校验或目录发布失败，已隔离并清理废弃目标。",
) -> MigrationDrillError:
    _QUARANTINED_RESTORE_TARGETS.setdefault(session.run_id, set()).add(target_db)
    cleanup_errors: list[str] = []

    if restore_empty_target is not None and not restore_empty_target.exists():
        try:
            restore_empty_target.mkdir(exist_ok=True)
        except OSError:
            cleanup_errors.append("EMPTY_TARGET_RESTORE_FAILED")

    if not _cleanup_staging_dir(staging_dir):
        cleanup_errors.append("KB_STAGING_RESIDUAL")

    try:
        session.drop_database_if_managed(target_db)
        session.managed_restore_targets.discard(target_db)
    except Exception:
        cleanup_errors.append("DROP_QUARANTINED_DB_FAILED")

    primary_exc = (
        late_exc
        if isinstance(late_exc, MigrationDrillError)
        else MigrationDrillError(
            fallback_code,
            "restore",
            fallback_message,
        )
    )
    if cleanup_errors:
        return MigrationDrillError(
            "RESTORE_CLEANUP_UNVERIFIED",
            "restore_cleanup",
            f"恢复失败且清理未核实（{','.join(cleanup_errors)}），已隔离目标禁止复用。",
            original_error=primary_exc,
        )
    return primary_exc


async def restore_backup_batch(
    session: PgDrillSession,
    batch_dir: Path,
    target_db: str,
    target_kb_dir: Path,
    *,
    expected_batch_id: str,
    expected_manifest_sha256: str,
    expected_revision: str | None = None,
    expected_backend: str = "onnx",
    expected_dimension: int = 512,
    expected_signature: str = "synthetic-onnx-512",
    expected_content_digest: str | None = None,
    expected_table_counts: dict[str, int] | None = None,
    on_before_publish: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Restore with unified stage ownership, full baseline checks, and atomic rename completion."""
    stage = RestoreStage.PRECHECK
    if target_db in _QUARANTINED_RESTORE_TARGETS.get(session.run_id, set()):
        raise MigrationDrillError(
            "RESTORE_TARGET_QUARANTINED",
            "restore",
            "该目标库曾因恢复失败被隔离，禁止复用，请新建 template0 空库后重试。",
        )
    if target_db not in session.managed_restore_targets:
        raise MigrationDrillError(
            "RESTORE_TARGET_UNMANAGED",
            "restore",
            "拒绝恢复到非本轮演练管理的数据库。",
        )

    current_objects = session._collect_database_user_objects(target_db)
    if current_objects != session._template0_baseline:
        raise MigrationDrillError(
            "RESTORE_TARGET_NOT_EMPTY",
            "restore",
            "恢复目标库非空（存在已有表或对象），写前拒绝恢复。",
        )

    verified = verify_backup_batch_integrity(
        batch_dir,
        expected_batch_id=expected_batch_id,
        expected_manifest_sha256=expected_manifest_sha256,
        expected_revision=expected_revision,
        expected_backend=expected_backend,
        expected_dimension=expected_dimension,
        expected_signature=expected_signature,
    )
    dump_bytes: bytes = verified["_dump_bytes"]
    kb_zip_bytes: bytes = verified["_kb_zip_bytes"]
    kb_expected_manifest = dict(verified["kb_files"])

    # 1. STAGING：先校验目标目录可用性，并在私有暂存目录完成解压与全量校验（未触碰 PG）
    _validate_clean_kb_target(target_kb_dir)
    stage = RestoreStage.STAGING
    target_kb_dir.parent.mkdir(parents=True, exist_ok=True)
    staging_dir = target_kb_dir.parent / f".kb_restore_stage_{secrets.token_hex(6)}"
    try:
        restored_kb = _extract_verified_kb_zip_bytes(
            kb_zip_bytes, kb_expected_manifest, staging_dir
        )
    except Exception as stage_exc:
        primary = (
            stage_exc
            if isinstance(stage_exc, MigrationDrillError)
            else MigrationDrillError("KB_STAGING_FAILED", "kb_restore", "知识库暂存解压失败。")
        )
        if not _cleanup_staging_dir(staging_dir):
            raise MigrationDrillError(
                "RESTORE_CLEANUP_UNVERIFIED",
                "restore_cleanup",
                "知识库暂存失败且暂存目录清理未核实。",
                original_error=primary,
            ) from None
        raise primary from None

    # 2. DB_RESTORING：单事务恢复数据库；抛异常或非零退出时必须核对完整 template0 基线
    stage = RestoreStage.DB_RESTORING
    try:
        rst = session.exec_pg_tool(
            [
                "pg_restore",
                "--single-transaction",
                "--exit-on-error",
                "--no-owner",
                "--no-privileges",
                "-U",
                session.user,
                "-d",
                target_db,
            ],
            stdin_bytes=dump_bytes,
            text_mode=False,
        )
    except Exception:
        baseline_ok, _public_count = _verify_db_matches_baseline(session, target_db)
        if baseline_ok:
            tool_err = MigrationDrillError(
                "PG_RESTORE_TOOL_ERROR",
                "restore",
                "pg_restore 执行异常或响应丢失，已确认目标库回到 template0 基线，可重试。",
            )
            if not _cleanup_staging_dir(staging_dir):
                raise MigrationDrillError(
                    "RESTORE_CLEANUP_UNVERIFIED",
                    "restore_cleanup",
                    "pg_restore 执行异常且暂存目录清理未核实。",
                    original_error=tool_err,
                ) from None
            raise tool_err from None
        tool_err = MigrationDrillError(
            "PG_RESTORE_TOOL_ERROR",
            "restore",
            "pg_restore 执行异常或响应丢失，目标库非空或状态未知，已隔离禁止复用。",
        )
        raise _quarantine_and_cleanup_failed_restore(
            session, target_db, staging_dir, tool_err
        ) from None

    if rst.returncode != 0:
        raw_err = rst.stderr.decode("utf-8", errors="replace") if rst.stderr else ""
        _ = redact_text(raw_err, session.password)
        baseline_ok, public_count = _verify_db_matches_baseline(session, target_db)
        if baseline_ok:
            fail_err = MigrationDrillError(
                "PG_RESTORE_FAILED",
                "restore",
                f"pg_restore 单事务恢复失败，已确认回滚至基线（public_tables={public_count}）。",
            )
            if not _cleanup_staging_dir(staging_dir):
                raise MigrationDrillError(
                    "RESTORE_CLEANUP_UNVERIFIED",
                    "restore_cleanup",
                    "pg_restore 失败且暂存目录清理未核实。",
                    original_error=fail_err,
                ) from None
            raise fail_err from None
        fail_err = MigrationDrillError(
            "PG_RESTORE_FAILED",
            "restore",
            "pg_restore 失败且目标库未确认回到 template0 基线，已隔离禁止复用。",
        )
        raise _quarantine_and_cleanup_failed_restore(
            session, target_db, staging_dir, fail_err
        ) from None

    # 3. PRE_PUBLISH_VERIFY -> PUBLISHED：所有可失败验证移至原子改名前，改名成功即完成点
    stage = RestoreStage.PRE_PUBLISH_VERIFY
    removed_empty_target = False
    try:
        target_url = session.db_url(target_db)
        schema_res = inspect_schema_isolated(
            target_url,
            embedding_backend=expected_backend,
            embedding_dimension=expected_dimension,
            cwd=session.drill_dir,
        )
        if not schema_res["ok"] or schema_res["current_revision"] != verified["alembic_revision"]:
            raise MigrationDrillError(
                "RESTORED_SCHEMA_INVALID",
                "restore_verify",
                "恢复库结构或 Alembic 版本校验未通过。",
            )

        dim_fmt = session._scalar_sql(
            target_db,
            "SELECT format_type(a.atttypid, a.atttypmod) "
            "FROM pg_attribute a "
            "JOIN pg_class c ON a.attrelid = c.oid "
            "JOIN pg_namespace n ON c.relnamespace = n.oid "
            "WHERE n.nspname = 'public' AND c.relname = 'document_chunks' "
            "AND a.attname = 'embedding';",
        )
        if dim_fmt != f"vector({expected_dimension})":
            raise MigrationDrillError(
                "RESTORED_VECTOR_DIMENSION_MISMATCH",
                "restore_verify",
                f"恢复库向量维度不匹配（期望 vector({expected_dimension})）。",
            )

        actual_table_counts = _query_actual_pg_table_counts(session, target_db)
        if actual_table_counts != verified["db_table_counts"]:
            raise MigrationDrillError(
                "RESTORED_ROW_COUNT_MISMATCH",
                "restore_verify",
                "恢复库逐表实际行数与备份批次清单不一致。",
            )

        if on_before_publish is not None:
            on_before_publish()

        restored_canonical = await read_pg_canonical_dataset(
            target_url, expected_dimension=expected_dimension
        )
        restored_table_counts = {tbl: len(rows) for tbl, rows in restored_canonical.items()}
        restored_content_digest = compute_canonical_content_digest(restored_canonical)
        if restored_table_counts != verified["db_table_counts"]:
            raise MigrationDrillError(
                "RESTORED_ROW_COUNT_MISMATCH",
                "restore_verify",
                "恢复库发布前逐表实际行数与备份批次清单不一致。",
            )
        if expected_table_counts is not None and restored_table_counts != expected_table_counts:
            raise MigrationDrillError(
                "RESTORED_ROW_COUNT_MISMATCH",
                "restore_verify",
                "恢复库逐表实际行数与切换基线不一致。",
            )
        if (
            expected_content_digest is not None
            and restored_content_digest != expected_content_digest
        ):
            raise MigrationDrillError(
                "RESTORED_CONTENT_DIGEST_MISMATCH",
                "restore_verify",
                "恢复库 18 表规范化内容摘要与切换基线不一致。",
            )

        if scan_kb_directory(staging_dir) != kb_expected_manifest:
            raise MigrationDrillError(
                "KB_RESTORE_MISMATCH",
                "restore_verify",
                "发布前暂存知识库目录逐文件核对未通过，已拒绝发布。",
            )

        _validate_clean_kb_target(target_kb_dir)
        if target_kb_dir.exists():
            try:
                target_kb_dir.rmdir()
                removed_empty_target = True
            except OSError:
                raise MigrationDrillError(
                    "KB_PUBLISH_FAILED",
                    "restore_publish",
                    "清理原空目标目录失败，未发布知识库。",
                ) from None

        try:
            staging_dir.rename(target_kb_dir)
        except OSError:
            raise MigrationDrillError(
                "KB_PUBLISH_FAILED",
                "restore_publish",
                "知识库目录原子发布失败，已隔离并清理废弃目标。",
            ) from None
        stage = RestoreStage.PUBLISHED
    except Exception as late_exc:
        if stage == RestoreStage.PUBLISHED:
            raise
        raise _quarantine_and_cleanup_failed_restore(
            session,
            target_db,
            staging_dir,
            late_exc,
            restore_empty_target=target_kb_dir if removed_empty_target else None,
        ) from None

    return {
        "ok": True,
        "stage": stage.value,
        "batch_id": verified["batch_id"],
        "manifest_sha256": expected_manifest_sha256,
        "target_db": target_db,
        "alembic_revision": schema_res["current_revision"],
        "table_count": len(restored_table_counts),
        "kb_file_count": len(restored_kb),
        "restored_kb_manifest_sha256": compute_kb_manifest_sha256(restored_kb),
        "restored_content_digest": restored_content_digest,
        "db_table_counts": restored_table_counts,
    }

"""Persistent desktop switch coordinator, v2 switch record, unified state gate & recovery.

Design invariants:
1. One immutable schema-version-2 switch record binds op, stable target identity,
   source SQLite+WAL+snapshot digests, 18-table baseline, managed KB copy, backup batch,
   independent empty-DB restore proof, and readback verification flags under one digest.
2. runtime-pointer.json holds the full v2 record; pg-operation-state.json holds a strict
   reference matching its digest and key fields. Publish, crash recovery, and desktop
   startup all share ONE side-effect-free decision function: inspect_desktop_switch_state.
3. Switch holds .desktop/instance.lock for the entire duration (lock order: instance.lock
   -> desktop-switch.lock), uses a frozen private KB copy, and re-verifies source SQLite,
   WAL, original KB, frozen KB, backup manifest, and restored KB after all callbacks.
4. Normal desktop startup never scans the full live database and never treats normal new
   business writes as corruption. Persistent volumes are never auto-deleted on failure.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from .desktop_postgres import MANIFEST_FILENAME, DesktopPostgresError, DesktopPostgresManager
from .services.file_lock import file_lock

POINTER_FILENAME = "runtime-pointer.json"
OPERATION_STATE_FILENAME = "pg-operation-state.json"
SWITCH_LOCK_FILENAME = "desktop-switch.lock"
INSTANCE_LOCK_FILENAME = "instance.lock"
SWITCH_WORK_OWNER_TAG = "smartpv-desktop-switch"
MANAGED_KB_PARENT_DIR = "kb_managed"
MANAGED_KB_OWNER_TAG = "smartpv-managed-kb"
SWITCH_RECORD_SCHEMA_VERSION = 2
ROLLBACK_MODE = "legacy_sqlite_rollback"
QUARANTINED_INSTANCES_DIR = "quarantined-instances"

REQUIRED_IDENTITY_KEYS = (
    "instance_id",
    "volume_name",
    "database_name",
    "embedding_backend",
    "embedding_dimension",
)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_OPERATION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,63}$")
_MANAGED_KB_RELPATH_RE = re.compile(r"^kb_managed/kb-[0-9a-zA-Z_-]+$")
_ROOT = Path(__file__).resolve().parents[2]
_PROBE_WINDOW_LEEWAY_SECONDS = 10


@dataclass(frozen=True)
class ProbeLoginReceipt:
    """In-memory receipt binding one probe HTTP login to its session hash and audit window."""

    username: str
    user_id: str
    token_hash: str
    started_at: datetime
    finished_at: datetime


@dataclass(frozen=True)
class ProbeReadbackResult:
    """Result from desktop_server.py readback carrying exact expected login side effects."""

    ok: bool
    login_receipts: tuple[ProbeLoginReceipt, ...] = ()


class OperationState(StrEnum):
    IN_PROGRESS = "in_progress"
    COMMITTED_UNCONFIRMED = "committed_unconfirmed"
    QUARANTINED = "quarantined"
    COMPLETED = "completed"


@dataclass(frozen=True)
class DesktopSwitchDecision:
    """Single side-effect-free decision shared by publish, recovery, and desktop startup."""

    # start_legacy | start_b21_managed | start_postgres | start_rolled_back_legacy
    # | recoverable_* | stop
    action: str
    mode: str | None = None
    error_code: str | None = None
    user_message: str | None = None
    pointer: dict[str, Any] | None = None
    pending_ref: dict[str, Any] | None = None
    completed_ref: dict[str, Any] | None = None
    pending_backup_registration: dict[str, Any] | None = None
    pending_rollback_ref: dict[str, Any] | None = None


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _is_sha256_hex(val: Any) -> bool:
    return type(val) is str and bool(_SHA256_RE.fullmatch(val))


def _is_optional_sha256_hex(val: Any) -> bool:
    return val is None or _is_sha256_hex(val)


def _is_strict_int(val: Any) -> bool:
    return type(val) is int


def _is_nonempty_str(val: Any) -> bool:
    return type(val) is str and bool(val.strip())


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(65536):
            digest.update(chunk)
    return digest.hexdigest()


def _source_sqlite_fingerprint(src_path: Path) -> tuple[str, str | None]:
    """Compute SHA-256 fingerprint of main SQLite file and non-empty companion -wal file."""
    main_sha = _sha256_file(src_path)
    wal_path = Path(f"{src_path}-wal")
    wal_sha = (
        _sha256_file(wal_path) if wal_path.is_file() and wal_path.stat().st_size > 0 else None
    )
    return main_sha, wal_sha


def canonical_json_bytes(payload: Any) -> bytes:
    """Deterministic UTF-8 JSON encoding rejecting NaN/Infinity for record digests."""
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def compute_switch_record_digest(record: dict[str, Any]) -> str:
    """Compute SHA-256 over the canonical switch record excluding its own digest field."""
    filtered = {k: v for k, v in record.items() if k != "record_digest"}
    return hashlib.sha256(canonical_json_bytes(filtered)).hexdigest()


def _expected_table_names() -> set[str]:
    from . import models  # noqa: F401
    from .db import Base

    return set(Base.metadata.tables.keys())


def _normalize_identity(target_identity: dict[str, Any]) -> dict[str, Any]:
    backend = str(target_identity.get("embedding_backend") or "")
    dim = int(target_identity.get("embedding_dimension") or 0)
    sig = str(target_identity.get("embedding_signature") or "").strip()
    if not sig and backend and dim > 0:
        sig = f"{backend}:{dim}"
    return {
        "instance_id": str(target_identity.get("instance_id") or ""),
        "volume_name": str(target_identity.get("volume_name") or ""),
        "database_name": str(target_identity.get("database_name") or ""),
        "embedding_backend": backend,
        "embedding_dimension": dim,
        "embedding_signature": sig,
    }


def _identities_equal(left: dict[str, Any], right: dict[str, Any]) -> bool:
    try:
        return _normalize_identity(left) == _normalize_identity(right)
    except (TypeError, ValueError):
        return False


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(json.dumps(payload, ensure_ascii=False, indent=2))
            handle.flush()
            os.fsync(handle.fileno())
        tmp_path.replace(path)
    except OSError as exc:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise DesktopPostgresError(
            "DESKTOP_STATE_WRITE_FAILED",
            "持久化桌面切换状态写入失败，已保护现有记录不被覆盖。",
        ) from exc


def target_identity_key(target_identity: dict[str, Any]) -> str:
    """Stable identity key independent of ephemeral loopback ports."""
    return "|".join(
        [
            str(target_identity.get("instance_id") or ""),
            str(target_identity.get("volume_name") or ""),
            str(target_identity.get("database_name") or ""),
        ]
    )


def _validate_target_identity(target_identity: dict[str, Any]) -> None:
    if type(target_identity) is not dict:
        raise DesktopPostgresError(
            "DESKTOP_TARGET_IDENTITY_INVALID",
            "目标数据库稳定身份字段格式无效。",
        )
    for k in ("instance_id", "volume_name", "database_name", "embedding_backend"):
        if not _is_nonempty_str(target_identity.get(k)):
            raise DesktopPostgresError(
                "DESKTOP_TARGET_IDENTITY_INVALID",
                f"目标数据库稳定身份字段无效或类型非法（{k}）。",
            )
    dim = target_identity.get("embedding_dimension")
    if type(dim) is not int or dim <= 0:
        raise DesktopPostgresError(
            "DESKTOP_TARGET_IDENTITY_INVALID",
            "目标数据库向量维度字段无效。",
        )
    if "embedding_signature" in target_identity:
        sig = target_identity.get("embedding_signature")
        expected_sig = f"{target_identity['embedding_backend']}:{dim}"
        if not _is_nonempty_str(sig) or sig != expected_sig:
            raise DesktopPostgresError(
                "DESKTOP_TARGET_IDENTITY_INVALID",
                "目标数据库向量签名与后端/维度不一致或类型非法。",
            )


def _desktop_dir(data_root: Path) -> Path:
    return Path(data_root).resolve() / ".desktop"


def _state_path(data_root: Path) -> Path:
    return _desktop_dir(data_root) / OPERATION_STATE_FILENAME


def _pointer_path(data_root: Path) -> Path:
    return _desktop_dir(data_root) / POINTER_FILENAME


def _lock_path(data_root: Path) -> Path:
    path = _desktop_dir(data_root) / SWITCH_LOCK_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _instance_lock_path(data_root: Path) -> Path:
    path = _desktop_dir(data_root) / INSTANCE_LOCK_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


@contextmanager
def acquire_desktop_instance_lock(data_root: Path):
    """Hold the shared desktop instance.lock across the entire switch lifecycle."""
    lock_ctx = file_lock(_instance_lock_path(data_root))
    try:
        lock_ctx.__enter__()
    except OSError as exc:
        raise DesktopPostgresError(
            "SWITCH_BLOCKED_SOURCE_ACTIVE",
            "桌面客户端实例仍在运行（持有 instance.lock），请先关闭客户端后再切换。",
        ) from exc
    try:
        yield
    finally:
        lock_ctx.__exit__(None, None, None)


@contextmanager
def _acquire_switch_lock(data_root: Path):
    lock_ctx = file_lock(_lock_path(data_root))
    try:
        lock_ctx.__enter__()
    except OSError as exc:
        raise DesktopPostgresError(
            "DESKTOP_SWITCH_BUSY",
            "另一桌面数据库切换或恢复操作正在进行中，请等待完成后再试。",
        ) from exc
    try:
        yield
    finally:
        lock_ctx.__exit__(None, None, None)


def _is_link_or_junction(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junction = getattr(os.path, "isjunction", None)
    if is_junction is not None:
        try:
            return bool(is_junction(path))
        except OSError:
            return False
    return False


def _path_has_link_or_junction(path: Path, *, stop_at: Path | None = None) -> bool:
    cur = path
    stop_res = stop_at.resolve() if stop_at is not None else None
    seen: set[Path] = set()
    while cur not in seen:
        seen.add(cur)
        if _is_link_or_junction(cur):
            return True
        if stop_res is not None:
            try:
                if cur.resolve() == stop_res:
                    break
            except OSError:
                break
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return False


def _is_valid_managed_kb_relpath(rel: Any) -> bool:
    if type(rel) is not str or not rel.strip():
        return False
    if rel != rel.strip() or "\\" in rel or ":" in rel or rel.startswith("/"):
        return False
    if ".." in rel.split("/") or "." in rel.split("/"):
        return False
    return bool(_MANAGED_KB_RELPATH_RE.fullmatch(rel))


def _is_safe_relpath(rel: Any) -> bool:
    if not isinstance(rel, str) or not rel.strip():
        return False
    p = Path(rel)
    if p.is_absolute() or ":" in rel or rel.startswith(("/", "\\")):
        return False
    return ".." not in p.parts and "." not in p.parts


def _validate_table_counts_strict(counts: Any) -> bool:
    expected_tables = _expected_table_names()
    return (
        type(counts) is dict
        and set(counts.keys()) == expected_tables
        and all(_is_strict_int(v) and v >= 0 for v in counts.values())
    )


def _validate_baseline_structure(baseline: Any) -> tuple[bool, str]:
    if type(baseline) is not dict:
        return False, "ROLLBACK_EVIDENCE_INCOMPLETE"
    if not _validate_table_counts_strict(baseline.get("table_counts")):
        return False, "ROLLBACK_EVIDENCE_INCOMPLETE"
    if not _is_sha256_hex(baseline.get("content_digest")):
        return False, "ROLLBACK_EVIDENCE_INCOMPLETE"
    if not _is_sha256_hex(baseline.get("kb_manifest_sha256")):
        return False, "ROLLBACK_EVIDENCE_INCOMPLETE"
    return True, "OK"


def _validate_verification_evidence(
    evidence: Any,
    *,
    operation_id: str,
    target_identity: dict[str, Any],
    source_sqlite_sha256: str,
) -> None:
    if not isinstance(evidence, dict):
        raise DesktopPostgresError(
            "DESKTOP_SWITCH_EVIDENCE_INVALID",
            "缺少绑定本次切换操作的完整验证证据，拒绝发布运行指针。",
        )
    if evidence.get("operation_id") != operation_id:
        raise DesktopPostgresError(
            "DESKTOP_SWITCH_EVIDENCE_INVALID",
            "验证证据与当前切换操作标识不匹配，拒绝发布运行指针。",
        )
    if evidence.get("target_key") != target_identity_key(target_identity):
        raise DesktopPostgresError(
            "DESKTOP_SWITCH_EVIDENCE_INVALID",
            "验证证据与目标数据库身份不匹配，拒绝发布运行指针。",
        )
    if evidence.get("source_sqlite_sha256") != source_sqlite_sha256:
        raise DesktopPostgresError(
            "DESKTOP_SWITCH_EVIDENCE_INVALID",
            "验证证据与源数据库快照摘要不匹配，拒绝发布运行指针。",
        )
    required_flags = (
        "reconciliation_ok",
        "rag_permissions_ok",
        "backup_restore_verified",
        "app_readback_ok",
    )
    missing = [flag for flag in required_flags if evidence.get(flag) is not True]
    if missing:
        raise DesktopPostgresError(
            "DESKTOP_SWITCH_EVIDENCE_INVALID",
            f"切换验收证据未全部通过（缺少 {', '.join(missing)}），拒绝发布运行指针。",
        )


def _validate_backup_evidence_strict(
    backup_evidence: Any,
    *,
    expected_table_counts: dict[str, int],
    expected_content_digest: str,
    expected_kb_sha: str,
    error_code: str,
) -> dict[str, Any]:
    """Strictly validate backup/restore evidence without coercing types or backfilling."""
    if type(backup_evidence) is not dict:
        raise DesktopPostgresError(error_code, "缺少备份恢复证据。")
    batch_id = backup_evidence.get("batch_id")
    manifest_sha = backup_evidence.get("manifest_sha256")
    restore_verified = backup_evidence.get("restore_verified")
    restored_kb_sha = backup_evidence.get("restored_kb_manifest_sha256")
    restored_digest = backup_evidence.get("restored_content_digest")
    restored_table_count = backup_evidence.get("restored_table_count")
    restored_table_counts = backup_evidence.get("restored_table_counts")

    expected_n = len(_expected_table_names())
    if (
        not _is_nonempty_str(batch_id)
        or not _is_sha256_hex(manifest_sha)
        or restore_verified is not True
        or not _is_sha256_hex(restored_kb_sha)
        or restored_kb_sha != expected_kb_sha
        or not _is_sha256_hex(restored_digest)
        or restored_digest != expected_content_digest
        or not _is_strict_int(restored_table_count)
        or restored_table_count != expected_n
        or not _validate_table_counts_strict(restored_table_counts)
        or restored_table_counts != expected_table_counts
    ):
        raise DesktopPostgresError(
            error_code,
            "备份或独立恢复证据缺失、类型非法或与切换基线不一致，已拒绝。",
        )
    return {
        "batch_id": batch_id,
        "manifest_sha256": manifest_sha,
        "restore_verified": True,
        "restored_kb_manifest_sha256": restored_kb_sha,
        "restored_content_digest": restored_digest,
        "restored_table_count": restored_table_count,
        "restored_table_counts": dict(restored_table_counts),
    }


def build_switch_record(
    *,
    operation_id: str,
    switched_at: str,
    target_identity: dict[str, Any],
    source_sqlite_sha256: str,
    source_wal_sha256: str | None,
    snapshot_sha256: str,
    switch_baseline: dict[str, Any],
    kb_runtime_relpath: str,
    backup_evidence: dict[str, Any],
    verification_evidence: dict[str, Any],
) -> dict[str, Any]:
    """Build, seal, and strictly validate an immutable v2 switch record (zero backfills)."""
    _validate_target_identity(target_identity)
    norm_target = _normalize_identity(target_identity)
    if not _is_nonempty_str(operation_id):
        raise DesktopPostgresError("DESKTOP_SWITCH_EVIDENCE_INVALID", "缺少操作编号。")
    if _parse_iso_utc(switched_at) is None:
        raise DesktopPostgresError("DESKTOP_SWITCH_EVIDENCE_INVALID", "切换时间格式无效。")
    if not _is_sha256_hex(source_sqlite_sha256):
        raise DesktopPostgresError("DESKTOP_SWITCH_EVIDENCE_INVALID", "源主库摘要无效。")
    if not _is_optional_sha256_hex(source_wal_sha256):
        raise DesktopPostgresError("DESKTOP_SWITCH_EVIDENCE_INVALID", "源 WAL 摘要无效。")
    if not _is_sha256_hex(snapshot_sha256):
        raise DesktopPostgresError("DESKTOP_SWITCH_EVIDENCE_INVALID", "源快照摘要无效。")
    ok_base, _ = _validate_baseline_structure(switch_baseline)
    if not ok_base:
        raise DesktopPostgresError("DESKTOP_SWITCH_EVIDENCE_INVALID", "切换基线不完整。")
    if not _is_valid_managed_kb_relpath(kb_runtime_relpath):
        raise DesktopPostgresError(
            "DESKTOP_SWITCH_EVIDENCE_INVALID",
            "运行知识库相对路径非法（须为专属 kb_managed 子目录）。",
        )
    _validate_verification_evidence(
        verification_evidence,
        operation_id=operation_id,
        target_identity=norm_target,
        source_sqlite_sha256=source_sqlite_sha256,
    )
    base_counts = dict(switch_baseline["table_counts"])
    base_digest = switch_baseline["content_digest"]
    kb_sha = switch_baseline["kb_manifest_sha256"]
    sealed_backup = _validate_backup_evidence_strict(
        backup_evidence,
        expected_table_counts=base_counts,
        expected_content_digest=base_digest,
        expected_kb_sha=kb_sha,
        error_code="DESKTOP_SWITCH_EVIDENCE_INVALID",
    )
    # Reject conflicting duplicate backup references before sealing (single source of truth).
    if "backup_batch_id" in verification_evidence and (
        verification_evidence["backup_batch_id"] != sealed_backup["batch_id"]
    ):
        raise DesktopPostgresError(
            "DESKTOP_SWITCH_EVIDENCE_INVALID", "验证证据中的备份批次编号与备份证据冲突。"
        )
    if "backup_manifest_sha256" in verification_evidence and (
        verification_evidence["backup_manifest_sha256"] != sealed_backup["manifest_sha256"]
    ):
        raise DesktopPostgresError(
            "DESKTOP_SWITCH_EVIDENCE_INVALID", "验证证据中的备份清单摘要与备份证据冲突。"
        )
    if (
        "revoked_login_sessions" not in verification_evidence
        or "probe_session_rows" not in verification_evidence
    ):
        raise DesktopPostgresError(
            "DESKTOP_SWITCH_EVIDENCE_INVALID",
            "验证证据缺少必填会话统计字段（revoked_login_sessions/probe_session_rows）。",
        )
    revoked_cnt = verification_evidence["revoked_login_sessions"]
    probe_cnt = verification_evidence["probe_session_rows"]
    if not _is_strict_int(revoked_cnt) or revoked_cnt < 0:
        raise DesktopPostgresError("DESKTOP_SWITCH_EVIDENCE_INVALID", "撤销会话计数字段非法。")
    if not _is_strict_int(probe_cnt) or probe_cnt < 0:
        raise DesktopPostgresError("DESKTOP_SWITCH_EVIDENCE_INVALID", "探针会话计数字段非法。")
    if probe_cnt != base_counts["login_sessions"]:
        raise DesktopPostgresError(
            "DESKTOP_SWITCH_EVIDENCE_INVALID",
            "探针会话计数与最终切换基线 login_sessions 行数不一致。",
        )

    record: dict[str, Any] = {
        "schema_version": SWITCH_RECORD_SCHEMA_VERSION,
        "mode": "postgres",
        "operation_id": operation_id,
        "switched_at": switched_at,
        "target_identity": norm_target,
        "source_sqlite_sha256": source_sqlite_sha256,
        "source_evidence": {
            "source_sqlite_sha256": source_sqlite_sha256,
            "source_wal_sha256": source_wal_sha256,
            "snapshot_sha256": snapshot_sha256,
        },
        "switch_baseline": {
            "table_counts": base_counts,
            "content_digest": base_digest,
            "kb_manifest_sha256": kb_sha,
        },
        "kb_evidence": {
            "kb_runtime_relpath": kb_runtime_relpath,
            "kb_manifest_sha256": kb_sha,
            "kb_owner_tag": MANAGED_KB_OWNER_TAG,
        },
        "backup_evidence": sealed_backup,
        "verification_evidence": {
            "operation_id": operation_id,
            "target_key": target_identity_key(norm_target),
            "source_sqlite_sha256": source_sqlite_sha256,
            "reconciliation_ok": True,
            "rag_permissions_ok": True,
            "backup_restore_verified": True,
            "app_readback_ok": True,
            "revoked_login_sessions": revoked_cnt,
            "probe_session_rows": probe_cnt,
        },
    }
    record["record_digest"] = compute_switch_record_digest(record)
    return validate_switch_record(record)


def build_switch_record_ref(record: dict[str, Any]) -> dict[str, Any]:
    """Build the compact journal reference tightly bound to a full v2 switch record."""
    target = _normalize_identity(record["target_identity"])
    src_ev = record["source_evidence"]
    kb_ev = record["kb_evidence"]
    bk_ev = record["backup_evidence"]
    return {
        "schema_version": SWITCH_RECORD_SCHEMA_VERSION,
        "operation_id": record["operation_id"],
        "switched_at": record["switched_at"],
        "target_key": target_identity_key(target),
        "target_identity": target,
        "source_sqlite_sha256": src_ev["source_sqlite_sha256"],
        "source_wal_sha256": src_ev["source_wal_sha256"],
        "snapshot_sha256": src_ev["snapshot_sha256"],
        "kb_runtime_relpath": kb_ev["kb_runtime_relpath"],
        "kb_manifest_sha256": kb_ev["kb_manifest_sha256"],
        "backup_batch_id": bk_ev["batch_id"],
        "backup_manifest_sha256": bk_ev["manifest_sha256"],
        "restored_content_digest": bk_ev["restored_content_digest"],
        "record_digest": record["record_digest"],
    }


def validate_switch_record(payload: Any) -> dict[str, Any]:
    """Strictly validate a v2 switch record, refusing v1, incomplete evidence & any conflict."""
    if type(payload) is not dict or payload.get("mode") != "postgres":
        raise DesktopPostgresError(
            "DESKTOP_POINTER_CORRUPTED",
            "桌面运行指针模式无效，已拒绝启动且不会回落到旧 SQLite。",
        )
    version = payload.get("schema_version")
    if version == 1:
        raise DesktopPostgresError(
            "DESKTOP_POINTER_VERSION_UNSUPPORTED",
            "检测到旧版 v1 运行指针，缺少完整证据摘要，请重新执行受控切换验证。",
        )
    if type(version) is not int or version != SWITCH_RECORD_SCHEMA_VERSION:
        raise DesktopPostgresError(
            "DESKTOP_POINTER_CORRUPTED",
            "桌面运行指针格式版本不支持，已拒绝启动且不会回落到旧 SQLite。",
        )
    target = payload.get("target_identity")
    if type(target) is not dict:
        raise DesktopPostgresError(
            "DESKTOP_POINTER_CORRUPTED",
            "桌面运行指针缺少目标身份记录，已拒绝启动。",
        )
    _validate_target_identity(target)
    norm_target = _normalize_identity(target)
    if target.get("embedding_signature") != norm_target["embedding_signature"]:
        raise DesktopPostgresError(
            "DESKTOP_POINTER_INCOMPLETE",
            "桌面运行指针缺少或不一致的向量签名，已拒绝启动。",
        )

    op_id = payload.get("operation_id")
    switched_at = payload.get("switched_at")
    src_sha = payload.get("source_sqlite_sha256")
    rec_digest = payload.get("record_digest")
    if not _is_nonempty_str(op_id):
        raise DesktopPostgresError("DESKTOP_POINTER_INCOMPLETE", "指针缺少操作编号。")
    if _parse_iso_utc(switched_at) is None:
        raise DesktopPostgresError("DESKTOP_POINTER_INCOMPLETE", "指针切换时间无效。")
    if not _is_sha256_hex(src_sha):
        raise DesktopPostgresError("DESKTOP_POINTER_INCOMPLETE", "指针缺少合法源库摘要。")
    if not _is_sha256_hex(rec_digest):
        raise DesktopPostgresError("DESKTOP_POINTER_INCOMPLETE", "指针缺少合法记录摘要。")

    src_ev = payload.get("source_evidence")
    kb_ev = payload.get("kb_evidence")
    bk_ev = payload.get("backup_evidence")
    base = payload.get("switch_baseline")
    ver_ev = payload.get("verification_evidence")

    if type(src_ev) is not dict:
        raise DesktopPostgresError("DESKTOP_POINTER_INCOMPLETE", "指针缺少源证据段。")
    if src_ev.get("source_sqlite_sha256") != src_sha:
        raise DesktopPostgresError("DESKTOP_POINTER_DIGEST_MISMATCH", "指针源摘要字段冲突。")
    if "source_wal_sha256" not in src_ev:
        raise DesktopPostgresError("DESKTOP_POINTER_INCOMPLETE", "指针缺少 source_wal_sha256 键。")
    if not _is_optional_sha256_hex(src_ev["source_wal_sha256"]):
        raise DesktopPostgresError("DESKTOP_POINTER_INCOMPLETE", "指针 WAL 摘要无效。")
    if not _is_sha256_hex(src_ev.get("snapshot_sha256")):
        raise DesktopPostgresError("DESKTOP_POINTER_INCOMPLETE", "指针快照摘要无效。")

    ok_base, _ = _validate_baseline_structure(base)
    if not ok_base:
        raise DesktopPostgresError("DESKTOP_POINTER_INCOMPLETE", "指针缺少完整 18 表基线。")

    if type(kb_ev) is not dict or kb_ev.get("kb_owner_tag") != MANAGED_KB_OWNER_TAG:
        raise DesktopPostgresError("DESKTOP_POINTER_INCOMPLETE", "指针缺少受管知识库归属信息。")
    if not _is_valid_managed_kb_relpath(kb_ev.get("kb_runtime_relpath")):
        raise DesktopPostgresError("DESKTOP_POINTER_INCOMPLETE", "指针知识库路径非法。")
    if kb_ev.get("kb_manifest_sha256") != base["kb_manifest_sha256"]:
        raise DesktopPostgresError("DESKTOP_POINTER_DIGEST_MISMATCH", "指针知识库摘要冲突。")

    sealed_bk = _validate_backup_evidence_strict(
        bk_ev,
        expected_table_counts=base["table_counts"],
        expected_content_digest=base["content_digest"],
        expected_kb_sha=base["kb_manifest_sha256"],
        error_code="DESKTOP_POINTER_DIGEST_MISMATCH",
    )

    try:
        _validate_verification_evidence(
            ver_ev,
            operation_id=op_id,
            target_identity=norm_target,
            source_sqlite_sha256=src_sha,
        )
    except DesktopPostgresError as exc:
        raise DesktopPostgresError(
            "DESKTOP_POINTER_INCOMPLETE",
            "桌面运行指针缺少完整且绑定的验证证据，已拒绝启动。",
        ) from exc

    if "backup_batch_id" in ver_ev and ver_ev["backup_batch_id"] != sealed_bk["batch_id"]:
        raise DesktopPostgresError(
            "DESKTOP_POINTER_DIGEST_MISMATCH", "指针验证证据与备份批次编号冲突。"
        )
    if (
        "backup_manifest_sha256" in ver_ev
        and ver_ev["backup_manifest_sha256"] != sealed_bk["manifest_sha256"]
    ):
        raise DesktopPostgresError(
            "DESKTOP_POINTER_DIGEST_MISMATCH", "指针验证证据与备份清单摘要冲突。"
        )
    if "revoked_login_sessions" not in ver_ev or "probe_session_rows" not in ver_ev:
        raise DesktopPostgresError(
            "DESKTOP_POINTER_INCOMPLETE",
            "桌面运行指针缺少必填会话统计字段，已拒绝启动。",
        )
    revoked_cnt = ver_ev["revoked_login_sessions"]
    probe_cnt = ver_ev["probe_session_rows"]
    if (
        not _is_strict_int(revoked_cnt)
        or revoked_cnt < 0
        or not _is_strict_int(probe_cnt)
        or probe_cnt < 0
    ):
        raise DesktopPostgresError(
            "DESKTOP_POINTER_INCOMPLETE",
            "桌面运行指针会话统计字段类型非法，已拒绝启动。",
        )
    if probe_cnt != base["table_counts"]["login_sessions"]:
        raise DesktopPostgresError(
            "DESKTOP_POINTER_DIGEST_MISMATCH",
            "桌面运行指针探针会话数与 login_sessions 基线不一致，已拒绝启动。",
        )

    try:
        expected_digest = compute_switch_record_digest(payload)
    except (TypeError, ValueError) as exc:
        raise DesktopPostgresError(
            "DESKTOP_POINTER_CORRUPTED",
            "桌面运行指针含非法非有限值，已拒绝启动。",
        ) from exc
    if expected_digest != rec_digest:
        raise DesktopPostgresError(
            "DESKTOP_POINTER_DIGEST_MISMATCH",
            "桌面运行指针记录摘要校验失败（文件可能已受损或被修改），已拒绝启动。",
        )
    return payload


def _is_valid_operation_id(val: Any) -> bool:
    return type(val) is str and bool(_OPERATION_ID_RE.fullmatch(val))


def _is_safe_relpath_under_root(rel: Any) -> bool:
    if type(rel) is not str or not rel.strip():
        return False
    if rel != rel.strip() or "\\" in rel or ":" in rel or rel.startswith("/"):
        return False
    parts = rel.split("/")
    return all(part not in {"", ".", ".."} for part in parts)


def load_operation_state(data_root: Path) -> dict[str, Any]:
    path = _state_path(data_root)
    if not path.is_file():
        return {
            "schema_version": SWITCH_RECORD_SCHEMA_VERSION,
            "active_operation": None,
            "pending_publish_record": None,
            "pending_backup_registration": None,
            "switch_completed_record": None,
            "pending_rollback_record": None,
            "rollback_completed_record": None,
            "quarantined_targets": {},
            "history": [],
        }
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("not a dict")
        data.setdefault("schema_version", SWITCH_RECORD_SCHEMA_VERSION)
        data.setdefault("active_operation", None)
        data.setdefault("pending_publish_record", None)
        data.setdefault("pending_backup_registration", None)
        data.setdefault("switch_completed_record", None)
        data.setdefault("pending_rollback_record", None)
        data.setdefault("rollback_completed_record", None)
        data.setdefault("quarantined_targets", {})
        data.setdefault("history", [])
        if not isinstance(data["quarantined_targets"], dict):
            raise ValueError("quarantined_targets must be dict")
        return data
    except Exception as exc:
        raise DesktopPostgresError(
            "DESKTOP_OPERATION_STATE_CORRUPTED",
            "桌面数据库操作状态文件损坏，为保护持久化数据已中止后续变更。",
        ) from exc


def _save_operation_state(data_root: Path, state: dict[str, Any]) -> None:
    if len(state.get("history", [])) > 20:
        state["history"] = state["history"][-20:]
    _atomic_write_json(_state_path(data_root), state)


def is_target_quarantined(data_root: Path, target_identity: dict[str, Any]) -> bool:
    state = load_operation_state(data_root)
    return target_identity_key(target_identity) in state.get("quarantined_targets", {})


def quarantine_target(
    data_root: Path,
    target_identity: dict[str, Any],
    *,
    reason_code: str,
    operation_id: str | None = None,
) -> dict[str, Any]:
    """Persistently quarantine a target identity across process restarts."""
    _validate_target_identity(target_identity)
    with _acquire_switch_lock(data_root):
        state = load_operation_state(data_root)
        key = target_identity_key(target_identity)
        record = {
            "reason_code": reason_code,
            "recorded_at": _utc_now_iso(),
            "operation_id": operation_id,
            "target_identity": _normalize_identity(target_identity),
        }
        state.setdefault("quarantined_targets", {})[key] = record
        active = state.get("active_operation")
        if active and (operation_id is None or active.get("operation_id") == operation_id):
            active["state"] = OperationState.QUARANTINED.value
            active["detail_code"] = reason_code
            active["updated_at"] = record["recorded_at"]
        state.setdefault("history", []).append(
            {
                "event": "quarantined",
                "operation_id": operation_id,
                "target_key": key,
                "reason_code": reason_code,
                "at": record["recorded_at"],
            }
        )
        _save_operation_state(data_root, state)
        return record


def begin_operation(
    data_root: Path,
    *,
    kind: str,
    target_identity: dict[str, Any],
    pid: int | None = None,
    operation_id: str | None = None,
) -> dict[str, Any]:
    _validate_target_identity(target_identity)
    if operation_id is not None and not _is_valid_operation_id(operation_id):
        raise DesktopPostgresError(
            "DESKTOP_OPERATION_ID_INVALID",
            "操作编号格式非法，仅允许字母、数字、点、下划线和连字符（3~64 位）。",
        )
    with _acquire_switch_lock(data_root):
        state = load_operation_state(data_root)
        key = target_identity_key(target_identity)
        if key in state.get("quarantined_targets", {}):
            raise DesktopPostgresError(
                "DESKTOP_TARGET_QUARANTINED",
                "目标数据库已被持久化隔离，禁止发布、复用或自动删除其数据卷。",
            )
        if state.get("pending_publish_record") is not None:
            raise DesktopPostgresError(
                "DESKTOP_PUBLISH_INCOMPLETE",
                "检测到未完成收尾的指针发布记录，请先执行恢复核对。",
            )
        if state.get("pending_rollback_record") is not None:
            raise DesktopPostgresError(
                "DESKTOP_ROLLBACK_INCOMPLETE",
                "检测到未完成收尾的回退记录，请先执行恢复核对。",
            )
        active = state.get("active_operation")
        if active and active.get("state") in {
            OperationState.IN_PROGRESS.value,
            OperationState.COMMITTED_UNCONFIRMED.value,
            OperationState.QUARANTINED.value,
        }:
            raise DesktopPostgresError(
                "DESKTOP_OPERATION_UNFINISHED",
                "存在尚未完成或待核查的数据库操作，请先完成重启恢复核对后再试。",
            )
        op = {
            "operation_id": operation_id or f"op-{secrets.token_hex(6)}",
            "kind": kind,
            "state": OperationState.IN_PROGRESS.value,
            "pid": os.getpid() if pid is None else int(pid),
            "started_at": _utc_now_iso(),
            "updated_at": _utc_now_iso(),
            "target_identity": _normalize_identity(target_identity),
            "detail_code": None,
        }
        state["active_operation"] = op
        _save_operation_state(data_root, state)
        return op


def mark_operation_state(
    data_root: Path,
    operation_id: str,
    new_state: OperationState,
    *,
    detail_code: str | None = None,
) -> dict[str, Any]:
    with _acquire_switch_lock(data_root):
        state = load_operation_state(data_root)
        active = state.get("active_operation")
        if not active or active.get("operation_id") != operation_id:
            raise DesktopPostgresError(
                "DESKTOP_OPERATION_NOT_FOUND",
                "未找到匹配的在途数据库操作记录。",
            )
        active["state"] = new_state.value
        active["updated_at"] = _utc_now_iso()
        if detail_code is not None:
            active["detail_code"] = detail_code
        if new_state == OperationState.COMPLETED:
            state.setdefault("history", []).append(
                {
                    "event": "completed",
                    "operation_id": operation_id,
                    "kind": active.get("kind"),
                    "at": active["updated_at"],
                }
            )
            state["active_operation"] = None
        _save_operation_state(data_root, state)
        return active


def _default_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        import ctypes

        kernel = ctypes.windll.kernel32
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = kernel.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if not kernel.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return True
            return exit_code.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def reconcile_unfinished_operation(
    data_root: Path,
    *,
    pid_alive_fn: Callable[[int], bool] | None = None,
    active_pg_writers_fn: Callable[[dict[str, Any]], int] | None = None,
    inspect_target_empty_fn: Callable[[dict[str, Any]], bool] | None = None,
) -> dict[str, Any]:
    """Reconcile any unfinished persistent operation after crash/timeout/restart."""
    with _acquire_switch_lock(data_root):
        state = load_operation_state(data_root)
        active = state.get("active_operation")
        if not active:
            return {
                "decision": "idle",
                "can_publish": True,
                "can_retry": False,
                "auto_delete_volume": False,
            }

        target = active.get("target_identity") or {}
        key = target_identity_key(target)
        if (
            active.get("state") == OperationState.QUARANTINED.value
            or key in state.get("quarantined_targets", {})
        ):
            return {
                "decision": "quarantined",
                "reason_code": active.get("detail_code") or "TARGET_QUARANTINED",
                "operation_id": active.get("operation_id"),
                "can_publish": False,
                "can_retry": False,
                "auto_delete_volume": False,
            }

        alive_fn = pid_alive_fn or _default_pid_alive
        if bool(alive_fn(int(active.get("pid") or -1))):
            return {
                "decision": "wait_in_flight",
                "reason_code": "LOCAL_WRITER_STILL_RUNNING",
                "operation_id": active.get("operation_id"),
                "can_publish": False,
                "can_retry": False,
                "auto_delete_volume": False,
            }

        if active_pg_writers_fn is None:
            record_reason: str | None = "PG_WRITER_STATE_UNKNOWN"
        else:
            try:
                writers = int(active_pg_writers_fn(target))
            except Exception:
                return {
                    "decision": "wait_in_flight",
                    "reason_code": "PG_WRITER_PROBE_FAILED",
                    "operation_id": active.get("operation_id"),
                    "can_publish": False,
                    "can_retry": False,
                    "auto_delete_volume": False,
                }
            if writers > 0:
                return {
                    "decision": "wait_in_flight",
                    "reason_code": "PG_WRITER_STILL_ACTIVE",
                    "operation_id": active.get("operation_id"),
                    "can_publish": False,
                    "can_retry": False,
                    "auto_delete_volume": False,
                }
            record_reason = None

        if (
            record_reason is None
            and active.get("state") == OperationState.COMMITTED_UNCONFIRMED.value
        ):
            record_reason = "COMMITTED_TARGET_UNCONFIRMED"
        elif record_reason is None and inspect_target_empty_fn is None:
            record_reason = "TARGET_STATE_UNKNOWN"
        elif record_reason is None:
            try:
                is_empty = bool(inspect_target_empty_fn(target))
            except Exception:
                record_reason = "TARGET_EMPTY_CHECK_FAILED"
            else:
                if not is_empty:
                    record_reason = "TARGET_NON_EMPTY_AFTER_FAILURE"

        if record_reason is not None:
            now_iso = _utc_now_iso()
            state.setdefault("quarantined_targets", {})[key] = {
                "reason_code": record_reason,
                "recorded_at": now_iso,
                "operation_id": active.get("operation_id"),
                "target_identity": _normalize_identity(target),
            }
            active["state"] = OperationState.QUARANTINED.value
            active["detail_code"] = record_reason
            active["updated_at"] = now_iso
            state.setdefault("history", []).append(
                {
                    "event": "quarantined",
                    "operation_id": active.get("operation_id"),
                    "target_key": key,
                    "reason_code": record_reason,
                    "at": now_iso,
                }
            )
            _save_operation_state(data_root, state)
            return {
                "decision": "quarantined",
                "reason_code": record_reason,
                "operation_id": active.get("operation_id"),
                "can_publish": False,
                "can_retry": False,
                "auto_delete_volume": False,
            }

        state["history"].append(
            {
                "event": "retry_cleared_empty",
                "operation_id": active.get("operation_id"),
                "target_key": key,
                "at": _utc_now_iso(),
            }
        )
        state["active_operation"] = None
        _save_operation_state(data_root, state)
        return {
            "decision": "retry_allowed",
            "reason_code": "VERIFIED_EMPTY_NO_WRITERS",
            "operation_id": active.get("operation_id"),
            "can_publish": False,
            "can_retry": True,
            "auto_delete_volume": False,
        }


def check_switch_preconditions(
    data_root: Path | None = None,
    *,
    has_pending_tasks: bool = False,
    has_unsent_drafts: bool = False,
    source_writer_active: bool = False,
    instance_lock_held: bool = False,
) -> None:
    if has_pending_tasks:
        raise DesktopPostgresError(
            "SWITCH_BLOCKED_PENDING_TASKS",
            "检测到未完成任务，为避免丢失处理状态已暂停切换。",
        )
    if has_unsent_drafts:
        raise DesktopPostgresError(
            "SWITCH_BLOCKED_UNSENT_DRAFTS",
            "检测到未发送草稿，请先保存或发送后再执行切换。",
        )
    if source_writer_active:
        raise DesktopPostgresError(
            "SWITCH_BLOCKED_SOURCE_ACTIVE",
            "原数据库仍处于写入状态，请先完成停写后再执行切换。",
        )
    if data_root is not None:
        desk_dir = _desktop_dir(data_root)
        if not instance_lock_held:
            inst_lock = desk_dir / INSTANCE_LOCK_FILENAME
            if inst_lock.is_file():
                try:
                    with file_lock(inst_lock):
                        pass
                except OSError as exc:
                    raise DesktopPostgresError(
                        "SWITCH_BLOCKED_SOURCE_ACTIVE",
                        "桌面客户端实例仍在运行（持有 instance.lock），请先关闭客户端后再切换。",
                    ) from exc
        for marker_name, code, msg in (
            ("pending-tasks.json", "SWITCH_BLOCKED_PENDING_TASKS", "检测到未完成任务记录文件。"),
            ("unsent-drafts.json", "SWITCH_BLOCKED_UNSENT_DRAFTS", "检测到未发送草稿记录文件。"),
        ):
            marker = desk_dir / marker_name
            if marker.is_file():
                try:
                    raw = json.loads(marker.read_text(encoding="utf-8"))
                except Exception as exc:
                    raise DesktopPostgresError(code, msg) from exc
                if raw:
                    raise DesktopPostgresError(code, msg)


def build_rollback_record(
    *,
    rollback_operation_id: str,
    rolled_back_at: str,
    reverted_switch_operation_id: str,
    reverted_switch_record_digest: str,
    archived_pg_target_identity: dict[str, Any],
    archived_pg_recovery_point: dict[str, Any],
    legacy_route: dict[str, Any],
) -> dict[str, Any]:
    """Build and seal an immutable v2 rollback pointer for controlled SQLite re-routing."""
    _validate_target_identity(archived_pg_target_identity)
    norm_target = _normalize_identity(archived_pg_target_identity)
    if not _is_valid_operation_id(rollback_operation_id):
        raise DesktopPostgresError("ROLLBACK_EVIDENCE_INVALID", "回退操作编号非法。")
    if _parse_iso_utc(rolled_back_at) is None:
        raise DesktopPostgresError("ROLLBACK_EVIDENCE_INVALID", "回退时间格式非法。")
    if not _is_nonempty_str(reverted_switch_operation_id):
        raise DesktopPostgresError("ROLLBACK_EVIDENCE_INVALID", "缺少原切换操作编号。")
    if not _is_sha256_hex(reverted_switch_record_digest):
        raise DesktopPostgresError("ROLLBACK_EVIDENCE_INVALID", "原切换记录摘要非法。")
    if type(archived_pg_recovery_point) is not dict:
        raise DesktopPostgresError("ROLLBACK_EVIDENCE_INVALID", "缺少归档 PG 恢复点信息。")
    if type(legacy_route) is not dict:
        raise DesktopPostgresError("ROLLBACK_EVIDENCE_INVALID", "缺少旧 SQLite 路由信息。")

    record: dict[str, Any] = {
        "schema_version": SWITCH_RECORD_SCHEMA_VERSION,
        "mode": ROLLBACK_MODE,
        "rollback_operation_id": rollback_operation_id,
        "rolled_back_at": rolled_back_at,
        "reverted_switch_operation_id": reverted_switch_operation_id,
        "reverted_switch_record_digest": reverted_switch_record_digest,
        "archived_pg_target_identity": norm_target,
        "archived_pg_recovery_point": {
            "recovery_point_dir": archived_pg_recovery_point.get("recovery_point_dir"),
            "backup_batch_id": archived_pg_recovery_point.get("backup_batch_id"),
            "backup_manifest_sha256": archived_pg_recovery_point.get("backup_manifest_sha256"),
            "pg_content_digest": archived_pg_recovery_point.get("pg_content_digest"),
            "running_kb_manifest_sha256": archived_pg_recovery_point.get(
                "running_kb_manifest_sha256"
            ),
        },
        "legacy_route": {
            "sqlite_relpath": legacy_route.get("sqlite_relpath"),
            "kb_relpath": legacy_route.get("kb_relpath"),
            "expected_sqlite_17_tables_digest": legacy_route.get(
                "expected_sqlite_17_tables_digest"
            ),
            "source_kb_manifest_sha256_at_rollback": legacy_route.get(
                "source_kb_manifest_sha256_at_rollback"
            ),
            "revoked_login_sessions_cleared": legacy_route.get("revoked_login_sessions_cleared"),
            "embedding_backend": legacy_route.get("embedding_backend"),
            "embedding_dimension": legacy_route.get("embedding_dimension"),
            "embedding_signature": legacy_route.get("embedding_signature"),
        },
    }
    record["record_digest"] = compute_switch_record_digest(record)
    return validate_rollback_record(record)


def validate_rollback_record(payload: Any) -> dict[str, Any]:
    """Strictly validate a v2 controlled rollback pointer without touching live SQLite rows."""
    if type(payload) is not dict or payload.get("mode") != ROLLBACK_MODE:
        raise DesktopPostgresError(
            "DESKTOP_POINTER_CORRUPTED",
            "桌面回退运行指针模式无效，已拒绝启动。",
        )
    if type(payload.get("schema_version")) is not int or (
        payload["schema_version"] != SWITCH_RECORD_SCHEMA_VERSION
    ):
        raise DesktopPostgresError(
            "DESKTOP_POINTER_CORRUPTED",
            "桌面回退运行指针版本不支持，已拒绝启动。",
        )
    if not _is_valid_operation_id(payload.get("rollback_operation_id")):
        raise DesktopPostgresError("DESKTOP_POINTER_INCOMPLETE", "回退指针缺少合法操作编号。")
    if _parse_iso_utc(payload.get("rolled_back_at")) is None:
        raise DesktopPostgresError("DESKTOP_POINTER_INCOMPLETE", "回退指针时间无效。")
    if not _is_nonempty_str(payload.get("reverted_switch_operation_id")):
        raise DesktopPostgresError("DESKTOP_POINTER_INCOMPLETE", "回退指针缺少原切换操作号。")
    if not _is_sha256_hex(payload.get("reverted_switch_record_digest")):
        raise DesktopPostgresError("DESKTOP_POINTER_INCOMPLETE", "回退指针缺少原切换摘要。")

    archived_target = payload.get("archived_pg_target_identity")
    _validate_target_identity(archived_target)
    norm_target = _normalize_identity(archived_target)
    if archived_target.get("embedding_signature") != norm_target["embedding_signature"]:
        raise DesktopPostgresError("DESKTOP_POINTER_INCOMPLETE", "回退归档目标签名不一致。")

    arch_rp = payload.get("archived_pg_recovery_point")
    if type(arch_rp) is not dict:
        raise DesktopPostgresError("DESKTOP_POINTER_INCOMPLETE", "回退指针缺少归档 PG 恢复点。")
    if (
        not _is_nonempty_str(arch_rp.get("recovery_point_dir"))
        or not _is_nonempty_str(arch_rp.get("backup_batch_id"))
        or not _is_sha256_hex(arch_rp.get("backup_manifest_sha256"))
        or not _is_sha256_hex(arch_rp.get("pg_content_digest"))
        or not _is_sha256_hex(arch_rp.get("running_kb_manifest_sha256"))
    ):
        raise DesktopPostgresError("DESKTOP_POINTER_INCOMPLETE", "回退指针归档 PG 恢复点不完整。")

    lr = payload.get("legacy_route")
    if type(lr) is not dict:
        raise DesktopPostgresError("DESKTOP_POINTER_INCOMPLETE", "回退指针缺少旧路由信息。")
    if (
        not _is_safe_relpath_under_root(lr.get("sqlite_relpath"))
        or not _is_safe_relpath_under_root(lr.get("kb_relpath"))
        or not _is_sha256_hex(lr.get("expected_sqlite_17_tables_digest"))
        or not _is_sha256_hex(lr.get("source_kb_manifest_sha256_at_rollback"))
        or not _is_strict_int(lr.get("revoked_login_sessions_cleared"))
        or lr["revoked_login_sessions_cleared"] < 0
        or not _is_nonempty_str(lr.get("embedding_backend"))
        or not _is_strict_int(lr.get("embedding_dimension"))
        or lr["embedding_dimension"] <= 0
        or lr.get("embedding_signature")
        != f"{lr['embedding_backend']}:{lr['embedding_dimension']}"
    ):
        raise DesktopPostgresError("DESKTOP_POINTER_INCOMPLETE", "回退指针旧路由信息无效。")

    rec_digest = payload.get("record_digest")
    if not _is_sha256_hex(rec_digest):
        raise DesktopPostgresError("DESKTOP_POINTER_INCOMPLETE", "回退指针缺少记录摘要。")
    try:
        expected = compute_switch_record_digest(payload)
    except (TypeError, ValueError) as exc:
        raise DesktopPostgresError("DESKTOP_POINTER_CORRUPTED", "回退指针含非法值。") from exc
    if expected != rec_digest:
        raise DesktopPostgresError(
            "DESKTOP_POINTER_DIGEST_MISMATCH",
            "回退指针记录摘要校验失败，已拒绝启动。",
        )
    return payload


def build_rollback_record_ref(record: dict[str, Any]) -> dict[str, Any]:
    """Build compact journal reference tightly bound to a full rollback pointer record."""
    target = _normalize_identity(record["archived_pg_target_identity"])
    arch_rp = record["archived_pg_recovery_point"]
    lr = record["legacy_route"]
    return {
        "schema_version": SWITCH_RECORD_SCHEMA_VERSION,
        "mode": ROLLBACK_MODE,
        "rollback_operation_id": record["rollback_operation_id"],
        "rolled_back_at": record["rolled_back_at"],
        "reverted_switch_operation_id": record["reverted_switch_operation_id"],
        "reverted_switch_record_digest": record["reverted_switch_record_digest"],
        "archived_pg_target_key": target_identity_key(target),
        "archived_pg_target_identity": target,
        "pg_recovery_point_dir": arch_rp["recovery_point_dir"],
        "pg_content_digest": arch_rp["pg_content_digest"],
        "sqlite_relpath": lr["sqlite_relpath"],
        "kb_relpath": lr["kb_relpath"],
        "expected_sqlite_17_tables_digest": lr["expected_sqlite_17_tables_digest"],
        "record_digest": record["record_digest"],
    }


def _rollback_ref_matches_pointer(ref: Any, pointer: dict[str, Any]) -> bool:
    if type(ref) is not dict:
        return False
    expected = build_rollback_record_ref(pointer)
    return all(k in ref and ref[k] == expected[k] for k in expected)


def resolve_rolled_back_legacy_paths(data_root: Path, pointer: dict[str, Any]) -> tuple[Path, Path]:
    """Validate and resolve the bound SQLite file & original KB dir for a completed rollback."""
    validated = validate_rollback_record(pointer)
    state = load_operation_state(data_root)
    completed = state.get("rollback_completed_record")
    if state.get("pending_rollback_record") is not None or not _rollback_ref_matches_pointer(
        completed, validated
    ):
        raise DesktopPostgresError(
            "DESKTOP_ROLLBACK_STATE_MISMATCH",
            "回退完成记录与运行指针不一致或回退尚未完成，已拒绝启动。",
        )
    root_raw = Path(data_root)
    if _path_has_link_or_junction(root_raw):
        raise DesktopPostgresError(
            "DESKTOP_ROLLBACK_PATH_INVALID",
            "桌面数据根目录含符号链接或目录联接，已拒绝启动。",
        )
    root = root_raw.resolve()
    lr = validated["legacy_route"]
    sqlite_raw = root / lr["sqlite_relpath"]
    kb_raw = root / lr["kb_relpath"]
    for item, label in ((sqlite_raw, "旧 SQLite 数据库"), (kb_raw, "原知识库目录")):
        if _path_has_link_or_junction(item, stop_at=root):
            raise DesktopPostgresError(
                "DESKTOP_ROLLBACK_PATH_INVALID",
                f"回退绑定的{label}含符号链接或目录联接，已拒绝启动。",
            )
    sqlite_res = sqlite_raw.resolve()
    kb_res = kb_raw.resolve()
    if not sqlite_res.is_relative_to(root) or not sqlite_res.is_file():
        raise DesktopPostgresError(
            "DESKTOP_ROLLBACK_PATH_INVALID",
            "回退绑定的旧 SQLite 数据库缺失或越界，已拒绝启动。",
        )
    if not kb_res.is_relative_to(root) or not kb_res.is_dir():
        raise DesktopPostgresError(
            "DESKTOP_ROLLBACK_PATH_INVALID",
            "回退绑定的原知识库目录缺失或越界，已拒绝启动。",
        )
    return sqlite_res, kb_res


def read_runtime_pointer(data_root: Path) -> dict[str, Any] | None:
    """Return strictly validated v2 runtime pointer dict (PG or rollback), or None if absent."""
    path = _pointer_path(data_root)
    if not path.exists():
        return None
    if not path.is_file():
        raise DesktopPostgresError(
            "DESKTOP_POINTER_CORRUPTED",
            "桌面运行指针路径异常，已拒绝启动且不会回落到旧 SQLite。",
        )
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise DesktopPostgresError(
            "DESKTOP_POINTER_CORRUPTED",
            "桌面运行指针文件损坏，已拒绝启动且不会回落到旧 SQLite。",
        ) from exc
    if type(payload) is dict and payload.get("mode") == ROLLBACK_MODE:
        return validate_rollback_record(payload)
    return validate_switch_record(payload)


def _managed_kb_owner_path(frozen_kb_dir: Path) -> Path:
    return frozen_kb_dir.parent / f".{frozen_kb_dir.name}.owner.json"


def _write_managed_kb_owner(
    frozen_kb_dir: Path,
    *,
    kb_runtime_relpath: str,
    kb_manifest_sha256: str,
    operation_id: str | None = None,
) -> None:
    _atomic_write_json(
        _managed_kb_owner_path(frozen_kb_dir),
        {
            "owner_tag": MANAGED_KB_OWNER_TAG,
            "kb_runtime_relpath": kb_runtime_relpath,
            "kb_manifest_sha256": kb_manifest_sha256,
            "operation_id": operation_id,
        },
    )


def resolve_managed_kb_dir(data_root: Path, pointer: dict[str, Any]) -> Path:
    """Resolve and validate the managed frozen KB directory using independent ownership proof."""
    kb_ev = pointer.get("kb_evidence") if type(pointer) is dict else None
    rel = kb_ev.get("kb_runtime_relpath") if type(kb_ev) is dict else None
    if not _is_valid_managed_kb_relpath(rel):
        raise DesktopPostgresError(
            "DESKTOP_KB_RUNTIME_MISSING",
            "运行指针中的受管知识库路径非法，已拒绝启动。",
        )
    root_raw = Path(data_root)
    if _path_has_link_or_junction(root_raw):
        raise DesktopPostgresError(
            "DESKTOP_KB_RUNTIME_MISSING",
            "受管知识库数据根含非法符号链接或目录联接，已拒绝启动。",
        )
    root = root_raw.resolve()
    parent_raw = root / MANAGED_KB_PARENT_DIR
    candidate_raw = root / str(rel)
    if _is_link_or_junction(parent_raw) or _is_link_or_junction(candidate_raw):
        raise DesktopPostgresError(
            "DESKTOP_KB_RUNTIME_MISSING",
            "受管知识库路径含非法符号链接或目录联接，已拒绝启动。",
        )
    resolved = candidate_raw.resolve()
    parent_resolved = parent_raw.resolve()
    if resolved.parent != parent_resolved or not resolved.is_dir():
        raise DesktopPostgresError(
            "DESKTOP_KB_RUNTIME_MISSING",
            "已切换的受管知识库目录缺失或越界，已拒绝启动且不会改用旧目录。",
        )

    # Independent ownership check OUTSIDE the pointer itself (journal ref and/or sidecar owner).
    has_proof = False
    state = load_operation_state(root)
    op_id = pointer.get("operation_id")
    for ref_key in ("switch_completed_record",):
        ref = state.get(ref_key)
        if type(ref) is dict and ref.get("kb_runtime_relpath") is not None:
            if ref.get("kb_runtime_relpath") != rel or (
                op_id is not None and ref.get("operation_id") != op_id
            ):
                raise DesktopPostgresError(
                    "DESKTOP_KB_RUNTIME_MISSING",
                    "受管知识库路径与操作日志记录不一致，已拒绝启动。",
                )
            has_proof = True
    pending = state.get("pending_publish_record")
    if type(pending) is dict and type(pending.get("record_ref")) is dict:
        pref = pending["record_ref"]
        if pref.get("kb_runtime_relpath") is not None:
            if pref.get("kb_runtime_relpath") != rel or (
                op_id is not None and pref.get("operation_id") != op_id
            ):
                raise DesktopPostgresError(
                    "DESKTOP_KB_RUNTIME_MISSING",
                    "受管知识库路径与待发布日志记录不一致，已拒绝启动。",
                )
            has_proof = True
    owner_file = _managed_kb_owner_path(resolved)
    if owner_file.is_file():
        try:
            owner = json.loads(owner_file.read_text(encoding="utf-8"))
        except Exception as exc:
            raise DesktopPostgresError(
                "DESKTOP_KB_RUNTIME_MISSING", "受管知识库归属凭证损坏，已拒绝启动。"
            ) from exc
        if (
            type(owner) is not dict
            or owner.get("owner_tag") != MANAGED_KB_OWNER_TAG
            or owner.get("kb_runtime_relpath") != rel
            or (
                kb_ev.get("kb_manifest_sha256") is not None
                and owner.get("kb_manifest_sha256") != kb_ev.get("kb_manifest_sha256")
            )
            or (
                op_id is not None
                and owner.get("operation_id") is not None
                and owner.get("operation_id") != op_id
            )
        ):
            raise DesktopPostgresError(
                "DESKTOP_KB_RUNTIME_MISSING",
                "受管知识库独立归属凭证与运行指针冲突，已拒绝启动。",
            )
        has_proof = True
    if not has_proof:
        raise DesktopPostgresError(
            "DESKTOP_KB_RUNTIME_MISSING",
            "缺少独立于运行指针的受管知识库归属凭证，已拒绝启动。",
        )
    return resolved


def _endpoint_matches_identity(endpoint: Any, target: dict[str, Any]) -> bool:
    norm = _normalize_identity(target)
    ep_backend = str(getattr(endpoint, "embedding_backend", ""))
    ep_dim = int(getattr(endpoint, "embedding_dimension", -1))
    ep_sig = str(getattr(endpoint, "embedding_signature", "") or f"{ep_backend}:{ep_dim}")
    actual = (
        str(getattr(endpoint, "instance_id", "")),
        str(getattr(endpoint, "volume_name", "")),
        str(getattr(endpoint, "database_name", "")),
        ep_backend,
        ep_dim,
        ep_sig,
    )
    expected = (
        norm["instance_id"],
        norm["volume_name"],
        norm["database_name"],
        norm["embedding_backend"],
        norm["embedding_dimension"],
        norm["embedding_signature"],
    )
    return actual == expected


def _read_manifest_meta(data_root: Path) -> dict[str, Any] | None:
    path = _desktop_dir(data_root) / MANIFEST_FILENAME
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _ref_matches_pointer(ref: Any, pointer: dict[str, Any]) -> bool:
    if type(ref) is not dict:
        return False
    expected = build_switch_record_ref(pointer)
    return all(k in ref and ref[k] == expected[k] for k in expected)


def _pending_backup_reg_matches(pending_reg: Any, pointer: dict[str, Any]) -> bool:
    if type(pending_reg) is not dict:
        return False
    bk_ev = pointer["backup_evidence"]
    return (
        pending_reg.get("operation_id") == pointer["operation_id"]
        and pending_reg.get("record_digest") == pointer["record_digest"]
        and pending_reg.get("batch_id") == bk_ev["batch_id"]
        and pending_reg.get("manifest_sha256") == bk_ev["manifest_sha256"]
    )


def inspect_desktop_switch_state(
    data_root: Path,
    *,
    resolved_endpoint: Any | None = None,
    env_requests_pg: bool = False,
) -> DesktopSwitchDecision:
    """Single side-effect-free state decision shared by publish, recovery, and startup."""
    try:
        pointer = read_runtime_pointer(data_root)
    except DesktopPostgresError as exc:
        return DesktopSwitchDecision("stop", error_code=exc.code, user_message=exc.user_message)

    try:
        state = load_operation_state(data_root)
    except DesktopPostgresError as exc:
        return DesktopSwitchDecision("stop", error_code=exc.code, user_message=exc.user_message)

    quarantined = state.get("quarantined_targets") or {}
    active = state.get("active_operation")
    pending = state.get("pending_publish_record")
    pending_bk = state.get("pending_backup_registration")
    completed = state.get("switch_completed_record")
    pending_rb = state.get("pending_rollback_record")
    completed_rb = state.get("rollback_completed_record")
    manifest = _read_manifest_meta(data_root)

    # 0. Pending controlled rollback ALWAYS blocks normal desktop startup until recovered.
    if pending_rb is not None:
        if not isinstance(pending_rb, dict):
            return DesktopSwitchDecision(
                "stop",
                error_code="DESKTOP_ROLLBACK_INCOMPLETE",
                user_message="检测到损坏的待恢复回退意图记录，已拒绝启动。",
            )
        rb_ref = pending_rb.get("rollback_record_ref")
        if (
            isinstance(rb_ref, dict)
            and isinstance(active, dict)
            and active.get("kind") == "rollback"
            and active.get("state") == OperationState.IN_PROGRESS.value
            and active.get("operation_id") == rb_ref.get("rollback_operation_id")
            and isinstance(completed, dict)
            and completed.get("operation_id") == rb_ref.get("reverted_switch_operation_id")
            and completed.get("record_digest") == rb_ref.get("reverted_switch_record_digest")
        ):
            if pointer is not None:
                if pointer.get("mode") == ROLLBACK_MODE and not _rollback_ref_matches_pointer(
                    rb_ref, pointer
                ):
                    return DesktopSwitchDecision(
                        "stop",
                        error_code="DESKTOP_ROLLBACK_INCOMPLETE",
                        user_message="回退运行指针与待恢复回退意图冲突，已拒绝启动。",
                    )
                if (
                    pointer.get("mode") == "postgres"
                    and pointer.get("record_digest") != rb_ref.get("reverted_switch_record_digest")
                ):
                    return DesktopSwitchDecision(
                        "stop",
                        error_code="DESKTOP_ROLLBACK_INCOMPLETE",
                        user_message="当前 PostgreSQL 指针与待恢复回退记录不匹配，已拒绝启动。",
                    )
            return DesktopSwitchDecision(
                "recoverable_rollback",
                mode=ROLLBACK_MODE,
                error_code="DESKTOP_ROLLBACK_INCOMPLETE",
                user_message="检测到未完成的受控回退操作，已阻止启动，请先执行 recover 幂等恢复。",
                pointer=pointer,
                completed_ref=completed,
                pending_rollback_ref=rb_ref,
            )
        return DesktopSwitchDecision(
            "stop",
            error_code="DESKTOP_ROLLBACK_INCOMPLETE",
            user_message="检测到未完成且状态不一致的回退记录，已拒绝启动且不会自动切换。",
            pointer=pointer,
        )

    # 1. Pending publish intent present (crash window during 3-phase commit).
    if pending is not None:
        if not isinstance(pending, dict):
            return DesktopSwitchDecision(
                "stop",
                error_code="DESKTOP_PUBLISH_INCOMPLETE",
                user_message="待发布意图记录损坏，已拒绝启动。",
            )
        pending_ref = pending.get("record_ref")
        if pointer is None or not _ref_matches_pointer(pending_ref, pointer):
            return DesktopSwitchDecision(
                "stop",
                error_code="DESKTOP_PUBLISH_INCOMPLETE",
                user_message="检测到未完成收尾的指针发布记录（指针未替换或摘要冲突），已拒绝启动。",
                pointer=pointer,
                pending_ref=pending_ref if isinstance(pending_ref, dict) else None,
            )
        target = pointer["target_identity"]
        key = target_identity_key(target)
        if isinstance(completed_rb, dict) and (
            completed_rb.get("reverted_switch_operation_id") == pointer["operation_id"]
        ):
            return DesktopSwitchDecision(
                "stop",
                error_code="DESKTOP_ROLLBACK_STATE_MISMATCH",
                user_message="检测到已回退完成记录与当前 PostgreSQL 指针冲突，已拒绝启动。",
                pointer=pointer,
                completed_ref=completed_rb,
            )
        if key in quarantined:
            return DesktopSwitchDecision(
                "stop",
                error_code="DESKTOP_TARGET_QUARANTINED",
                user_message="待恢复的数据库目标已被持久化隔离，禁止补完或启动。",
                pointer=pointer,
                pending_ref=pending_ref,
            )
        if (
            not isinstance(active, dict)
            or active.get("operation_id") != pointer["operation_id"]
            or active.get("kind") != "switch"
            or active.get("state") != OperationState.IN_PROGRESS.value
            or not _identities_equal(active.get("target_identity") or {}, target)
        ):
            return DesktopSwitchDecision(
                "stop",
                error_code="DESKTOP_PUBLISH_INCOMPLETE",
                user_message="待发布记录与在途操作记录不一致，已拒绝自动补完与启动。",
                pointer=pointer,
                pending_ref=pending_ref,
            )
        return DesktopSwitchDecision(
            "recoverable_publish",
            mode="postgres",
            error_code="DESKTOP_PUBLISH_INCOMPLETE",
            user_message="检测到完整一致的待发布指针，可安全补完发布记录后再启动。",
            pointer=pointer,
            pending_ref=pending_ref,
        )

    # 2. Pointer file exists and passed full v2 digest validation.
    if pointer is not None:
        if pointer.get("mode") == ROLLBACK_MODE:
            if env_requests_pg or resolved_endpoint is not None:
                return DesktopSwitchDecision(
                    "stop",
                    error_code="DESKTOP_ROLLBACK_CONFIG_CONFLICT",
                    user_message="当前桌面已受控回退到旧 SQLite，拒绝与 PostgreSQL 启动参数混用。",
                    pointer=pointer,
                )
            if active is not None or pending_bk is not None:
                return DesktopSwitchDecision(
                    "stop",
                    error_code="DESKTOP_OPERATION_UNFINISHED",
                    user_message="回退完成后检测到未决操作记录，已拒绝启动。",
                    pointer=pointer,
                )
            if not isinstance(completed_rb, dict) or not _rollback_ref_matches_pointer(
                completed_rb, pointer
            ):
                return DesktopSwitchDecision(
                    "stop",
                    error_code="DESKTOP_ROLLBACK_STATE_MISMATCH",
                    user_message="回退指针缺少匹配的回退完成记录或摘要不一致，已拒绝启动。",
                    pointer=pointer,
                )
            if manifest is not None and manifest:
                archived_id = pointer["archived_pg_target_identity"]
                if (
                    manifest.get("instance_id") != archived_id.get("instance_id")
                    or manifest.get("volume_name") != archived_id.get("volume_name")
                    or manifest.get("database_name") != archived_id.get("database_name")
                ):
                    return DesktopSwitchDecision(
                        "stop",
                        error_code="DESKTOP_ROLLBACK_CONFIG_CONFLICT",
                        user_message="本机 PG 实例清单与已归档回退记录不一致，已拒绝启动。",
                        pointer=pointer,
                    )
            return DesktopSwitchDecision(
                "start_rolled_back_legacy",
                mode="rolled_back_legacy",
                pointer=pointer,
                completed_ref=completed_rb,
            )

        target = pointer["target_identity"]
        key = target_identity_key(target)
        if isinstance(completed_rb, dict) and (
            completed_rb.get("reverted_switch_operation_id") == pointer["operation_id"]
        ):
            return DesktopSwitchDecision(
                "stop",
                error_code="DESKTOP_ROLLBACK_STATE_MISMATCH",
                user_message="检测到已回退完成记录与当前 PostgreSQL 指针冲突，已拒绝启动。",
                pointer=pointer,
                completed_ref=completed_rb,
            )
        if key in quarantined:
            return DesktopSwitchDecision(
                "stop",
                error_code="DESKTOP_TARGET_QUARANTINED",
                user_message="已登记的桌面数据库目标已被隔离，禁止启动且不会回落到旧 SQLite。",
                pointer=pointer,
            )
        if active is not None:
            return DesktopSwitchDecision(
                "stop",
                error_code="DESKTOP_OPERATION_UNFINISHED",
                user_message="检测到未完成的数据库操作，请先排查恢复后再启动。",
                pointer=pointer,
            )
        if not isinstance(completed, dict):
            return DesktopSwitchDecision(
                "stop",
                error_code="DESKTOP_SWITCH_RECORD_MISSING",
                user_message="运行指针缺少匹配的切换完成记录，已拒绝启动。",
                pointer=pointer,
            )
        if not _ref_matches_pointer(completed, pointer):
            return DesktopSwitchDecision(
                "stop",
                error_code="DESKTOP_SWITCH_RECORD_MISMATCH",
                user_message="运行指针与切换完成记录字段或摘要不一致，已拒绝启动。",
                pointer=pointer,
                completed_ref=completed,
            )
        if pending_bk is not None:
            if not _pending_backup_reg_matches(pending_bk, pointer):
                return DesktopSwitchDecision(
                    "stop",
                    error_code="DESKTOP_BACKUP_FINALIZATION_CONFLICT",
                    user_message="待登记恢复点与已发布运行指针不一致，已拒绝启动。",
                    pointer=pointer,
                    completed_ref=completed,
                )
            return DesktopSwitchDecision(
                "recoverable_finalization",
                mode="postgres",
                error_code="DESKTOP_BACKUP_FINALIZATION_PENDING",
                user_message="切换已完成指针发布但候选备份尚待正式登记，请先完成恢复收尾。",
                pointer=pointer,
                completed_ref=completed,
                pending_backup_registration=pending_bk,
            )
        if resolved_endpoint is not None:
            ep_key = target_identity_key(
                {
                    "instance_id": getattr(resolved_endpoint, "instance_id", ""),
                    "volume_name": getattr(resolved_endpoint, "volume_name", ""),
                    "database_name": getattr(resolved_endpoint, "database_name", ""),
                }
            )
            if ep_key in quarantined:
                return DesktopSwitchDecision(
                    "stop",
                    error_code="DESKTOP_TARGET_QUARANTINED",
                    user_message="解析到的桌面数据库目标已被隔离，已拒绝启动。",
                    pointer=pointer,
                )
            if not _endpoint_matches_identity(resolved_endpoint, target):
                return DesktopSwitchDecision(
                    "stop",
                    error_code="DESKTOP_POINTER_IDENTITY_MISMATCH",
                    user_message="当前数据库实例身份与已切换的桌面运行指针不一致，已拒绝启动。",
                    pointer=pointer,
                )
        return DesktopSwitchDecision(
            "start_postgres",
            mode="postgres",
            pointer=pointer,
            completed_ref=completed,
        )

    # 3. Pointer absent: strictly separate never-switched vs crash/quarantine/lost pointer.
    if completed_rb is not None:
        return DesktopSwitchDecision(
            "stop",
            error_code="DESKTOP_POINTER_MISSING_AFTER_ROLLBACK",
            user_message="该桌面目录存在回退完成记录但运行指针丢失，已拒绝自动回落启动。",
        )
    if completed is not None:
        return DesktopSwitchDecision(
            "stop",
            error_code="DESKTOP_POINTER_MISSING_AFTER_SWITCH",
            user_message="该桌面目录已完成 PostgreSQL 切换但运行指针丢失，已拒绝回落旧 SQLite。",
        )
    if quarantined:
        all_closed_pre_publish = all(
            isinstance(entry, dict) and entry.get("closed_pre_publish") is True
            for entry in quarantined.values()
        )
        if not all_closed_pre_publish or active is not None or manifest is not None:
            return DesktopSwitchDecision(
                "stop",
                error_code="DESKTOP_TARGET_QUARANTINED",
                user_message=(
                    "检测到已隔离的数据库切换记录且缺少有效运行指针，已拒绝回落旧 SQLite。"
                ),
            )
    if active is not None:
        return DesktopSwitchDecision(
            "stop",
            error_code="DESKTOP_OPERATION_UNFINISHED",
            user_message="检测到未完成的数据库切换操作，请先核查恢复后再启动。",
        )
    if manifest is not None:
        if not env_requests_pg:
            return DesktopSwitchDecision(
                "stop",
                error_code="DESKTOP_UNVERIFIED_INSTANCE_PRESENT",
                user_message=(
                    "检测到未完成切换验证的数据库实例清单，已拒绝启动且不会回落旧 SQLite。"
                ),
            )
        if manifest.get("origin") == "desktop_switch" or manifest.get("initialized") is not True:
            return DesktopSwitchDecision(
                "stop",
                error_code="DESKTOP_SWITCH_INCOMPLETE",
                user_message="检测到未完成的桌面切换实例，禁止当作已切换数据库启动。",
            )
        return DesktopSwitchDecision("start_b21_managed", mode="postgres")

    if env_requests_pg:
        return DesktopSwitchDecision("start_b21_managed", mode="postgres")
    return DesktopSwitchDecision("start_legacy", mode="never_switched")


def evaluate_desktop_startup_state(
    data_root: Path,
    *,
    resolved_endpoint: Any | None = None,
    env_requests_pg: bool = False,
) -> tuple[str, dict[str, Any] | None]:
    """Startup wrapper over the unified inspect_desktop_switch_state decision function."""
    decision = inspect_desktop_switch_state(
        data_root,
        resolved_endpoint=resolved_endpoint,
        env_requests_pg=env_requests_pg,
    )
    if decision.action == "start_legacy":
        return "never_switched", None
    if decision.action == "start_rolled_back_legacy":
        return "rolled_back_legacy", decision.pointer
    if decision.action == "start_b21_managed":
        return "postgres", None
    if decision.action == "start_postgres":
        return "postgres", decision.pointer
    raise DesktopPostgresError(
        decision.error_code or "DESKTOP_SWITCH_STATE_INVALID",
        decision.user_message or "桌面数据库切换状态无效，已拒绝启动。",
    )


def publish_runtime_pointer(
    data_root: Path,
    *,
    operation_id: str,
    target_identity: dict[str, Any],
    source_sqlite_sha256: str,
    source_wal_sha256: str | None,
    snapshot_sha256: str,
    switch_baseline: dict[str, Any],
    kb_runtime_relpath: str,
    backup_evidence: dict[str, Any],
    verification_evidence: dict[str, Any],
    pending_backup_registration: dict[str, Any] | None = None,
    requires_source_target_recheck: bool = False,
    _on_before_stage: Callable[[str], None] | None = None,
    _crash_after_stage: str | None = None,
    _crash_after_pointer_write: bool = False,
) -> dict[str, Any]:
    """Locked 3-phase atomic publish requiring explicit verified evidence (zero backfills)."""
    switched_at = _utc_now_iso()
    record = build_switch_record(
        operation_id=operation_id,
        switched_at=switched_at,
        target_identity=target_identity,
        source_sqlite_sha256=source_sqlite_sha256,
        source_wal_sha256=source_wal_sha256,
        snapshot_sha256=snapshot_sha256,
        switch_baseline=switch_baseline,
        kb_runtime_relpath=kb_runtime_relpath,
        backup_evidence=backup_evidence,
        verification_evidence=verification_evidence,
    )
    record_ref = build_switch_record_ref(record)
    bound_pending_bk: dict[str, Any] | None = None
    if pending_backup_registration is not None:
        if type(pending_backup_registration) is not dict:
            raise DesktopPostgresError(
                "DESKTOP_SWITCH_EVIDENCE_INVALID", "待登记候选备份元信息无效。"
            )
        bound_pending_bk = {
            **pending_backup_registration,
            "operation_id": operation_id,
            "record_digest": record["record_digest"],
            "batch_id": record["backup_evidence"]["batch_id"],
            "manifest_sha256": record["backup_evidence"]["manifest_sha256"],
        }
        if not _pending_backup_reg_matches(bound_pending_bk, record):
            raise DesktopPostgresError(
                "DESKTOP_SWITCH_EVIDENCE_INVALID", "待登记候选备份与切换记录不一致。"
            )

    with _acquire_switch_lock(data_root):
        state = load_operation_state(data_root)
        norm_target = _normalize_identity(target_identity)
        key = target_identity_key(norm_target)
        if key in state.get("quarantined_targets", {}):
            raise DesktopPostgresError(
                "DESKTOP_TARGET_QUARANTINED",
                "目标数据库已被持久化隔离，禁止发布运行指针。",
            )
        if state.get("pending_publish_record") is not None:
            raise DesktopPostgresError(
                "DESKTOP_PUBLISH_INCOMPLETE",
                "检测到未完成收尾的发布记录，拒绝覆盖。",
            )
        if state.get("pending_backup_registration") is not None:
            raise DesktopPostgresError(
                "DESKTOP_BACKUP_FINALIZATION_PENDING",
                "存在未完成正式登记的候选备份，拒绝开始新发布。",
            )
        active = state.get("active_operation")
        if not active or active.get("operation_id") != operation_id:
            raise DesktopPostgresError(
                "DESKTOP_OPERATION_NOT_FOUND",
                "未找到与发布请求匹配的在途切换操作，拒绝发布运行指针。",
            )
        if active.get("kind") != "switch":
            raise DesktopPostgresError(
                "DESKTOP_OPERATION_KIND_MISMATCH",
                "当前操作类型不是切换操作，拒绝发布运行指针。",
            )
        if active.get("state") != OperationState.IN_PROGRESS.value:
            raise DesktopPostgresError(
                "DESKTOP_OPERATION_STATE_INVALID",
                "当前切换操作状态无效或已隔离，拒绝发布运行指针。",
            )
        if not _identities_equal(active.get("target_identity") or {}, norm_target):
            raise DesktopPostgresError(
                "DESKTOP_OPERATION_TARGET_MISMATCH",
                "待发布目标身份与登记操作绑定的目标不一致，拒绝发布运行指针。",
            )

        prev_pointer_ref = None
        if _pointer_path(data_root).is_file():
            try:
                prev_ptr = read_runtime_pointer(data_root)
                if prev_ptr is not None:
                    prev_pointer_ref = build_switch_record_ref(prev_ptr)
            except DesktopPostgresError:
                prev_pointer_ref = None

        # Phase 1: persist pending publish intent referencing exact v2 record digest.
        if _on_before_stage is not None:
            _on_before_stage("intent")
        state["pending_publish_record"] = {
            "schema_version": SWITCH_RECORD_SCHEMA_VERSION,
            "record_ref": record_ref,
            "previous_pointer_ref": prev_pointer_ref,
            "pending_backup_registration": bound_pending_bk,
            "requires_source_target_recheck": bool(requires_source_target_recheck),
            "started_at": switched_at,
        }
        _save_operation_state(data_root, state)
        if _crash_after_stage == "intent":
            raise RuntimeError("SIMULATED_CRASH_AFTER_INTENT")

        # Phase 2: atomically write full v2 switch record to runtime-pointer.json.
        if _on_before_stage is not None:
            _on_before_stage("pointer")
        _atomic_write_json(_pointer_path(data_root), record)
        if _crash_after_stage == "pointer" or _crash_after_pointer_write:
            raise RuntimeError("SIMULATED_CRASH_AFTER_POINTER_WRITE")

        # Phase 3: atomically persist completed ref + pending backup registration in ONE write.
        if _on_before_stage is not None:
            _on_before_stage("completed")
        state["switch_completed_record"] = record_ref
        state["pending_backup_registration"] = bound_pending_bk
        state["pending_publish_record"] = None
        state["active_operation"] = None
        state.setdefault("history", []).append(
            {
                "event": "switch_published",
                "operation_id": operation_id,
                "target_key": key,
                "record_digest": record["record_digest"],
                "at": switched_at,
            }
        )
        _save_operation_state(data_root, state)
        if _crash_after_stage == "completed":
            raise RuntimeError("SIMULATED_CRASH_AFTER_COMPLETED")
        return record


def finalize_pending_backup_registration(
    data_root: Path,
    *,
    _instance_lock_held: bool = False,
    _crash_after_stage: str | None = None,
) -> dict[str, Any]:
    """Idempotently promote a verified switch candidate and clear pending registration mark."""
    from .services.pg_continuous_backup import promote_switch_candidate_backup

    root = Path(data_root).resolve()

    def _do_finalize() -> dict[str, Any]:
        with _acquire_switch_lock(root):
            decision = inspect_desktop_switch_state(root)
            state = load_operation_state(root)
            pending_bk = state.get("pending_backup_registration")
            if pending_bk is None:
                return {"status": "no_pending_backup"}
            if decision.action != "recoverable_finalization" or decision.pointer is None:
                raise DesktopPostgresError(
                    decision.error_code or "DESKTOP_BACKUP_FINALIZATION_CONFLICT",
                    decision.user_message or "待登记候选备份状态异常或冲突，拒绝晋升。",
                )
            backup_dir = root / ".backups"
            try:
                promo = promote_switch_candidate_backup(
                    backup_dir,
                    pending_bk,
                    _crash_after_stage=_crash_after_stage,
                )
            except DesktopPostgresError:
                raise
            except Exception as exc:
                msg = str(exc)
                if msg.startswith("SIMULATED_CRASH_"):
                    raise
                code = msg.split(":", 1)[0].strip() or "PG_BACKUP_PROMOTE_FAILED"
                raise DesktopPostgresError(
                    code[:80],
                    f"候选备份正式登记收尾失败（{code[:80]}），已保留现场待核查。",
                ) from exc

            state["pending_backup_registration"] = None
            state.setdefault("history", []).append(
                {
                    "event": "backup_finalized",
                    "operation_id": pending_bk.get("operation_id"),
                    "batch_id": pending_bk.get("batch_id"),
                    "at": _utc_now_iso(),
                }
            )
            _save_operation_state(root, state)
            return {
                "status": "backup_finalized",
                "operation_id": pending_bk.get("operation_id"),
                "batch_id": promo["batch_id"],
                "entry": promo["entry"],
            }

    if _instance_lock_held:
        return _do_finalize()
    with acquire_desktop_instance_lock(root):
        return _do_finalize()


async def _complete_locked_switch_recovery(
    root: Path,
    raw_src: Path,
    raw_kb: Path,
    resolved_target_url: str,
    initial_pointer: dict[str, Any],
    *,
    expected_operation_id: str | None = None,
    verify_target_fn: Callable[[dict[str, Any]], bool] | None = None,
    lock_timeout_ms: int = 2000,
    _on_after_pg_read: Callable[[], None] | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Verify PG target under SHARE locks, re-check source & both KBs, and commit completion."""
    from .sqlite_pg_migration import (
        MigrationDrillError,
        compute_kb_manifest_sha256,
        lock_and_read_pg_canonical_dataset,
        scan_kb_directory,
    )

    exp_target = initial_pointer["target_identity"]
    exp_dim = int(exp_target["embedding_dimension"])
    try:
        async with lock_and_read_pg_canonical_dataset(
            resolved_target_url,
            expected_dimension=exp_dim,
            lock_timeout_ms=lock_timeout_ms,
        ) as (actual_canonical, actual_pg_db):
            # Re-read state INSIDE locks before making any decision or write.
            decision_now = inspect_desktop_switch_state(root)
            state_now = load_operation_state(root)
            pending_now = state_now.get("pending_publish_record")
            if (
                decision_now.action != "recoverable_publish"
                or decision_now.pointer is None
                or type(pending_now) is not dict
                or decision_now.pointer["operation_id"] != initial_pointer["operation_id"]
                or decision_now.pointer["record_digest"] != initial_pointer["record_digest"]
            ):
                raise DesktopPostgresError(
                    decision_now.error_code or "DESKTOP_PUBLISH_INCOMPLETE",
                    decision_now.user_message or "恢复持锁重读时发现待发布状态已变化，已停下。",
                )
            ptr_now = decision_now.pointer
            if (
                expected_operation_id is not None
                and ptr_now["operation_id"] != expected_operation_id
            ):
                raise DesktopPostgresError(
                    "RECOVER_OPERATION_MISMATCH",
                    "指定操作编号与待恢复发布操作编号不一致，已拒绝补完。",
                )
            bound_pending_bk = pending_now.get("pending_backup_registration")
            if (
                expected_operation_id is not None
                and isinstance(bound_pending_bk, dict)
                and bound_pending_bk.get("operation_id") != expected_operation_id
            ):
                raise DesktopPostgresError(
                    "RECOVER_OPERATION_MISMATCH",
                    "指定操作编号与待登记备份归属不一致，已拒绝补完。",
                )
            _verify_final_target_dataset(
                actual_canonical,
                ptr_now["switch_baseline"],
                actual_pg_db=actual_pg_db,
                expected_pg_db=ptr_now["target_identity"]["database_name"],
                root=root,
                expected_identity=ptr_now["target_identity"],
            )
            if verify_target_fn is not None and not bool(verify_target_fn(ptr_now)):
                raise DesktopPostgresError(
                    "DESKTOP_RECOVERY_DRIFT_UNVERIFIED",
                    "目标库附加核验未通过，已拒绝补完并保留现场。",
                )
            if _on_after_pg_read is not None:
                _on_after_pg_read()

            # Re-verify source SQLite main+WAL, original KB & managed frozen KB right before write.
            if _path_has_link_or_junction(raw_src) or not raw_src.resolve().is_file():
                raise DesktopPostgresError(
                    "DESKTOP_RECOVERY_DRIFT_UNVERIFIED",
                    "恢复期间源 SQLite 文件身份异常或缺失，已拒绝补完并保留现场。",
                )
            src_fp = _source_sqlite_fingerprint(raw_src.resolve())
            src_ev = ptr_now["source_evidence"]
            if src_fp != (src_ev["source_sqlite_sha256"], src_ev["source_wal_sha256"]):
                raise DesktopPostgresError(
                    "DESKTOP_RECOVERY_DRIFT_UNVERIFIED",
                    "恢复期间检测到源 SQLite 主文件或 WAL 已变化，已拒绝补完并保留现场。",
                )
            if _path_has_link_or_junction(raw_kb) or not raw_kb.resolve().is_dir():
                raise DesktopPostgresError(
                    "DESKTOP_RECOVERY_DRIFT_UNVERIFIED",
                    "恢复期间原始知识库目录异常或缺失，已拒绝补完并保留现场。",
                )
            expected_kb_sha = ptr_now["kb_evidence"]["kb_manifest_sha256"]
            orig_kb_sha = compute_kb_manifest_sha256(scan_kb_directory(raw_kb.resolve()))
            if orig_kb_sha != expected_kb_sha:
                raise DesktopPostgresError(
                    "DESKTOP_RECOVERY_DRIFT_UNVERIFIED",
                    "恢复期间检测到原始知识库清单已变化，已拒绝补完并保留现场。",
                )
            managed_kb_dir = resolve_managed_kb_dir(root, ptr_now)
            managed_kb_sha = compute_kb_manifest_sha256(scan_kb_directory(managed_kb_dir))
            if managed_kb_sha != expected_kb_sha:
                raise DesktopPostgresError(
                    "DESKTOP_RECOVERY_DRIFT_UNVERIFIED",
                    "恢复期间检测到受管运行知识库副本已变化，已拒绝补完并保留现场。",
                )

            ref = build_switch_record_ref(ptr_now)
            bound_pending_bk = pending_now.get("pending_backup_registration")
            with _acquire_switch_lock(root):
                state_commit = load_operation_state(root)
                state_commit["switch_completed_record"] = ref
                state_commit["pending_backup_registration"] = bound_pending_bk
                state_commit["pending_publish_record"] = None
                state_commit["active_operation"] = None
                state_commit.setdefault("history", []).append(
                    {
                        "event": "publish_recovered",
                        "operation_id": ref["operation_id"],
                        "record_digest": ref["record_digest"],
                        "at": _utc_now_iso(),
                    }
                )
                _save_operation_state(root, state_commit)
            return ref, bound_pending_bk
    except MigrationDrillError as exc:
        raise DesktopPostgresError(exc.code, exc.summary) from exc


def _promote_pending_backup_under_switch_lock(
    root: Path,
    operation_id: str,
    pending_bk: dict[str, Any],
    *,
    _crash_after_stage: str | None = None,
) -> dict[str, Any]:
    from .services.pg_continuous_backup import promote_switch_candidate_backup

    with _acquire_switch_lock(root):
        state = load_operation_state(root)
        try:
            promo = promote_switch_candidate_backup(
                root / ".backups",
                pending_bk,
                _crash_after_stage=_crash_after_stage,
            )
        except DesktopPostgresError:
            raise
        except Exception as exc:
            msg = str(exc)
            if msg.startswith("SIMULATED_CRASH_"):
                raise
            code = msg.split(":", 1)[0].strip() or "PG_BACKUP_PROMOTE_FAILED"
            raise DesktopPostgresError(
                code[:80],
                f"发布恢复后候选备份登记失败（{code[:80]}），已保留现场待核查。",
            ) from exc
        state["pending_backup_registration"] = None
        state.setdefault("history", []).append(
            {
                "event": "backup_finalized",
                "operation_id": operation_id,
                "batch_id": promo["batch_id"],
                "at": _utc_now_iso(),
            }
        )
        _save_operation_state(root, state)
        return promo


def _recover_incomplete_publish_under_instance_lock(
    root: Path,
    *,
    expected_operation_id: str | None = None,
    source_sqlite_path: Path | None = None,
    kb_dir: Path | None = None,
    target_url: str | None = None,
    pg_manager: DesktopPostgresManager | None = None,
    verify_target_fn: Callable[[dict[str, Any]], bool] | None = None,
    lock_timeout_ms: int = 2000,
    _on_after_pg_read: Callable[[], None] | None = None,
    _crash_after_stage: str | None = None,
) -> dict[str, Any]:
    """Run recovery while caller holds instance.lock; never re-acquire instance.lock."""
    from concurrent.futures import ThreadPoolExecutor

    decision = inspect_desktop_switch_state(root)
    state = load_operation_state(root)
    pending = state.get("pending_publish_record")
    pending_bk = state.get("pending_backup_registration")

    def _assert_op_id(actual_op_id: Any, *, label: str = "当前待恢复操作") -> None:
        if expected_operation_id is not None and actual_op_id != expected_operation_id:
            raise DesktopPostgresError(
                "RECOVER_OPERATION_MISMATCH",
                f"指定操作编号与{label}编号不一致，已拒绝推进发布或登记。",
            )

    if decision.action == "start_postgres" and pending is None and pending_bk is None:
        op_id = (decision.pointer or {}).get("operation_id")
        _assert_op_id(op_id, label="已完成切换记录")
        return {"status": "already_finalized", "operation_id": op_id}

    if decision.action == "recoverable_finalization" and decision.pointer is not None:
        _assert_op_id(decision.pointer.get("operation_id"), label="待登记切换指针")
        if isinstance(pending_bk, dict):
            _assert_op_id(pending_bk.get("operation_id"), label="待登记候选备份")
        promo = _promote_pending_backup_under_switch_lock(
            root,
            decision.pointer["operation_id"],
            pending_bk,  # type: ignore[arg-type]
            _crash_after_stage=_crash_after_stage,
        )
        return {
            "status": "finalized",
            "operation_id": decision.pointer["operation_id"],
            "backup_batch_id": promo["batch_id"],
        }

    if decision.action == "recoverable_publish" and decision.pointer is not None:
        assert isinstance(pending, dict)
        _assert_op_id(decision.pointer.get("operation_id"), label="待发布指针")
        pref = pending.get("record_ref")
        if isinstance(pref, dict):
            _assert_op_id(pref.get("operation_id"), label="待发布意图")
        active_op = state.get("active_operation")
        if isinstance(active_op, dict):
            _assert_op_id(active_op.get("operation_id"), label="在途切换操作")
        if isinstance(pending.get("pending_backup_registration"), dict):
            _assert_op_id(
                pending["pending_backup_registration"].get("operation_id"),
                label="待登记候选备份",
            )
        need_recheck = bool(pending.get("requires_source_target_recheck"))
        if need_recheck:
            if source_sqlite_path is None or kb_dir is None:
                raise DesktopPostgresError(
                    "DESKTOP_RECOVERY_DRIFT_UNVERIFIED",
                    "指针已写但缺少源 SQLite 或原始知识库路径，已停下保留现场。",
                )
            raw_src = Path(source_sqlite_path)
            raw_kb = Path(kb_dir)
            ptr = decision.pointer
            exp_target = ptr["target_identity"]
            resolved_url = target_url
            if resolved_url is None:
                mgr = pg_manager or DesktopPostgresManager(root)
                ep = mgr.ensure_ready(
                    embedding_backend=str(exp_target["embedding_backend"]),
                    embedding_dimension=int(exp_target["embedding_dimension"]),
                )
                if not _endpoint_matches_identity(ep, exp_target):
                    raise DesktopPostgresError(
                        "DESKTOP_POINTER_IDENTITY_MISMATCH",
                        "恢复解析到的 PostgreSQL 实例身份与运行指针不一致，已保留现场。",
                    )
                resolved_url = ep.render_url()

            # Fixed lock order: instance.lock (held) -> SQLite -> PG SHARE -> switch.lock -> backup.
            with _hold_sqlite_write_reservation(raw_src):
                coro = _complete_locked_switch_recovery(
                    root,
                    raw_src,
                    raw_kb,
                    resolved_url,
                    ptr,
                    expected_operation_id=expected_operation_id,
                    verify_target_fn=verify_target_fn,
                    lock_timeout_ms=lock_timeout_ms,
                    _on_after_pg_read=_on_after_pg_read,
                )
                try:
                    asyncio.get_running_loop()
                except RuntimeError:
                    ref, bound_pending_bk = asyncio.run(coro)
                else:
                    with ThreadPoolExecutor(max_workers=1) as pool_ex:
                        ref, bound_pending_bk = pool_ex.submit(lambda: asyncio.run(coro)).result()

            if bound_pending_bk is not None:
                _promote_pending_backup_under_switch_lock(
                    root,
                    ref["operation_id"],
                    bound_pending_bk,
                    _crash_after_stage=_crash_after_stage,
                )
            return {"status": "finalized", "operation_id": ref["operation_id"]}

        # Legacy unit-test synthetic publish without requires_source_target_recheck.
        with _acquire_switch_lock(root):
            state_sync = load_operation_state(root)
            dec_sync = inspect_desktop_switch_state(root)
            if dec_sync.action != "recoverable_publish" or dec_sync.pointer is None:
                raise DesktopPostgresError(
                    dec_sync.error_code or "DESKTOP_PUBLISH_INCOMPLETE",
                    dec_sync.user_message or "待发布状态在持锁复核时发生变化，已停下。",
                )
            _assert_op_id(dec_sync.pointer.get("operation_id"), label="待发布指针")
            pending_sync = state_sync.get("pending_publish_record") or {}
            ref = build_switch_record_ref(dec_sync.pointer)
            bound_pending_bk = pending_sync.get("pending_backup_registration")
            state_sync["switch_completed_record"] = ref
            state_sync["pending_backup_registration"] = bound_pending_bk
            state_sync["pending_publish_record"] = None
            state_sync["active_operation"] = None
            state_sync.setdefault("history", []).append(
                {
                    "event": "publish_recovered",
                    "operation_id": ref["operation_id"],
                    "record_digest": ref["record_digest"],
                    "at": _utc_now_iso(),
                }
            )
            _save_operation_state(root, state_sync)
        if bound_pending_bk is not None:
            _promote_pending_backup_under_switch_lock(
                root,
                ref["operation_id"],
                bound_pending_bk,
                _crash_after_stage=_crash_after_stage,
            )
        return {"status": "finalized", "operation_id": ref["operation_id"]}

    with _acquire_switch_lock(root):
        state = load_operation_state(root)
        pending = state.get("pending_publish_record")
        pending_bk = state.get("pending_backup_registration")
        if pending is None:
            if decision.action == "stop" and pending_bk is not None:
                raise DesktopPostgresError(
                    decision.error_code or "DESKTOP_BACKUP_FINALIZATION_CONFLICT",
                    decision.user_message or "待登记候选备份状态冲突，已停下保留现场。",
                )
            return {"status": "idle"}

        pending_ref = pending.get("record_ref") if isinstance(pending, dict) else None
        if isinstance(pending_ref, dict):
            _assert_op_id(pending_ref.get("operation_id"), label="待发布意图")
        prev_ref = pending.get("previous_pointer_ref") if isinstance(pending, dict) else None
        ptr_exists = _pointer_path(root).exists()
        if not ptr_exists:
            state["pending_publish_record"] = None
            _save_operation_state(root, state)
            return {"status": "rolled_back_intent", "old_pointer_preserved": False}

        if isinstance(prev_ref, dict) and decision.pointer is not None:
            if _ref_matches_pointer(prev_ref, decision.pointer):
                state["pending_publish_record"] = None
                _save_operation_state(root, state)
                return {"status": "rolled_back_intent", "old_pointer_preserved": True}

        if isinstance(pending_ref, dict) and isinstance(pending_ref.get("target_identity"), dict):
            pt = pending_ref["target_identity"]
            if all(pt.get(k) for k in REQUIRED_IDENTITY_KEYS):
                key = target_identity_key(pt)
                state.setdefault("quarantined_targets", {})[key] = {
                    "reason_code": "PUBLISH_CONFLICT",
                    "recorded_at": _utc_now_iso(),
                    "operation_id": pending_ref.get("operation_id"),
                    "target_identity": _normalize_identity(pt),
                }
                _save_operation_state(root, state)
        raise DesktopPostgresError(
            "DESKTOP_TARGET_QUARANTINED",
            "发布恢复期间发现指针与操作日志冲突，已隔离目标禁止启动。",
        )


def recover_incomplete_publish(
    data_root: Path,
    *,
    expected_operation_id: str | None = None,
    source_sqlite_path: Path | None = None,
    kb_dir: Path | None = None,
    target_url: str | None = None,
    pg_manager: DesktopPostgresManager | None = None,
    verify_target_fn: Callable[[dict[str, Any]], bool] | None = None,
    lock_timeout_ms: int = 2000,
    _on_after_pg_read: Callable[[], None] | None = None,
    _crash_after_stage: str | None = None,
) -> dict[str, Any]:
    """Idempotent recovery under fixed lock order: instance -> SQLite -> PG -> switch -> backup."""
    root = Path(data_root).resolve()
    with acquire_desktop_instance_lock(root):
        return _recover_incomplete_publish_under_instance_lock(
            root,
            expected_operation_id=expected_operation_id,
            source_sqlite_path=source_sqlite_path,
            kb_dir=kb_dir,
            target_url=target_url,
            pg_manager=pg_manager,
            verify_target_fn=verify_target_fn,
            lock_timeout_ms=lock_timeout_ms,
            _on_after_pg_read=_on_after_pg_read,
            _crash_after_stage=_crash_after_stage,
        )


def evaluate_rollback_safety(
    switch_baseline: dict[str, Any],
    current_stats: dict[str, Any],
) -> dict[str, Any]:
    """Require complete 18-table counts, content_digest, and kb_manifest_sha256 before rollback."""
    ok_base, reason_base = _validate_baseline_structure(switch_baseline)
    ok_curr, reason_curr = _validate_baseline_structure(current_stats)
    if not ok_base or not ok_curr:
        return {
            "safe_to_repoint_old_sqlite": False,
            "reason_code": reason_base if not ok_base else reason_curr,
            "changed_tables": [],
            "digest_changed": False,
            "kb_changed": False,
            "action": (
                "回退核对证据不完整（缺少完整 18 表计数、内容摘要或知识库摘要），"
                "禁止直接回指旧 SQLite。"
            ),
        }

    base_counts = switch_baseline["table_counts"]
    curr_counts = current_stats["table_counts"]
    changed_tables = [
        table
        for table in sorted(set(base_counts) | set(curr_counts))
        if int(base_counts.get(table, 0)) != int(curr_counts.get(table, 0))
    ]
    digest_changed = switch_baseline["content_digest"] != current_stats["content_digest"]
    kb_changed = switch_baseline["kb_manifest_sha256"] != current_stats["kb_manifest_sha256"]

    if changed_tables:
        return {
            "safe_to_repoint_old_sqlite": False,
            "reason_code": "NEW_WRITES_DETECTED",
            "changed_tables": changed_tables,
            "digest_changed": digest_changed,
            "kb_changed": kb_changed,
            "action": "检测到相对切换基线的新增或删除行，严禁直接回指旧 SQLite 快照。",
        }
    if digest_changed:
        return {
            "safe_to_repoint_old_sqlite": False,
            "reason_code": "CONTENT_MUTATED_DETECTED",
            "changed_tables": [],
            "digest_changed": True,
            "kb_changed": kb_changed,
            "action": "行数未变但业务内容/归属/附件摘要已变化，严禁直接回指旧 SQLite 快照。",
        }
    if kb_changed:
        return {
            "safe_to_repoint_old_sqlite": False,
            "reason_code": "KB_MUTATED_DETECTED",
            "changed_tables": [],
            "digest_changed": False,
            "kb_changed": True,
            "action": "知识库目录清单摘要已变化，严禁直接回指旧 SQLite 快照。",
        }
    return {
        "safe_to_repoint_old_sqlite": True,
        "reason_code": "NO_NEW_WRITES",
        "changed_tables": [],
        "digest_changed": False,
        "kb_changed": False,
        "action": "完整 18 表计数、内容摘要与知识库摘要均与切换基线一致。",
    }


def _build_probe_backend_from_spec(
    spec: dict[str, Any],
    *,
    embedding_backend: str,
    embedding_dimension: int,
    expected_signature: str,
) -> Any:
    """Build deterministic embedding probe backend from explicit verify_spec (no fake default)."""
    vectors_map = spec.get("probe_vectors_by_query")
    if not isinstance(vectors_map, dict) or not vectors_map:
        raise DesktopPostgresError(
            "SWITCH_PRECHECK_INVALID",
            "缺少有效的检索探针向量配置（probe_vectors_by_query 或 embedding_probe_backend）。",
        )

    class _SpecProbeBackend:
        name = embedding_backend
        signature = expected_signature
        semantic_trust_floor = float(spec.get("semantic_trust_floor", 0.0))

        async def embed_async(self, texts: list[str]) -> list[list[float]]:
            from .services.rag import RAGService

            normalized_map: dict[str, Any] = {}
            for k, v in vectors_map.items():
                norm_k = RAGService.query_terms(str(k))[0]
                normalized_map[norm_k] = v

            out: list[list[float]] = []
            for text in texts:
                raw = vectors_map.get(text)
                if raw is None:
                    raw = normalized_map.get(text)
                if raw is None:
                    raise DesktopPostgresError(
                        "SWITCH_PRECHECK_INVALID",
                        f"探针向量配置缺少查询词条目（len={len(text)}）。",
                    )
                if isinstance(raw, list):
                    vec = [float(x) for x in raw]
                elif isinstance(raw, dict):
                    vec = [0.0] * int(raw.get("dim", embedding_dimension))
                    for idx_str, val in (raw.get("values") or {}).items():
                        vec[int(idx_str)] = float(val)
                else:
                    raise DesktopPostgresError(
                        "SWITCH_PRECHECK_INVALID",
                        "探针向量条目格式无效。",
                    )
                if len(vec) != embedding_dimension:
                    raise DesktopPostgresError(
                        "SWITCH_PRECHECK_INVALID",
                        f"探针向量维度不匹配（期望 {embedding_dimension}）。",
                    )
                out.append(vec)
            return out

    return _SpecProbeBackend()


def _validate_verify_spec(
    verify_spec: dict[str, Any] | None,
    *,
    embedding_backend: str,
    embedding_dimension: int,
    expected_signature: str,
    has_probe_backend: bool,
) -> dict[str, Any]:
    if not isinstance(verify_spec, dict):
        raise DesktopPostgresError(
            "SWITCH_PRECHECK_INVALID",
            "缺少切换验证规格（verify_spec），在创建数据库实例前已拒绝。",
        )
    required_str = (
        "username",
        "password_env",
        "conv_id",
        "authorized_user_id",
        "unauthorized_user_id",
        "restricted_doc_id",
        "disabled_chunk_id",
    )
    missing = [k for k in required_str if not str(verify_spec.get(k) or "").strip()]
    if missing:
        raise DesktopPostgresError(
            "SWITCH_PRECHECK_INVALID",
            f"切换验证规格缺少必需字段（{', '.join(missing)}），已拒绝创建实例。",
        )
    pw_env = str(verify_spec["password_env"])
    if not os.environ.get(pw_env):
        raise DesktopPostgresError(
            "SWITCH_PRECHECK_INVALID",
            f"未提供验证账号口令环境变量 {pw_env}，已拒绝创建实例。",
        )
    unauth_user = str(verify_spec.get("unauthorized_username") or "").strip()
    unauth_pw_env = str(verify_spec.get("unauthorized_password_env") or "").strip()
    if unauth_user and (not unauth_pw_env or not os.environ.get(unauth_pw_env)):
        raise DesktopPostgresError(
            "SWITCH_PRECHECK_INVALID",
            f"未提供越权对照账号口令环境变量 {unauth_pw_env or '<unset>'}，已拒绝创建实例。",
        )
    queries = verify_spec.get("rag_queries")
    if not isinstance(queries, list) or not queries or not all(str(q).strip() for q in queries):
        raise DesktopPostgresError(
            "SWITCH_PRECHECK_INVALID",
            "切换验证规格缺少非空固定查询列表（rag_queries），已拒绝创建实例。",
        )
    exp_msgs = verify_spec.get("expected_message_ids")
    if not isinstance(exp_msgs, list) or not exp_msgs:
        raise DesktopPostgresError(
            "SWITCH_PRECHECK_INVALID",
            "切换验证规格缺少 expected_message_ids，已拒绝创建实例。",
        )
    if not has_probe_backend:
        _build_probe_backend_from_spec(
            verify_spec,
            embedding_backend=embedding_backend,
            embedding_dimension=embedding_dimension,
            expected_signature=expected_signature,
        )
    return verify_spec


def _validate_common_paths_and_space(
    root: Path,
    src_path: Path,
    kb_path: Path,
    *,
    extra_forbidden_dirs: tuple[Path, ...] = (),
    forbid_repo_root: bool = True,
    forbid_repo_root_sqlite: bool = True,
    min_free_bytes_multiplier: int = 3,
    disk_usage_fn: Callable[[Path], Any] | None = None,
) -> None:
    """Shared fail-closed path, symlink/junction, overlap, and free disk space validation."""
    # Check symlinks & Windows junctions on RAW paths BEFORE resolving aliases.
    for raw_item, label in (
        (root, "数据根目录"),
        (src_path, "源 SQLite 文件"),
        (kb_path, "源知识库目录"),
    ):
        if _path_has_link_or_junction(raw_item):
            raise DesktopPostgresError(
                "SWITCH_PRECHECK_INVALID",
                f"安全限制：{label}含符号链接或目录联接，已拒绝创建实例。",
            )
    for managed_name in (".desktop", ".backups", MANAGED_KB_PARENT_DIR):
        raw_sub = root / managed_name
        if _is_link_or_junction(raw_sub):
            raise DesktopPostgresError(
                "SWITCH_PRECHECK_INVALID",
                f"安全限制：受管子目录 {managed_name} 不得为符号链接或目录联接。",
            )

    root_res = root.resolve()
    src_res = src_path.resolve()
    kb_res = kb_path.resolve()
    repo_root = _ROOT.resolve()
    if forbid_repo_root and root_res == repo_root:
        raise DesktopPostgresError(
            "SWITCH_PRECHECK_INVALID",
            "安全限制：拒绝在默认仓库根目录执行隔离切换。",
        )
    if not src_res.is_file() or not kb_res.is_dir():
        raise DesktopPostgresError(
            "SWITCH_PRECHECK_INVALID",
            "源 SQLite 文件或知识库目录不存在，已拒绝创建实例。",
        )
    if forbid_repo_root_sqlite and src_res.parent == repo_root:
        raise DesktopPostgresError(
            "SWITCH_PRECHECK_INVALID",
            "安全限制：拒绝直接操作仓库根目录下的数据库文件作为切换源。",
        )
    if kb_res == root_res:
        raise DesktopPostgresError(
            "SWITCH_PRECHECK_INVALID",
            "安全限制：源知识库目录不得等同于数据根目录。",
        )
    for forbidden_kb in extra_forbidden_dirs:
        fb_resolved = forbidden_kb.resolve()
        if (
            kb_res == fb_resolved
            or kb_res.is_relative_to(fb_resolved)
            or fb_resolved.is_relative_to(kb_res)
        ):
            raise DesktopPostgresError(
                "SWITCH_PRECHECK_INVALID",
                "安全限制：拒绝与禁止重叠的内置目录发生包含关系。",
            )
    # Bidirectional isolation between KB and staging/backup/managed directories.
    for managed_sub in (
        root_res / ".desktop",
        root_res / ".backups",
        root_res / MANAGED_KB_PARENT_DIR,
    ):
        ms_resolved = managed_sub.resolve()
        if (
            ms_resolved == kb_res
            or ms_resolved.is_relative_to(kb_res)
            or kb_res.is_relative_to(ms_resolved)
        ):
            raise DesktopPostgresError(
                "SWITCH_PRECHECK_INVALID",
                "源知识库目录不得与工作目录、备份目录或受管目录相互包含。",
            )
        if src_res.is_relative_to(ms_resolved):
            raise DesktopPostgresError(
                "SWITCH_PRECHECK_INVALID",
                "源 SQLite 文件不得位于工作目录、备份目录或受管目录内部。",
            )
    if src_res.is_relative_to(kb_res):
        raise DesktopPostgresError(
            "SWITCH_PRECHECK_INVALID",
            "源 SQLite 文件不得位于源知识库目录内部。",
        )

    # Estimate required temporary disk space before provisioning Docker or copying KB.
    src_size = src_res.stat().st_size
    wal_path = Path(f"{src_res}-wal")
    wal_size = wal_path.stat().st_size if wal_path.is_file() else 0
    kb_size = sum(
        p.stat().st_size for p in kb_res.rglob("*") if p.is_file() and not _is_link_or_junction(p)
    )
    required_bytes = max(1, (src_size + wal_size + kb_size) * min_free_bytes_multiplier)
    usage_fn = disk_usage_fn or shutil.disk_usage
    free_bytes = int(usage_fn(root_res).free)
    if free_bytes < required_bytes:
        raise DesktopPostgresError(
            "SWITCH_INSUFFICIENT_DISK_SPACE",
            f"目录可用磁盘空间不足（需要至少 {required_bytes} 字节，可用 {free_bytes} 字节）。",
        )


def _validate_isolated_paths_and_space(
    root: Path,
    src_path: Path,
    kb_path: Path,
    *,
    min_free_bytes_multiplier: int = 3,
    disk_usage_fn: Callable[[Path], Any] | None = None,
) -> None:
    repo_root = _ROOT.resolve()
    _validate_common_paths_and_space(
        root,
        src_path,
        kb_path,
        extra_forbidden_dirs=(repo_root / "knowledge_base", repo_root / "本地文档"),
        forbid_repo_root=True,
        forbid_repo_root_sqlite=True,
        min_free_bytes_multiplier=min_free_bytes_multiplier,
        disk_usage_fn=disk_usage_fn,
    )


@contextmanager
def _hold_sqlite_write_reservation(src_path: Path, *, yield_connection: bool = False):
    """Hold BEGIN IMMEDIATE via encoded URI mode=rw; NEVER falls back to unlocked proceed."""
    if _path_has_link_or_junction(src_path):
        raise DesktopPostgresError(
            "SWITCH_PRECHECK_INVALID",
            "源 SQLite 文件为非法符号链接或目录联接，已拒绝建立写保留锁。",
        )
    resolved = src_path.resolve()
    if not resolved.is_file():
        raise DesktopPostgresError(
            "SWITCH_PRECHECK_INVALID",
            "源 SQLite 文件不存在，已拒绝建立写保留锁。",
        )
    guard: sqlite3.Connection | None = None
    try:
        guard = sqlite3.connect(f"{resolved.as_uri()}?mode=rw", uri=True, timeout=0)
        if hasattr(sqlite3, "SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE"):
            guard.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
        rows = guard.execute("PRAGMA database_list").fetchall()
        main_file = next((row[2] for row in rows if row[1] == "main"), "")
        if not main_file or not os.path.samefile(main_file, resolved):
            raise DesktopPostgresError(
                "SOURCE_FILE_IDENTITY_MISMATCH",
                "写保留连接实际打开文件与指定源路径不一致，已中止切换。",
            )
        guard.execute("BEGIN IMMEDIATE")
    except DesktopPostgresError:
        if guard is not None:
            try:
                guard.close()
            except Exception:
                pass
        raise
    except sqlite3.OperationalError as exc:
        if guard is not None:
            try:
                guard.close()
            except Exception:
                pass
        lower = str(exc).lower()
        if "readonly" in lower or "read-only" in lower:
            raise DesktopPostgresError(
                "SWITCH_WRITE_RESERVATION_UNAVAILABLE",
                "源 SQLite 文件只读或无法建立写保留锁，已默认拒绝自动切换。",
            ) from exc
        raise DesktopPostgresError(
            "SWITCH_BLOCKED_SOURCE_ACTIVE",
            "源 SQLite 仍存在并发写入锁，已拒绝拍摄快照与继续切换。",
        ) from exc
    try:
        yield guard if yield_connection else True
    finally:
        if guard is not None:
            try:
                if guard.in_transaction:
                    guard.rollback()
            except Exception:
                pass
            try:
                guard.close()
            except Exception:
                pass


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _verify_switched_desktop_app_readback(
    data_root: Path,
    endpoint: Any,
    verify_spec: dict[str, Any],
    *,
    managed_kb_dir: Path | None = None,
) -> ProbeReadbackResult:
    """Spawn desktop_server.py and return exact in-memory login receipts (never raw cookies)."""
    import httpx

    from .services.auth import COOKIE_NAME, token_hash

    port = _pick_free_port()
    token = secrets.token_hex(12)
    stop_req = _desktop_dir(data_root) / "service-stop.request"
    stop_req.unlink(missing_ok=True)
    username = str(verify_spec["username"])
    password = os.environ[str(verify_spec["password_env"])]
    conv_id = str(verify_spec["conv_id"])
    expected_msg_ids = [str(mid) for mid in verify_spec["expected_message_ids"]]
    att_name = verify_spec.get("expected_attachment_filename")
    att_sha = verify_spec.get("expected_attachment_sha256")
    unauth_user = str(verify_spec.get("unauthorized_username") or "").strip()
    unauth_pw = (
        os.environ[str(verify_spec["unauthorized_password_env"])] if unauth_user else ""
    )

    env = os.environ.copy()
    env.pop("SUPPORT_AGENT_ALLOW_LEGACY_SQLITE", None)
    env["SUPPORT_AGENT_DATA_DIR"] = str(data_root)
    env["SUPPORT_AGENT_DESKTOP_PG"] = "1"
    env["DATABASE_URL"] = endpoint.render_url()
    env["AUTO_CREATE_SCHEMA"] = "false"
    env["EMBEDDING_BACKEND"] = str(endpoint.embedding_backend)
    env["EMBEDDING_DIMENSION"] = str(endpoint.embedding_dimension)
    env["AUTH_ENABLED"] = "true"
    env["KNOWLEDGE_ACCESS_ENABLED"] = "true"
    env["AUTOMATIC_BACKUP_ENABLED"] = "false"
    if managed_kb_dir is not None:
        env["KNOWLEDGE_BASE_DIR"] = str(managed_kb_dir)
        env["SUPPORT_AGENT_MANAGED_KB_DIR"] = str(managed_kb_dir)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONPATH"] = os.pathsep.join([str(_ROOT / "src"), str(_ROOT / ".localdeps")])

    proc = subprocess.Popen(
        [
            sys.executable,
            "-u",
            str(_ROOT / "scripts" / "desktop_server.py"),
            "--port",
            str(port),
            "--token",
            token,
            "--parent",
            str(os.getpid()),
        ],
        cwd=str(data_root),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
        text=True,
    )
    receipts: list[ProbeLoginReceipt] = []
    try:
        base_url = f"http://127.0.0.1:{port}"
        ready = False
        for _ in range(60):
            if proc.poll() is not None:
                return ProbeReadbackResult(ok=False)
            try:
                with urllib.request.urlopen(f"{base_url}/ready", timeout=2) as resp:
                    if resp.status == 200:
                        ready = True
                        break
            except Exception:
                time.sleep(0.5)
        if not ready:
            return ProbeReadbackResult(ok=False)

        with httpx.Client(base_url=base_url, timeout=10.0) as client:
            t_start = datetime.now(UTC)
            login = client.post("/auth/login", json={"username": username, "password": password})
            t_end = datetime.now(UTC)
            if login.status_code != 200:
                return ProbeReadbackResult(ok=False)
            raw_cookie = login.cookies.get(COOKIE_NAME)
            uid = str(login.json().get("user_id") or "")
            if not raw_cookie or not uid:
                return ProbeReadbackResult(ok=False)
            receipts.append(
                ProbeLoginReceipt(
                    username=username,
                    user_id=uid,
                    token_hash=token_hash(raw_cookie),
                    started_at=t_start,
                    finished_at=t_end,
                )
            )
            sess = client.get(f"/sessions/{conv_id}")
            if sess.status_code != 200:
                return ProbeReadbackResult(ok=False)
            got_ids = [str(m["id"]) for m in sess.json().get("messages", [])]
            if got_ids != expected_msg_ids:
                return ProbeReadbackResult(ok=False)
            if att_name and att_sha:
                att = client.get(f"/sessions/{conv_id}/attachments", params={"filename": att_name})
                if att.status_code != 200:
                    return ProbeReadbackResult(ok=False)
                if hashlib.sha256(att.content).hexdigest() != att_sha:
                    return ProbeReadbackResult(ok=False)
        if unauth_user and unauth_pw:
            with httpx.Client(base_url=base_url, timeout=10.0) as other_client:
                t_start = datetime.now(UTC)
                lo = other_client.post(
                    "/auth/login", json={"username": unauth_user, "password": unauth_pw}
                )
                t_end = datetime.now(UTC)
                if lo.status_code != 200:
                    return ProbeReadbackResult(ok=False)
                raw_cookie2 = lo.cookies.get(COOKIE_NAME)
                uid2 = str(lo.json().get("user_id") or "")
                if not raw_cookie2 or not uid2:
                    return ProbeReadbackResult(ok=False)
                receipts.append(
                    ProbeLoginReceipt(
                        username=unauth_user,
                        user_id=uid2,
                        token_hash=token_hash(raw_cookie2),
                        started_at=t_start,
                        finished_at=t_end,
                    )
                )
                if other_client.get(f"/sessions/{conv_id}").status_code != 404:
                    return ProbeReadbackResult(ok=False)
        return ProbeReadbackResult(ok=True, login_receipts=tuple(receipts))
    finally:
        stop_req.write_text(token, encoding="ascii")
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.terminate()
            proc.wait(timeout=5)


def _parse_iso_utc(raw: Any) -> datetime | None:
    if type(raw) is not str:
        return None
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _verify_exact_probe_table_deltas(
    expected_rows: list[dict[str, Any]],
    actual_rows: list[dict[str, Any]],
    *,
    pk_col: str,
) -> tuple[list[dict[str, Any]], bool]:
    """Ensure every historical row is preserved verbatim; return only strictly new rows."""
    exp_by_pk = {str(r[pk_col]): r for r in expected_rows}
    act_by_pk = {str(r[pk_col]): r for r in actual_rows}
    if len(exp_by_pk) != len(expected_rows) or len(act_by_pk) != len(actual_rows):
        return [], False
    for pk, old_row in exp_by_pk.items():
        if pk not in act_by_pk or act_by_pk[pk] != old_row:
            return [], False
    new_rows = [row for pk, row in act_by_pk.items() if pk not in exp_by_pk]
    return new_rows, True


def _match_receipts_to_new_rows(
    new_sessions: list[dict[str, Any]],
    new_audits: list[dict[str, Any]],
    receipts: tuple[ProbeLoginReceipt, ...],
) -> None:
    from .services.auth import SESSION_SECONDS

    if len(new_sessions) != len(receipts) or len(new_audits) != len(receipts):
        raise DesktopPostgresError(
            "SWITCH_POST_PROBE_DRIFT",
            "回读验证产生的会话或审计增量数量与本次登录回执不一致，已阻断发布。",
        )
    if not receipts:
        return

    # Validate receipt token_hash uniqueness and format first (no secrets logged).
    receipt_tokens: list[str] = []
    seen_receipt_tokens: set[str] = set()
    for receipt in receipts:
        if not _is_sha256_hex(receipt.token_hash) or receipt.token_hash in seen_receipt_tokens:
            raise DesktopPostgresError(
                "SWITCH_POST_PROBE_DRIFT", "登录回执令牌摘要非法或存在重复回执，已阻断发布。"
            )
        seen_receipt_tokens.add(receipt.token_hash)
        receipt_tokens.append(receipt.token_hash)

    sess_by_tok: dict[str, dict[str, Any]] = {}
    for row in new_sessions:
        tok = row.get("token_hash")
        if not _is_sha256_hex(tok) or tok in sess_by_tok:
            raise DesktopPostgresError(
                "SWITCH_POST_PROBE_DRIFT", "新增登录会话 token_hash 非法或重复。"
            )
        sess_by_tok[tok] = row

    if set(sess_by_tok.keys()) != seen_receipt_tokens:
        raise DesktopPostgresError(
            "SWITCH_POST_PROBE_DRIFT", "新增登录会话集合与登录回执集合不完全一致，已阻断发布。"
        )

    consumed_tokens: set[str] = set()
    used_audit_ids: set[str] = set()
    for receipt in receipts:
        if receipt.token_hash in consumed_tokens:
            raise DesktopPostgresError(
                "SWITCH_POST_PROBE_DRIFT", "检测到重复消费登录回执，已阻断发布。"
            )
        srow = sess_by_tok.get(receipt.token_hash)
        if srow is None:
            raise DesktopPostgresError(
                "SWITCH_POST_PROBE_DRIFT", "未找到与本次登录回执匹配的会话记录。"
            )
        consumed_tokens.add(receipt.token_hash)
        created = _parse_iso_utc(srow.get("created_at"))
        exp_at = srow.get("expires_at")
        lo_ts = (
            int(receipt.started_at.timestamp()) + SESSION_SECONDS - _PROBE_WINDOW_LEEWAY_SECONDS
        )
        hi_ts = (
            int(receipt.finished_at.timestamp()) + SESSION_SECONDS + _PROBE_WINDOW_LEEWAY_SECONDS
        )
        t_lo = receipt.started_at.timestamp() - _PROBE_WINDOW_LEEWAY_SECONDS
        t_hi = receipt.finished_at.timestamp() + _PROBE_WINDOW_LEEWAY_SECONDS
        if (
            srow.get("user_id") != receipt.user_id
            or not _is_strict_int(exp_at)
            or not (lo_ts <= exp_at <= hi_ts)
            or created is None
            or not (t_lo <= created.timestamp() <= t_hi)
        ):
            raise DesktopPostgresError(
                "SWITCH_POST_PROBE_DRIFT", "新增登录会话账号、有效期或时间与回执不符。"
            )

        matched_audit: dict[str, Any] | None = None
        for arow in new_audits:
            aid = str(arow.get("id") or "")
            if aid in used_audit_ids:
                continue
            acreated = _parse_iso_utc(arow.get("created_at"))
            if (
                arow.get("actor") == receipt.user_id
                and arow.get("action") == "login"
                and arow.get("resource") == "session"
                and arow.get("detail") == "{}"
                and acreated is not None
                and (t_lo <= acreated.timestamp() <= t_hi)
            ):
                matched_audit = arow
                break
        if matched_audit is None:
            raise DesktopPostgresError(
                "SWITCH_POST_PROBE_DRIFT", "未找到与本次登录回执唯一匹配的登录审计记录。"
            )
        used_audit_ids.add(str(matched_audit["id"]))

    if consumed_tokens != set(sess_by_tok.keys()) or len(used_audit_ids) != len(new_audits):
        raise DesktopPostgresError(
            "SWITCH_POST_PROBE_DRIFT", "检测到未归因的额外会话或审计记录，已阻断发布。"
        )


async def _capture_post_probe_baseline(
    target_url: str,
    expected_canonical: dict[str, list[dict[str, Any]]],
    *,
    expected_dimension: int,
    kb_manifest_sha256: str,
    login_receipts: tuple[ProbeLoginReceipt, ...] = (),
) -> tuple[dict[str, Any], int]:
    """Verify full 18 tables preserving ALL historical rows and matching exact login receipts."""
    from .sqlite_pg_migration import compute_canonical_content_digest, read_pg_canonical_dataset

    expected_tables = _expected_table_names()
    actual = await read_pg_canonical_dataset(target_url, expected_dimension=expected_dimension)
    if set(actual.keys()) != expected_tables or set(expected_canonical.keys()) != expected_tables:
        raise DesktopPostgresError(
            "SWITCH_POST_PROBE_DRIFT",
            "回读验证后数据库表集合不完整或与期望不一致，已阻断发布。",
        )

    unexpected_tables = [
        tbl
        for tbl in sorted(expected_tables)
        if tbl not in {"login_sessions", "audit_logs"}
        and actual[tbl] != expected_canonical[tbl]
    ]
    if unexpected_tables:
        raise DesktopPostgresError(
            "SWITCH_POST_PROBE_DRIFT",
            f"回读验证期间检测到非探针业务表发生变化（{', '.join(unexpected_tables)}）。",
        )

    new_sessions, sess_hist_ok = _verify_exact_probe_table_deltas(
        expected_canonical["login_sessions"], actual["login_sessions"], pk_col="token_hash"
    )
    new_audits, audit_hist_ok = _verify_exact_probe_table_deltas(
        expected_canonical["audit_logs"], actual["audit_logs"], pk_col="id"
    )
    if not sess_hist_ok or not audit_hist_ok:
        raise DesktopPostgresError(
            "SWITCH_POST_PROBE_DRIFT",
            "回读验证期间检测到历史会话或历史审计被删除或篡改，已阻断发布。",
        )
    _match_receipts_to_new_rows(new_sessions, new_audits, login_receipts)

    table_counts = {tbl: len(actual[tbl]) for tbl in sorted(expected_tables)}
    baseline = {
        "table_counts": table_counts,
        "content_digest": compute_canonical_content_digest(actual),
        "kb_manifest_sha256": kb_manifest_sha256,
    }
    return baseline, len(new_sessions)


def _create_frozen_kb_copy(
    kb_path: Path,
    work_dir: Path,
    managed_kb_dir: Path,
    *,
    kb_runtime_relpath: str,
    operation_id: str | None = None,
) -> tuple[dict[str, dict[str, Any]], str]:
    from .sqlite_pg_migration import (
        archive_kb_directory,
        compute_kb_manifest_sha256,
        restore_kb_directory,
        scan_kb_directory,
    )

    initial_manifest = scan_kb_directory(kb_path)
    initial_sha = compute_kb_manifest_sha256(initial_manifest)
    frozen_zip = work_dir / "kb_frozen.zip"
    zip_sha = archive_kb_directory(kb_path, frozen_zip, initial_manifest)
    restore_kb_directory(frozen_zip, zip_sha, initial_manifest, managed_kb_dir)
    if compute_kb_manifest_sha256(scan_kb_directory(managed_kb_dir)) != initial_sha:
        raise DesktopPostgresError(
            "KB_FROZEN_COPY_MISMATCH",
            "私有冻结知识库副本摘要与源目录不一致，已拒绝继续迁移。",
        )
    _write_managed_kb_owner(
        managed_kb_dir,
        kb_runtime_relpath=kb_runtime_relpath,
        kb_manifest_sha256=initial_sha,
        operation_id=operation_id,
    )
    return initial_manifest, initial_sha


def _verify_restore_result_strict(
    restore_res: Any,
    *,
    batch_entry: dict[str, Any],
    final_baseline: dict[str, Any],
    expected_kb_sha: str,
) -> dict[str, Any]:
    """Strictly verify independent restore results against batch and final baseline (no fill)."""
    if type(restore_res) is not dict or restore_res.get("ok") is not True:
        raise DesktopPostgresError(
            "SWITCH_RESTORE_CHECK_FAILED",
            "首份 PG 备份批次在独立空库恢复抽检未通过，已阻断切换发布。",
        )
    expected_batch_id = batch_entry.get("batch_id")
    expected_manifest_sha = batch_entry.get("manifest_sha256")
    if (
        restore_res.get("batch_id") != expected_batch_id
        or restore_res.get("manifest_sha256") != expected_manifest_sha
    ):
        raise DesktopPostgresError(
            "SWITCH_RESTORE_CHECK_FAILED",
            "独立恢复返回批次编号或清单摘要与本轮备份不一致，已阻断切换发布。",
        )
    return _validate_backup_evidence_strict(
        {
            "batch_id": restore_res.get("batch_id"),
            "manifest_sha256": restore_res.get("manifest_sha256"),
            "restore_verified": True,
            "restored_kb_manifest_sha256": restore_res.get("restored_kb_manifest_sha256"),
            "restored_content_digest": restore_res.get("restored_content_digest"),
            "restored_table_count": restore_res.get("table_count"),
            "restored_table_counts": restore_res.get("db_table_counts"),
        },
        expected_table_counts=final_baseline["table_counts"],
        expected_content_digest=final_baseline["content_digest"],
        expected_kb_sha=expected_kb_sha,
        error_code="SWITCH_RESTORE_CHECK_FAILED",
    )


def _verify_final_file_and_kb_state(
    src_path: Path,
    initial_src_fp: tuple[str, str | None],
    snap_path: Path,
    initial_snap_sha: str,
    orig_kb_path: Path,
    frozen_kb_dir: Path,
    expected_kb_sha: str,
    restored_kb_sha: str,
) -> None:
    from .sqlite_pg_migration import compute_kb_manifest_sha256, scan_kb_directory

    if _path_has_link_or_junction(src_path) or not src_path.resolve().is_file():
        raise DesktopPostgresError(
            "SOURCE_MUTATED_DURING_SWITCH",
            "发布前源 SQLite 文件身份异常或被替换，已拒绝发布。",
        )
    if _source_sqlite_fingerprint(src_path.resolve()) != initial_src_fp:
        raise DesktopPostgresError(
            "SOURCE_MUTATED_DURING_SWITCH",
            "切换期间检测到源 SQLite 主文件或 WAL 变化，已拒绝发布并隔离目标。",
        )
    if not snap_path.is_file() or _sha256_file(snap_path) != initial_snap_sha:
        raise DesktopPostgresError(
            "SOURCE_MUTATED_DURING_SWITCH",
            "发布前快照文件摘要发生变化，已拒绝发布并隔离目标。",
        )
    orig_after_sha = compute_kb_manifest_sha256(scan_kb_directory(orig_kb_path))
    frozen_after_sha = compute_kb_manifest_sha256(scan_kb_directory(frozen_kb_dir))
    if not (orig_after_sha == frozen_after_sha == expected_kb_sha == restored_kb_sha):
        raise DesktopPostgresError(
            "KB_MUTATED_DURING_SWITCH",
            "切换期间检测到源知识库、冻结副本或恢复摘要不一致，已拒绝发布并隔离目标。",
        )


def _verify_final_target_dataset(
    final_target_canonical: dict[str, list[dict[str, Any]]],
    final_baseline: dict[str, Any],
    *,
    actual_pg_db: str | None = None,
    expected_pg_db: str | None = None,
    root: Path | None = None,
    expected_identity: dict[str, Any] | None = None,
) -> None:
    from .sqlite_pg_migration import compute_canonical_content_digest

    if actual_pg_db is not None and expected_pg_db is not None and actual_pg_db != expected_pg_db:
        raise DesktopPostgresError(
            "TARGET_MUTATED_BEFORE_PUBLISH",
            "发布前实际连接的目标数据库名与期望不一致，已拒绝发布。",
        )
    if root is not None and expected_identity is not None:
        manifest = _read_manifest_meta(root)
        if manifest is not None and (
            manifest.get("instance_id") != expected_identity.get("instance_id")
            or manifest.get("volume_name") != expected_identity.get("volume_name")
            or manifest.get("database_name") != expected_identity.get("database_name")
            or manifest.get("embedding_backend") != expected_identity.get("embedding_backend")
            or manifest.get("embedding_dimension") != expected_identity.get("embedding_dimension")
        ):
            raise DesktopPostgresError(
                "TARGET_MUTATED_BEFORE_PUBLISH",
                "发布前受管 PostgreSQL 实例清单身份与期望不一致，已拒绝发布。",
            )
    final_target_counts = {tbl: len(rows) for tbl, rows in final_target_canonical.items()}
    final_target_digest = compute_canonical_content_digest(final_target_canonical)
    if (
        final_target_counts != final_baseline["table_counts"]
        or final_target_digest != final_baseline["content_digest"]
    ):
        raise DesktopPostgresError(
            "TARGET_MUTATED_BEFORE_PUBLISH",
            "发布前目标库 18 表计数或内容摘要与切换基线不一致，已拒绝发布并隔离目标。",
        )


def _verify_local_desktop_app_readback(
    data_root: Path,
    endpoint: Any,
    *,
    managed_kb_dir: Path,
    login_credentials: list[tuple[str, str]] | None = None,
    expected_accounts_by_username: dict[str, dict[str, str]] | None = None,
    expected_sessions_by_user: dict[str, list[dict[str, Any]]] | None = None,
    expected_attachments: list[tuple[str, str, str]] | None = None,
    auth_enabled: bool = True,
) -> ProbeReadbackResult:
    """Spawn desktop_server.py using effective settings & memory-only creds (no env/CLI leak)."""
    import httpx

    from .services.auth import COOKIE_NAME, token_hash

    creds = list(login_credentials or [])
    if auth_enabled and not creds:
        raise DesktopPostgresError(
            "LOCAL_VERIFY_ACCOUNTS_REQUIRED",
            "开启身份认证时必须提供有效管理员与普通账号进行登录及历史访问验证。",
        )

    port = _pick_free_port()
    token = secrets.token_hex(12)
    stop_req = _desktop_dir(data_root) / "service-stop.request"
    stop_req.unlink(missing_ok=True)

    env = os.environ.copy()
    env.pop("SUPPORT_AGENT_ALLOW_LEGACY_SQLITE", None)
    env["SUPPORT_AGENT_DATA_DIR"] = str(data_root)
    env["SUPPORT_AGENT_DESKTOP_PG"] = "1"
    env["DATABASE_URL"] = endpoint.render_url()
    env["AUTO_CREATE_SCHEMA"] = "false"
    env["EMBEDDING_BACKEND"] = str(endpoint.embedding_backend)
    env["EMBEDDING_DIMENSION"] = str(endpoint.embedding_dimension)
    env["AUTOMATIC_BACKUP_ENABLED"] = "false"
    env["KNOWLEDGE_BASE_DIR"] = str(managed_kb_dir)
    env["SUPPORT_AGENT_MANAGED_KB_DIR"] = str(managed_kb_dir)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONPATH"] = os.pathsep.join([str(_ROOT / "src"), str(_ROOT / ".localdeps")])

    proc = subprocess.Popen(
        [
            sys.executable,
            "-u",
            str(_ROOT / "scripts" / "desktop_server.py"),
            "--port",
            str(port),
            "--token",
            token,
            "--parent",
            str(os.getpid()),
        ],
        cwd=str(data_root),
        env=env,
        # The probe uses HTTP only. Unread Windows pipes fill during long history scans.
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    receipts: list[ProbeLoginReceipt] = []
    try:
        base_url = f"http://127.0.0.1:{port}"
        ready = False
        for _ in range(60):
            if proc.poll() is not None:
                return ProbeReadbackResult(ok=False)
            try:
                with urllib.request.urlopen(f"{base_url}/ready", timeout=2) as resp:
                    if resp.status == 200:
                        ready = True
                        break
            except Exception:
                time.sleep(0.5)
        if not ready:
            return ProbeReadbackResult(ok=False)

        if not auth_enabled:
            # Auth explicitly disabled in effective config: zero-write readiness verification.
            return ProbeReadbackResult(ok=True, login_receipts=())

        sessions_map = expected_sessions_by_user or {}
        seen_admin = False
        seen_regular = False
        for username, password in creds:
            with httpx.Client(base_url=base_url, timeout=10.0) as client:
                t_start = datetime.now(UTC)
                login = client.post(
                    "/auth/login", json={"username": username, "password": password}
                )
                t_end = datetime.now(UTC)
                if login.status_code != 200:
                    return ProbeReadbackResult(ok=False)
                raw_cookie = login.cookies.get(COOKIE_NAME)
                uid = str(login.json().get("user_id") or "")
                role = str(login.json().get("role") or "")
                if not raw_cookie or not uid:
                    return ProbeReadbackResult(ok=False)
                if expected_accounts_by_username is not None:
                    expected_acct = expected_accounts_by_username.get(username)
                    if (
                        expected_acct is None
                        or uid != expected_acct["id"]
                        or role != expected_acct["role"]
                    ):
                        return ProbeReadbackResult(ok=False)
                if role == "admin":
                    seen_admin = True
                else:
                    seen_regular = True
                receipts.append(
                    ProbeLoginReceipt(
                        username=username,
                        user_id=uid,
                        token_hash=token_hash(raw_cookie),
                        started_at=t_start,
                        finished_at=t_end,
                    )
                )
                sess_list = client.get("/sessions", params={"limit": 50})
                if sess_list.status_code != 200:
                    return ProbeReadbackResult(ok=False)
                if role != "admin":
                    expected_total = len(sessions_map.get(uid, []))
                    if int(sess_list.json().get("total", -1)) != expected_total:
                        return ProbeReadbackResult(ok=False)
                for conv_spec in sessions_map.get(uid, []):
                    cid = str(conv_spec["id"])
                    exp_msg_ids = [str(mid) for mid in conv_spec.get("message_ids", [])]
                    sess = client.get(f"/sessions/{cid}")
                    if sess.status_code != 200:
                        return ProbeReadbackResult(ok=False)
                    got_ids = [str(m["id"]) for m in sess.json().get("messages", [])]
                    if got_ids != exp_msg_ids:
                        return ProbeReadbackResult(ok=False)
                if role != "admin":
                    # Non-admin must not see another user's private sessions.
                    for other_uid, other_convs in sessions_map.items():
                        if other_uid == uid:
                            continue
                        for conv_spec in other_convs:
                            other_cid = str(conv_spec["id"])
                            if client.get(f"/sessions/{other_cid}").status_code != 404:
                                return ProbeReadbackResult(ok=False)
                for att_conv_id, att_name, att_sha in expected_attachments or []:
                    if any(str(c["id"]) == att_conv_id for c in sessions_map.get(uid, [])):
                        att = client.get(
                            f"/sessions/{att_conv_id}/attachments",
                            params={"filename": att_name},
                        )
                        if att.status_code != 200:
                            return ProbeReadbackResult(ok=False)
                        if hashlib.sha256(att.content).hexdigest() != att_sha:
                            return ProbeReadbackResult(ok=False)
        if not (seen_admin and seen_regular):
            return ProbeReadbackResult(ok=False)
        return ProbeReadbackResult(ok=True, login_receipts=tuple(receipts))
    finally:
        stop_req.write_text(token, encoding="ascii")
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.terminate()
            proc.wait(timeout=5)


def _compute_sqlite_17_tables_canonical_digest(
    sqlite_path: Path,
    *,
    expected_dimension: int,
    expected_signature: str,
) -> tuple[str, int]:
    """Read SQLite read-only and compute canonical digest of the 17 non-session business tables."""
    from .sqlite_pg_migration import (
        canonicalize_dataset,
        compute_canonical_content_digest,
        create_sqlite_readonly_snapshot,
        preflight_validate_sqlite_snapshot,
    )

    with tempfile.TemporaryDirectory(prefix="smartpv-rb-snap-") as tmp_dir:
        snap = create_sqlite_readonly_snapshot(sqlite_path, Path(tmp_dir) / "rb_check.db")
        dataset = preflight_validate_sqlite_snapshot(
            snap.snapshot_path,
            expected_dimension=expected_dimension,
            expected_signature=expected_signature,
        )
        canonical = canonicalize_dataset(
            dataset.tables_rows,
            expected_dimension=expected_dimension,
        )
        return compute_canonical_content_digest(canonical), dataset.revoked_login_session_count


def _archive_failed_instance_manifest(data_root: Path, operation_id: str | None) -> Path | None:
    """Move failed pre-publish manifest/creds aside without deleting the Docker PG volume."""
    desk = _desktop_dir(data_root)
    manifest_path = desk / MANIFEST_FILENAME
    creds_path = desk / "postgres-credentials.json"
    if not manifest_path.exists() and not creds_path.exists():
        return None
    tag = operation_id or f"prepub-{secrets.token_hex(4)}"
    archive_dir = desk / QUARANTINED_INSTANCES_DIR / tag
    archive_dir.mkdir(parents=True, exist_ok=True)
    if manifest_path.exists():
        manifest_path.replace(archive_dir / MANIFEST_FILENAME)
    if creds_path.exists():
        creds_path.replace(archive_dir / "postgres-credentials.json")
    return archive_dir


def close_pre_publish_failed_maintenance(
    data_root: Path,
    *,
    source_sqlite_path: Path,
    kb_dir: Path,
    expected_dimension: int = 512,
    expected_signature: str = "onnx:512",
    operation_id: str | None = None,
) -> dict[str, Any]:
    """Safely close a pre-publish failure after verifying no pointer, intact source & stopped IO."""
    from .sqlite_pg_migration import (
        create_sqlite_readonly_snapshot,
        preflight_validate_sqlite_snapshot,
        scan_kb_directory,
    )

    root = Path(data_root).resolve()
    with acquire_desktop_instance_lock(root):
        with _hold_sqlite_write_reservation(source_sqlite_path):
            with _acquire_switch_lock(root):
                state = load_operation_state(root)
                if _pointer_path(root).exists():
                    raise DesktopPostgresError(
                        "RECOVER_PREPUBLISH_POINTER_EXISTS",
                        "检测到运行指针已存在，不属于发布前失败场景，拒绝结束维护。",
                    )
                if state.get("pending_publish_record") is not None:
                    raise DesktopPostgresError(
                        "RECOVER_PREPUBLISH_PENDING_EXISTS",
                        "检测到待发布意图记录，请走发布恢复核对流程。",
                    )
                if state.get("switch_completed_record") is not None:
                    raise DesktopPostgresError(
                        "RECOVER_PREPUBLISH_ALREADY_SWITCHED",
                        "检测到已完成切换记录，禁止按发布前失败结束维护。",
                    )
                if state.get("pending_rollback_record") is not None:
                    raise DesktopPostgresError(
                        "RECOVER_PREPUBLISH_ROLLBACK_PENDING",
                        "检测到未完成回退记录，禁止按发布前失败结束维护。",
                    )
                active = state.get("active_operation")
                if (
                    operation_id is not None
                    and active is not None
                    and active.get("operation_id") != operation_id
                ):
                    raise DesktopPostgresError(
                        "RECOVER_OPERATION_MISMATCH",
                        "指定操作编号与当前在途记录不匹配。",
                    )
                # Verify source SQLite integrity + 18 tables and KB readability before closing.
                with tempfile.TemporaryDirectory(prefix="smartpv-prepub-chk-") as tmp_dir:
                    snap = create_sqlite_readonly_snapshot(
                        Path(source_sqlite_path).resolve(), Path(tmp_dir) / "src_chk.db"
                    )
                    preflight_validate_sqlite_snapshot(
                        snap.snapshot_path,
                        expected_dimension=expected_dimension,
                        expected_signature=expected_signature,
                    )
                scan_kb_directory(Path(kb_dir).resolve())

                now_iso = _utc_now_iso()
                manifest = _read_manifest_meta(root)
                if manifest and all(
                    manifest.get(k)
                    for k in (
                        "instance_id",
                        "volume_name",
                        "database_name",
                        "embedding_backend",
                        "embedding_dimension",
                    )
                ):
                    key = target_identity_key(manifest)
                    entry = state.setdefault("quarantined_targets", {}).get(key) or {
                        "reason_code": (active or {}).get("detail_code") or "PRE_PUBLISH_ABORTED",
                        "recorded_at": now_iso,
                        "operation_id": (active or {}).get("operation_id") or operation_id,
                        "target_identity": _normalize_identity(manifest),
                    }
                    entry["closed_pre_publish"] = True
                    entry["closed_at"] = now_iso
                    state["quarantined_targets"][key] = entry
                for q_entry in state.get("quarantined_targets", {}).values():
                    if isinstance(q_entry, dict) and q_entry.get("closed_pre_publish") is not True:
                        q_entry["closed_pre_publish"] = True
                        q_entry["closed_at"] = now_iso

                archived_dir = _archive_failed_instance_manifest(
                    root, (active or {}).get("operation_id") or operation_id
                )
                state["active_operation"] = None
                state.setdefault("history", []).append(
                    {
                        "event": "pre_publish_maintenance_closed",
                        "operation_id": (active or {}).get("operation_id") or operation_id,
                        "archived_manifest_dir": str(archived_dir) if archived_dir else None,
                        "at": now_iso,
                    }
                )
                _save_operation_state(root, state)
                return {
                    "status": "pre_publish_closed",
                    "archived_manifest_dir": str(archived_dir) if archived_dir else None,
                    "source_sqlite_verified": True,
                    "source_kb_verified": True,
                    "docker_volume_preserved": True,
                }


async def _execute_verified_switch_pipeline(
    data_root: Path,
    *,
    source_sqlite_path: Path,
    kb_dir: Path,
    embedding_backend: str,
    embedding_dimension: int,
    expected_signature: str,
    rag_verifier: Callable[[str, str, Any], Any],
    app_readback_fn: Callable[[Any, dict[str, Any], Path], Any],
    pre_verified_snapshot_path: Path | None = None,
    expected_snapshot_sha256: str | None = None,
    expected_kb_manifest_sha256: str | None = None,
    operation_id: str | None = None,
    has_pending_tasks: bool = False,
    has_unsent_drafts: bool = False,
    source_writer_active: bool = False,
    unverified_online_source: bool = False,
    pg_manager: DesktopPostgresManager | None = None,
    fault_after_table: str | None = None,
    instance_lock_held: bool = False,
    sqlite_lock_held: bool = False,
    _on_before_publish_stage: Callable[[str], None] | None = None,
    _crash_after_stage: str | None = None,
    _crash_after_backup_stage: str | None = None,
) -> dict[str, Any]:
    """Shared fail-closed switch pipeline reused by both isolated and local switch entrypoints."""
    from .config import Settings
    from .services import pg_continuous_backup as pg_bk
    from .sqlite_pg_migration import (
        canonicalize_dataset,
        create_sqlite_readonly_snapshot,
        lock_and_read_pg_canonical_dataset,
        migrate_dataset_to_pg_url,
        preflight_validate_sqlite_snapshot,
        verify_pg_against_expected,
    )

    if unverified_online_source:
        raise DesktopPostgresError(
            "SWITCH_BLOCKED_SOURCE_ACTIVE",
            "无法证明在线桌面端任务/草稿已停写，已拒绝自动切换。",
        )

    raw_root = Path(data_root)
    raw_src = Path(source_sqlite_path)
    raw_kb = Path(kb_dir)
    root = raw_root.resolve()
    src_path = raw_src.resolve()
    kb_path = raw_kb.resolve()

    # Lock order: instance.lock -> SQLite BEGIN IMMEDIATE -> PG SHARE lock / switch.lock -> backup.
    with ExitStack() as lock_stack:
        if not instance_lock_held:
            lock_stack.enter_context(acquire_desktop_instance_lock(root))
        check_switch_preconditions(
            root,
            has_pending_tasks=has_pending_tasks,
            has_unsent_drafts=has_unsent_drafts,
            source_writer_active=source_writer_active,
            instance_lock_held=True,
        )
        if not sqlite_lock_held:
            lock_stack.enter_context(_hold_sqlite_write_reservation(raw_src))

        run_token = secrets.token_hex(4)
        work_dir = _desktop_dir(root) / f"switch-work-{run_token}"
        work_dir.mkdir(parents=True, exist_ok=True)
        (work_dir / "owner.json").write_text(
            json.dumps({"owner_tag": SWITCH_WORK_OWNER_TAG, "created_at": _utc_now_iso()}),
            encoding="utf-8",
        )
        kb_runtime_rel = f"{MANAGED_KB_PARENT_DIR}/kb-{run_token}"
        frozen_kb_dir = root / kb_runtime_rel
        pointer_written = False
        op_id: str | None = None
        target_identity: dict[str, Any] | None = None
        result_payload: dict[str, Any] | None = None

        try:
            # 1. Reuse pre-verified snapshot from persistent recovery point OR take readonly backup.
            initial_src_fp = _source_sqlite_fingerprint(src_path)
            if pre_verified_snapshot_path is not None:
                snap_path = Path(pre_verified_snapshot_path).resolve()
                if not snap_path.is_file():
                    raise DesktopPostgresError(
                        "RECOVERY_POINT_SNAPSHOT_MISSING",
                        "已核验恢复点快照文件缺失，拒绝继续迁移。",
                    )
                local_snap_path = work_dir / "src.db"
                shutil.copy2(snap_path, local_snap_path)
                if _sha256_file(local_snap_path) != _sha256_file(snap_path):
                    raise DesktopPostgresError(
                        "RECOVERY_POINT_SNAPSHOT_CORRUPTED",
                        "恢复点快照拷贝摘要不一致，拒绝继续迁移。",
                    )
                snap_path_active = local_snap_path
            else:
                snap = create_sqlite_readonly_snapshot(src_path, work_dir / "src.db")
                snap_path_active = snap.snapshot_path
            if _source_sqlite_fingerprint(src_path) != initial_src_fp:
                raise DesktopPostgresError(
                    "SOURCE_MUTATED_DURING_SWITCH",
                    "拍摄快照期间源 SQLite 或 WAL 文件发生变化，已中止切换。",
                )
            snapshot_sha = _sha256_file(snap_path_active)
            if expected_snapshot_sha256 is not None and snapshot_sha != expected_snapshot_sha256:
                raise DesktopPostgresError(
                    "RECOVERY_POINT_SNAPSHOT_MISMATCH",
                    "工作快照摘要与已试恢复验证摘要不一致，已在创建 PG 实例前阻断。",
                )
            dataset = preflight_validate_sqlite_snapshot(
                snap_path_active,
                expected_dimension=embedding_dimension,
                expected_signature=expected_signature,
            )
            expected_canonical = canonicalize_dataset(
                dataset.tables_rows,
                expected_dimension=embedding_dimension,
            )

            # 2. Build verified private frozen KB copy used by server & backups.
            _initial_kb_manifest, initial_kb_sha = _create_frozen_kb_copy(
                kb_path,
                work_dir,
                frozen_kb_dir,
                kb_runtime_relpath=kb_runtime_rel,
            )
            if (
                expected_kb_manifest_sha256 is not None
                and initial_kb_sha != expected_kb_manifest_sha256
            ):
                raise DesktopPostgresError(
                    "KB_MUTATED_BEFORE_PG_CREATE",
                    "冻结知识库清单摘要与预检/恢复点/试恢复摘要不一致，已在创建 PG 前阻断。",
                )

            # 3. Provision dedicated persistent PG16 volume marked origin="desktop_switch".
            mgr = pg_manager or DesktopPostgresManager(root)
            endpoint = mgr.initialize_instance(
                embedding_backend=embedding_backend,
                embedding_dimension=embedding_dimension,
                origin="desktop_switch",
            )
            target_identity = _normalize_identity(
                {
                    "instance_id": endpoint.instance_id,
                    "volume_name": endpoint.volume_name,
                    "database_name": endpoint.database_name,
                    "embedding_backend": endpoint.embedding_backend,
                    "embedding_dimension": endpoint.embedding_dimension,
                    "embedding_signature": expected_signature,
                }
            )
            op = begin_operation(
                root,
                kind="switch",
                target_identity=target_identity,
                operation_id=operation_id,
            )
            op_id = op["operation_id"]
            _write_managed_kb_owner(
                frozen_kb_dir,
                kb_runtime_relpath=kb_runtime_rel,
                kb_manifest_sha256=initial_kb_sha,
                operation_id=op_id,
            )
            target_url = endpoint.render_url()

            # 4. Single-transaction 18-table copy & canonical verification.
            await migrate_dataset_to_pg_url(
                target_url,
                dataset,
                fault_after_table=fault_after_table,
                cwd=_desktop_dir(root),
            )
            recon = await verify_pg_against_expected(
                target_url,
                expected_canonical,
                expected_dimension=embedding_dimension,
            )
            if not recon["ok"]:
                diffs = ", ".join(recon["mismatched_tables"])
                raise DesktopPostgresError(
                    "SWITCH_RECONCILIATION_FAILED",
                    f"迁移后全量 18 表对账未通过（差异表：{diffs}）。",
                )

            # 5. Mandatory source-vs-target RAG recall & permissions check.
            from sqlalchemy.engine import URL as SA_URL

            source_snap_url = SA_URL.create(
                "sqlite+aiosqlite", database=str(snap_path_active.resolve())
            ).render_as_string(hide_password=False)
            await rag_verifier(source_snap_url, target_url, dataset)

            # 6. Real desktop_server.py child-process readback bound to frozen_kb_dir.
            probe_out = app_readback_fn(endpoint, recon, frozen_kb_dir)
            if isinstance(probe_out, ProbeReadbackResult):
                probe_ok = probe_out.ok
                login_receipts = probe_out.login_receipts
            else:
                probe_ok = bool(probe_out)
                login_receipts = ()
            if not probe_ok:
                raise DesktopPostgresError(
                    "SWITCH_APP_READBACK_FAILED",
                    "迁移后真实服务子进程与应用接口回读核验未通过，拒绝发布运行指针。",
                )

            # 7. Capture post-probe baseline preserving ALL history & binding exact login receipts.
            final_baseline, probe_session_rows = await _capture_post_probe_baseline(
                target_url,
                expected_canonical,
                expected_dimension=embedding_dimension,
                kb_manifest_sha256=initial_kb_sha,
                login_receipts=login_receipts,
            )

            # 8. Create ISOLATED CANDIDATE backup under .backups/.pending/<op_id>/ (never formal).
            backup_dir = root / ".backups"
            backup_settings = Settings(
                _env_file=None,
                database_url=target_url,
                backup_dir=str(backup_dir),
                knowledge_base_dir=str(frozen_kb_dir),
                embedding_backend=embedding_backend,
                embedding_dimension=embedding_dimension,
                automatic_backup_enabled=True,
            )
            cand_res = pg_bk.create_switch_candidate_backup(
                backup_settings,
                op_id,
                data_root=root,
                expected_signature=expected_signature,
            )
            if type(cand_res) is not dict or cand_res.get("status") != "candidate_created":
                raise DesktopPostgresError(
                    "SWITCH_BACKUP_FAILED",
                    "迁移后生成切换候选备份批次失败，未污染正式恢复点。",
                )
            cand_entry = cand_res["candidate"]
            restore_res = await asyncio.to_thread(
                pg_bk.verify_switch_candidate_restore,
                backup_dir,
                op_id,
                cand_entry["batch_id"],
                expected_manifest_sha256=cand_entry["manifest_sha256"],
                expected_backend=embedding_backend,
                expected_dimension=embedding_dimension,
                expected_signature=expected_signature,
                expected_content_digest=final_baseline["content_digest"],
                expected_table_counts=final_baseline["table_counts"],
            )
            backup_evidence = _verify_restore_result_strict(
                restore_res,
                batch_entry=cand_entry,
                final_baseline=final_baseline,
                expected_kb_sha=initial_kb_sha,
            )
            restored_kb_sha = backup_evidence["restored_kb_manifest_sha256"]

            # 9. Lock all 18 PG tables IN SHARE MODE, read canonically, re-verify source/KB/snap,
            #    and execute 3-phase atomic pointer publish inside the SAME protected window!
            async with lock_and_read_pg_canonical_dataset(
                target_url, expected_dimension=embedding_dimension
            ) as (final_target_canonical, actual_pg_db):
                _verify_final_target_dataset(
                    final_target_canonical,
                    final_baseline,
                    actual_pg_db=actual_pg_db,
                    expected_pg_db=endpoint.database_name,
                    root=root,
                    expected_identity=target_identity,
                )
                _verify_final_file_and_kb_state(
                    raw_src,
                    initial_src_fp,
                    snap_path_active,
                    snapshot_sha,
                    kb_path,
                    frozen_kb_dir,
                    initial_kb_sha,
                    restored_kb_sha,
                )

                evidence = {
                    "operation_id": op_id,
                    "target_key": target_identity_key(target_identity),
                    "source_sqlite_sha256": initial_src_fp[0],
                    "reconciliation_ok": True,
                    "rag_permissions_ok": True,
                    "backup_restore_verified": True,
                    "app_readback_ok": True,
                    "revoked_login_sessions": dataset.revoked_login_session_count,
                    "probe_session_rows": probe_session_rows,
                }
                pending_bk_reg = {
                    "operation_id": op_id,
                    "batch_id": cand_entry["batch_id"],
                    "manifest_sha256": cand_entry["manifest_sha256"],
                    "created_at": cand_entry.get("created_at"),
                    "restore_verified_at": _utc_now_iso(),
                }

                def _track_stage(stage: str) -> None:
                    nonlocal pointer_written
                    if stage == "completed":
                        pointer_written = True
                    if _on_before_publish_stage is not None:
                        _on_before_publish_stage(stage)

                pointer = publish_runtime_pointer(
                    root,
                    operation_id=op_id,
                    target_identity=target_identity,
                    source_sqlite_sha256=initial_src_fp[0],
                    source_wal_sha256=initial_src_fp[1],
                    snapshot_sha256=snapshot_sha,
                    switch_baseline=final_baseline,
                    kb_runtime_relpath=kb_runtime_rel,
                    backup_evidence=backup_evidence,
                    verification_evidence=evidence,
                    pending_backup_registration=pending_bk_reg,
                    requires_source_target_recheck=True,
                    _on_before_stage=_track_stage,
                    _crash_after_stage=_crash_after_stage,
                )
                pointer_written = True

            # 10. Promote verified candidate into formal backup registry AFTER releasing PG lock.
            final_bk = finalize_pending_backup_registration(
                root,
                _instance_lock_held=True,
                _crash_after_stage=_crash_after_backup_stage,
            )
            result_payload = {
                "ok": True,
                "endpoint": endpoint,
                "pointer": pointer,
                "reconciliation": recon,
                "backup_batch": final_bk.get("entry") or cand_entry,
                "snapshot_cleanup_status": "pending",
                "stop_write_evidence": {
                    "mode": "offline_verified_source",
                    "instance_lock_held": True,
                    "sqlite_write_reservation_held": True,
                    "pg_share_lock_used": True,
                    "unverified_online_conditions": [
                        "real_desktop_client_external_writers",
                        "real_browser_unsent_drafts",
                    ],
                },
            }
            return result_payload
        except BaseException as exc:
            ptr_on_disk = False
            if op_id is not None and _pointer_path(root).is_file():
                try:
                    existing_ptr = read_runtime_pointer(root)
                    ptr_on_disk = (
                        existing_ptr is not None and existing_ptr.get("operation_id") == op_id
                    )
                except DesktopPostgresError:
                    ptr_on_disk = False
            if ptr_on_disk:
                pointer_written = True
            if not pointer_written and target_identity is not None:
                code = getattr(exc, "code", None) or type(exc).__name__
                try:
                    quarantine_target(
                        root,
                        target_identity,
                        reason_code=str(code)[:80],
                        operation_id=op_id,
                    )
                except Exception:
                    pass
            raise
        finally:
            if work_dir.exists():
                try:
                    shutil.rmtree(work_dir, ignore_errors=True)
                except Exception:
                    pass
            if not pointer_written and frozen_kb_dir.exists():
                try:
                    shutil.rmtree(frozen_kb_dir, ignore_errors=True)
                except Exception:
                    pass
                try:
                    owner_f = _managed_kb_owner_path(frozen_kb_dir)
                    if owner_f.exists():
                        owner_f.unlink(missing_ok=True)
                except Exception:
                    pass
            snapshot_cleanup_status = "cleaned" if not work_dir.exists() else "residual"
            if result_payload is not None:
                result_payload["snapshot_cleanup_status"] = snapshot_cleanup_status
            if snapshot_cleanup_status != "cleaned":
                os.environ["SMARTPV_LAST_SNAPSHOT_CLEANUP"] = snapshot_cleanup_status


async def execute_desktop_sqlite_to_pg_switch(
    data_root: Path,
    *,
    source_sqlite_path: Path,
    kb_dir: Path,
    verify_spec: dict[str, Any] | None = None,
    embedding_backend: str = "onnx",
    embedding_dimension: int = 512,
    expected_signature: str = "onnx:512",
    embedding_probe_backend: Any | None = None,
    has_pending_tasks: bool = False,
    has_unsent_drafts: bool = False,
    source_writer_active: bool = False,
    unverified_online_source: bool = False,
    app_readback_verifier: Callable[[Any, dict[str, Any]], bool] | None = None,
    pg_manager: DesktopPostgresManager | None = None,
    fault_after_table: str | None = None,
    min_free_bytes_multiplier: int = 3,
    disk_usage_fn: Callable[[Path], Any] | None = None,
    _on_before_publish_stage: Callable[[str], None] | None = None,
    _crash_after_stage: str | None = None,
    _crash_after_backup_stage: str | None = None,
) -> dict[str, Any]:
    """Isolated switch entrypoint preserving strict repo-root & verify_spec refusal contracts."""
    from .sqlite_pg_migration import verify_rag_and_permissions

    raw_root = Path(data_root)
    raw_src = Path(source_sqlite_path)
    raw_kb = Path(kb_dir)
    _validate_isolated_paths_and_space(
        raw_root,
        raw_src,
        raw_kb,
        min_free_bytes_multiplier=min_free_bytes_multiplier,
        disk_usage_fn=disk_usage_fn,
    )
    validated_spec = _validate_verify_spec(
        verify_spec,
        embedding_backend=embedding_backend,
        embedding_dimension=embedding_dimension,
        expected_signature=expected_signature,
        has_probe_backend=embedding_probe_backend is not None,
    )
    probe_backend = embedding_probe_backend or _build_probe_backend_from_spec(
        validated_spec,
        embedding_backend=embedding_backend,
        embedding_dimension=embedding_dimension,
        expected_signature=expected_signature,
    )
    root = raw_root.resolve()

    async def _isolated_rag_check(source_snap_url: str, target_url: str, _dataset: Any) -> None:
        rag_queries = [str(q) for q in validated_spec["rag_queries"]]
        source_rag = await verify_rag_and_permissions(
            source_snap_url,
            backend=probe_backend,
            queries=rag_queries,
            authorized_user_id=str(validated_spec["authorized_user_id"]),
            unauthorized_user_id=str(validated_spec["unauthorized_user_id"]),
            restricted_doc_id=str(validated_spec["restricted_doc_id"]),
            disabled_chunk_id=str(validated_spec["disabled_chunk_id"]),
            embedding_dimension=embedding_dimension,
        )
        rag_res = await verify_rag_and_permissions(
            target_url,
            backend=probe_backend,
            queries=rag_queries,
            authorized_user_id=str(validated_spec["authorized_user_id"]),
            unauthorized_user_id=str(validated_spec["unauthorized_user_id"]),
            restricted_doc_id=str(validated_spec["restricted_doc_id"]),
            disabled_chunk_id=str(validated_spec["disabled_chunk_id"]),
            embedding_dimension=embedding_dimension,
        )
        non_empty_recall = bool(rag_res["top2_by_query"]) and all(
            len(hits) > 0 for hits in rag_res["top2_by_query"]
        )
        if not non_empty_recall:
            raise DesktopPostgresError(
                "SWITCH_EMPTY_RECALL",
                "迁移后固定查询出现空召回，已阻断切换发布。",
            )
        if rag_res["top2_by_query"] != source_rag["top2_by_query"]:
            raise DesktopPostgresError(
                "SWITCH_RAG_MISMATCH",
                "迁移前后固定查询 Top-K 召回结果不一致，已阻断切换发布。",
            )
        if not (
            rag_res["authorized_sees_restricted_doc"]
            and not rag_res["unauthorized_sees_restricted_doc"]
            and not rag_res["disabled_chunk_visible"]
        ):
            raise DesktopPostgresError(
                "SWITCH_RAG_PERMISSION_FAILED",
                "迁移后检索或逐账号权限对账未通过，已阻断切换发布。",
            )

    def _isolated_app_readback(endpoint: Any, recon: dict[str, Any], frozen_kb_dir: Path) -> Any:
        if app_readback_verifier is not None:
            return app_readback_verifier(endpoint, recon)
        return _verify_switched_desktop_app_readback(
            root, endpoint, validated_spec, managed_kb_dir=frozen_kb_dir
        )

    return await _execute_verified_switch_pipeline(
        raw_root,
        source_sqlite_path=raw_src,
        kb_dir=raw_kb,
        embedding_backend=embedding_backend,
        embedding_dimension=embedding_dimension,
        expected_signature=expected_signature,
        rag_verifier=_isolated_rag_check,
        app_readback_fn=_isolated_app_readback,
        has_pending_tasks=has_pending_tasks,
        has_unsent_drafts=has_unsent_drafts,
        source_writer_active=source_writer_active,
        unverified_online_source=unverified_online_source,
        pg_manager=pg_manager,
        fault_after_table=fault_after_table,
        _on_before_publish_stage=_on_before_publish_stage,
        _crash_after_stage=_crash_after_stage,
        _crash_after_backup_stage=_crash_after_backup_stage,
    )


def _archive_pg_before_rollback(
    root: Path,
    endpoint: Any,
    pointer: dict[str, Any],
    managed_kb_dir: Path,
    pg_recovery_dir: Path,
    *,
    rollback_operation_id: str,
    pg_content_digest: str,
    running_kb_sha: str,
) -> dict[str, Any]:
    """Save current PG dump + running KB into a NEW restricted dir (never alters parent ACL)."""
    from .config import Settings
    from .desktop_runtime import create_restricted_directory
    from .services.pg_continuous_backup import create_pg_backup_batch

    raw_target = Path(pg_recovery_dir).expanduser()
    if _path_has_link_or_junction(raw_target):
        raise DesktopPostgresError(
            "ROLLBACK_RECOVERY_DIR_INVALID",
            "回退前 PG 归档目录含符号链接或目录联接，已拒绝。",
        )
    # Create ONLY the new exclusive child directory with verified restricted permissions.
    target_dir, perm_mode = create_restricted_directory(raw_target.parent, raw_target.name)
    batch_id = f"pre-rollback-{rollback_operation_id}"
    batch_dir = target_dir / batch_id
    settings = Settings(
        _env_file=None,
        database_url=endpoint.render_url(),
        backup_dir=str(target_dir),
        knowledge_base_dir=str(managed_kb_dir),
        embedding_backend=str(endpoint.embedding_backend),
        embedding_dimension=int(endpoint.embedding_dimension),
        automatic_backup_enabled=True,
    )
    created = create_pg_backup_batch(settings, batch_dir, batch_id, data_root=root)
    manifest_sha = str(created.get("manifest_sha256") or "")
    if len(manifest_sha) != 64:
        raise DesktopPostgresError(
            "ROLLBACK_ARCHIVE_FAILED",
            "回退前另存当前 PostgreSQL 与运行知识库失败，已中止回退。",
        )
    meta = {
        "recovery_point_dir": str(target_dir),
        "permission_mode": perm_mode,
        "backup_batch_id": batch_id,
        "backup_manifest_sha256": manifest_sha,
        "pg_content_digest": pg_content_digest,
        "running_kb_manifest_sha256": running_kb_sha,
        "reverted_switch_operation_id": pointer["operation_id"],
        "archived_at": _utc_now_iso(),
    }
    _atomic_write_json(target_dir / "rollback-pg-archive.json", meta)
    return meta


def _resolve_original_switch_record_for_rollback_recovery(
    pending_rb: dict[str, Any],
    state: dict[str, Any],
    pointer: dict[str, Any] | None,
    rb_record: dict[str, Any],
) -> dict[str, Any]:
    """Resolve and strictly cross-check the original v2 switch record (never rebuild from PG)."""
    raw_orig = pending_rb.get("original_switch_record")
    if raw_orig is None and pointer is not None and pointer.get("mode") == "postgres":
        raw_orig = pointer
    if type(raw_orig) is not dict:
        raise DesktopPostgresError(
            "ROLLBACK_ORIGINAL_EVIDENCE_MISSING",
            "回退待办缺少原完整切换记录且当前指针非 PostgreSQL，已停下保留现场。",
        )
    orig_record = validate_switch_record(raw_orig)
    orig_ref = build_switch_record_ref(orig_record)
    prev_ref = pending_rb.get("previous_switch_pointer_ref")
    completed_sw = state.get("switch_completed_record")

    if not _ref_matches_pointer(prev_ref, orig_record):
        raise DesktopPostgresError(
            "ROLLBACK_ORIGINAL_EVIDENCE_MISSING",
            "回退待办中的原切换引用与完整切换记录不一致，已停下保留现场。",
        )
    if not _ref_matches_pointer(completed_sw, orig_record):
        raise DesktopPostgresError(
            "ROLLBACK_ORIGINAL_EVIDENCE_MISSING",
            "切换完成记录与待恢复回退的原切换记录不一致，已停下保留现场。",
        )
    if (
        rb_record["reverted_switch_operation_id"] != orig_record["operation_id"]
        or rb_record["reverted_switch_record_digest"] != orig_record["record_digest"]
        or not _identities_equal(
            rb_record["archived_pg_target_identity"], orig_record["target_identity"]
        )
    ):
        raise DesktopPostgresError(
            "ROLLBACK_ORIGINAL_EVIDENCE_MISSING",
            "回退目标记录与原切换记录的操作号、摘要或目标身份冲突，已停下保留现场。",
        )
    if pointer is not None and pointer.get("mode") == "postgres":
        if not _ref_matches_pointer(orig_ref, pointer):
            raise DesktopPostgresError(
                "ROLLBACK_ORIGINAL_EVIDENCE_MISSING",
                "当前 PostgreSQL 运行指针与待恢复回退记录的原切换记录冲突，已停下。",
            )
    return orig_record


def _clear_sessions_and_reverify_under_lock(
    sqlite_guard: sqlite3.Connection,
    src_res: Path,
    orig_kb_res: Path,
    managed_kb_dir: Path,
    *,
    expected_17_digest: str,
    expected_kb_sha: str,
    expected_dimension: int,
    expected_signature: str,
) -> None:
    """Delete revoked login_sessions, re-acquire BEGIN IMMEDIATE & re-verify 17 tables + KBs."""
    from .sqlite_pg_migration import compute_kb_manifest_sha256, scan_kb_directory

    sqlite_guard.execute("DELETE FROM login_sessions")
    sqlite_guard.commit()
    sqlite_guard.execute("BEGIN IMMEDIATE")

    remaining = int(sqlite_guard.execute("SELECT COUNT(*) FROM login_sessions").fetchone()[0])
    if remaining != 0:
        raise DesktopPostgresError(
            "ROLLBACK_SESSION_CLEAR_FAILED",
            "回退重锁复核检测到旧登录会话未清零，已拒绝切换路由。",
        )
    after_17_digest, _ = _compute_sqlite_17_tables_canonical_digest(
        src_res,
        expected_dimension=expected_dimension,
        expected_signature=expected_signature,
    )
    if after_17_digest != expected_17_digest:
        raise DesktopPostgresError(
            "ROLLBACK_RECOVERY_DRIFT",
            "清会话重锁后检测到旧 SQLite 17 表业务摘要发生变化，已拒绝切换路由。",
        )
    if compute_kb_manifest_sha256(scan_kb_directory(orig_kb_res)) != expected_kb_sha:
        raise DesktopPostgresError(
            "ROLLBACK_ORIG_KB_MUTATED",
            "清会话重锁后检测到原知识库目录清单发生变化，已拒绝切换路由。",
        )
    if compute_kb_manifest_sha256(scan_kb_directory(managed_kb_dir)) != expected_kb_sha:
        raise DesktopPostgresError(
            "KB_MUTATED_DETECTED",
            "清会话重锁后检测到受管运行知识库发生变化，已拒绝切换路由。",
        )


def _verify_pg_and_kbs_under_share_lock(
    root: Path,
    orig_switch_record: dict[str, Any],
    orig_kb_res: Path,
    actual_canonical: dict[str, list[dict[str, Any]]],
    actual_pg_db: str | None,
) -> tuple[dict[str, Any], dict[str, Any], Path, str, str]:
    """Shared final rollback safety barrier invoked inside PG 18-table SHARE locks."""
    from .sqlite_pg_migration import (
        compute_canonical_content_digest,
        compute_kb_manifest_sha256,
        scan_kb_directory,
    )

    exp_target = orig_switch_record["target_identity"]
    if actual_pg_db is not None and actual_pg_db != exp_target["database_name"]:
        raise DesktopPostgresError(
            "ROLLBACK_TARGET_MISMATCH",
            "实际连接的目标数据库名与原切换记录不一致，拒绝回退。",
        )
    manifest = _read_manifest_meta(root)
    if manifest is not None and (
        manifest.get("instance_id") != exp_target.get("instance_id")
        or manifest.get("volume_name") != exp_target.get("volume_name")
        or manifest.get("database_name") != exp_target.get("database_name")
        or manifest.get("embedding_backend") != exp_target.get("embedding_backend")
        or manifest.get("embedding_dimension") != exp_target.get("embedding_dimension")
    ):
        raise DesktopPostgresError(
            "ROLLBACK_TARGET_MISMATCH",
            "本机 PostgreSQL 实例清单身份与原切换记录不一致，拒绝回退。",
        )

    managed_kb_dir = resolve_managed_kb_dir(root, orig_switch_record)
    running_kb_sha = compute_kb_manifest_sha256(scan_kb_directory(managed_kb_dir))
    orig_kb_sha = compute_kb_manifest_sha256(scan_kb_directory(orig_kb_res))
    current_stats = {
        "table_counts": {tbl: len(rows) for tbl, rows in actual_canonical.items()},
        "content_digest": compute_canonical_content_digest(actual_canonical),
        "kb_manifest_sha256": running_kb_sha,
    }
    safety = evaluate_rollback_safety(orig_switch_record["switch_baseline"], current_stats)
    if not safety["safe_to_repoint_old_sqlite"]:
        raise DesktopPostgresError(
            safety["reason_code"],
            f"{safety['action']}（已保护当前 PG 与运行知识库）",
        )
    if orig_kb_sha != orig_switch_record["kb_evidence"]["kb_manifest_sha256"]:
        raise DesktopPostgresError(
            "ROLLBACK_ORIG_KB_MUTATED",
            "原知识库目录清单与切换基线不一致，已拒绝直接回退。",
        )
    return current_stats, safety, managed_kb_dir, running_kb_sha, orig_kb_sha


async def _verify_and_commit_rollback_under_pg_lock(
    root: Path,
    raw_src: Path,
    raw_kb: Path,
    endpoint: Any,
    orig_switch_record: dict[str, Any],
    *,
    sqlite_guard: sqlite3.Connection,
    rollback_operation_id: str,
    pg_recovery_dir: Path | None,
    existing_rb_record: dict[str, Any] | None = None,
    is_recovery: bool = False,
    lock_timeout_ms: int = 2000,
    _crash_after_rollback_stage: str | None = None,
) -> dict[str, Any]:
    """Shared locked rollback/recovery execution: PG SHARE -> SQLite re-verify -> commit."""
    from .sqlite_pg_migration import (
        MigrationDrillError,
        compute_kb_manifest_sha256,
        lock_and_read_pg_canonical_dataset,
        scan_kb_directory,
    )

    exp_target = orig_switch_record["target_identity"]
    exp_dim = int(exp_target["embedding_dimension"])
    exp_sig = str(exp_target["embedding_signature"])
    src_res = raw_src.resolve()
    kb_res = raw_kb.resolve()

    try:
        sqlite_rel = src_res.relative_to(root).as_posix()
        kb_rel = kb_res.relative_to(root).as_posix()
    except ValueError as exc:
        raise DesktopPostgresError(
            "ROLLBACK_PATH_INVALID",
            "回退目标 SQLite 或原知识库必须位于当前桌面数据根目录内。",
        ) from exc

    try:
        async with lock_and_read_pg_canonical_dataset(
            endpoint.render_url(),
            expected_dimension=exp_dim,
            lock_timeout_ms=lock_timeout_ms,
        ) as (actual_canonical, actual_pg_db):
            # Re-read state inside locks.
            decision_now = inspect_desktop_switch_state(root)
            state_now = load_operation_state(root)
            if is_recovery:
                pending_now = state_now.get("pending_rollback_record")
                if decision_now.action != "recoverable_rollback" or not isinstance(
                    pending_now, dict
                ):
                    raise DesktopPostgresError(
                        decision_now.error_code or "ROLLBACK_RECOVERY_BLOCKED",
                        decision_now.user_message or "持锁重读发现待恢复回退状态已变化，已停下。",
                    )
                rb_record = validate_rollback_record(pending_now.get("rollback_record"))
                if rb_record["rollback_operation_id"] != rollback_operation_id:
                    raise DesktopPostgresError(
                        "RECOVER_OPERATION_MISMATCH",
                        "指定操作编号与待恢复回退操作编号不一致，已拒绝补完。",
                    )
                orig_switch_record = _resolve_original_switch_record_for_rollback_recovery(
                    pending_now, state_now, decision_now.pointer, rb_record
                )
            else:
                if decision_now.action != "start_postgres" or decision_now.pointer is None:
                    raise DesktopPostgresError(
                        decision_now.error_code or "ROLLBACK_NOT_ALLOWED",
                        decision_now.user_message or "持锁重读发现当前状态不允许执行回退。",
                    )
                orig_switch_record = decision_now.pointer

            current_stats, safety, managed_kb_dir, running_kb_sha, orig_kb_sha = (
                _verify_pg_and_kbs_under_share_lock(
                    root, orig_switch_record, kb_res, actual_canonical, actual_pg_db
                )
            )
            expected_kb_sha = orig_switch_record["kb_evidence"]["kb_manifest_sha256"]

            if not is_recovery:
                src_fp = _source_sqlite_fingerprint(src_res)
                src_ev = orig_switch_record["source_evidence"]
                if src_fp != (src_ev["source_sqlite_sha256"], src_ev["source_wal_sha256"]):
                    raise DesktopPostgresError(
                        "ROLLBACK_SOURCE_MUTATED",
                        "原 SQLite 主文件或 WAL 与切换基线不一致，已拒绝直接回退。",
                    )
                assert pg_recovery_dir is not None
                archived_rp = _archive_pg_before_rollback(
                    root,
                    endpoint,
                    orig_switch_record,
                    managed_kb_dir,
                    pg_recovery_dir,
                    rollback_operation_id=rollback_operation_id,
                    pg_content_digest=current_stats["content_digest"],
                    running_kb_sha=running_kb_sha,
                )
                # Re-verify BOTH KBs AFTER archiving PG + running KB.
                if compute_kb_manifest_sha256(scan_kb_directory(managed_kb_dir)) != expected_kb_sha:
                    raise DesktopPostgresError(
                        "KB_MUTATED_DETECTED",
                        "归档后检测到受管运行知识库发生变化，已拒绝回退。",
                    )
                if compute_kb_manifest_sha256(scan_kb_directory(kb_res)) != expected_kb_sha:
                    raise DesktopPostgresError(
                        "ROLLBACK_ORIG_KB_MUTATED",
                        "归档后检测到原知识库目录发生变化，已拒绝回退。",
                    )
                sqlite_17_digest, old_sessions_cnt = _compute_sqlite_17_tables_canonical_digest(
                    src_res,
                    expected_dimension=exp_dim,
                    expected_signature=exp_sig,
                )
                rolled_back_at = _utc_now_iso()
                rb_record = build_rollback_record(
                    rollback_operation_id=rollback_operation_id,
                    rolled_back_at=rolled_back_at,
                    reverted_switch_operation_id=orig_switch_record["operation_id"],
                    reverted_switch_record_digest=orig_switch_record["record_digest"],
                    archived_pg_target_identity=orig_switch_record["target_identity"],
                    archived_pg_recovery_point=archived_rp,
                    legacy_route={
                        "sqlite_relpath": sqlite_rel,
                        "kb_relpath": kb_rel,
                        "expected_sqlite_17_tables_digest": sqlite_17_digest,
                        "source_kb_manifest_sha256_at_rollback": orig_kb_sha,
                        "revoked_login_sessions_cleared": old_sessions_cnt,
                        "embedding_backend": orig_switch_record["target_identity"][
                            "embedding_backend"
                        ],
                        "embedding_dimension": exp_dim,
                        "embedding_signature": exp_sig,
                    },
                )
                rb_ref = build_rollback_record_ref(rb_record)
            else:
                assert existing_rb_record is not None
                rb_record = existing_rb_record
                rb_ref = build_rollback_record_ref(rb_record)
                lr = rb_record["legacy_route"]
                if orig_kb_sha != lr["source_kb_manifest_sha256_at_rollback"]:
                    raise DesktopPostgresError(
                        "ROLLBACK_RECOVERY_DRIFT",
                        "回退恢复期间原知识库目录清单发生变化，已停下保留现场。",
                    )
                sqlite_17_digest, _ = _compute_sqlite_17_tables_canonical_digest(
                    src_res,
                    expected_dimension=exp_dim,
                    expected_signature=exp_sig,
                )
                if sqlite_17_digest != lr["expected_sqlite_17_tables_digest"]:
                    raise DesktopPostgresError(
                        "ROLLBACK_RECOVERY_DRIFT",
                        "回退恢复期间旧 SQLite 业务内容摘要发生变化，已停下保留现场。",
                    )
                archived_rp = rb_record["archived_pg_recovery_point"]
                rolled_back_at = rb_record["rolled_back_at"]

            with _acquire_switch_lock(root):
                state = load_operation_state(root)
                if not is_recovery:
                    state["active_operation"] = {
                        "operation_id": rollback_operation_id,
                        "kind": "rollback",
                        "state": OperationState.IN_PROGRESS.value,
                        "pid": os.getpid(),
                        "started_at": rolled_back_at,
                        "updated_at": rolled_back_at,
                        "target_identity": _normalize_identity(
                            orig_switch_record["target_identity"]
                        ),
                        "detail_code": None,
                    }
                    # Persist FULL original v2 switch record (secret-free) inside rollback intent!
                    state["pending_rollback_record"] = {
                        "schema_version": SWITCH_RECORD_SCHEMA_VERSION,
                        "rollback_record": rb_record,
                        "rollback_record_ref": rb_ref,
                        "previous_switch_pointer_ref": build_switch_record_ref(orig_switch_record),
                        "original_switch_record": orig_switch_record,
                        "started_at": rolled_back_at,
                    }
                    _save_operation_state(root, state)
                    if _crash_after_rollback_stage == "intent":
                        raise RuntimeError("SIMULATED_CRASH_AFTER_ROLLBACK_INTENT")

                # Clear sessions, re-acquire BEGIN IMMEDIATE & re-verify 17 tables + BOTH KBs
                # while PG 18-table SHARE locks remain held!
                _clear_sessions_and_reverify_under_lock(
                    sqlite_guard,
                    src_res,
                    kb_res,
                    managed_kb_dir,
                    expected_17_digest=rb_record["legacy_route"]["expected_sqlite_17_tables_digest"],
                    expected_kb_sha=expected_kb_sha,
                    expected_dimension=exp_dim,
                    expected_signature=exp_sig,
                )
                if not is_recovery and _crash_after_rollback_stage == "clear_sessions":
                    raise RuntimeError("SIMULATED_CRASH_AFTER_ROLLBACK_CLEAR_SESSIONS")

                # Atomically switch pointer to v2 legacy_sqlite_rollback record.
                _atomic_write_json(_pointer_path(root), rb_record)
                if not is_recovery and _crash_after_rollback_stage == "pointer":
                    raise RuntimeError("SIMULATED_CRASH_AFTER_ROLLBACK_POINTER")

                # Mark rollback completed (keep PG manifest, volume, history & backups intact).
                state["rollback_completed_record"] = rb_ref
                state["pending_rollback_record"] = None
                state["active_operation"] = None
                state.setdefault("history", []).append(
                    {
                        "event": (
                            "rollback_recovered"
                            if is_recovery
                            else "controlled_rollback_completed"
                        ),
                        "rollback_operation_id": rollback_operation_id,
                        "reverted_switch_operation_id": orig_switch_record["operation_id"],
                        "record_digest": rb_record["record_digest"],
                        "at": _utc_now_iso(),
                    }
                )
                _save_operation_state(root, state)
                if not is_recovery and _crash_after_rollback_stage == "completed":
                    raise RuntimeError("SIMULATED_CRASH_AFTER_ROLLBACK_COMPLETED")

            return {
                "ok": True,
                "status": "finalized" if is_recovery else "rolled_back",
                "rollback_operation_id": rollback_operation_id,
                "pointer": rb_record,
                "safety": safety,
                "archived_pg_recovery_point": archived_rp,
                "pg_volume_preserved": True,
            }
    except MigrationDrillError as exc:
        raise DesktopPostgresError(exc.code, exc.summary) from exc


def execute_controlled_rollback(
    data_root: Path,
    *,
    source_sqlite_path: Path,
    kb_dir: Path,
    rollback_operation_id: str,
    expected_switch_operation_id: str,
    pg_recovery_dir: Path,
    pg_manager: DesktopPostgresManager | None = None,
    lock_timeout_ms: int = 2000,
    _crash_after_rollback_stage: str | None = None,
) -> dict[str, Any]:
    """Perform a locked, audited, zero-data-loss rollback back to original SQLite + KB."""
    from concurrent.futures import ThreadPoolExecutor

    if not _is_valid_operation_id(rollback_operation_id):
        raise DesktopPostgresError(
            "DESKTOP_OPERATION_ID_INVALID",
            "回退操作编号格式非法，仅允许字母、数字、点、下划线和连字符（3~64 位）。",
        )
    root = Path(data_root).resolve()
    raw_src = Path(source_sqlite_path)
    raw_kb = Path(kb_dir)
    if _path_has_link_or_junction(raw_src) or _path_has_link_or_junction(raw_kb):
        raise DesktopPostgresError(
            "ROLLBACK_PATH_INVALID",
            "原 SQLite 或原知识库路径含符号链接或目录联接，已拒绝回退。",
        )

    with acquire_desktop_instance_lock(root):
        decision = inspect_desktop_switch_state(root)
        if decision.action == "start_rolled_back_legacy":
            return {
                "ok": True,
                "status": "already_rolled_back",
                "rollback_operation_id": (decision.pointer or {}).get("rollback_operation_id"),
                "pointer": decision.pointer,
            }
        if decision.action != "start_postgres" or decision.pointer is None:
            raise DesktopPostgresError(
                decision.error_code or "ROLLBACK_NOT_ALLOWED",
                decision.user_message or "当前状态不允许执行受控回退，请先核查或执行 recover。",
            )
        pointer = decision.pointer
        if pointer["operation_id"] != expected_switch_operation_id:
            raise DesktopPostgresError(
                "ROLLBACK_SWITCH_OPERATION_MISMATCH",
                "确认的原切换操作编号与当前运行指针不一致，已拒绝回退。",
            )
        exp_target = pointer["target_identity"]
        mgr = pg_manager or DesktopPostgresManager(root)
        endpoint = mgr.ensure_ready(
            embedding_backend=str(exp_target["embedding_backend"]),
            embedding_dimension=int(exp_target["embedding_dimension"]),
        )
        if not _endpoint_matches_identity(endpoint, exp_target):
            raise DesktopPostgresError(
                "DESKTOP_POINTER_IDENTITY_MISMATCH",
                "解析到的 PostgreSQL 实例与运行指针不一致，拒绝回退。",
            )

        def _run_rollback_sync() -> dict[str, Any]:
            # Acquire SQLite write reservation & run async PG transaction on the SAME thread.
            with _hold_sqlite_write_reservation(raw_src, yield_connection=True) as sqlite_guard:
                return asyncio.run(
                    _verify_and_commit_rollback_under_pg_lock(
                        root,
                        raw_src,
                        raw_kb,
                        endpoint,
                        pointer,
                        sqlite_guard=sqlite_guard,
                        rollback_operation_id=rollback_operation_id,
                        pg_recovery_dir=Path(pg_recovery_dir),
                        is_recovery=False,
                        lock_timeout_ms=lock_timeout_ms,
                        _crash_after_rollback_stage=_crash_after_rollback_stage,
                    )
                )

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return _run_rollback_sync()
        with ThreadPoolExecutor(max_workers=1) as pool_ex:
            return pool_ex.submit(_run_rollback_sync).result()


def recover_incomplete_rollback(
    data_root: Path,
    *,
    operation_id: str | None = None,
    pg_manager: DesktopPostgresManager | None = None,
    lock_timeout_ms: int = 2000,
) -> dict[str, Any]:
    """Idempotently finish an interrupted rollback using full PG+KB+SQLite safety verification."""
    from concurrent.futures import ThreadPoolExecutor

    root = Path(data_root).resolve()
    with acquire_desktop_instance_lock(root):
        decision = inspect_desktop_switch_state(root)
        state = load_operation_state(root)
        pending_rb = state.get("pending_rollback_record")
        if decision.action == "start_rolled_back_legacy" and pending_rb is None:
            actual_rb_id = (decision.pointer or {}).get("rollback_operation_id")
            if operation_id is not None and actual_rb_id != operation_id:
                raise DesktopPostgresError(
                    "RECOVER_OPERATION_MISMATCH",
                    "指定操作编号与已完成回退记录编号不一致。",
                )
            return {
                "status": "already_finalized",
                "rollback_operation_id": actual_rb_id,
            }
        if decision.action != "recoverable_rollback" or not isinstance(pending_rb, dict):
            raise DesktopPostgresError(
                decision.error_code or "ROLLBACK_RECOVERY_BLOCKED",
                decision.user_message or "当前不存在可安全恢复的未完成回退记录。",
            )
        rb_record = validate_rollback_record(pending_rb.get("rollback_record"))
        rb_ref = build_rollback_record_ref(rb_record)
        if pending_rb.get("rollback_record_ref") != rb_ref:
            raise DesktopPostgresError(
                "DESKTOP_ROLLBACK_INCOMPLETE",
                "待恢复回退记录引用与完整回退记录不一致，已拒绝补完。",
            )
        if operation_id is not None and rb_record["rollback_operation_id"] != operation_id:
            raise DesktopPostgresError(
                "RECOVER_OPERATION_MISMATCH",
                "指定操作编号与待恢复回退操作编号不一致，已拒绝补完。",
            )

        orig_switch_record = _resolve_original_switch_record_for_rollback_recovery(
            pending_rb, state, decision.pointer, rb_record
        )
        lr = rb_record["legacy_route"]
        raw_sqlite = root / lr["sqlite_relpath"]
        raw_kb = root / lr["kb_relpath"]
        if (
            _path_has_link_or_junction(raw_sqlite, stop_at=root)
            or _path_has_link_or_junction(raw_kb, stop_at=root)
            or not raw_sqlite.resolve().is_file()
            or not raw_kb.resolve().is_dir()
        ):
            raise DesktopPostgresError(
                "ROLLBACK_PATH_INVALID",
                "回退恢复期间发现绑定的 SQLite 或原知识库缺失或含链接，已停下。",
            )

        exp_target = orig_switch_record["target_identity"]
        mgr = pg_manager or DesktopPostgresManager(root)
        endpoint = mgr.ensure_ready(
            embedding_backend=str(exp_target["embedding_backend"]),
            embedding_dimension=int(exp_target["embedding_dimension"]),
        )
        if not _endpoint_matches_identity(endpoint, exp_target):
            raise DesktopPostgresError(
                "DESKTOP_POINTER_IDENTITY_MISMATCH",
                "恢复解析到的 PostgreSQL 实例与原切换记录不一致，已停下保留现场。",
            )

        def _run_recover_sync() -> dict[str, Any]:
            with _hold_sqlite_write_reservation(
                raw_sqlite, yield_connection=True
            ) as sqlite_guard:
                return asyncio.run(
                    _verify_and_commit_rollback_under_pg_lock(
                        root,
                        raw_sqlite,
                        raw_kb,
                        endpoint,
                        orig_switch_record,
                        sqlite_guard=sqlite_guard,
                        rollback_operation_id=rb_record["rollback_operation_id"],
                        pg_recovery_dir=None,
                        existing_rb_record=rb_record,
                        is_recovery=True,
                        lock_timeout_ms=lock_timeout_ms,
                    )
                )

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return _run_recover_sync()
        with ThreadPoolExecutor(max_workers=1) as pool_ex:
            return pool_ex.submit(_run_recover_sync).result()

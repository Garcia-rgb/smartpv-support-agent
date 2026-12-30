"""Local desktop SQLite-to-PostgreSQL switch, recovery point, verification & rollback (B2.5).

Design invariants:
1. ``preflight_local_desktop_switch`` and ``check_local_desktop_rollback`` are strictly
   read-only: they never create directories, locks, plans, containers, or start services.
2. Persistent recovery points MUST live outside both the repository root and the desktop
   data root, with restrictive permissions, preserving the exact original SQLite snapshot
   (including WAL), full KB manifest + archive, extra originals (no symlink following),
   version, and launch metadata independently from temporary switch-work directories.
3. Trial restore runs in an isolated empty directory before provisioning PostgreSQL and
   explicitly distinguishes original snapshot session rows vs cleared login_sessions.
4. No generic skip/force switches or test-double hooks are exposed on the production CLI.
5. Credentials remain strictly in memory (hidden interactive prompt on CLI) and never enter
   argv, environment variables inherited by child servers, files, JSON reports, or logs.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import shutil
import sqlite3
import subprocess
import tempfile
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from . import __version__
from .desktop_postgres import (
    DEFAULT_PG_IMAGE,
    DesktopPostgresError,
    DesktopPostgresManager,
    resolve_docker_executable,
)
from .desktop_runtime import (
    check_onnx_model_assets,
    create_restricted_directory,
    load_effective_desktop_settings,
    redact_desktop_settings_summary,
    resolve_configured_dir,
    resolve_sqlite_path_from_url,
    validate_and_resolve_local_data_root,
    validate_local_default_layout,
)
from .desktop_switch import (
    _execute_verified_switch_pipeline,
    _hold_sqlite_write_reservation,
    _is_valid_operation_id,
    _path_has_link_or_junction,
    _source_sqlite_fingerprint,
    _utc_now_iso,
    _validate_common_paths_and_space,
    _verify_local_desktop_app_readback,
    acquire_desktop_instance_lock,
    canonical_json_bytes,
    check_switch_preconditions,
    close_pre_publish_failed_maintenance,
    evaluate_rollback_safety,
    execute_controlled_rollback,
    inspect_desktop_switch_state,
    load_operation_state,
    recover_incomplete_publish,
    recover_incomplete_rollback,
    resolve_managed_kb_dir,
)
from .sqlite_pg_migration import (
    MigrationDrillError,
    archive_kb_directory,
    canonicalize_dataset,
    compute_canonical_content_digest,
    compute_kb_manifest_sha256,
    create_sqlite_readonly_snapshot,
    derive_representative_chinese_queries,
    preflight_validate_sqlite_snapshot,
    restore_kb_directory,
    scan_kb_directory,
    verify_rag_and_permissions_parity,
)

ROOT = Path(__file__).resolve().parents[2]
RECOVERY_POINT_SCHEMA_VERSION = 1
RECOVERY_POINT_OWNER_TAG = "smartpv-local-recovery-point"
_EXTRA_ORIGINAL_CANDIDATES = (".env", "config/agent.toml", ".desktop/startup.json")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(65536):
            digest.update(chunk)
    return digest.hexdigest()


def _restrict_dir_permissions(parent_dir: Path, dirname: str) -> tuple[Path, str]:
    """Create ONLY a new restricted child dir without altering parent permissions."""
    return create_restricted_directory(parent_dir, dirname)


def _validate_recovery_root(recovery_root: Path, data_root: Path) -> Path:
    raw = Path(recovery_root).expanduser()
    if _path_has_link_or_junction(raw):
        raise DesktopPostgresError(
            "LOCAL_RECOVERY_ROOT_INVALID",
            "持久恢复点根目录不得包含符号链接或目录联接。",
        )
    resolved = raw.resolve()
    repo_root = ROOT.resolve()
    root_res = data_root.resolve()
    if resolved == repo_root or resolved.is_relative_to(repo_root):
        raise DesktopPostgresError(
            "LOCAL_RECOVERY_ROOT_INVALID",
            "安全限制：持久恢复点根目录必须位于代码仓库目录之外。",
        )
    if resolved == root_res or resolved.is_relative_to(root_res):
        raise DesktopPostgresError(
            "LOCAL_RECOVERY_ROOT_INVALID",
            "安全限制：持久恢复点根目录必须独立于桌面数据目录和临时 switch-work。",
        )
    if root_res.is_relative_to(resolved):
        raise DesktopPostgresError(
            "LOCAL_RECOVERY_ROOT_INVALID",
            "安全限制：持久恢复点根目录不得包含桌面数据目录。",
        )
    return resolved


def _probe_docker_and_cached_image_readonly(image: str = DEFAULT_PG_IMAGE) -> dict[str, Any]:
    """Read-only probe for local Docker CLI, daemon, and cached PG16 image (never starts)."""
    try:
        docker_exe = resolve_docker_executable()
    except DesktopPostgresError as exc:
        return {
            "status": "pending_verification",
            "docker_cli_found": False,
            "engine_running": False,
            "image_cached": False,
            "reason_code": exc.code,
        }
    try:
        info = subprocess.run(
            [docker_exe, "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            text=True,
            timeout=5,
            check=False,
        )
    except Exception:
        return {
            "status": "pending_verification",
            "docker_cli_found": True,
            "engine_running": False,
            "image_cached": False,
            "reason_code": "DOCKER_PROBE_TIMEOUT",
        }
    if info.returncode != 0 or not (info.stdout or "").strip():
        return {
            "status": "pending_verification",
            "docker_cli_found": True,
            "engine_running": False,
            "image_cached": False,
            "reason_code": "DOCKER_ENGINE_NOT_RUNNING",
        }
    img = subprocess.run(
        [docker_exe, "image", "inspect", image, "--format", "{{.Id}}"],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        text=True,
        timeout=5,
        check=False,
    )
    image_cached = img.returncode == 0 and bool((img.stdout or "").strip())
    return {
        "status": "ready" if image_cached else "pending_verification",
        "docker_cli_found": True,
        "engine_running": True,
        "server_version": (info.stdout or "").strip(),
        "image": image,
        "image_cached": image_cached,
        "reason_code": "OK" if image_cached else "PG_IMAGE_NOT_CACHED",
    }


def _sqlite_family_snapshot(sqlite_path: Path) -> dict[str, str]:
    """Hash main SQLite file and any companion -wal/-shm/-journal files (read-only)."""
    resolved = sqlite_path.resolve()
    snap: dict[str, str] = {}
    for candidate in (
        resolved,
        Path(f"{resolved}-wal"),
        Path(f"{resolved}-shm"),
        Path(f"{resolved}-journal"),
    ):
        if candidate.is_file():
            snap[candidate.name] = _sha256_file(candidate)
    return snap


def _profile_sqlite_connection(
    conn: sqlite3.Connection,
    *,
    resolved_display_path: Path,
    wal_present: bool,
    expected_dimension: int,
    expected_signature: str,
) -> dict[str, Any]:
    conn.row_factory = sqlite3.Row
    integrity_rows = conn.execute("PRAGMA integrity_check").fetchall()
    integrity_ok = len(integrity_rows) == 1 and integrity_rows[0][0] == "ok"
    fk_rows = conn.execute("PRAGMA foreign_key_check").fetchall()
    fk_ok = len(fk_rows) == 0
    tables = sorted(
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name NOT LIKE 'sqlite_%' AND name <> 'alembic_version'"
        ).fetchall()
    )
    has_alembic = (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='alembic_version'"
        ).fetchone()
        is not None
    )
    table_counts = {
        t: int(conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]) for t in tables
    }
    empty_convs = 0
    if "conversations" in tables and "messages" in tables:
        empty_convs = int(
            conn.execute(
                "SELECT COUNT(*) FROM conversations c "
                "WHERE NOT EXISTS (SELECT 1 FROM messages m WHERE m.session_id = c.id)"
            ).fetchone()[0]
        )
    regular_users = 0
    regular_user_convs = 0
    admin_users = 0
    if "user_accounts" in tables:
        admin_users = int(
            conn.execute("SELECT COUNT(*) FROM user_accounts WHERE role = 'admin'").fetchone()[0]
        )
        regular_users = int(
            conn.execute("SELECT COUNT(*) FROM user_accounts WHERE role <> 'admin'").fetchone()[0]
        )
        if "conversations" in tables:
            regular_user_convs = int(
                conn.execute(
                    "SELECT COUNT(*) FROM conversations c "
                    "JOIN user_accounts u ON u.id = c.user_id "
                    "WHERE u.role <> 'admin'"
                ).fetchone()[0]
            )
    explicit_grants = (
        int(conn.execute("SELECT COUNT(*) FROM document_access_grants").fetchone()[0])
        if "document_access_grants" in tables
        else 0
    )
    disabled_chunks = 0
    sig_mismatches = 0
    dim_mismatches = 0
    if "document_chunks" in tables:
        for row in conn.execute("SELECT metadata, embedding FROM document_chunks").fetchall():
            try:
                meta = json.loads(row["metadata"]) if isinstance(row["metadata"], str) else {}
            except ValueError:
                meta = {}
            if isinstance(meta, dict) and meta.get("enabled") is False:
                disabled_chunks += 1
            if (
                not isinstance(meta, dict)
                or meta.get("embedding_signature") != expected_signature
            ):
                sig_mismatches += 1
            try:
                vec = (
                    json.loads(row["embedding"])
                    if isinstance(row["embedding"], str)
                    else row["embedding"]
                )
                if not isinstance(vec, list) or len(vec) != expected_dimension:
                    dim_mismatches += 1
            except ValueError:
                dim_mismatches += 1

    return {
        "sqlite_path": str(resolved_display_path),
        "wal_present": wal_present,
        "integrity_ok": integrity_ok,
        "foreign_key_ok": fk_ok,
        "has_alembic_version": has_alembic,
        "table_count": len(tables),
        "table_counts": table_counts,
        "admin_users": admin_users,
        "regular_users": regular_users,
        "empty_conversations": empty_convs,
        "regular_user_conversations": regular_user_convs,
        "explicit_grants": explicit_grants,
        "disabled_chunks": disabled_chunks,
        "embedding_signature_mismatches": sig_mismatches,
        "embedding_dimension_mismatches": dim_mismatches,
    }


def _profile_sqlite_readonly(
    sqlite_path: Path,
    *,
    expected_dimension: int,
    expected_signature: str,
) -> tuple[dict[str, Any], tuple[str, str | None]]:
    """Profile SQLite with ZERO source/sidecar creation or mutation."""
    resolved = sqlite_path.resolve()
    before_family = _sqlite_family_snapshot(resolved)
    main_fp = _source_sqlite_fingerprint(resolved)
    wal_path = Path(f"{resolved}-wal")
    shm_path = Path(f"{resolved}-shm")
    journal_path = Path(f"{resolved}-journal")
    wal_present = wal_path.is_file() and wal_path.stat().st_size > 0
    has_any_sidecar = wal_path.exists() or shm_path.exists() or journal_path.exists()

    if not has_any_sidecar:
        # Quiescent DB with no sidecars: immutable read-only prevents WAL/SHM creation.
        uri = f"{resolved.as_uri()}?mode=ro&immutable=1"
        conn = sqlite3.connect(uri, uri=True, timeout=2)
        try:
            profile = _profile_sqlite_connection(
                conn,
                resolved_display_path=resolved,
                wal_present=False,
                expected_dimension=expected_dimension,
                expected_signature=expected_signature,
            )
        finally:
            conn.close()
        if _sqlite_family_snapshot(resolved) != before_family:
            raise DesktopPostgresError(
                "SOURCE_UNSTABLE_DURING_PREFLIGHT",
                "预检期间源 SQLite 文件集合或内容发生变化，待重新核验。",
            )
        return profile, main_fp

    # Sidecars present (WAL/SHM/journal): copy main + WAL into a restricted temp dir
    # without copying SHM, so SQLite reads the full WAL from the disposable copy only.
    temp_dir, _perm = create_restricted_directory(
        Path(tempfile.gettempdir()), f"smartpv-preflight-{secrets.token_hex(6)}"
    )
    try:
        copy_name = f"pf-{secrets.token_hex(6)}.db"
        copy_db = temp_dir / copy_name
        shutil.copy2(resolved, copy_db)
        if _sha256_file(copy_db) != before_family.get(resolved.name):
            raise DesktopPostgresError(
                "SOURCE_UNSTABLE_DURING_PREFLIGHT",
                "复制预检主库副本时源摘要不一致，待重新核验。",
            )
        if wal_path.is_file():
            copy_wal = temp_dir / f"{copy_name}-wal"
            shutil.copy2(wal_path, copy_wal)
            if _sha256_file(copy_wal) != before_family.get(wal_path.name):
                raise DesktopPostgresError(
                    "SOURCE_UNSTABLE_DURING_PREFLIGHT",
                    "复制预检 WAL 副本时源摘要不一致，待重新核验。",
                )
        if _sqlite_family_snapshot(resolved) != before_family:
            raise DesktopPostgresError(
                "SOURCE_UNSTABLE_DURING_PREFLIGHT",
                "复制预检副本期间源库发生变化，待重新核验。",
            )
        conn = sqlite3.connect(f"{copy_db.resolve().as_uri()}?mode=rw", uri=True, timeout=2)
        try:
            if hasattr(sqlite3, "SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE"):
                conn.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
            conn.execute("PRAGMA query_only=ON")
            profile = _profile_sqlite_connection(
                conn,
                resolved_display_path=resolved,
                wal_present=wal_present,
                expected_dimension=expected_dimension,
                expected_signature=expected_signature,
            )
        finally:
            conn.close()
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)

    if _sqlite_family_snapshot(resolved) != before_family:
        raise DesktopPostgresError(
            "SOURCE_UNSTABLE_DURING_PREFLIGHT",
            "预检完成后检测到源 SQLite 或旁文件变化，待重新核验。",
        )
    return profile, main_fp


def compute_local_plan_digest(
    *,
    data_root: Path,
    sqlite_fingerprint: tuple[str, str | None],
    kb_manifest_sha256: str,
    embedding_signature: str,
    settings_summary: dict[str, Any],
) -> str:
    payload = {
        "data_root": str(data_root.resolve()),
        "source_sqlite_sha256": sqlite_fingerprint[0],
        "source_wal_sha256": sqlite_fingerprint[1],
        "kb_manifest_sha256": kb_manifest_sha256,
        "embedding_signature": embedding_signature,
        "auth_enabled": settings_summary.get("auth_enabled"),
        "knowledge_access_enabled": settings_summary.get("knowledge_access_enabled"),
        "sqlite_path": settings_summary.get("sqlite_path"),
        "knowledge_base_dir": settings_summary.get("knowledge_base_dir"),
        "backup_dir": settings_summary.get("backup_dir"),
    }
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def _detect_writable_lock_state_readonly(data_root: Path) -> str:
    """Best-effort read-only check whether desktop instance.lock already exists."""
    inst_lock = Path(data_root).resolve() / ".desktop" / "instance.lock"
    if not inst_lock.exists():
        return "not_present"
    return "present_pending_write_stop_verification"


def preflight_local_desktop_switch(
    data_root: Path,
    *,
    recovery_root: Path | None = None,
    check_onnx_imports: bool = True,
    probe_docker: bool = True,
    min_free_bytes_multiplier: int = 3,
    disk_usage_fn: Callable[[Path], Any] | None = None,
) -> dict[str, Any]:
    """Strictly read-only preflight inspection for local desktop PostgreSQL switch."""
    raw_root = Path(data_root).expanduser()
    try:
        root_res = validate_and_resolve_local_data_root(raw_root)
    except DesktopPostgresError as exc:
        return {
            "action": "preflight",
            "read_only": True,
            "ok": False,
            "app_version": __version__,
            "switch_state_action": None,
            "settings": None,
            "onnx_assets": None,
            "dataset_profile": None,
            "kb_profile": None,
            "source_fingerprint": None,
            "instance_lock_state": "not_checked",
            "docker_status": {
                "status": "pending_verification",
                "reason_code": "LAYOUT_BLOCKED",
            },
            "pending_checks": [],
            "blockers": [{"code": exc.code, "message": exc.user_message}],
            "plan_digest": None,
        }
    blockers: list[dict[str, str]] = []
    pending_checks: list[str] = []

    settings = load_effective_desktop_settings(root_res)
    summary = redact_desktop_settings_summary(settings, root_res)
    embedding_backend = summary["embedding_backend"]
    embedding_dim = int(summary["embedding_dimension"])
    expected_sig = f"{embedding_backend}:{embedding_dim}"

    sqlite_path: Path | None = None
    kb_path: Path | None = None
    try:
        sqlite_path, kb_path, _backup_path = validate_local_default_layout(raw_root, settings)
    except DesktopPostgresError as exc:
        blockers.append({"code": exc.code, "message": exc.user_message})

    if recovery_root is not None:
        try:
            _validate_recovery_root(recovery_root, root_res)
        except DesktopPostgresError as exc:
            blockers.append({"code": exc.code, "message": exc.user_message})

    # If default layout failed, do NOT open any business SQLite DB or scan KB directory.
    layout_ok = sqlite_path is not None and kb_path is not None
    if not layout_ok:
        return {
            "action": "preflight",
            "read_only": True,
            "ok": False,
            "app_version": __version__,
            "switch_state_action": None,
            "settings": summary,
            "onnx_assets": check_onnx_model_assets(
                settings, data_root=root_res, check_runtime_imports=check_onnx_imports
            ),
            "dataset_profile": None,
            "kb_profile": None,
            "source_fingerprint": None,
            "instance_lock_state": _detect_writable_lock_state_readonly(root_res),
            "docker_status": {"status": "pending_verification", "reason_code": "LAYOUT_BLOCKED"},
            "pending_checks": [],
            "blockers": blockers,
            "plan_digest": None,
        }

    assert sqlite_path is not None and kb_path is not None
    if not blockers:
        try:
            _validate_common_paths_and_space(
                raw_root,
                sqlite_path,
                kb_path,
                forbid_repo_root=False,
                forbid_repo_root_sqlite=False,
                min_free_bytes_multiplier=min_free_bytes_multiplier,
                disk_usage_fn=disk_usage_fn,
            )
        except DesktopPostgresError as exc:
            blockers.append({"code": exc.code, "message": exc.user_message})

    # Inspect switch state read-only without creating .desktop/.
    state_decision = inspect_desktop_switch_state(root_res)
    if state_decision.action not in {"start_legacy", "start_rolled_back_legacy"}:
        blockers.append(
            {
                "code": state_decision.error_code or "DESKTOP_SWITCH_STATE_BLOCKED",
                "message": (
                    state_decision.user_message
                    or f"当前切换状态为 {state_decision.action}，不可直接发起新切换。"
                ),
            }
        )

    onnx_check = check_onnx_model_assets(
        settings, data_root=root_res, check_runtime_imports=check_onnx_imports
    )
    if not onnx_check["ok"]:
        blockers.append(
            {
                "code": onnx_check["reason_code"],
                "message": "ONNX 语义模型权重、tokenizer 或运行依赖缺失，正式模式已阻断。",
            }
        )

    dataset_profile: dict[str, Any] | None = None
    sqlite_fp: tuple[str, str | None] | None = None
    if (
        sqlite_path is not None
        and sqlite_path.is_file()
        and not _path_has_link_or_junction(sqlite_path)
    ):
        try:
            dataset_profile, sqlite_fp = _profile_sqlite_readonly(
                sqlite_path,
                expected_dimension=embedding_dim,
                expected_signature=expected_sig,
            )
            if not dataset_profile["integrity_ok"] or not dataset_profile["foreign_key_ok"]:
                blockers.append(
                    {
                        "code": "SOURCE_INTEGRITY_FAILED",
                        "message": "源 SQLite 完整性或外键核验失败。",
                    }
                )
            if dataset_profile["has_alembic_version"]:
                blockers.append(
                    {
                        "code": "SOURCE_STAMPED_UNEXPECTEDLY",
                        "message": "源库意外包含 alembic_version。",
                    }
                )
            if dataset_profile["table_count"] != 18:
                blockers.append(
                    {
                        "code": "SOURCE_TABLE_COUNT_INVALID",
                        "message": (
                            f"源库业务表数量应为 18，实测 {dataset_profile['table_count']}。"
                        ),
                    }
                )
            if (
                dataset_profile["embedding_dimension_mismatches"] > 0
                or dataset_profile["embedding_signature_mismatches"] > 0
            ):
                blockers.append(
                    {
                        "code": "SOURCE_VECTOR_SIGNATURE_MISMATCH",
                        "message": "源库向量维度或签名与有效配置不一致。",
                    }
                )
        except DesktopPostgresError as exc:
            blockers.append({"code": exc.code, "message": exc.user_message})
            pending_checks.append(exc.code)
        except sqlite3.Error:
            blockers.append(
                {"code": "SOURCE_READ_FAILED", "message": "只读打开源 SQLite 数据库失败。"}
            )
    else:
        blockers.append({"code": "SOURCE_DB_MISSING", "message": "未找到源 SQLite 文件。"})

    kb_file_count = 0
    kb_manifest_sha: str | None = None
    if kb_path.is_dir() and not _path_has_link_or_junction(kb_path):
        try:
            kb_manifest = scan_kb_directory(kb_path)
            kb_file_count = len(kb_manifest)
            kb_manifest_sha = compute_kb_manifest_sha256(kb_manifest)
        except MigrationDrillError as exc:
            blockers.append({"code": exc.code, "message": exc.user_message})
    else:
        blockers.append({"code": "KB_DIRECTORY_INVALID", "message": "未找到源知识库目录。"})

    instance_lock_state = _detect_writable_lock_state_readonly(root_res)
    if instance_lock_state != "not_present":
        pending_checks.append("instance_lock_write_stop_verification")

    docker_status = (
        _probe_docker_and_cached_image_readonly(DEFAULT_PG_IMAGE)
        if probe_docker
        else {"status": "pending_verification", "reason_code": "SKIPPED_BY_CALLER"}
    )
    if docker_status.get("status") != "ready":
        pending_checks.append(str(docker_status.get("reason_code") or "DOCKER_PENDING"))

    plan_digest: str | None = None
    if sqlite_fp is not None and kb_manifest_sha is not None:
        plan_digest = compute_local_plan_digest(
            data_root=root_res,
            sqlite_fingerprint=sqlite_fp,
            kb_manifest_sha256=kb_manifest_sha,
            embedding_signature=expected_sig,
            settings_summary=summary,
        )

    return {
        "action": "preflight",
        "read_only": True,
        "ok": len(blockers) == 0,
        "app_version": __version__,
        "switch_state_action": state_decision.action,
        "settings": summary,
        "onnx_assets": onnx_check,
        "dataset_profile": dataset_profile,
        "kb_profile": {
            "kb_dir": str(kb_path),
            "file_count": kb_file_count,
            "kb_manifest_sha256": kb_manifest_sha,
        },
        "source_fingerprint": (
            {"source_sqlite_sha256": sqlite_fp[0], "source_wal_sha256": sqlite_fp[1]}
            if sqlite_fp is not None
            else None
        ),
        "instance_lock_state": instance_lock_state,
        "docker_status": docker_status,
        "pending_checks": pending_checks,
        "blockers": blockers,
        "plan_digest": plan_digest,
    }


def create_persistent_recovery_point(
    data_root: Path,
    *,
    recovery_root: Path,
    operation_id: str,
    source_sqlite_path: Path,
    kb_dir: Path,
    settings_summary: dict[str, Any],
    embedding_dimension: int,
    embedding_signature: str,
    launch_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create a persistent out-of-repo recovery point independent of temporary switch-work."""
    if not _is_valid_operation_id(operation_id):
        raise DesktopPostgresError("DESKTOP_OPERATION_ID_INVALID", "恢复点操作编号格式非法。")
    root = validate_and_resolve_local_data_root(data_root)
    src_path = Path(source_sqlite_path).resolve()
    kb_path = Path(kb_dir).resolve()
    rec_base = _validate_recovery_root(recovery_root, root)
    rec_base.mkdir(parents=True, exist_ok=True)
    # Restrict ONLY the new exclusive child dir; never modify the user's existing parent dir ACL.
    rp_dir, perm_mode = _restrict_dir_permissions(
        rec_base, f"rp-{operation_id}-{secrets.token_hex(4)}"
    )

    src_fp = _source_sqlite_fingerprint(src_path)
    snap_path = rp_dir / "source_snapshot.db"
    snap = create_sqlite_readonly_snapshot(src_path, snap_path)
    snap_sha = _sha256_file(snap.snapshot_path)

    kb_manifest = scan_kb_directory(kb_path)
    kb_manifest_sha = compute_kb_manifest_sha256(kb_manifest)
    kb_zip_path = rp_dir / "kb_files.zip"
    kb_zip_sha = archive_kb_directory(kb_path, kb_zip_path, kb_manifest)

    # Copy extra original configuration files without following symlinks/junctions.
    extras_dir = rp_dir / "originals"
    copied_extras: dict[str, dict[str, Any]] = {}
    for rel in _EXTRA_ORIGINAL_CANDIDATES:
        candidate = root / rel
        if _path_has_link_or_junction(candidate, stop_at=root):
            continue
        if candidate.is_file():
            dest = extras_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(candidate, dest)
            copied_extras[rel] = {
                "size": dest.stat().st_size,
                "sha256": _sha256_file(dest),
            }

    manifest = {
        "schema_version": RECOVERY_POINT_SCHEMA_VERSION,
        "owner_tag": RECOVERY_POINT_OWNER_TAG,
        "operation_id": operation_id,
        "created_at": _utc_now_iso(),
        "app_version": __version__,
        "permission_mode": perm_mode,
        "data_root": str(root),
        "source_sqlite_sha256": src_fp[0],
        "source_wal_sha256": src_fp[1],
        "wal_present": snap.wal_present,
        "snapshot_filename": snap_path.name,
        "snapshot_sha256": snap_sha,
        "embedding_dimension": embedding_dimension,
        "embedding_signature": embedding_signature,
        "kb_zip_filename": kb_zip_path.name,
        "kb_zip_sha256": kb_zip_sha,
        "kb_manifest_sha256": kb_manifest_sha,
        "kb_files": kb_manifest,
        "extra_originals": copied_extras,
        "settings_summary": settings_summary,
        "launch_info": launch_info or {
            "entry": "scripts/start_desktop.py",
            "data_root": str(root),
            "cwd": str(root),
        },
    }
    manifest_path = rp_dir / "recovery-manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        "recovery_point_dir": str(rp_dir),
        "manifest_path": str(manifest_path),
        "snapshot_path": str(snap_path),
        "snapshot_sha256": snap_sha,
        "kb_manifest_sha256": kb_manifest_sha,
        "source_sqlite_sha256": src_fp[0],
        "source_wal_sha256": src_fp[1],
        "manifest": manifest,
    }


def trial_restore_recovery_point(recovery_point_dir: Path) -> dict[str, Any]:
    """Trial-restore snapshot & KB into a fresh empty directory BEFORE creating PostgreSQL."""
    rp_dir = Path(recovery_point_dir).resolve()
    manifest_path = rp_dir / "recovery-manifest.json"
    if not manifest_path.is_file():
        raise DesktopPostgresError(
            "RECOVERY_POINT_MANIFEST_MISSING",
            "持久恢复点缺少清单文件，已停止创建 PostgreSQL 实例。",
        )
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise DesktopPostgresError(
            "RECOVERY_POINT_CORRUPTED",
            "持久恢复点清单损坏，已停止创建 PostgreSQL 实例。",
        ) from exc

    snap_path = rp_dir / str(manifest["snapshot_filename"])
    kb_zip_path = rp_dir / str(manifest["kb_zip_filename"])
    if not snap_path.is_file() or _sha256_file(snap_path) != manifest.get("snapshot_sha256"):
        raise DesktopPostgresError(
            "RECOVERY_POINT_SNAPSHOT_CORRUPTED",
            "持久恢复点数据库快照摘要校验失败，已停止创建 PostgreSQL 实例。",
        )
    if not kb_zip_path.is_file() or _sha256_file(kb_zip_path) != manifest.get("kb_zip_sha256"):
        raise DesktopPostgresError(
            "RECOVERY_POINT_KB_CORRUPTED",
            "持久恢复点知识库归档摘要校验失败，已停止创建 PostgreSQL 实例。",
        )

    dim = int(manifest["embedding_dimension"])
    sig = str(manifest["embedding_signature"])
    kb_expected = dict(manifest["kb_files"])

    with tempfile.TemporaryDirectory(prefix="smartpv-trial-restore-") as tmp_dir:
        tmp_root = Path(tmp_dir)
        restored_db = tmp_root / "trial_restored.db"
        restored_kb = tmp_root / "trial_kb"
        shutil.copy2(snap_path, restored_db)
        if _sha256_file(restored_db) != manifest["snapshot_sha256"]:
            raise DesktopPostgresError(
                "RECOVERY_POINT_SNAPSHOT_CORRUPTED",
                "空目录试恢复拷贝数据库摘要不一致。",
            )
        conn = sqlite3.connect(f"{restored_db.resolve().as_uri()}?mode=rw", uri=True)
        try:
            integrity = conn.execute("PRAGMA integrity_check").fetchall()
            if len(integrity) != 1 or integrity[0][0] != "ok":
                raise DesktopPostgresError(
                    "RECOVERY_TRIAL_INTEGRITY_FAILED",
                    "空目录试恢复完整性校验失败。",
                )
            if conn.execute("PRAGMA foreign_key_check").fetchall():
                raise DesktopPostgresError(
                    "RECOVERY_TRIAL_FK_FAILED",
                    "空目录试恢复外键一致性校验失败。",
                )
            orig_sessions_count = int(
                conn.execute("SELECT COUNT(*) FROM login_sessions").fetchone()[0]
            )
            # Clear sessions only in disposable trial-restore DB; keep original snapshot intact.
            conn.execute("DELETE FROM login_sessions")
            conn.commit()
            cleared_sessions_count = int(
                conn.execute("SELECT COUNT(*) FROM login_sessions").fetchone()[0]
            )
        finally:
            conn.close()

        dataset_orig = preflight_validate_sqlite_snapshot(
            snap_path, expected_dimension=dim, expected_signature=sig
        )
        dataset_trial = preflight_validate_sqlite_snapshot(
            restored_db, expected_dimension=dim, expected_signature=sig
        )
        orig_17_digest = compute_canonical_content_digest(
            canonicalize_dataset(dataset_orig.tables_rows, expected_dimension=dim)
        )
        trial_17_digest = compute_canonical_content_digest(
            canonicalize_dataset(dataset_trial.tables_rows, expected_dimension=dim)
        )
        if orig_17_digest != trial_17_digest:
            raise DesktopPostgresError(
                "RECOVERY_TRIAL_DATA_MISMATCH",
                "空目录试恢复业务数据摘要与原始快照不一致。",
            )
        restore_kb_directory(kb_zip_path, manifest["kb_zip_sha256"], kb_expected, restored_kb)
        restored_kb_sha = compute_kb_manifest_sha256(scan_kb_directory(restored_kb))
        if restored_kb_sha != manifest["kb_manifest_sha256"]:
            raise DesktopPostgresError(
                "RECOVERY_TRIAL_KB_MISMATCH",
                "空目录试恢复知识库摘要与原始清单不一致。",
            )

    return {
        "ok": True,
        "snapshot_sha256": str(manifest["snapshot_sha256"]),
        "table_count": len(dataset_trial.table_names),
        "kb_file_count": len(kb_expected),
        "kb_manifest_sha256": restored_kb_sha,
        "original_snapshot_login_sessions": orig_sessions_count,
        "trial_restored_login_sessions": cleared_sessions_count,
        "business_17_tables_digest": trial_17_digest,
    }


def validate_local_account_credentials_coverage(
    dataset: Any,
    login_credentials: list[tuple[str, str]] | None,
    *,
    auth_enabled: bool,
) -> dict[str, dict[str, str]]:
    """Require real active admin + regular accounts when auth is enabled (no duplicate roles)."""
    if not auth_enabled:
        return {}
    creds = list(login_credentials or [])
    if not creds:
        raise DesktopPostgresError(
            "LOCAL_VERIFY_ACCOUNTS_REQUIRED",
            "开启身份认证时必须提供至少一个启用管理员和一个启用普通账号进行回读验证。",
        )
    users_by_name = {
        str(row.get("username") or ""): row
        for row in dataset.tables_rows.get("user_accounts", [])
        if row.get("active") is not False and str(row.get("username") or "")
    }
    expected_accounts: dict[str, dict[str, str]] = {}
    seen_usernames: set[str] = set()
    seen_admin = False
    seen_regular = False
    for username, password in creds:
        uname = str(username or "").strip()
        if not uname or not password:
            raise DesktopPostgresError(
                "LOCAL_VERIFY_ACCOUNTS_REQUIRED",
                "验证账号名或口令为空，已在创建 PG 前阻断。",
            )
        if uname in seen_usernames:
            raise DesktopPostgresError(
                "LOCAL_VERIFY_ROLES_INCOMPLETE",
                "重复提供同一验证账号不能替代管理员与普通两类账号覆盖。",
            )
        row = users_by_name.get(uname)
        if row is None:
            raise DesktopPostgresError(
                "LOCAL_VERIFY_ACCOUNTS_REQUIRED",
                f"验证账号 {uname} 不存在或已停用，已在创建 PG 前阻断。",
            )
        seen_usernames.add(uname)
        role = str(row.get("role") or "")
        expected_accounts[uname] = {"id": str(row["id"]), "role": role}
        if role == "admin":
            seen_admin = True
        else:
            seen_regular = True
    if not (seen_admin and seen_regular):
        raise DesktopPostgresError(
            "LOCAL_VERIFY_ROLES_INCOMPLETE",
            "正式认证模式必须同时验证至少一个启用管理员和一个启用普通账号。",
        )
    return expected_accounts


def _select_account_ids_for_parity(dataset: Any) -> list[str]:
    """Select representative admin & regular accounts from migrated data (no synthetic IDs)."""
    users = sorted(
        dataset.tables_rows.get("user_accounts", []),
        key=lambda row: (0 if row.get("role") == "admin" else 1, str(row.get("id") or "")),
    )
    selected: list[str] = []
    seen_roles: set[str] = set()
    for row in users:
        role = str(row.get("role") or "")
        uid = str(row.get("id") or "")
        if not uid or row.get("active") is False:
            continue
        if role not in seen_roles:
            selected.append(uid)
            seen_roles.add(role)
        if len(selected) >= 2:
            break
    if not selected and users:
        selected.append(str(users[0]["id"]))
    return selected


def _build_expected_sessions_map(
    dataset: Any,
) -> tuple[dict[str, list[dict[str, Any]]], list[tuple[str, str, str]]]:
    msgs_by_conv: dict[str, list[dict[str, Any]]] = {}
    for msg in dataset.tables_rows.get("messages", []):
        msgs_by_conv.setdefault(str(msg["session_id"]), []).append(msg)
    sessions_by_user: dict[str, list[dict[str, Any]]] = {}
    for conv in dataset.tables_rows.get("conversations", []):
        cid = str(conv["id"])
        uid = str(conv["user_id"])
        ordered_msgs = sorted(
            msgs_by_conv.get(cid, []),
            key=lambda m: (str(m["created_at"]), str(m["id"])),
        )
        sessions_by_user.setdefault(uid, []).append(
            {"id": cid, "message_ids": [str(m["id"]) for m in ordered_msgs]}
        )
    attachments: list[tuple[str, str, str]] = []
    for ctx in dataset.tables_rows.get("oam_session_contexts", []):
        bname = ctx.get("base_backup_name")
        bdata = ctx.get("base_backup_data")
        if bname and isinstance(bdata, (bytes, bytearray)):
            attachments.append(
                (str(ctx["session_id"]), str(bname), hashlib.sha256(bytes(bdata)).hexdigest())
            )
    return sessions_by_user, attachments


async def apply_local_desktop_switch(
    data_root: Path,
    *,
    recovery_root: Path,
    operation_id: str,
    confirm_operation_id: str,
    expected_plan_digest: str,
    confirm_no_pending_tasks: bool = False,
    confirm_no_unsent_drafts: bool = False,
    login_credentials: list[tuple[str, str]] | None = None,
    queries: list[str] | None = None,
    pg_manager: DesktopPostgresManager | None = None,
    embedding_probe_backend: Any | None = None,
    allow_missing_onnx_imports: bool = False,
    fault_after_table: str | None = None,
    _on_before_publish_stage: Callable[[str], None] | None = None,
    _crash_after_stage: str | None = None,
    _crash_after_backup_stage: str | None = None,
) -> dict[str, Any]:
    """Execute explicit local desktop switch using one verified recovery-point snapshot."""
    if not _is_valid_operation_id(operation_id) or operation_id != confirm_operation_id:
        raise DesktopPostgresError(
            "LOCAL_CONFIRMATION_REQUIRED",
            "写操作必须显式提供且两次确认一致的操作编号（--operation-id/--confirm-operation-id）。",
        )
    if not confirm_no_pending_tasks or not confirm_no_unsent_drafts:
        raise DesktopPostgresError(
            "SWITCH_BLOCKED_CONFIRMATION_MISSING",
            "正式切换前必须明确确认无未完成任务且无未发送草稿。",
        )

    root = validate_and_resolve_local_data_root(data_root)
    # Idempotent status check before touching locks/resources.
    initial_state = inspect_desktop_switch_state(root)
    if initial_state.action == "start_postgres":
        return {
            "ok": True,
            "status": "already_switched",
            "operation_id": (initial_state.pointer or {}).get("operation_id"),
            "target_identity": (initial_state.pointer or {}).get("target_identity"),
        }
    if initial_state.action in {
        "recoverable_publish",
        "recoverable_finalization",
        "recoverable_rollback",
    }:
        raise DesktopPostgresError(
            initial_state.error_code or "DESKTOP_OPERATION_UNFINISHED",
            "检测到未完成收尾的操作，请先执行 recover 动作。",
        )
    if initial_state.action == "stop":
        raise DesktopPostgresError(
            initial_state.error_code or "DESKTOP_SWITCH_STATE_BLOCKED",
            initial_state.user_message or "当前状态已阻断，请先执行 recover 或排查现场。",
        )

    preflight = preflight_local_desktop_switch(
        data_root,
        recovery_root=recovery_root,
        check_onnx_imports=not allow_missing_onnx_imports,
        probe_docker=False,
    )
    if not preflight["ok"]:
        first = preflight["blockers"][0]
        raise DesktopPostgresError(first["code"], first["message"])
    if preflight["plan_digest"] != expected_plan_digest:
        raise DesktopPostgresError(
            "LOCAL_PLAN_DIGEST_MISMATCH",
            "当前桌面数据或配置已相对预检结果发生变化，请重新执行 preflight。",
        )

    settings = load_effective_desktop_settings(root)
    sqlite_path, kb_path, _backup_path = validate_local_default_layout(data_root, settings)
    embedding_backend = str(settings.embedding_backend or "onnx").lower()
    embedding_dim = int(settings.vector_dimension)
    expected_sig = f"{embedding_backend}:{embedding_dim}"

    # Enforce real two-role credentials BEFORE creating any recovery artifacts or PG resources.
    if bool(settings.auth_enabled) and not list(login_credentials or []):
        raise DesktopPostgresError(
            "LOCAL_VERIFY_ACCOUNTS_REQUIRED",
            "开启身份认证时必须提供至少一个启用管理员和一个启用普通账号进行回读验证。",
        )

    # Build real embedding backend BEFORE provisioning PG (strict fail-closed when missing).
    if embedding_probe_backend is not None:
        backend = embedding_probe_backend
    else:
        from .services.semantic import EmbeddingUnavailableError, build_embedding_backend

        try:
            backend = build_embedding_backend(settings)
        except EmbeddingUnavailableError as exc:
            raise DesktopPostgresError(
                "ONNX_RUNTIME_UNAVAILABLE",
                f"正式模式语义向量后端不可用，已阻断切换：{exc}",
            ) from exc

    with ExitStack() as stack:
        stack.enter_context(acquire_desktop_instance_lock(root))
        check_switch_preconditions(
            root,
            has_pending_tasks=False,
            has_unsent_drafts=False,
            source_writer_active=False,
            instance_lock_held=True,
        )
        stack.enter_context(_hold_sqlite_write_reservation(sqlite_path))

        # Re-verify default layout, SQLite fingerprint & KB manifest INSIDE lock.
        sqlite_path, kb_path, _backup_path = validate_local_default_layout(data_root, settings)
        locked_fp = _source_sqlite_fingerprint(sqlite_path)
        expected_fp = preflight["source_fingerprint"]
        if locked_fp != (
            expected_fp["source_sqlite_sha256"],
            expected_fp["source_wal_sha256"],
        ):
            raise DesktopPostgresError(
                "SOURCE_MUTATED_BEFORE_SWITCH",
                "加锁复核发现源 SQLite 或 WAL 已变化，已中止切换。",
            )
        expected_kb_sha = str(preflight["kb_profile"]["kb_manifest_sha256"])
        locked_kb_sha = compute_kb_manifest_sha256(scan_kb_directory(kb_path))
        if locked_kb_sha != expected_kb_sha:
            raise DesktopPostgresError(
                "KB_MUTATED_BEFORE_PG_CREATE",
                "加锁复核发现源知识库清单已相对 preflight 变化，已中止切换。",
            )

        # Persistent recovery point & empty-dir trial restore BEFORE creating PG instance.
        rp = create_persistent_recovery_point(
            root,
            recovery_root=recovery_root,
            operation_id=operation_id,
            source_sqlite_path=sqlite_path,
            kb_dir=kb_path,
            settings_summary=preflight["settings"],
            embedding_dimension=embedding_dim,
            embedding_signature=expected_sig,
        )
        if rp["kb_manifest_sha256"] != expected_kb_sha:
            raise DesktopPostgresError(
                "KB_MUTATED_BEFORE_PG_CREATE",
                "恢复点知识库清单与 preflight 不一致，已在创建 PG 前阻断。",
            )
        trial = trial_restore_recovery_point(Path(rp["recovery_point_dir"]))
        if trial["kb_manifest_sha256"] != expected_kb_sha:
            raise DesktopPostgresError(
                "KB_MUTATED_BEFORE_PG_CREATE",
                "试恢复知识库清单与恢复点不一致，已在创建 PG 前阻断。",
            )
        if trial["snapshot_sha256"] != rp["snapshot_sha256"]:
            raise DesktopPostgresError(
                "RECOVERY_POINT_SNAPSHOT_MISMATCH",
                "试恢复快照摘要与恢复点不一致，已在创建 PG 前阻断。",
            )

        # Validate real active admin + regular accounts from the verified snapshot BEFORE PG.
        dataset_for_auth = preflight_validate_sqlite_snapshot(
            Path(rp["snapshot_path"]),
            expected_dimension=embedding_dim,
            expected_signature=expected_sig,
        )
        expected_accounts = validate_local_account_credentials_coverage(
            dataset_for_auth,
            login_credentials,
            auth_enabled=bool(settings.auth_enabled),
        )
        parity_account_ids = (
            [info["id"] for info in expected_accounts.values()]
            if expected_accounts
            else _select_account_ids_for_parity(dataset_for_auth)
        )

        async def _local_rag_check(source_snap_url: str, target_url: str, dataset: Any) -> None:
            active_queries = list(queries or []) or derive_representative_chinese_queries(dataset)
            if not active_queries:
                raise DesktopPostgresError(
                    "SWITCH_RAG_QUERIES_EMPTY",
                    "无法从已核验快照中提取代表性中文查询，请通过 --query 显式提供。",
                )
            parity = await verify_rag_and_permissions_parity(
                source_snap_url,
                target_url,
                backend=backend,
                queries=active_queries,
                account_ids=parity_account_ids,
                effective_settings=settings,
                top_k=5,
                embedding_dimension=embedding_dim,
                require_non_empty=True,
            )
            if not parity["ok"]:
                raise DesktopPostgresError(
                    "SWITCH_RAG_PARITY_FAILED",
                    "迁移前后真实配置下的检索 Top-K 或账号可见范围不一致，已阻断发布。",
                )

        def _local_app_readback(endpoint: Any, _recon: dict[str, Any], frozen_kb_dir: Path) -> Any:
            sess_map, atts = _build_expected_sessions_map(dataset_for_auth)
            return _verify_local_desktop_app_readback(
                root,
                endpoint,
                managed_kb_dir=frozen_kb_dir,
                login_credentials=login_credentials,
                expected_accounts_by_username=expected_accounts or None,
                expected_sessions_by_user=sess_map,
                expected_attachments=atts,
                auth_enabled=bool(settings.auth_enabled),
            )

        res = await _execute_verified_switch_pipeline(
            root,
            source_sqlite_path=sqlite_path,
            kb_dir=kb_path,
            embedding_backend=embedding_backend,
            embedding_dimension=embedding_dim,
            expected_signature=expected_sig,
            rag_verifier=_local_rag_check,
            app_readback_fn=_local_app_readback,
            pre_verified_snapshot_path=Path(rp["snapshot_path"]),
            expected_snapshot_sha256=str(rp["snapshot_sha256"]),
            expected_kb_manifest_sha256=expected_kb_sha,
            operation_id=operation_id,
            has_pending_tasks=False,
            has_unsent_drafts=False,
            source_writer_active=False,
            pg_manager=pg_manager,
            fault_after_table=fault_after_table,
            instance_lock_held=True,
            sqlite_lock_held=True,
            _on_before_publish_stage=_on_before_publish_stage,
            _crash_after_stage=_crash_after_stage,
            _crash_after_backup_stage=_crash_after_backup_stage,
        )
        res["recovery_point"] = {
            "recovery_point_dir": rp["recovery_point_dir"],
            "manifest_path": rp["manifest_path"],
            "snapshot_sha256": rp["snapshot_sha256"],
            "kb_manifest_sha256": rp["kb_manifest_sha256"],
            "trial_restore": trial,
        }
        return res


def recover_local_desktop_switch(
    data_root: Path,
    *,
    operation_id: str,
    confirm_operation_id: str,
    pg_manager: DesktopPostgresManager | None = None,
) -> dict[str, Any]:
    """Recover pending publish, pending backup finalization, rollback, or pre-publish failure."""
    if not _is_valid_operation_id(operation_id) or operation_id != confirm_operation_id:
        raise DesktopPostgresError(
            "LOCAL_CONFIRMATION_REQUIRED",
            "恢复操作必须显式提供且两次确认一致的操作编号。",
        )
    root = validate_and_resolve_local_data_root(data_root)
    decision = inspect_desktop_switch_state(root)
    state = load_operation_state(root)
    settings = load_effective_desktop_settings(root)
    sqlite_path = resolve_sqlite_path_from_url(str(settings.database_url or ""), root)
    kb_path = resolve_configured_dir(str(settings.knowledge_base_dir or "knowledge_base"), root)

    if decision.action == "recoverable_rollback":
        return recover_incomplete_rollback(
            root,
            operation_id=operation_id,
            pg_manager=pg_manager,
        )
    if decision.action == "start_rolled_back_legacy":
        actual_rb_id = (decision.pointer or {}).get("rollback_operation_id")
        if actual_rb_id != operation_id:
            raise DesktopPostgresError(
                "RECOVER_OPERATION_MISMATCH",
                "指定操作编号与已完成回退记录编号不一致。",
            )
        return {
            "status": "already_finalized",
            "mode": "rolled_back_legacy",
            "rollback_operation_id": actual_rb_id,
        }
    if decision.action == "recoverable_finalization":
        return recover_incomplete_publish(
            root,
            expected_operation_id=operation_id,
            pg_manager=pg_manager,
        )
    if decision.action == "recoverable_publish":
        return recover_incomplete_publish(
            root,
            expected_operation_id=operation_id,
            source_sqlite_path=sqlite_path,
            kb_dir=kb_path,
            pg_manager=pg_manager,
        )
    if decision.action == "start_postgres":
        actual_op_id = (decision.pointer or {}).get("operation_id")
        if actual_op_id != operation_id:
            raise DesktopPostgresError(
                "RECOVER_OPERATION_MISMATCH",
                "指定操作编号与已完成切换记录编号不一致。",
            )
        return {
            "status": "already_finalized",
            "mode": "postgres",
            "operation_id": actual_op_id,
        }
    if decision.action == "start_legacy" and not state.get("quarantined_targets"):
        return {"status": "idle", "mode": "never_switched"}

    # Pre-publish failure safe closure (only when no pointer/pending publish/completed record).
    if (
        state.get("pending_publish_record") is None
        and state.get("switch_completed_record") is None
        and state.get("pending_rollback_record") is None
        and sqlite_path is not None
    ):
        return close_pre_publish_failed_maintenance(
            root,
            source_sqlite_path=sqlite_path,
            kb_dir=kb_path,
            expected_dimension=int(settings.vector_dimension),
            expected_signature=(
                f"{str(settings.embedding_backend or 'onnx').lower()}"
                f":{int(settings.vector_dimension)}"
            ),
            operation_id=operation_id,
        )

    raise DesktopPostgresError(
        decision.error_code or "DESKTOP_RECOVERY_BLOCKED",
        decision.user_message or "当前持久化状态存在冲突或证据不足，已停下保留现场。",
    )


def check_local_desktop_rollback(
    data_root: Path,
    *,
    pg_manager: DesktopPostgresManager | None = None,
) -> dict[str, Any]:
    """Strictly read-only rollback safety check (never starts containers or mutates files)."""
    try:
        root = validate_and_resolve_local_data_root(data_root)
    except DesktopPostgresError as exc:
        return {
            "action": "rollback-check",
            "read_only": True,
            "safe_to_repoint_old_sqlite": False,
            "reason_code": exc.code,
            "message": exc.user_message,
        }
    decision = inspect_desktop_switch_state(root)
    if decision.action == "start_rolled_back_legacy":
        return {
            "action": "rollback-check",
            "read_only": True,
            "safe_to_repoint_old_sqlite": False,
            "reason_code": "ALREADY_ROLLED_BACK",
            "message": "当前桌面已处于受控回退状态。",
        }
    if decision.action != "start_postgres" or decision.pointer is None:
        return {
            "action": "rollback-check",
            "read_only": True,
            "safe_to_repoint_old_sqlite": False,
            "reason_code": decision.error_code or "ROLLBACK_NOT_APPLICABLE",
            "message": decision.user_message or f"当前状态 ({decision.action}) 不允许直接回退。",
        }

    pointer = decision.pointer
    settings = load_effective_desktop_settings(root)
    try:
        sqlite_path, kb_path, _backup_path = validate_local_default_layout(data_root, settings)
    except DesktopPostgresError as exc:
        return {
            "action": "rollback-check",
            "read_only": True,
            "safe_to_repoint_old_sqlite": False,
            "reason_code": exc.code,
            "message": exc.user_message,
        }
    if not sqlite_path.is_file() or not kb_path.is_dir():
        return {
            "action": "rollback-check",
            "read_only": True,
            "safe_to_repoint_old_sqlite": False,
            "reason_code": "ROLLBACK_ORIGINAL_MISSING",
            "message": "缺少原 SQLite 或原知识库目录，禁止直接回退。",
        }
    try:
        managed_kb_dir = resolve_managed_kb_dir(root, pointer)
        running_kb_sha = compute_kb_manifest_sha256(scan_kb_directory(managed_kb_dir))
        orig_kb_sha = compute_kb_manifest_sha256(scan_kb_directory(kb_path))
    except (DesktopPostgresError, MigrationDrillError) as exc:
        return {
            "action": "rollback-check",
            "read_only": True,
            "safe_to_repoint_old_sqlite": False,
            "reason_code": getattr(exc, "code", "ROLLBACK_KB_INVALID"),
            "message": "无法读取或核验知识库目录清单，禁止直接回退。",
        }

    src_fp = _source_sqlite_fingerprint(sqlite_path)
    src_ev = pointer["source_evidence"]
    if src_fp != (src_ev["source_sqlite_sha256"], src_ev["source_wal_sha256"]):
        return {
            "action": "rollback-check",
            "read_only": True,
            "safe_to_repoint_old_sqlite": False,
            "reason_code": "ROLLBACK_SOURCE_MUTATED",
            "message": "原 SQLite 主文件或 WAL 与切换基线不一致，禁止直接回退。",
        }
    if orig_kb_sha != pointer["kb_evidence"]["kb_manifest_sha256"]:
        return {
            "action": "rollback-check",
            "read_only": True,
            "safe_to_repoint_old_sqlite": False,
            "reason_code": "ROLLBACK_ORIG_KB_MUTATED",
            "message": "原知识库目录与切换基线不一致，禁止直接回退。",
        }

    # Check PG read-only without starting a stopped container.
    from concurrent.futures import ThreadPoolExecutor

    from .sqlite_pg_migration import read_pg_canonical_dataset

    exp_target = pointer["target_identity"]
    try:
        manifest_path = root / ".desktop" / "postgres-instance.json"
        creds_path = root / ".desktop" / "postgres-credentials.json"
        if not manifest_path.is_file() or not creds_path.is_file():
            raise DesktopPostgresError(
                "DESKTOP_PG_INSTANCE_NOT_INITIALIZED", "缺少实例清单或凭据。"
            )
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        creds = json.loads(creds_path.read_text(encoding="utf-8"))
        if pg_manager is not None:
            ep = pg_manager.ensure_ready(
                embedding_backend=str(exp_target["embedding_backend"]),
                embedding_dimension=int(exp_target["embedding_dimension"]),
            )
            pg_url = ep.render_url()
        else:
            docker_exe = resolve_docker_executable()
            ctr_ref = str(manifest.get("container_id") or manifest.get("container_name") or "")
            port_res = subprocess.run(
                [docker_exe, "port", ctr_ref, "5432/tcp"],
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                text=True,
                timeout=5,
                check=False,
            )
            if port_res.returncode != 0 or not (port_res.stdout or "").strip():
                return {
                    "action": "rollback-check",
                    "read_only": True,
                    "safe_to_repoint_old_sqlite": False,
                    "reason_code": "PG_STATUS_PENDING_VERIFICATION",
                    "message": "目标 PG 容器未运行或无法只读查询端口（只读预检不主动拉起服务）。",
                }
            from .desktop_postgres import _parse_loopback_port

            port = _parse_loopback_port(port_res.stdout)
            pg_url = (
                f"postgresql+asyncpg://{manifest['username']}:{creds['password']}"
                f"@127.0.0.1:{port}/{manifest['database_name']}"
            )
        coro = read_pg_canonical_dataset(
            pg_url, expected_dimension=int(exp_target["embedding_dimension"])
        )
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            actual_canonical = asyncio.run(coro)
        else:
            with ThreadPoolExecutor(max_workers=1) as pool_ex:
                actual_canonical = pool_ex.submit(lambda: asyncio.run(coro)).result()
    except Exception:
        return {
            "action": "rollback-check",
            "read_only": True,
            "safe_to_repoint_old_sqlite": False,
            "reason_code": "PG_STATUS_PENDING_VERIFICATION",
            "message": "无法只读核验目标 PostgreSQL 当前数据，待核验。",
        }

    current_stats = {
        "table_counts": {tbl: len(rows) for tbl, rows in actual_canonical.items()},
        "content_digest": compute_canonical_content_digest(actual_canonical),
        "kb_manifest_sha256": running_kb_sha,
    }
    safety = evaluate_rollback_safety(pointer["switch_baseline"], current_stats)
    return {
        "action": "rollback-check",
        "read_only": True,
        "switch_operation_id": pointer["operation_id"],
        "pg_content_digest": current_stats["content_digest"],
        "running_kb_manifest_sha256": running_kb_sha,
        **safety,
    }


def execute_local_desktop_rollback(
    data_root: Path,
    *,
    recovery_root: Path,
    operation_id: str,
    confirm_operation_id: str,
    confirm_switch_operation_id: str,
    pg_manager: DesktopPostgresManager | None = None,
    _crash_after_rollback_stage: str | None = None,
) -> dict[str, Any]:
    if not _is_valid_operation_id(operation_id) or operation_id != confirm_operation_id:
        raise DesktopPostgresError(
            "LOCAL_CONFIRMATION_REQUIRED",
            "回退操作必须显式提供且两次确认一致的操作编号。",
        )
    root = validate_and_resolve_local_data_root(data_root)
    rec_base = _validate_recovery_root(recovery_root, root)
    pg_archive_dir = rec_base / f"pg-pre-rollback-{operation_id}"
    settings = load_effective_desktop_settings(root)
    sqlite_path, kb_path, _backup_path = validate_local_default_layout(data_root, settings)
    return execute_controlled_rollback(
        root,
        source_sqlite_path=sqlite_path,
        kb_dir=kb_path,
        rollback_operation_id=operation_id,
        expected_switch_operation_id=confirm_switch_operation_id,
        pg_recovery_dir=pg_archive_dir,
        pg_manager=pg_manager,
        _crash_after_rollback_stage=_crash_after_rollback_stage,
    )

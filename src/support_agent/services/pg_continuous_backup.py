"""Continuous PostgreSQL backup scheduling with MVCC snapshot consistency & archive checks."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import secrets
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy.engine import make_url

from .file_lock import file_lock

logger = logging.getLogger(__name__)

PG_BACKUP_REGISTRY = "pg-backup-registry.json"
PG_BACKUP_STATE = "pg-automatic-state.json"
PG_BACKUP_LOCK = "pg-automatic.lock"
PG_BACKUP_OWNER_TAG = "smartpv-pg-auto-backup"
PG_PENDING_DIRNAME = ".pending"
PG_CANDIDATE_MANIFEST = "candidate-manifest.json"
_REQUIRED_BATCH_FILES = ("database.dump", "kb_files.zip", "batch_manifest.json")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(65536):
            digest.update(chunk)
    return digest.hexdigest()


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
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def is_legacy_sqlite_zip_name(name: str) -> bool:
    return name.startswith("backup-") and name.endswith(".zip")


def load_pg_backup_registry_strict(backup_dir: Path) -> list[dict[str, Any]]:
    """Load formal registry strictly; corrupt JSON or invalid shape MUST raise (never empty)."""
    path = Path(backup_dir).resolve() / PG_BACKUP_REGISTRY
    if not path.exists():
        return []
    if not path.is_file():
        raise RuntimeError("PG_BACKUP_REGISTRY_CORRUPTED: 正式备份登记路径不是有效文件。")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError("PG_BACKUP_REGISTRY_CORRUPTED: 正式备份登记文件损坏。") from exc
    if not isinstance(data, dict) or not isinstance(data.get("batches"), list):
        raise RuntimeError("PG_BACKUP_REGISTRY_CORRUPTED: 正式备份登记结构无效。")
    batches: list[dict[str, Any]] = []
    for item in data["batches"]:
        if not isinstance(item, dict) or not str(item.get("batch_id") or "").strip():
            raise RuntimeError("PG_BACKUP_REGISTRY_CORRUPTED: 正式备份登记条目无效。")
        batches.append(item)
    return batches


def load_pg_backup_registry(backup_dir: Path) -> list[dict[str, Any]]:
    path = Path(backup_dir).resolve() / PG_BACKUP_REGISTRY
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        batches = data.get("batches", []) if isinstance(data, dict) else []
        return [item for item in batches if isinstance(item, dict)]
    except (OSError, ValueError):
        return []


def load_pg_backup_state(backup_dir: Path) -> dict[str, Any]:
    path = Path(backup_dir).resolve() / PG_BACKUP_STATE
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _resolve_managed_container_for_url(database_url: str, data_root: Path | None) -> str | None:
    """Return container ref ONLY when explicitly registered for this local data root & DB name."""
    if data_root is None:
        return None
    manifest_path = Path(data_root).resolve() / ".desktop" / "postgres-instance.json"
    if not manifest_path.is_file():
        return None
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        parsed = make_url(database_url)
    except Exception:
        return None
    if (
        manifest.get("initialized") is True
        and str(manifest.get("database_name") or "") == str(parsed.database or "")
        and (parsed.host or "").lower() in {"127.0.0.1", "localhost", "::1"}
    ):
        return str(manifest.get("container_id") or manifest.get("container_name") or "") or None
    return None


def _run_pg_dump_bytes(
    database_url: str,
    *,
    data_root: Path | None = None,
    snapshot_id: str | None = None,
) -> bytes:
    parsed = make_url(database_url)
    if (parsed.get_backend_name() or "").lower() != "postgresql":
        raise RuntimeError("PG_DUMP_UNSUPPORTED_BACKEND: 仅支持 PostgreSQL 数据库归档。")
    user = parsed.username or ""
    password = parsed.password or ""
    db_name = parsed.database or ""
    host = parsed.host or "127.0.0.1"
    port = str(parsed.port or 5432)

    env = os.environ.copy()
    env["PGPASSWORD"] = password
    snap_args = [f"--snapshot={snapshot_id}"] if snapshot_id else []

    local_pg_dump = shutil.which("pg_dump")
    if local_pg_dump:
        proc = subprocess.run(
            [local_pg_dump, "-Fc", *snap_args, "-h", host, "-p", port, "-U", user, "-d", db_name],
            env=env,
            capture_output=True,
            text=False,
            timeout=120,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.startswith(b"PGDMP"):
            raise RuntimeError("PG_DUMP_FAILED: 原生 pg_dump 归档失败。")
        return proc.stdout

    container_ref = _resolve_managed_container_for_url(database_url, data_root)
    if container_ref:
        from ..desktop_postgres import resolve_docker_executable

        docker_exe = resolve_docker_executable()
        proc = subprocess.run(
            [
                docker_exe,
                "exec",
                "-e",
                "PGPASSWORD",
                container_ref,
                "pg_dump",
                "-Fc",
                *snap_args,
                "-U",
                user,
                "-d",
                db_name,
            ],
            env=env,
            capture_output=True,
            text=False,
            timeout=120,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.startswith(b"PGDMP"):
            raise RuntimeError("PG_DUMP_FAILED: 受管容器内 pg_dump 归档失败。")
        return proc.stdout

    raise RuntimeError(
        "PG_DUMP_UNAVAILABLE: 未找到本机 pg_dump 且未登记匹配的受管桌面 PostgreSQL 容器。"
    )


def _list_pg_archive_catalog(
    dump_bytes: bytes,
    *,
    database_url: str | None = None,
    data_root: Path | None = None,
    archive_lister: Callable[[bytes], str] | None = None,
) -> str:
    """Validate and list a PostgreSQL custom archive using real pg_restore --list."""
    if archive_lister is not None:
        return archive_lister(dump_bytes)

    local_pg_restore = shutil.which("pg_restore")
    if local_pg_restore:
        proc = subprocess.run(
            [local_pg_restore, "--list"],
            input=dump_bytes,
            capture_output=True,
            text=False,
            timeout=60,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError("PG_BACKUP_ARCHIVE_CORRUPT: pg_restore 无法解析归档目录。")
        return proc.stdout.decode("utf-8", errors="replace")

    if database_url:
        container_ref = _resolve_managed_container_for_url(database_url, data_root)
        if container_ref:
            from ..desktop_postgres import resolve_docker_executable

            docker_exe = resolve_docker_executable()
            proc = subprocess.run(
                [docker_exe, "exec", "-i", container_ref, "pg_restore", "--list"],
                input=dump_bytes,
                capture_output=True,
                text=False,
                timeout=60,
                check=False,
            )
            if proc.returncode != 0:
                raise RuntimeError("PG_BACKUP_ARCHIVE_CORRUPT: 容器内 pg_restore 无法解析归档。")
            return proc.stdout.decode("utf-8", errors="replace")

    raise RuntimeError(
        "PG_RESTORE_UNAVAILABLE: 缺少 pg_restore 工具，无法验证 PostgreSQL 归档可解析性。"
    )


def _verify_archive_catalog_has_all_tables(catalog_text: str) -> bool:
    """Confirm pg_restore --list contains TABLE DATA entries for all 18 ORM tables & alembic."""
    from .. import models  # noqa: F401
    from ..db import Base

    required = set(Base.metadata.tables.keys()) | {"alembic_version"}
    found_data: set[str] = set()
    for line in catalog_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(";"):
            continue
        if " TABLE DATA " in stripped:
            parts = stripped.split()
            # Format: <id>; <oid> <table> TABLE DATA <schema> <name> <owner>
            try:
                td_idx = parts.index("DATA")
                table_name = parts[td_idx + 2]
                found_data.add(table_name)
            except (ValueError, IndexError):
                continue
    return required.issubset(found_data)


def _capture_consistent_snapshot_and_dump(
    database_url: str,
    *,
    data_root: Path | None = None,
    pg_dump_fn: Callable[[str], bytes] | None = None,
) -> tuple[bytes, str, dict[str, int]]:
    """Export one MVCC snapshot so pg_dump and all 18 table counts come from the exact same view."""
    import sqlalchemy as sa
    from sqlalchemy import pool
    from sqlalchemy.ext.asyncio import create_async_engine

    from .. import models  # noqa: F401
    from ..db import Base

    async def _run() -> tuple[bytes, str, dict[str, int]]:
        eng = create_async_engine(database_url, poolclass=pool.NullPool)
        try:
            async with eng.connect() as conn:
                conn = await conn.execution_options(
                    isolation_level="REPEATABLE READ",
                )
                await conn.begin()
                try:
                    await conn.execute(sa.text("SET TRANSACTION READ ONLY"))
                    snap_id = str(
                        (await conn.execute(sa.text("SELECT pg_export_snapshot()"))).scalar_one()
                    )
                    rev = (
                        await conn.execute(
                            sa.text(
                                "SELECT COALESCE("
                                "(SELECT version_num FROM alembic_version LIMIT 1), ''"
                                ")"
                            )
                        )
                    ).scalar_one()
                    counts: dict[str, int] = {}
                    for table in Base.metadata.sorted_tables:
                        val = (
                            await conn.execute(sa.select(sa.func.count()).select_from(table))
                        ).scalar_one()
                        counts[table.name] = int(val)

                    if pg_dump_fn is not None:
                        dump_bytes = pg_dump_fn(database_url)
                    else:
                        dump_bytes = await asyncio.to_thread(
                            _run_pg_dump_bytes,
                            database_url,
                            data_root=data_root,
                            snapshot_id=snap_id,
                        )
                    return dump_bytes, str(rev), counts
                finally:
                    await conn.rollback()
        finally:
            await eng.dispose()

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_run())
    with ThreadPoolExecutor(max_workers=1) as executor:
        return executor.submit(lambda: asyncio.run(_run())).result()


def create_pg_backup_batch(
    settings: Any,
    batch_dir: Path,
    batch_id: str,
    *,
    data_root: Path | None = None,
    pg_dump_fn: Callable[[str], bytes] | None = None,
    expected_signature: str | None = None,
) -> dict[str, Any]:
    """Create a snapshot-consistent PG backup batch (database.dump + kb_files.zip + manifest)."""
    from ..sqlite_pg_migration import archive_kb_directory, scan_kb_directory

    if batch_dir.exists():
        raise RuntimeError("BACKUP_BATCH_DIR_EXISTS: 备份批次目录已存在，拒绝覆盖。")

    kb_dir = Path(settings.knowledge_base_dir).resolve()
    kb_dir.mkdir(parents=True, exist_ok=True)
    kb_manifest = scan_kb_directory(kb_dir)

    if (
        pg_dump_fn is None
        and not shutil.which("pg_dump")
        and not _resolve_managed_container_for_url(settings.database_url, data_root)
    ):
        raise RuntimeError(
            "PG_DUMP_UNAVAILABLE: 未找到本机 pg_dump 且未登记匹配的受管桌面 PostgreSQL 容器。"
        )

    dump_bytes, alembic_rev, table_counts = _capture_consistent_snapshot_and_dump(
        settings.database_url,
        data_root=data_root,
        pg_dump_fn=pg_dump_fn,
    )
    if not isinstance(dump_bytes, (bytes, bytearray)) or not bytes(dump_bytes).startswith(b"PGDMP"):
        raise RuntimeError("PG_DUMP_INVALID: 生成的数据库归档缺少有效 PGDMP 魔数。")

    backend = str(settings.embedding_backend or "onnx").lower()
    dimension = int(settings.vector_dimension)
    signature = expected_signature or f"{backend}:{dimension}"

    batch_dir.parent.mkdir(parents=True, exist_ok=True)
    stage_dir = batch_dir.parent / f".pg_batch_stage_{secrets.token_hex(6)}"
    stage_dir.mkdir(parents=True, exist_ok=False)
    try:
        dump_path = stage_dir / "database.dump"
        kb_zip_path = stage_dir / "kb_files.zip"
        manifest_path = stage_dir / "batch_manifest.json"

        dump_path.write_bytes(bytes(dump_bytes))
        kb_zip_sha = archive_kb_directory(kb_dir, kb_zip_path, kb_manifest)

        manifest = {
            "owner_tag": PG_BACKUP_OWNER_TAG,
            "batch_id": batch_id,
            "snapshot_consistent": True,
            "alembic_revision": alembic_rev,
            "embedding_backend": backend,
            "embedding_dimension": dimension,
            "embedding_signature": signature,
            "pg_dump_bytes": dump_path.stat().st_size,
            "pg_dump_sha256": _sha256_file(dump_path),
            "kb_zip_bytes": kb_zip_path.stat().st_size,
            "kb_zip_sha256": kb_zip_sha,
            "kb_file_count": len(kb_manifest),
            "kb_files": kb_manifest,
            "db_table_counts": table_counts,
        }
        manifest_bytes = json.dumps(
            manifest, ensure_ascii=False, indent=2, sort_keys=True
        ).encode("utf-8")
        manifest_path.write_bytes(manifest_bytes)
        manifest_sha = _sha256_bytes(manifest_bytes)
        stage_dir.rename(batch_dir)
    except Exception:
        if stage_dir.exists():
            shutil.rmtree(stage_dir, ignore_errors=True)
        raise

    return {**manifest, "manifest_sha256": manifest_sha}


def verify_pg_backup_batch(
    batch_dir: Path,
    expected_entry: dict[str, Any],
    *,
    expected_backend: str | None = None,
    expected_dimension: int | None = None,
    expected_signature: str | None = None,
    database_url: str | None = None,
    data_root: Path | None = None,
    archive_lister: Callable[[bytes], str] | None = None,
    require_archive_catalog: bool = True,
) -> bool:
    """Verify bytes AND real pg_restore --list catalog; rejects fake PGDMP-only headers."""
    from ..sqlite_pg_migration import verify_backup_batch_integrity

    if not batch_dir.is_dir():
        return False
    for filename in _REQUIRED_BATCH_FILES:
        if not (batch_dir / filename).is_file():
            return False

    batch_id = str(expected_entry.get("batch_id") or "")
    manifest_sha = str(expected_entry.get("manifest_sha256") or "")
    if not batch_id or len(manifest_sha) != 64:
        return False

    manifest_path = batch_dir / "batch_manifest.json"
    try:
        manifest_raw = manifest_path.read_bytes()
        if _sha256_bytes(manifest_raw) != manifest_sha:
            return False
        manifest = json.loads(manifest_raw.decode("utf-8"))
    except (OSError, ValueError):
        return False

    if not isinstance(manifest, dict) or manifest.get("owner_tag") != PG_BACKUP_OWNER_TAG:
        return False

    backend = expected_backend or str(manifest.get("embedding_backend") or "")
    dim = (
        expected_dimension
        if expected_dimension is not None
        else manifest.get("embedding_dimension")
    )
    sig = expected_signature or str(manifest.get("embedding_signature") or "")
    if not backend or not isinstance(dim, int) or not sig:
        return False

    try:
        verify_backup_batch_integrity(
            batch_dir,
            expected_batch_id=batch_id,
            expected_manifest_sha256=manifest_sha,
            expected_backend=backend,
            expected_dimension=dim,
            expected_signature=sig,
        )
        if require_archive_catalog:
            dump_bytes = (batch_dir / "database.dump").read_bytes()
            catalog = _list_pg_archive_catalog(
                dump_bytes,
                database_url=database_url,
                data_root=data_root,
                archive_lister=archive_lister,
            )
            if not _verify_archive_catalog_has_all_tables(catalog):
                return False
    except Exception:
        return False
    return True


def _restore_and_verify_batch_in_empty_db(
    batch_dir: Path,
    batch_id: str,
    *,
    expected_manifest_sha256: str,
    expected_backend: str,
    expected_dimension: int,
    expected_signature: str,
    expected_content_digest: str | None = None,
    expected_table_counts: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Restore a batch in a disposable template0 DB without touching locks, registry, or state."""
    from ..pg_restore_drill import PgDrillSession
    from ..sqlite_pg_migration import restore_backup_batch

    def _run_restore() -> dict[str, Any]:
        with PgDrillSession() as drill:
            return asyncio.run(
                restore_backup_batch(
                    drill,
                    batch_dir,
                    drill.restore_db,
                    drill.drill_dir / "restored_kb",
                    expected_batch_id=batch_id,
                    expected_manifest_sha256=expected_manifest_sha256,
                    expected_backend=expected_backend,
                    expected_dimension=expected_dimension,
                    expected_signature=expected_signature,
                )
            )

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        res = _run_restore()
    else:
        with ThreadPoolExecutor(max_workers=1) as executor:
            res = executor.submit(_run_restore).result()

    archive_ok = res.get("ok") is True and res.get("stage") == "published"
    restored_counts = res.get("db_table_counts")
    restored_digest = res.get("restored_content_digest")
    mismatch_code: str | None = None
    if archive_ok:
        if expected_table_counts is not None and restored_counts != expected_table_counts:
            mismatch_code = "RESTORED_ROW_COUNT_MISMATCH"
        elif (
            expected_content_digest is not None
            and restored_digest != expected_content_digest
        ):
            mismatch_code = "RESTORED_CONTENT_DIGEST_MISMATCH"

    return {
        "ok": archive_ok and mismatch_code is None,
        "archive_ok": archive_ok,
        "error_code": mismatch_code if archive_ok else "restore_archive_corrupt",
        "batch_id": batch_id,
        "manifest_sha256": expected_manifest_sha256,
        "table_count": res.get("table_count"),
        "db_table_counts": restored_counts,
        "restored_content_digest": restored_digest,
        "kb_file_count": res.get("kb_file_count"),
        "restored_kb_manifest_sha256": res.get("restored_kb_manifest_sha256"),
    }


def verify_batch_restore_in_empty_db(
    backup_dir: Path,
    batch_id: str,
    *,
    expected_backend: str,
    expected_dimension: int,
    expected_signature: str,
    expected_content_digest: str | None = None,
    expected_table_counts: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Restore one PG batch into a disposable template0 DB and verify optional expectations.

    Backup archive integrity is separated from caller-supplied switch expectations so a
    switch-baseline drift NEVER corrupts or overwrites the registry's last good batch.
    """
    folder = Path(backup_dir).resolve()
    registry = load_pg_backup_registry(folder)
    entry = next((e for e in registry if e.get("batch_id") == batch_id), None)
    if entry is None:
        raise RuntimeError("BACKUP_BATCH_NOT_REGISTERED: 批次未在登记表中找到。")

    manifest_sha = str(entry["manifest_sha256"])
    res = _restore_and_verify_batch_in_empty_db(
        folder / batch_id,
        batch_id,
        expected_manifest_sha256=manifest_sha,
        expected_backend=expected_backend,
        expected_dimension=expected_dimension,
        expected_signature=expected_signature,
        expected_content_digest=expected_content_digest,
        expected_table_counts=expected_table_counts,
    )
    archive_ok = bool(res["archive_ok"])
    mismatch_code = res["error_code"] if archive_ok else None

    # Only update registry/state when the archive ITSELF failed or fully passed expectations.
    if mismatch_code is None:
        with file_lock(folder / PG_BACKUP_LOCK):
            registry = load_pg_backup_registry_strict(folder)
            entry = next((e for e in registry if e.get("batch_id") == batch_id), None)
            if entry is None:
                raise RuntimeError("BACKUP_BATCH_NOT_REGISTERED: 批次未在登记表中找到。")
            verified_at = datetime.now(UTC).isoformat() if archive_ok else None
            entry["restore_verified"] = archive_ok
            entry["restore_verified_at"] = verified_at
            entry["recoverable"] = archive_ok
            entry["corrupt"] = not archive_ok
            _atomic_write_json(
                folder / PG_BACKUP_REGISTRY, {"schema_version": 1, "batches": registry}
            )
            prev_state = load_pg_backup_state(folder)
            if prev_state and (prev_state.get("last_good_batch") or {}).get("batch_id") == batch_id:
                updated_state = dict(prev_state)
                if archive_ok:
                    updated_state["last_good_batch"] = dict(entry)
                else:
                    updated_state["last_good_batch"] = _latest_recoverable_entry(registry)
                    updated_state["alert"] = True
                _atomic_write_json(folder / PG_BACKUP_STATE, updated_state)

    return {
        "ok": bool(res["ok"]),
        "error_code": mismatch_code,
        "batch_id": batch_id,
        "manifest_sha256": manifest_sha,
        "table_count": res["table_count"],
        "db_table_counts": res["db_table_counts"],
        "restored_content_digest": res["restored_content_digest"],
        "kb_file_count": res["kb_file_count"],
        "restored_kb_manifest_sha256": res["restored_kb_manifest_sha256"],
    }


def list_pg_backups(
    backup_dir: Path,
    *,
    database_url: str | None = None,
    data_root: Path | None = None,
    archive_lister: Callable[[bytes], str] | None = None,
    require_archive_catalog: bool = False,
) -> list[dict[str, Any]]:
    """Return ONLY intact registered PG batches; expose integrity vs restore verification flags."""
    folder = Path(backup_dir).resolve()
    items: list[dict[str, Any]] = []
    for entry in load_pg_backup_registry(folder):
        if entry.get("recoverable") is not True or entry.get("corrupt") is True:
            continue
        batch_id = str(entry.get("batch_id") or "")
        if not batch_id or is_legacy_sqlite_zip_name(batch_id):
            continue
        batch_path = folder / batch_id
        if not verify_pg_backup_batch(
            batch_path,
            entry,
            database_url=database_url,
            data_root=data_root,
            archive_lister=archive_lister,
            require_archive_catalog=require_archive_catalog,
        ):
            continue
        items.append(
            {
                "batch_id": batch_id,
                "manifest_sha256": entry.get("manifest_sha256"),
                "created_at": entry.get("created_at"),
                "kind": entry.get("kind", "automatic"),
                "bytes": int(entry.get("total_bytes") or 0),
                "verified_at": entry.get("verified_at"),
                "backend": "postgresql",
                "integrity_verified": bool(entry.get("integrity_verified", True)),
                "restore_verified": bool(entry.get("restore_verified", False)),
                "recoverable": bool(entry.get("recoverable", False)),
            }
        )
    items.sort(key=lambda item: str(item.get("created_at") or ""), reverse=True)
    return items


def _latest_recoverable_entry(registry: list[dict[str, Any]]) -> dict[str, Any] | None:
    for entry in reversed(registry):
        if entry.get("recoverable") is True and entry.get("corrupt") is not True:
            return entry
    return None


def _is_owned_batch_dir(batch_dir: Path) -> bool:
    manifest_path = batch_dir / "batch_manifest.json"
    if not manifest_path.is_file():
        return False
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        return isinstance(manifest, dict) and manifest.get("owner_tag") == PG_BACKUP_OWNER_TAG
    except (OSError, ValueError):
        return False


def _candidate_op_dir(backup_dir: Path, operation_id: str) -> Path:
    if not operation_id or "/" in operation_id or "\\" in operation_id or ".." in operation_id:
        raise RuntimeError("PG_BACKUP_CANDIDATE_INVALID: 非法候选操作编号。")
    return Path(backup_dir).resolve() / PG_PENDING_DIRNAME / operation_id


def create_switch_candidate_backup(
    settings: Any,
    operation_id: str,
    *,
    data_root: Path | None = None,
    expected_signature: str | None = None,
    pg_dump_fn: Callable[[str], bytes] | None = None,
    archive_lister: Callable[[bytes], str] | None = None,
    clock: Callable[[], float] | None = None,
) -> dict[str, Any]:
    """Create a switch candidate under .backups/.pending/<op_id>/ without touching formal files."""
    now_ts = (clock or time.time)()
    folder = Path(settings.backup_dir).resolve()
    cand_root = _candidate_op_dir(folder, operation_id)
    cand_root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.fromtimestamp(now_ts, UTC).strftime("%Y%m%dT%H%M%SZ")
    batch_id = f"pg-batch-{stamp}-{secrets.token_hex(4)}"
    batch_dir = cand_root / batch_id

    created = create_pg_backup_batch(
        settings,
        batch_dir,
        batch_id,
        data_root=data_root,
        pg_dump_fn=pg_dump_fn,
        expected_signature=expected_signature,
    )
    manifest_sha = str(created.get("manifest_sha256") or "")
    if len(manifest_sha) != 64:
        raise RuntimeError("PG_BACKUP_MANIFEST_INVALID")

    check_entry = {**created, "batch_id": batch_id, "manifest_sha256": manifest_sha}
    if not verify_pg_backup_batch(
        batch_dir,
        check_entry,
        expected_backend=str(settings.embedding_backend or "onnx").lower(),
        expected_dimension=int(settings.vector_dimension),
        expected_signature=expected_signature,
        database_url=settings.database_url,
        data_root=data_root,
        archive_lister=archive_lister,
        require_archive_catalog=True,
    ):
        raise RuntimeError("PG_BACKUP_ARCHIVE_INVALID")

    total_bytes = int(created.get("pg_dump_bytes") or 0) + int(created.get("kb_zip_bytes") or 0)
    cand_entry = {
        "owner_tag": PG_BACKUP_OWNER_TAG,
        "operation_id": operation_id,
        "batch_id": batch_id,
        "manifest_sha256": manifest_sha,
        "created_at": datetime.fromtimestamp(now_ts, UTC).isoformat(),
        "verified_at": datetime.fromtimestamp(now_ts, UTC).isoformat(),
        "kind": "switch_candidate",
        "total_bytes": total_bytes,
        "embedding_backend": str(settings.embedding_backend or "onnx").lower(),
        "embedding_dimension": int(settings.vector_dimension),
        "embedding_signature": str(
            created.get("embedding_signature")
            or f"{settings.embedding_backend}:{settings.vector_dimension}"
        ),
        "integrity_verified": True,
        "restore_verified": False,
        "restore_verified_at": None,
        "status": "pending_restore_verify",
        "recoverable": False,
        "corrupt": False,
    }
    _atomic_write_json(cand_root / PG_CANDIDATE_MANIFEST, cand_entry)
    return {
        "status": "candidate_created",
        "candidate": cand_entry,
        "candidate_dir": str(batch_dir),
    }


def verify_switch_candidate_restore(
    backup_dir: Path,
    operation_id: str,
    batch_id: str,
    *,
    expected_manifest_sha256: str,
    expected_backend: str,
    expected_dimension: int,
    expected_signature: str,
    expected_content_digest: str,
    expected_table_counts: dict[str, int],
) -> dict[str, Any]:
    """Restore candidate into an empty template0 DB; NEVER touches formal registry or state."""
    folder = Path(backup_dir).resolve()
    cand_root = _candidate_op_dir(folder, operation_id)
    cand_manifest_path = cand_root / PG_CANDIDATE_MANIFEST
    if not cand_manifest_path.is_file():
        raise RuntimeError("PG_BACKUP_CANDIDATE_MISSING: 未找到待验证候选备份清单。")
    cand_entry = json.loads(cand_manifest_path.read_text(encoding="utf-8"))
    if (
        cand_entry.get("operation_id") != operation_id
        or cand_entry.get("batch_id") != batch_id
        or cand_entry.get("manifest_sha256") != expected_manifest_sha256
    ):
        raise RuntimeError("PG_BACKUP_CANDIDATE_CONFLICT: 候选备份清单与期望标识不符。")

    res = _restore_and_verify_batch_in_empty_db(
        cand_root / batch_id,
        batch_id,
        expected_manifest_sha256=expected_manifest_sha256,
        expected_backend=expected_backend,
        expected_dimension=expected_dimension,
        expected_signature=expected_signature,
        expected_content_digest=expected_content_digest,
        expected_table_counts=expected_table_counts,
    )
    archive_ok = bool(res["archive_ok"])
    mismatch_code = res["error_code"] if archive_ok else None
    final_ok = bool(res["ok"])
    cand_entry["restore_verified"] = final_ok
    cand_entry["restore_verified_at"] = datetime.now(UTC).isoformat() if final_ok else None
    cand_entry["corrupt"] = not archive_ok
    cand_entry["recoverable"] = False
    cand_entry["status"] = (
        "verified_ready_to_promote"
        if final_ok
        else (mismatch_code or "restore_archive_corrupt")
    )
    _atomic_write_json(cand_manifest_path, cand_entry)
    return {
        "ok": final_ok,
        "error_code": res["error_code"],
        "batch_id": batch_id,
        "manifest_sha256": expected_manifest_sha256,
        "table_count": res["table_count"],
        "db_table_counts": res["db_table_counts"],
        "restored_content_digest": res["restored_content_digest"],
        "kb_file_count": res["kb_file_count"],
        "restored_kb_manifest_sha256": res["restored_kb_manifest_sha256"],
    }


def promote_switch_candidate_backup(
    backup_dir: Path,
    pending_reg: dict[str, Any],
    *,
    _crash_after_stage: str | None = None,
) -> dict[str, Any]:
    """Idempotently promote a verified switch candidate into formal registry & state under lock."""
    folder = Path(backup_dir).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    op_id = str(pending_reg.get("operation_id") or "")
    batch_id = str(pending_reg.get("batch_id") or "")
    manifest_sha = str(pending_reg.get("manifest_sha256") or "")
    if not op_id or not batch_id or len(manifest_sha) != 64:
        raise RuntimeError("PG_BACKUP_PROMOTE_INVALID: 待登记批次参数不完整。")

    cand_root = _candidate_op_dir(folder, op_id)
    cand_batch_dir = cand_root / batch_id
    formal_batch_dir = folder / batch_id
    cand_manifest_path = cand_root / PG_CANDIDATE_MANIFEST

    with file_lock(folder / PG_BACKUP_LOCK):
        registry = load_pg_backup_registry_strict(folder)
        existing_same_id = next((e for e in registry if e.get("batch_id") == batch_id), None)
        if existing_same_id is not None and existing_same_id.get("manifest_sha256") != manifest_sha:
            raise RuntimeError("PG_BACKUP_REGISTRY_CONFLICT: 正式登记存在同批次号但摘要不同记录。")

        cand_exists = cand_batch_dir.exists()
        formal_exists = formal_batch_dir.exists()
        if cand_exists and formal_exists:
            raise RuntimeError("PG_BACKUP_CANDIDATE_CONFLICT: 候选目录与正式目录同时存在。")
        if not cand_exists and not formal_exists:
            raise RuntimeError("PG_BACKUP_CANDIDATE_MISSING: 候选目录与正式目录均不存在。")

        if cand_exists:
            if not verify_pg_backup_batch(
                cand_batch_dir,
                {"batch_id": batch_id, "manifest_sha256": manifest_sha},
                require_archive_catalog=False,
            ):
                raise RuntimeError("PG_BACKUP_CANDIDATE_CORRUPT: 候选归档校验失败，拒绝晋升。")
            if cand_manifest_path.is_file():
                cm = json.loads(cand_manifest_path.read_text(encoding="utf-8"))
                if (
                    cm.get("operation_id") != op_id
                    or cm.get("batch_id") != batch_id
                    or cm.get("manifest_sha256") != manifest_sha
                    or cm.get("restore_verified") is not True
                ):
                    raise RuntimeError("PG_BACKUP_CANDIDATE_CONFLICT: 候选清单未通过验证或冲突。")
            cand_batch_dir.rename(formal_batch_dir)
            if _crash_after_stage == "after_move":
                raise RuntimeError("SIMULATED_CRASH_AFTER_MOVE")
        else:
            if not verify_pg_backup_batch(
                formal_batch_dir,
                {"batch_id": batch_id, "manifest_sha256": manifest_sha},
                require_archive_catalog=False,
            ):
                raise RuntimeError("PG_BACKUP_CANDIDATE_CORRUPT: 正式目录归档与待登记摘要不符。")

        # Build formal registry entry from pending_reg & formal manifest bytes.
        now_iso = datetime.now(UTC).isoformat()
        if existing_same_id is None:
            cand_meta: dict[str, Any] = {}
            if cand_manifest_path.is_file():
                try:
                    cand_meta = json.loads(cand_manifest_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    cand_meta = {}
            formal_mf = json.loads(
                (formal_batch_dir / "batch_manifest.json").read_text(encoding="utf-8")
            )
            total_bytes = int(formal_mf.get("pg_dump_bytes") or 0) + int(
                formal_mf.get("kb_zip_bytes") or 0
            )
            formal_entry = {
                "batch_id": batch_id,
                "manifest_sha256": manifest_sha,
                "created_at": str(
                    cand_meta.get("created_at") or pending_reg.get("created_at") or now_iso
                ),
                "verified_at": str(cand_meta.get("verified_at") or now_iso),
                "kind": "desktop_switch",
                "total_bytes": total_bytes,
                "integrity_verified": True,
                "restore_verified": True,
                "restore_verified_at": str(
                    cand_meta.get("restore_verified_at")
                    or pending_reg.get("restore_verified_at")
                    or now_iso
                ),
                "recoverable": True,
                "corrupt": False,
            }
            registry.append(formal_entry)
            _atomic_write_json(
                folder / PG_BACKUP_REGISTRY, {"schema_version": 1, "batches": registry}
            )
            if _crash_after_stage == "after_registry":
                raise RuntimeError("SIMULATED_CRASH_AFTER_REGISTRY")
        else:
            formal_entry = existing_same_id
            if (
                formal_entry.get("restore_verified") is not True
                or formal_entry.get("recoverable") is not True
                or formal_entry.get("corrupt") is True
            ):
                formal_entry["restore_verified"] = True
                formal_entry["recoverable"] = True
                formal_entry["corrupt"] = False
                formal_entry["restore_verified_at"] = (
                    formal_entry.get("restore_verified_at") or now_iso
                )
                _atomic_write_json(
                    folder / PG_BACKUP_REGISTRY, {"schema_version": 1, "batches": registry}
                )

        # Refresh formal state without rolling back a newer concurrent formal good batch.
        prev_state = load_pg_backup_state(folder)
        latest_good = _latest_recoverable_entry(registry) or formal_entry
        state = {
            **prev_state,
            "status": prev_state.get("status") or "ok",
            "alert": bool(prev_state.get("corrupt_count", 0) > 0),
            "last_good_batch": latest_good,
        }
        _atomic_write_json(folder / PG_BACKUP_STATE, state)
        if _crash_after_stage == "after_state":
            raise RuntimeError("SIMULATED_CRASH_AFTER_STATE")

        # Best-effort cleanup of empty candidate folder (never mask promotion success).
        try:
            if cand_root.exists():
                shutil.rmtree(cand_root, ignore_errors=True)
            pending_parent = folder / PG_PENDING_DIRNAME
            if pending_parent.is_dir() and not any(pending_parent.iterdir()):
                pending_parent.rmdir()
        except Exception:
            pass

        return {"ok": True, "batch_id": batch_id, "entry": formal_entry, "last_good": latest_good}


def spot_check_pg_registry(
    backup_dir: Path,
    batch_verifier: Callable[[Path, dict[str, Any]], bool] | None = None,
    *,
    database_url: str | None = None,
    data_root: Path | None = None,
    archive_lister: Callable[[bytes], str] | None = None,
    require_archive_catalog: bool = False,
    _lock_held: bool = False,
) -> dict[str, Any]:
    """Spot-check registered PG batches, persist corruption flags, and refresh last_good_batch."""
    folder = Path(backup_dir).resolve()

    def _run_check() -> dict[str, Any]:
        registry = load_pg_backup_registry_strict(folder)
        checked: list[dict[str, Any]] = []
        last_good: dict[str, Any] | None = None
        corrupt_count = 0
        changed = False

        for entry in registry:
            batch_id = str(entry.get("batch_id") or "")
            batch_dir = folder / batch_id
            try:
                ok = verify_pg_backup_batch(
                    batch_dir,
                    entry,
                    database_url=database_url,
                    data_root=data_root,
                    archive_lister=archive_lister,
                    require_archive_catalog=require_archive_catalog,
                )
                if ok and batch_verifier is not None:
                    ok = bool(batch_verifier(batch_dir, entry))
            except Exception:
                ok = False

            if ok:
                if entry.get("recoverable") is not True or entry.get("corrupt") is True:
                    entry["recoverable"] = True
                    entry["corrupt"] = False
                    changed = True
                last_good = entry
            else:
                corrupt_count += 1
                if entry.get("recoverable") is not False or entry.get("corrupt") is not True:
                    entry["recoverable"] = False
                    entry["corrupt"] = True
                    entry["integrity_verified"] = False
                    changed = True
            checked.append({"batch_id": batch_id, "ok": ok})

        if changed and (folder / PG_BACKUP_REGISTRY).is_file():
            _atomic_write_json(
                folder / PG_BACKUP_REGISTRY, {"schema_version": 1, "batches": registry}
            )
        prev_state = load_pg_backup_state(folder)
        if prev_state or corrupt_count > 0:
            updated_state = {
                **prev_state,
                "last_good_batch": last_good,
                "alert": bool(prev_state.get("alert") or corrupt_count > 0),
                "corrupt_count": corrupt_count,
            }
            _atomic_write_json(folder / PG_BACKUP_STATE, updated_state)

        return {
            "ok": corrupt_count == 0,
            "corrupt_count": corrupt_count,
            "checked": checked,
            "last_good_batch": last_good,
        }

    if _lock_held or not folder.is_dir():
        return _run_check()
    with file_lock(folder / PG_BACKUP_LOCK):
        return _run_check()


def run_pg_automatic_backup(
    settings: Any,
    *,
    batch_creator: Callable[[Path, str], dict[str, Any]] | None = None,
    batch_verifier: Callable[[Path, dict[str, Any]], bool] | None = None,
    clock: Callable[[], float] | None = None,
    force: bool = False,
    retention_dry_run: bool = True,
    cleanup_fn: Callable[[Path], None] | None = None,
    data_root: Path | None = None,
    archive_lister: Callable[[bytes], str] | None = None,
    verify_restore_in_empty_db: bool = False,
) -> dict[str, Any]:
    """Execute one locked PG backup tick with catalog verification & pre-tick spot check."""
    if not settings.automatic_backup_enabled:
        return {"status": "disabled"}

    now_fn = clock or time.time
    folder = Path(settings.backup_dir).resolve()
    folder.mkdir(parents=True, exist_ok=True)
    lock_path = folder / PG_BACKUP_LOCK

    try:
        with file_lock(lock_path):
            # Always spot-check existing registry BEFORE checking not_due so corrupted batches
            # can NEVER remain listed as last_good_batch across ticks or restarts.
            if (folder / PG_BACKUP_REGISTRY).is_file():
                spot_check_pg_registry(
                    folder,
                    database_url=settings.database_url,
                    data_root=data_root,
                    archive_lister=archive_lister,
                    require_archive_catalog=False,
                    _lock_held=True,
                )

            previous = load_pg_backup_state(folder)
            last_success = float(previous.get("last_success") or 0.0)
            interval_seconds = float(settings.automatic_backup_interval_hours) * 3600.0
            now_ts = now_fn()
            if not force and last_success > 0 and (now_ts - last_success) < interval_seconds:
                return {**previous, "status": "not_due"}

            registry = load_pg_backup_registry_strict(folder)
            last_good = _latest_recoverable_entry(registry)
            stamp = datetime.fromtimestamp(now_ts, UTC).strftime("%Y%m%dT%H%M%SZ")
            batch_id = f"pg-batch-{stamp}-{secrets.token_hex(4)}"
            batch_dir = folder / batch_id
            stage_cleanup_error: str | None = None

            creator = batch_creator or (
                lambda bdir, bid: create_pg_backup_batch(
                    settings, bdir, bid, data_root=data_root
                )
            )

            try:
                created = creator(batch_dir, batch_id)
                manifest_sha = str(created.get("manifest_sha256") or "")
                if not manifest_sha:
                    manifest_file = batch_dir / "batch_manifest.json"
                    if manifest_file.is_file():
                        manifest_sha = _sha256_bytes(manifest_file.read_bytes())
                if len(manifest_sha) != 64:
                    raise RuntimeError("PG_BACKUP_MANIFEST_INVALID")

                check_entry = {**created, "batch_id": batch_id, "manifest_sha256": manifest_sha}
                # Mandatory byte-level + real pg_restore --list catalog check!
                if not verify_pg_backup_batch(
                    batch_dir,
                    check_entry,
                    expected_backend=str(settings.embedding_backend or "onnx").lower(),
                    expected_dimension=int(settings.vector_dimension),
                    database_url=settings.database_url,
                    data_root=data_root,
                    archive_lister=archive_lister,
                    require_archive_catalog=True,
                ):
                    raise RuntimeError("PG_BACKUP_ARCHIVE_INVALID")
                if batch_verifier is not None and not bool(batch_verifier(batch_dir, check_entry)):
                    raise RuntimeError("PG_BACKUP_SPOT_CHECK_FAILED")

                restore_verified = False
                restore_verified_at: str | None = None
                if verify_restore_in_empty_db:
                    rst = _restore_and_verify_batch_in_empty_db(
                        batch_dir,
                        batch_id,
                        expected_manifest_sha256=manifest_sha,
                        expected_backend=str(settings.embedding_backend or "onnx").lower(),
                        expected_dimension=int(settings.vector_dimension),
                        expected_signature=str(
                            created.get("embedding_signature")
                            or f"{settings.embedding_backend}:{settings.vector_dimension}"
                        ),
                    )
                    if not rst["ok"]:
                        raise RuntimeError("PG_BACKUP_RESTORE_DRILL_FAILED")
                    restore_verified = True
                    restore_verified_at = datetime.fromtimestamp(now_ts, UTC).isoformat()

                total_bytes = int(created.get("pg_dump_bytes") or 0) + int(
                    created.get("kb_zip_bytes") or 0
                )
                entry = {
                    "batch_id": batch_id,
                    "manifest_sha256": manifest_sha,
                    "created_at": datetime.fromtimestamp(now_ts, UTC).isoformat(),
                    "verified_at": datetime.fromtimestamp(now_ts, UTC).isoformat(),
                    "kind": "automatic",
                    "total_bytes": total_bytes,
                    "integrity_verified": True,
                    "restore_verified": restore_verified,
                    "restore_verified_at": restore_verified_at,
                    "recoverable": True,
                    "corrupt": False,
                }
                registry.append(entry)
                keep = max(1, int(settings.automatic_backup_keep))
                prune_candidates = (
                    [e["batch_id"] for e in registry[:-keep]] if len(registry) > keep else []
                )
                pruned: list[str] = []
                if not retention_dry_run:
                    for old_id in prune_candidates:
                        old_dir = folder / old_id
                        if old_dir.exists() and _is_owned_batch_dir(old_dir):
                            shutil.rmtree(old_dir)
                            pruned.append(old_id)
                    registry = registry[-keep:]

                _atomic_write_json(
                    folder / PG_BACKUP_REGISTRY,
                    {"schema_version": 1, "batches": registry},
                )

                state = {
                    "status": "ok",
                    "alert": False,
                    "last_success": now_ts,
                    "backup": batch_id,
                    "last_good_batch": entry,
                    "retention_dry_run": retention_dry_run,
                    "prune_candidates": prune_candidates,
                    "pruned": pruned,
                }
            except Exception as exc:
                primary_code = (
                    getattr(exc, "code", None)
                    or str(exc).split(":", 1)[0].strip()
                    or type(exc).__name__
                )
                primary_code = str(primary_code)[:80]
                if batch_dir.exists():
                    try:
                        if cleanup_fn is not None:
                            cleanup_fn(batch_dir)
                        else:
                            shutil.rmtree(batch_dir)
                    except Exception:
                        stage_cleanup_error = "CLEANUP_FAILED"
                state = {
                    **previous,
                    "status": "failed",
                    "alert": True,
                    "last_failure_at": now_ts,
                    "primary_error": primary_code,
                    "cleanup_status": stage_cleanup_error or "cleaned",
                    "last_good_batch": last_good,
                }
                logger.warning(
                    "PG automatic backup failed: %s (cleanup=%s)",
                    primary_code,
                    state["cleanup_status"],
                )

            _atomic_write_json(folder / PG_BACKUP_STATE, state)
            return state
    except OSError:
        return {"status": "busy"}


async def pg_backup_loop(
    settings: Any,
    *,
    batch_creator: Callable[[Path, str], dict[str, Any]] | None = None,
    batch_verifier: Callable[[Path, dict[str, Any]], bool] | None = None,
    clock: Callable[[], float] | None = None,
    interval_poll_seconds: float = 300.0,
) -> None:
    while True:
        await asyncio.to_thread(
            run_pg_automatic_backup,
            settings,
            batch_creator=batch_creator,
            batch_verifier=batch_verifier,
            clock=clock,
        )
        await asyncio.sleep(interval_poll_seconds)

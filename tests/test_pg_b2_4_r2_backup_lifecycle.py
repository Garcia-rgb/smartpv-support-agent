"""PG04-B2.3+B2.4 R2 blocking 3: real lifespan PG backup loop, MVCC snapshot & empty-DB restore."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import secrets
import shutil
import zipfile
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy import pool
from sqlalchemy.ext.asyncio import create_async_engine

from support_agent import main as app_main
from support_agent.config import Settings, get_settings
from support_agent.db import Base, dispose_engine
from support_agent.desktop_postgres import DesktopPostgresManager, destroy_managed_instance
from support_agent.migrations_support import get_head_revision
from support_agent.models import Conversation, Message, UserAccount
from support_agent.services.automatic_backup import automatic_backup, backup_loop
from support_agent.services.pg_continuous_backup import (
    PG_BACKUP_OWNER_TAG,
    list_pg_backups,
    load_pg_backup_state,
    run_pg_automatic_backup,
    verify_batch_restore_in_empty_db,
)


@pytest.mark.asyncio
async def test_real_pg_lifespan_backup_loop_snapshot_restore_and_corruption(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real PG16 container + main.lifespan backup_loop + concurrent writes + empty-DB restore."""
    data_root = tmp_path / "backup_desktop"
    kb_dir = data_root / "knowledge_base"
    backup_dir = data_root / "backups"
    log_dir = data_root / "logs"
    kb_dir.mkdir(parents=True)
    backup_dir.mkdir(parents=True)
    log_dir.mkdir(parents=True)
    (kb_dir / "synth_kb.md").write_text("# 合成备份知识库\n\n并网排查说明。\n", encoding="utf-8")

    mgr = DesktopPostgresManager(data_root)
    ep = mgr.initialize_instance(embedding_backend="hash", embedding_dimension=384)
    try:
        db_url = ep.render_url()
        monkeypatch.setenv("SUPPORT_AGENT_DATA_DIR", str(data_root))
        monkeypatch.setenv("DATABASE_URL", db_url)
        monkeypatch.setenv("EMBEDDING_BACKEND", "hash")
        monkeypatch.setenv("EMBEDDING_DIMENSION", "384")
        monkeypatch.setenv("BACKUP_DIR", str(backup_dir))
        monkeypatch.setenv("KNOWLEDGE_BASE_DIR", str(kb_dir))
        monkeypatch.setenv("LOG_DIR", str(log_dir))
        monkeypatch.setenv("AUTOMATIC_BACKUP_ENABLED", "true")
        monkeypatch.setenv("AUTOMATIC_BACKUP_INTERVAL_HOURS", "1")
        monkeypatch.setenv("AUTOMATIC_BACKUP_KEEP", "1")
        monkeypatch.setenv("AUTO_CREATE_SCHEMA", "false")
        await dispose_engine()
        get_settings.cache_clear()

        # Seed initial business rows
        eng = create_async_engine(db_url, poolclass=pool.NullPool)
        try:
            async with eng.begin() as conn:
                await conn.execute(
                    sa.insert(UserAccount.__table__).values(
                        id="bk-u1",
                        username="bk_user",
                        password_hash="unused",
                        role="user",
                        active=True,
                    )
                )
                await conn.execute(
                    sa.insert(Conversation.__table__).values(id="bk-c1", user_id="bk-u1")
                )
                await conn.execute(
                    sa.insert(Message.__table__).values(
                        id="bk-m1",
                        session_id="bk-c1",
                        role="user",
                        content="第一批消息",
                        citations=[],
                    )
                )
        finally:
            await eng.dispose()

        now = [1_700_000_000.0]

        async def _fast_loop(cfg):
            await backup_loop(cfg, poll_seconds=0.5, clock=lambda: now[0])

        monkeypatch.setattr(app_main, "backup_loop", _fast_loop)

        # 1. Enter REAL FastAPI lifespan(app) to drive first scheduled backup (NO manual force!).
        async with app_main.lifespan(app_main.app):
            for _ in range(80):
                st = load_pg_backup_state(backup_dir)
                if st.get("status") == "ok" and st.get("backup"):
                    break
                await asyncio.sleep(0.5)
            else:
                pytest.fail(
                    f"lifespan backup_loop did not complete first batch: "
                    f"{load_pg_backup_state(backup_dir)}"
                )

            first_id = load_pg_backup_state(backup_dir)["backup"]
            listed = list_pg_backups(
                backup_dir,
                database_url=db_url,
                data_root=data_root,
                require_archive_catalog=True,
            )
            assert [item["batch_id"] for item in listed] == [first_id]
            assert listed[0]["integrity_verified"] is True
            assert listed[0]["restore_verified"] is False

            # 2. Restore first batch into a disposable template0 DB -> restore_verified flips True.
            rst1 = verify_batch_restore_in_empty_db(
                backup_dir,
                first_id,
                expected_backend="hash",
                expected_dimension=384,
                expected_signature="hash:384",
            )
            assert rst1["ok"] is True and rst1["table_count"] == 18 and rst1["kb_file_count"] == 1
            listed_after = list_pg_backups(
                backup_dir,
                database_url=db_url,
                data_root=data_root,
                require_archive_catalog=True,
            )
            assert listed_after[0]["restore_verified"] is True

            # 3. Advance clock and run real concurrent writes DURING second scheduled backup.
            stop_writes = asyncio.Event()
            written_ids: list[str] = []

            async def _concurrent_writer() -> None:
                w_eng = create_async_engine(db_url, poolclass=pool.NullPool)
                try:
                    idx = 0
                    while not stop_writes.is_set() and idx < 120:
                        idx += 1
                        mid = f"bk-conc-{idx}"
                        async with w_eng.begin() as wconn:
                            await wconn.execute(
                                sa.insert(Message.__table__).values(
                                    id=mid,
                                    session_id="bk-c1",
                                    role="user",
                                    content=f"并发写入-{idx}",
                                    citations=[],
                                )
                            )
                        written_ids.append(mid)
                        await asyncio.sleep(0.02)
                finally:
                    await w_eng.dispose()

            writer_task = asyncio.create_task(_concurrent_writer())
            await asyncio.sleep(0.1)
            now[0] += 7200.0
            second_id = first_id
            for _ in range(80):
                st2 = load_pg_backup_state(backup_dir)
                if st2.get("status") == "ok" and st2.get("backup") and st2["backup"] != first_id:
                    second_id = st2["backup"]
                    break
                await asyncio.sleep(0.5)
            else:
                stop_writes.set()
                await writer_task
                pytest.fail(
                    f"lifespan backup_loop did not complete second batch: "
                    f"{load_pg_backup_state(backup_dir)}"
                )
            # Keep writing briefly after batch creation so live DB count strictly exceeds snapshot.
            await asyncio.sleep(0.1)
            stop_writes.set()
            await writer_task

        # Verify MVCC snapshot consistency: manifest count <= live count, and restored DB matches
        # manifest count EXACTLY!
        manifest2 = json.loads(
            (backup_dir / second_id / "batch_manifest.json").read_text(encoding="utf-8")
        )
        assert manifest2["snapshot_consistent"] is True
        snap_msg_count = int(manifest2["db_table_counts"]["messages"])
        eng_chk = create_async_engine(db_url, poolclass=pool.NullPool)
        try:
            async with eng_chk.connect() as conn:
                live_msg_count = int(
                    (await conn.execute(sa.text("SELECT COUNT(*) FROM messages"))).scalar_one()
                )
        finally:
            await eng_chk.dispose()
        assert len(written_ids) >= 5
        assert live_msg_count > snap_msg_count

        from support_agent.pg_restore_drill import PgDrillSession
        from support_agent.sqlite_pg_migration import restore_backup_batch

        def _restore_and_count() -> tuple[dict, int]:
            with PgDrillSession() as drill:
                entry_sha = hashlib.sha256(
                    (backup_dir / second_id / "batch_manifest.json").read_bytes()
                ).hexdigest()
                res = asyncio.run(
                    restore_backup_batch(
                        drill,
                        backup_dir / second_id,
                        drill.restore_db,
                        drill.drill_dir / "restored_kb",
                        expected_batch_id=second_id,
                        expected_manifest_sha256=entry_sha,
                        expected_backend="hash",
                        expected_dimension=384,
                        expected_signature="hash:384",
                    )
                )
                cnt = int(drill._scalar_sql(drill.restore_db, "SELECT COUNT(*) FROM messages;"))
                return res, cnt

        rst2, restored_msg_count = await asyncio.to_thread(_restore_and_count)
        assert rst2["ok"] is True and rst2["stage"] == "published"
        assert restored_msg_count == snap_msg_count

        # 4. Corrupt second batch and simulate service restart via lifespan startup spot check.
        (backup_dir / second_id / "database.dump").write_bytes(b"PGDMP-CORRUPTED")
        monkeypatch.setenv("AUTOMATIC_BACKUP_ENABLED", "false")
        await dispose_engine()
        get_settings.cache_clear()
        async with app_main.lifespan(app_main.app):
            pass

        restarted_state = load_pg_backup_state(backup_dir)
        assert restarted_state["alert"] is True
        assert restarted_state["corrupt_count"] == 1
        assert (restarted_state.get("last_good_batch") or {}).get("batch_id") == first_id
        remaining = list_pg_backups(
            backup_dir,
            database_url=db_url,
            data_root=data_root,
            require_archive_catalog=True,
        )
        assert [item["batch_id"] for item in remaining] == [first_id]

        # 5. Fake PGDMP-only archive MUST fail real pg_restore --list validation.
        settings = Settings(
            _env_file=None,
            database_url=db_url,
            backup_dir=str(backup_dir),
            knowledge_base_dir=str(kb_dir),
            embedding_backend="hash",
            embedding_dimension=384,
            automatic_backup_enabled=True,
            automatic_backup_interval_hours=1,
            automatic_backup_keep=1,
        )

        def _fake_pgdmp(batch_dir: Path, batch_id: str):
            batch_dir.mkdir(parents=True, exist_ok=True)
            dump = b"PGDMP-ONLY-FAKE-HEADER-" + secrets.token_bytes(8)
            (batch_dir / "database.dump").write_bytes(dump)
            kb_zip = batch_dir / "kb_files.zip"
            kb_b = b"# x\n"
            with zipfile.ZipFile(kb_zip, "w") as zf:
                zf.writestr("x.md", kb_b)
            zb = kb_zip.read_bytes()
            mf = {
                "owner_tag": PG_BACKUP_OWNER_TAG,
                "batch_id": batch_id,
                "alembic_revision": get_head_revision(),
                "embedding_backend": "hash",
                "embedding_dimension": 384,
                "embedding_signature": "hash:384",
                "pg_dump_bytes": len(dump),
                "pg_dump_sha256": hashlib.sha256(dump).hexdigest(),
                "kb_zip_bytes": len(zb),
                "kb_zip_sha256": hashlib.sha256(zb).hexdigest(),
                "kb_file_count": 1,
                "kb_files": {
                    "x.md": {"size": len(kb_b), "sha256": hashlib.sha256(kb_b).hexdigest()}
                },
                "db_table_counts": {n: 0 for n in Base.metadata.tables},
            }
            raw = json.dumps(mf, sort_keys=True).encode("utf-8")
            (batch_dir / "batch_manifest.json").write_bytes(raw)
            return {**mf, "manifest_sha256": hashlib.sha256(raw).hexdigest()}

        now[0] += 7200.0
        fake_res = run_pg_automatic_backup(
            settings,
            batch_creator=_fake_pgdmp,
            clock=lambda: now[0],
            data_root=data_root,
        )
        assert fake_res["status"] == "failed"
        assert fake_res["primary_error"] == "PG_BACKUP_ARCHIVE_INVALID"

        # 6. Unavailable native tools for unmanaged PG URL reports explicit PG_DUMP_UNAVAILABLE.
        unmanaged_settings = Settings(
            _env_file=None,
            database_url="postgresql+asyncpg://u:p@127.0.0.1:59999/unmanaged_db",
            backup_dir=str(tmp_path / "unmanaged_backups"),
            knowledge_base_dir=str(kb_dir),
            embedding_backend="hash",
            embedding_dimension=384,
            automatic_backup_enabled=True,
        )
        monkeypatch.setattr(shutil, "which", lambda _name: None)
        monkeypatch.delenv("SUPPORT_AGENT_DATA_DIR", raising=False)
        unavail = automatic_backup(unmanaged_settings, force=True)
        assert unavail["status"] == "failed"
        assert unavail["alert"] is True
        assert unavail["primary_error"] == "PG_DUMP_UNAVAILABLE"
    finally:
        await dispose_engine()
        cleanup = destroy_managed_instance(data_root)
        assert cleanup["ok"] is True, cleanup
        shutil.rmtree(data_root, ignore_errors=True)
        get_settings.cache_clear()
        os.environ.pop("SUPPORT_AGENT_DATA_DIR", None)

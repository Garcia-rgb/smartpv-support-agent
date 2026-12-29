"""PG04-B2.3+B2.4 closeout tests: locked crash recovery & single-lock inline auto backup."""

from __future__ import annotations

import asyncio
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy import pool
from sqlalchemy.engine import URL as SA_URL
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from support_agent.config import Settings
from support_agent.db import Base
from support_agent.desktop_postgres import (
    DesktopPostgresError,
    DesktopPostgresManager,
    destroy_managed_instance,
)
from support_agent.desktop_switch import (
    evaluate_desktop_startup_state,
    execute_desktop_sqlite_to_pg_switch,
    inspect_desktop_switch_state,
    read_runtime_pointer,
    recover_incomplete_publish,
)
from support_agent.models import (
    Conversation,
    DocumentAccessGrant,
    DocumentChunk,
    Message,
    SourceDocument,
    UserAccount,
)
from support_agent.services import pg_continuous_backup as pg_bk
from support_agent.services.pg_continuous_backup import (
    create_pg_backup_batch,
    load_pg_backup_registry,
    load_pg_backup_state,
    run_pg_automatic_backup,
    spot_check_pg_registry,
)
from support_agent.sqlite_pg_migration import compute_canonical_content_digest


async def _seed_synth_sqlite(src_db: Path, kb_dir: Path) -> dict[str, Any]:
    kb_dir.mkdir(parents=True, exist_ok=True)
    (kb_dir / "guide.md").write_text("# 合成指南\n\n## 绝缘\n\n直流绝缘排查。\n", encoding="utf-8")
    url_sql = SA_URL.create("sqlite+aiosqlite", database=str(src_db.resolve()))
    seng = create_async_engine(url_sql)
    async with seng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sfac = async_sessionmaker(seng, expire_on_commit=False)
    async with sfac() as db:
        db.add(UserAccount(id="co-u1", username="co_u1", password_hash="unused", role="user"))
        db.add(UserAccount(id="co-u2", username="co_u2", password_hash="unused", role="user"))
        db.add(
            SourceDocument(
                id="co-d1", filename="guide.md", content_type="text/markdown", checksum="1" * 64
            )
        )
        await db.flush()
        db.add(DocumentAccessGrant(document_id="co-d1", user_id="co-u1"))
        vec = [0.0] * 384
        vec[0] = 0.8
        db.add(
            DocumentChunk(
                id="co-c1",
                document_id="co-d1",
                position=0,
                content="直流绝缘排查",
                chunk_metadata={
                    "visibility": "private",
                    "enabled": True,
                    "embedding_signature": "hash:384",
                },
                embedding=vec,
            )
        )
        db.add(
            DocumentChunk(
                id="co-c-dis",
                document_id="co-d1",
                position=1,
                content="停用片段",
                chunk_metadata={
                    "visibility": "private",
                    "enabled": False,
                    "embedding_signature": "hash:384",
                },
                embedding=vec,
            )
        )
        db.add(Conversation(id="co-conv", user_id="co-u1"))
        await db.flush()
        db.add(
            Message(id="co-m1", session_id="co-conv", role="user", content="原始消息", citations=[])
        )
        await db.commit()
    await seng.dispose()
    raw = sqlite3.connect(str(src_db))
    raw.execute("PRAGMA journal_mode=WAL;")
    raw.commit()
    raw.close()
    return {
        "username": "co_u1",
        "password_env": "SYNTH_CO_PW",
        "unauthorized_username": "co_u2",
        "unauthorized_password_env": "SYNTH_CO_OT",
        "conv_id": "co-conv",
        "expected_message_ids": ["co-m1"],
        "authorized_user_id": "co-u1",
        "unauthorized_user_id": "co-u2",
        "restricted_doc_id": "co-d1",
        "disabled_chunk_id": "co-c-dis",
        "rag_queries": ["绝缘"],
        "probe_vectors_by_query": {"绝缘": {"dim": 384, "values": {"0": 0.8}}},
    }


def _subproc_write_sqlite(src_db: Path, new_text: str) -> tuple[bool, str]:
    code = (
        "import sqlite3, sys\n"
        "c = sqlite3.connect(sys.argv[1], timeout=0)\n"
        "try:\n"
        "    c.execute('UPDATE messages SET content = ? WHERE id = ?', (sys.argv[2], 'co-m1'))\n"
        "    c.commit()\n"
        "    print('COMMITTED')\n"
        "except sqlite3.OperationalError as e:\n"
        "    print('LOCKED:' + str(e))\n"
        "finally:\n"
        "    c.close()\n"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code, str(src_db), new_text],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        text=True,
        timeout=15,
        check=False,
    )
    out = (proc.stdout or "").strip()
    return out.startswith("COMMITTED"), out


def _read_sqlite_msg(src_db: Path) -> str:
    conn = sqlite3.connect(str(src_db))
    try:
        return str(conn.execute("SELECT content FROM messages WHERE id = 'co-m1'").fetchone()[0])
    finally:
        conn.close()


def _test_pg_update_blocked(target_url: str) -> str:
    async def _run() -> str:
        eng = create_async_engine(target_url, poolclass=pool.NullPool)
        try:
            async with eng.connect() as conn:
                await conn.begin()
                await conn.execute(sa.text("SET LOCAL lock_timeout = '300ms'"))
                try:
                    await conn.execute(
                        sa.text("UPDATE messages SET content = 'pg-conc' WHERE id = 'co-m1'")
                    )
                    await conn.rollback()
                    return "UPDATED"
                except Exception as exc:
                    await conn.rollback()
                    return str(exc)
        finally:
            await eng.dispose()

    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=1) as pool_ex:
        return pool_ex.submit(lambda: asyncio.run(_run())).result()


def test_closeout_incomplete_publish_recovery_protection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Closeout 1: recovery holds SQLite & PG locks, rejects managed/orig KB drift, idempotent."""
    data_root = tmp_path / "co_rec_root"
    kb_dir = data_root / "kb"
    src_db = data_root / "legacy_source.db"
    spec = asyncio.run(_seed_synth_sqlite(src_db, kb_dir))
    monkeypatch.setenv("SYNTH_CO_PW", "unused-pw")
    monkeypatch.setenv("SYNTH_CO_OT", "unused-ot")

    try:
        with pytest.raises(RuntimeError, match="SIMULATED_CRASH_AFTER_POINTER_WRITE"):
            asyncio.run(
                execute_desktop_sqlite_to_pg_switch(
                    data_root,
                    source_sqlite_path=src_db,
                    kb_dir=kb_dir,
                    verify_spec=spec,
                    embedding_backend="hash",
                    embedding_dimension=384,
                    expected_signature="hash:384",
                    app_readback_verifier=lambda _ep, _recon: True,
                    _crash_after_stage="pointer",
                )
            )
        assert inspect_desktop_switch_state(data_root).action == "recoverable_publish"
        ptr = read_runtime_pointer(data_root)
        assert ptr is not None
        managed_kb = data_root / ptr["kb_evidence"]["kb_runtime_relpath"]
        assert managed_kb.is_dir()
        assert load_pg_backup_registry(data_root / ".backups") == []

        mgr = DesktopPostgresManager(data_root)
        ep = mgr.ensure_ready(embedding_backend="hash", embedding_dimension=384)
        target_url = ep.render_url()

        # (a) Managed KB drift MUST be rejected before finalizing or promoting backup.
        extra_managed = managed_kb / "extra_managed.md"
        extra_managed.write_text("# drift\n", encoding="utf-8")
        try:
            with pytest.raises(DesktopPostgresError):
                recover_incomplete_publish(
                    data_root,
                    source_sqlite_path=src_db,
                    kb_dir=kb_dir,
                    target_url=target_url,
                )
        finally:
            extra_managed.unlink(missing_ok=True)
        assert load_pg_backup_registry(data_root / ".backups") == []
        assert inspect_desktop_switch_state(data_root).action == "recoverable_publish"

        # (b) Original KB drift MUST also be rejected before finalizing or promoting backup.
        extra_orig = kb_dir / "extra_orig.md"
        extra_orig.write_text("# drift orig\n", encoding="utf-8")
        try:
            with pytest.raises(DesktopPostgresError):
                recover_incomplete_publish(
                    data_root,
                    source_sqlite_path=src_db,
                    kb_dir=kb_dir,
                    target_url=target_url,
                )
        finally:
            extra_orig.unlink(missing_ok=True)
        assert load_pg_backup_registry(data_root / ".backups") == []
        assert inspect_desktop_switch_state(data_root).action == "recoverable_publish"

        # (c) Concurrent SQLite sub-process writer AND PG writer MUST be blocked during recovery.
        probe_out = {"committed": False, "detail": "", "pg_result": ""}

        def _after_pg_read() -> None:
            committed, detail = _subproc_write_sqlite(src_db, "late-recovery-write")
            probe_out["committed"] = committed
            probe_out["detail"] = detail
            probe_out["pg_result"] = _test_pg_update_blocked(target_url)

        res = recover_incomplete_publish(
            data_root,
            source_sqlite_path=src_db,
            kb_dir=kb_dir,
            target_url=target_url,
            _on_after_pg_read=_after_pg_read,
        )
        assert not probe_out["committed"], f"SQLite write escaped recovery lock: {probe_out}"
        assert "LOCKED:" in probe_out["detail"]
        assert probe_out["pg_result"] != "UPDATED", f"PG write escaped lock: {probe_out}"
        assert _read_sqlite_msg(src_db) == "原始消息"
        assert res["status"] == "finalized"
        assert evaluate_desktop_startup_state(data_root)[0] == "postgres"
        assert len(load_pg_backup_registry(data_root / ".backups")) == 1

        # (d) Second recovery call is strictly idempotent with zero duplicate registration.
        res2 = recover_incomplete_publish(
            data_root,
            source_sqlite_path=src_db,
            kb_dir=kb_dir,
            target_url=target_url,
        )
        assert res2["status"] == "already_finalized"
        assert len(load_pg_backup_registry(data_root / ".backups")) == 1
    finally:
        if (data_root / ".desktop" / "postgres-instance.json").is_file():
            cleanup = destroy_managed_instance(data_root)
            assert cleanup["ok"] is True, cleanup
        shutil.rmtree(data_root, ignore_errors=True)


def test_closeout_auto_backup_inline_empty_db_restore_single_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Closeout 2: single lock for auto backup with inline restore off -> on -> fail."""
    data_root = tmp_path / "co_bk_root"
    kb_dir = data_root / "kb"
    backup_dir = data_root / ".backups"
    kb_dir.mkdir(parents=True)
    backup_dir.mkdir(parents=True)
    (kb_dir / "synth.md").write_text("# 合成备份\n\n内容。\n", encoding="utf-8")

    mgr = DesktopPostgresManager(data_root)
    ep = mgr.initialize_instance(embedding_backend="hash", embedding_dimension=384)
    try:
        settings = Settings(
            _env_file=None,
            database_url=ep.render_url(),
            backup_dir=str(backup_dir),
            knowledge_base_dir=str(kb_dir),
            embedding_backend="hash",
            embedding_dimension=384,
            automatic_backup_enabled=True,
            automatic_backup_keep=5,
        )

        def _list_dirs() -> list[str]:
            return sorted(
                p.name for p in backup_dir.iterdir() if p.is_dir() and p.name.startswith("pg-batch")
            )

        # 1. Default verify_restore_in_empty_db=False succeeds.
        r1 = run_pg_automatic_backup(
            settings,
            batch_creator=lambda bdir, bid: create_pg_backup_batch(
                settings, bdir, bid, data_root=data_root, expected_signature="hash:384"
            ),
            force=True,
            data_root=data_root,
        )
        assert r1["status"] == "ok", r1
        b1 = r1["backup"]
        reg1 = load_pg_backup_registry(backup_dir)
        assert [e["batch_id"] for e in reg1] == [b1]
        assert reg1[0]["restore_verified"] is False
        assert _list_dirs() == [b1]

        # 2. Inline verify_restore_in_empty_db=True performs REAL empty-DB restore without deadlock.
        r2 = run_pg_automatic_backup(
            settings,
            batch_creator=lambda bdir, bid: create_pg_backup_batch(
                settings, bdir, bid, data_root=data_root, expected_signature="hash:384"
            ),
            force=True,
            data_root=data_root,
            verify_restore_in_empty_db=True,
        )
        assert r2["status"] == "ok", r2
        b2 = r2["backup"]
        reg2 = load_pg_backup_registry(backup_dir)
        assert [e["batch_id"] for e in reg2] == [b1, b2]
        assert reg2[1]["restore_verified"] is True
        assert load_pg_backup_state(backup_dir)["last_good_batch"]["batch_id"] == b2
        assert _list_dirs() == sorted([b1, b2])

        # 3. Simulated restore drill failure cleans batch 3 & keeps registry strictly [b1, b2].
        orig_helper = getattr(pg_bk, "_restore_and_verify_batch_in_empty_db", None)
        if orig_helper is not None:
            monkeypatch.setattr(
                pg_bk,
                "_restore_and_verify_batch_in_empty_db",
                lambda *_a, **_kw: {"ok": False, "archive_ok": False, "error_code": "DRILL_FAIL"},
            )
        else:
            monkeypatch.setattr(
                pg_bk,
                "verify_batch_restore_in_empty_db",
                lambda *_a, **_kw: {"ok": False, "error_code": "DRILL_FAIL"},
            )
        r3 = run_pg_automatic_backup(
            settings,
            batch_creator=lambda bdir, bid: create_pg_backup_batch(
                settings, bdir, bid, data_root=data_root, expected_signature="hash:384"
            ),
            force=True,
            data_root=data_root,
            verify_restore_in_empty_db=True,
        )
        assert r3["status"] == "failed"
        assert r3["primary_error"] == "PG_BACKUP_RESTORE_DRILL_FAILED"
        assert _list_dirs() == sorted([b1, b2])
        reg3 = load_pg_backup_registry(backup_dir)
        assert [e["batch_id"] for e in reg3] == [b1, b2]
        assert load_pg_backup_state(backup_dir)["last_good_batch"]["batch_id"] == b2

        chk = spot_check_pg_registry(backup_dir, database_url=ep.render_url(), data_root=data_root)
        assert chk["ok"] is True
        assert chk["last_good_batch"]["batch_id"] == b2
        assert compute_canonical_content_digest({})
    finally:
        cleanup = destroy_managed_instance(data_root)
        assert cleanup["ok"] is True, cleanup
        shutil.rmtree(data_root, ignore_errors=True)

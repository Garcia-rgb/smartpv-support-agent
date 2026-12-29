"""Tests for Tier 2 P0-B1: Alembic schema baseline, drift checks, legacy safety, and restore."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from support_agent.config import get_settings
from support_agent.db import Base
from support_agent.main import app
from support_agent.migrations_support import (
    _normalize_server_default,
    inspect_schema,
    render_offline_sql,
    upgrade_database,
    verify_database_compatibility,
)
from support_agent.models import (
    Conversation,
    DocumentChunk,
    Message,
    MessageImage,
    OamPackageArtifact,
    SourceDocument,
    UserAccount,
)

ROOT = Path(__file__).resolve().parents[1]


def _run_script(script_rel: str, args: list[str]) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["DISABLE_SQLALCHEMY_CEXT"] = "1"
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONPATH"] = os.pathsep.join(["src", ".localdeps", ".localdeps/win32", ".testdeps"])
    return subprocess.run(
        [sys.executable, script_rel, *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        text=True,
        check=False,
    )


async def _seed_legacy_database(db_url: str) -> dict[str, str]:
    engine = create_async_engine(db_url)
    img_bytes = b"\x89PNG\r\n\x1a\nLEGACY-IMAGE-PAYLOAD"
    oam_bytes = b"\x1f\x8b\x08\x00LEGACY-OAM-TARGZ-PAYLOAD"
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as db:
            user = UserAccount(
                id="u-legacy-1",
                username="legacy_engineer",
                password_hash="hashed",
                role="user",
            )
            conv = Conversation(id="conv-legacy-1", user_id=user.id)
            msg = Message(
                id="msg-legacy-1",
                session_id=conv.id,
                role="assistant",
                content="历史排障结论",
                citations=[{"filename": "legacy.md"}],
            )
            doc = SourceDocument(
                id="doc-legacy-1",
                filename="legacy.md",
                content_type="text/markdown",
                checksum="abc123legacychecksum",
            )
            chunk = DocumentChunk(
                id="chunk-legacy-1",
                document_id=doc.id,
                position=0,
                page=1,
                content="逆变器历史切块",
                chunk_metadata={"visibility": "private"},
                embedding=[0.1] * 384,
            )
            img = MessageImage(
                id="img-legacy-1",
                message_id=msg.id,
                position=0,
                content_type="image/png",
                data=img_bytes,
            )
            pkg = OamPackageArtifact(
                id="pkg-legacy-1",
                session_id=conv.id,
                message_id=msg.id,
                user_id=user.id,
                filename="oam_legacy.tar.gz",
                size_bytes=len(oam_bytes),
                summary={"devices": 2},
                data=oam_bytes,
            )
            db.add_all([user, conv, msg, doc, chunk, img, pkg])
            await db.commit()
            return {
                "msg_created_at": msg.created_at.replace(tzinfo=None).isoformat(),
                "img_sha256": hashlib.sha256(img_bytes).hexdigest(),
                "oam_sha256": hashlib.sha256(oam_bytes).hexdigest(),
            }
    finally:
        await engine.dispose()


async def test_empty_sqlite_upgrade_idempotent_and_downgrade(tmp_path):
    db_url = "sqlite+aiosqlite:///" + str(tmp_path / "fresh.db")
    pre = await inspect_schema(db_url)
    assert pre.ok is False
    assert pre.current_revision is None
    assert len(pre.missing_tables) == 18

    first = await upgrade_database(db_url, backup_dir=tmp_path / "bak")
    assert first["action"] == "upgraded"
    assert first["schema"]["ok"] is True
    assert first["schema"]["table_count"] == 18
    assert first["schema"]["current_revision"] == "0001_initial_schema"
    assert first["schema"]["diffs"] == []

    # Repeat upgrade must be idempotent.
    second = await upgrade_database(db_url, backup_dir=tmp_path / "bak")
    assert second["action"] == "already_at_head"
    assert second["schema"]["ok"] is True

    # Downgrade CLI and re-upgrade roundtrip.
    down = _run_script("scripts/migrate.py", ["--database-url", db_url, "--downgrade", "base"])
    assert down.returncode == 0, down.stdout + down.stderr
    after_down = await inspect_schema(db_url)
    assert after_down.ok is False
    assert after_down.table_count == 0

    re_up = await upgrade_database(db_url)
    assert re_up["schema"]["ok"] is True
    assert re_up["schema"]["table_count"] == 18


def test_offline_sql_generation_sqlite_and_postgresql():
    sqlite_sql = render_offline_sql("sqlite+aiosqlite:///./offline_only.db")
    assert "CREATE TABLE document_chunks" in sqlite_sql
    assert "embedding JSON NOT NULL" in sqlite_sql
    assert "CREATE EXTENSION IF NOT EXISTS vector" not in sqlite_sql

    pg_sql = render_offline_sql("postgresql+asyncpg://user:pass@127.0.0.1:5432/smartpv")
    assert "CREATE EXTENSION IF NOT EXISTS vector" in pg_sql
    assert "CREATE TABLE document_chunks" in pg_sql
    assert "VECTOR(384)" in pg_sql.upper()
    assert "ON DELETE CASCADE" in pg_sql.upper()


async def test_legacy_matching_db_upgrades_preserving_data_and_binary_hashes(tmp_path):
    db_path = tmp_path / "legacy.db"
    db_url = "sqlite+aiosqlite:///" + str(db_path)
    seed = await _seed_legacy_database(db_url)

    pre = await inspect_schema(db_url)
    assert pre.ok is False
    assert pre.legacy_unversioned is True
    assert pre.missing_tables == []
    assert pre.extra_tables == []
    assert pre.diffs == []

    # Without explicit stamp flag, legacy upgrade refuses to run blindly.
    with pytest.raises(RuntimeError, match="stamp-legacy-if-match"):
        await upgrade_database(db_url, stamp_legacy_if_match=False)

    res = await upgrade_database(
        db_url, stamp_legacy_if_match=True, backup_dir=tmp_path / "backups"
    )
    assert res["action"] == "stamped_legacy_and_upgraded"
    assert res["backup_path"] and Path(res["backup_path"]).is_file()
    assert res["schema"]["ok"] is True

    engine = create_async_engine(db_url)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            msg = await db.get(Message, "msg-legacy-1")
            img = await db.get(MessageImage, "img-legacy-1")
            pkg = await db.get(OamPackageArtifact, "pkg-legacy-1")
            chunk = await db.get(DocumentChunk, "chunk-legacy-1")
            assert msg is not None and msg.session_id == "conv-legacy-1"
            assert msg.created_at.replace(tzinfo=None).isoformat() == seed["msg_created_at"]
            assert img is not None and hashlib.sha256(img.data).hexdigest() == seed["img_sha256"]
            assert pkg is not None and hashlib.sha256(pkg.data).hexdigest() == seed["oam_sha256"]
            assert chunk is not None and chunk.document_id == "doc-legacy-1"
            assert len(chunk.embedding) == 384
            for model in (
                UserAccount,
                Conversation,
                Message,
                SourceDocument,
                DocumentChunk,
                MessageImage,
                OamPackageArtifact,
            ):
                count = await db.scalar(sa.select(sa.func.count()).select_from(model))
                assert count == 1
    finally:
        await engine.dispose()


async def test_legacy_drifted_db_refuses_stamp_and_reports_drift(tmp_path):
    db_url = "sqlite+aiosqlite:///" + str(tmp_path / "drifted.db")
    engine = create_async_engine(db_url)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(sa.text("DROP TABLE oam_session_contexts"))
            await conn.execute(sa.text("DROP INDEX ix_messages_session_id"))
    finally:
        await engine.dispose()

    chk = await inspect_schema(db_url)
    assert chk.ok is False
    assert "oam_session_contexts" in chk.missing_tables
    assert any("ix_messages_session_id" in d for d in chk.diffs)

    with pytest.raises(RuntimeError, match="禁止直接 stamp"):
        await upgrade_database(db_url, stamp_legacy_if_match=True)


async def test_failed_migration_auto_restores_sqlite_backup(tmp_path):
    db_path = tmp_path / "restore_me.db"
    db_url = "sqlite+aiosqlite:///" + str(db_path)
    seed = await _seed_legacy_database(db_url)
    # Stamp to simulate an existing versioned DB about to undergo a failing upgrade.
    await upgrade_database(db_url, stamp_legacy_if_match=True)

    # Force pre-check to see a mock older revision so upgrade_database runs alembic upgrade.
    fake_pre = await inspect_schema(db_url)
    fake_pre.current_revision = "0000_prior"
    fake_pre.ok = False

    def _corrupt_and_fail(cfg, rev):
        raw_conn = cfg.attributes["connection"]
        raw_conn.execute(sa.text("DROP TABLE message_images"))
        raise RuntimeError("模拟迁移中途失败")

    with (
        patch("support_agent.migrations_support.inspect_schema", return_value=fake_pre),
        patch("support_agent.migrations_support.command.upgrade", side_effect=_corrupt_and_fail),
    ):
        with pytest.raises(RuntimeError, match="模拟迁移中途失败"):
            await upgrade_database(db_url, backup_dir=tmp_path / "bak")

    # Backup restoration must bring back message_images and exact binary payload.
    engine = create_async_engine(db_url)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            img = await db.get(MessageImage, "img-legacy-1")
            pkg = await db.get(OamPackageArtifact, "pkg-legacy-1")
            assert img is not None and hashlib.sha256(img.data).hexdigest() == seed["img_sha256"]
            assert pkg is not None and hashlib.sha256(pkg.data).hexdigest() == seed["oam_sha256"]
    finally:
        await engine.dispose()


async def test_production_startup_checks_compatibility_without_create_schema(tmp_path, monkeypatch):
    db_url = "sqlite+aiosqlite:///" + str(tmp_path / "prod_startup.db")
    monkeypatch.setenv("SUPPORT_AGENT_ALLOW_LEGACY_SQLITE", "1")
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("SMARTPV_CREDENTIAL_PROFILE", "production")
    monkeypatch.setenv("CONFIRMATION_SECRET", "prod-secret-key-at-least-32-characters-long")
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("AUTOMATIC_BACKUP_ENABLED", "false")
    get_settings.cache_clear()
    try:
        # Unmigrated DB MUST refuse startup in production (and must NOT auto-create tables).
        with pytest.raises(RuntimeError, match="scripts/migrate.py"):
            async with app.router.lifespan_context(app):
                pass
        pre = await inspect_schema(db_url)
        assert pre.table_count == 0

        # After independent migration, startup succeeds cleanly.
        await upgrade_database(db_url)
        compat = await verify_database_compatibility(db_url)
        assert compat.ok is True
        async with app.router.lifespan_context(app):
            pass

        # Explicit auto_create_schema=False in development also blocks unmigrated startup.
        monkeypatch.setenv("APP_ENV", "development")
        monkeypatch.setenv("AUTO_CREATE_SCHEMA", "false")
        dev_unmigrated_url = "sqlite+aiosqlite:///" + str(tmp_path / "dev_unmigrated.db")
        monkeypatch.setenv("DATABASE_URL", dev_unmigrated_url)
        get_settings.cache_clear()
        with pytest.raises(RuntimeError, match="scripts/migrate.py"):
            async with app.router.lifespan_context(app):
                pass
    finally:
        get_settings.cache_clear()


def test_migrate_and_check_schema_cli_scripts(tmp_path):
    db_url = "sqlite+aiosqlite:///" + str(tmp_path / "cli_mig.db")

    pre_chk = _run_script("scripts/check_schema.py", ["--database-url", db_url, "--json"])
    assert pre_chk.returncode == 1
    assert json.loads(pre_chk.stdout)["ok"] is False

    mig = _run_script(
        "scripts/migrate.py",
        ["--database-url", db_url, "--backup-dir", str(tmp_path / "cli_bak")],
    )
    assert mig.returncode == 0, mig.stdout + mig.stderr

    post_chk = _run_script("scripts/check_schema.py", ["--database-url", db_url, "--json"])
    assert post_chk.returncode == 0
    assert json.loads(post_chk.stdout)["ok"] is True

    # Safety guard: migrate.py MUST refuse default local ./support_agent.db.
    real_guard = _run_script(
        "scripts/migrate.py",
        ["--database-url", "sqlite+aiosqlite:///./support_agent.db"],
    )
    assert real_guard.returncode != 0


def test_normalize_server_default_variants():
    assert _normalize_server_default(None) is None
    assert _normalize_server_default("   ") is None
    assert _normalize_server_default(sa.DefaultClause("0")) == "0"
    assert _normalize_server_default(sa.DefaultClause(sa.text("now()"))) == "now()"
    assert _normalize_server_default("'user'::character varying") == "'user'"
    assert _normalize_server_default("(('anonymous'::text))") == "'anonymous'"
    assert _normalize_server_default("((0))") == "0"
    assert _normalize_server_default("''::text") == "''"


@pytest.mark.skipif(
    not os.environ.get("TEST_POSTGRES_URL"),
    reason="未提供 TEST_POSTGRES_URL，跳过真实 PostgreSQL 迁移测试",
)
async def test_postgresql_real_migration_if_configured():
    pg_url = os.environ["TEST_POSTGRES_URL"]
    res = await upgrade_database(pg_url)
    assert res["schema"]["ok"] is True
    assert res["schema"]["dialect"] == "postgresql"

"""PG04-B2.3+B2.4 repair2 formal tests: stop-write window, candidate backups & edge closure."""

from __future__ import annotations

import asyncio
import copy
import json
import shutil
import sqlite3
from datetime import UTC, datetime, timedelta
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
    ProbeLoginReceipt,
    _match_receipts_to_new_rows,
    _validate_isolated_paths_and_space,
    begin_operation,
    build_switch_record,
    compute_switch_record_digest,
    execute_desktop_sqlite_to_pg_switch,
    inspect_desktop_switch_state,
    read_runtime_pointer,
    resolve_managed_kb_dir,
    target_identity_key,
    validate_switch_record,
)
from support_agent.models import (
    Conversation,
    DocumentAccessGrant,
    DocumentChunk,
    Message,
    SourceDocument,
    UserAccount,
)
from support_agent.services.auth import SESSION_SECONDS
from support_agent.services.knowledge_base import load_smartpv_corpus_documents
from support_agent.services.pg_continuous_backup import (
    create_pg_backup_batch,
    load_pg_backup_registry,
    load_pg_backup_state,
    run_pg_automatic_backup,
    spot_check_pg_registry,
    verify_batch_restore_in_empty_db,
)


def _target(suffix: str = "r2") -> dict[str, Any]:
    return {
        "instance_id": f"inst-{suffix}",
        "volume_name": f"vol-{suffix}",
        "database_name": f"db-{suffix}",
        "embedding_backend": "onnx",
        "embedding_dimension": 512,
        "embedding_signature": "onnx:512",
    }


def _baseline(
    kb_sha: str | None = None,
    content_digest: str | None = None,
    *,
    login_sessions: int = 0,
) -> dict[str, Any]:
    counts = {k: 0 for k in Base.metadata.tables}
    counts["login_sessions"] = login_sessions
    return {
        "table_counts": counts,
        "content_digest": content_digest or ("a" * 64),
        "kb_manifest_sha256": kb_sha or ("b" * 64),
    }


def _full_backup_ev(base: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    ev: dict[str, Any] = {
        "batch_id": "pg-batch-r2-1",
        "manifest_sha256": "c" * 64,
        "restore_verified": True,
        "restored_kb_manifest_sha256": base["kb_manifest_sha256"],
        "restored_content_digest": base["content_digest"],
        "restored_table_count": len(Base.metadata.tables),
        "restored_table_counts": dict(base["table_counts"]),
    }
    ev.update(overrides)
    return ev


def _evidence(op_id: str, target: dict[str, Any], src_sha: str, **overrides: Any) -> dict[str, Any]:
    ev: dict[str, Any] = {
        "operation_id": op_id,
        "target_key": target_identity_key(target),
        "source_sqlite_sha256": src_sha,
        "reconciliation_ok": True,
        "rag_permissions_ok": True,
        "backup_restore_verified": True,
        "app_readback_ok": True,
        "revoked_login_sessions": 0,
        "probe_session_rows": 0,
    }
    ev.update(overrides)
    return ev


async def _seed_synth_sqlite(src_db: Path, kb_dir: Path, *, journal_mode: str = "WAL") -> dict:
    kb_dir.mkdir(parents=True, exist_ok=True)
    (kb_dir / "guide.md").write_text("# 合成指南\n\n## 绝缘\n\n直流绝缘排查。\n", encoding="utf-8")
    url_sql = SA_URL.create("sqlite+aiosqlite", database=str(src_db.resolve()))
    seng = create_async_engine(url_sql)
    async with seng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sfac = async_sessionmaker(seng, expire_on_commit=False)
    async with sfac() as db:
        db.add(UserAccount(id="eq-u1", username="eq_u1", password_hash="unused", role="user"))
        db.add(UserAccount(id="eq-u2", username="eq_u2", password_hash="unused", role="user"))
        db.add(
            SourceDocument(
                id="eq-d1", filename="guide.md", content_type="text/markdown", checksum="1" * 64
            )
        )
        await db.flush()
        db.add(DocumentAccessGrant(document_id="eq-d1", user_id="eq-u1"))
        vec = [0.0] * 384
        vec[0] = 0.8
        db.add(
            DocumentChunk(
                id="eq-c1",
                document_id="eq-d1",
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
                id="eq-c-dis",
                document_id="eq-d1",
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
        db.add(Conversation(id="eq-conv", user_id="eq-u1"))
        await db.flush()
        db.add(
            Message(id="eq-m1", session_id="eq-conv", role="user", content="原始消息", citations=[])
        )
        await db.commit()
    await seng.dispose()
    raw = sqlite3.connect(str(src_db))
    raw.execute(f"PRAGMA journal_mode={journal_mode};")
    raw.commit()
    raw.close()
    return {
        "username": "eq_u1",
        "password_env": "SYNTH_R2_PW",
        "unauthorized_username": "eq_u2",
        "unauthorized_password_env": "SYNTH_R2_OT",
        "conv_id": "eq-conv",
        "expected_message_ids": ["eq-m1"],
        "authorized_user_id": "eq-u1",
        "unauthorized_user_id": "eq-u2",
        "restricted_doc_id": "eq-d1",
        "disabled_chunk_id": "eq-c-dis",
        "rag_queries": ["绝缘"],
        "probe_vectors_by_query": {"绝缘": {"dim": 384, "values": {"0": 0.8}}},
    }


def _write_dual_volume_kb(kb_dir: Path, m1_body: str, m2_body: str) -> tuple[Path, Path, Path]:
    vol = kb_dir / "HCSA-SmartPV-V2.0-知识库分卷"
    vol.mkdir(parents=True, exist_ok=True)
    m1 = vol / "M1-甲卷.md"
    m2 = vol / "M2-乙卷.md"
    idx = kb_dir / "HCSA-SmartPV-V2.0-index.json"
    m1.write_text(f"# M1\n\n## 甲节\n\n{m1_body}\n", encoding="utf-8")
    m2.write_text(f"# M2\n\n## 乙节\n\n{m2_body}\n", encoding="utf-8")
    idx.write_text(
        json.dumps(
            {
                "modules": [{"id": "M1", "title": "甲卷"}, {"id": "M2", "title": "乙卷"}],
                "appendices": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return idx, m1, m2


@pytest.mark.asyncio
async def test_r2_blocker1_concurrent_sqlite_write_during_final_readback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Blocker 1: concurrent SQLite commit before final barrier must be locked or block publish."""
    import support_agent.services.pg_continuous_backup as pg_bk
    import support_agent.sqlite_pg_migration as mig

    data_root = tmp_path / "r2_b1_root"
    kb_dir = data_root / "kb"
    src_db = data_root / "legacy_source.db"
    spec = await _seed_synth_sqlite(src_db, kb_dir)
    monkeypatch.setenv("SYNTH_R2_PW", "unused-pw")
    monkeypatch.setenv("SYNTH_R2_OT", "unused-ot")

    orig_read = mig.read_pg_canonical_dataset
    orig_verify_rst = pg_bk.verify_switch_candidate_restore
    restore_done = {"flag": False}
    late_write = {"committed": False, "locked": False, "triggered": False}

    def _wrapped_rst(backup_dir: Path, op_id: str, batch_id: str, **kwargs: Any):
        out = orig_verify_rst(backup_dir, op_id, batch_id, **kwargs)
        restore_done["flag"] = True
        return out

    async def _wrapped_read(target_url: str, *, expected_dimension: int = 512):
        res = await orig_read(target_url, expected_dimension=expected_dimension)
        if restore_done["flag"] and not late_write["triggered"]:
            late_write["triggered"] = True
            conn = sqlite3.connect(str(src_db), timeout=0)
            try:
                conn.execute(
                    "UPDATE messages SET content = 'late-concurrent-write' WHERE id = 'eq-m1'"
                )
                conn.commit()
                late_write["committed"] = True
            except sqlite3.OperationalError:
                late_write["locked"] = True
            finally:
                conn.close()
        return res

    monkeypatch.setattr(pg_bk, "verify_switch_candidate_restore", _wrapped_rst)
    monkeypatch.setattr(mig, "read_pg_canonical_dataset", _wrapped_read)
    try:
        published = False
        try:
            await execute_desktop_sqlite_to_pg_switch(
                data_root,
                source_sqlite_path=src_db,
                kb_dir=kb_dir,
                verify_spec=spec,
                embedding_backend="hash",
                embedding_dimension=384,
                expected_signature="hash:384",
                app_readback_verifier=lambda _ep, _recon: True,
            )
            published = True
        except DesktopPostgresError:
            published = False
        assert late_write["triggered"] is True
        if late_write["committed"]:
            assert not published, "late SQLite commit was NOT blocked yet switch published!"
        else:
            assert late_write["locked"] is True
            assert published is True
    finally:
        if (data_root / ".desktop" / "postgres-instance.json").is_file():
            cleanup = destroy_managed_instance(data_root)
            assert cleanup["ok"] is True, cleanup
        shutil.rmtree(data_root, ignore_errors=True)


@pytest.mark.asyncio
async def test_r2_blocker2_second_candidate_drift_preserves_first_last_good_batch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Blocker 2: after formal batch A passes, drifting switch batch B must keep A as last_good."""
    import support_agent.services.pg_continuous_backup as pg_bk

    data_root = tmp_path / "r2_b2_root"
    kb_dir = data_root / "kb"
    src_db = data_root / "legacy_source.db"
    spec = await _seed_synth_sqlite(src_db, kb_dir)
    monkeypatch.setenv("SYNTH_R2_PW", "unused-pw")
    monkeypatch.setenv("SYNTH_R2_OT", "unused-ot")

    mgr = DesktopPostgresManager(data_root)
    ep = mgr.initialize_instance(
        embedding_backend="hash", embedding_dimension=384, origin="desktop_switch"
    )
    backup_dir = data_root / ".backups"
    try:
        # 1. Seed & verify formal good batch A.
        bk_settings = Settings(
            _env_file=None,
            database_url=ep.render_url(),
            backup_dir=str(backup_dir),
            knowledge_base_dir=str(kb_dir),
            embedding_backend="hash",
            embedding_dimension=384,
            automatic_backup_enabled=True,
        )
        st_a = run_pg_automatic_backup(
            bk_settings,
            batch_creator=lambda bdir, bid: create_pg_backup_batch(
                bk_settings, bdir, bid, data_root=data_root, expected_signature="hash:384"
            ),
            force=True,
            retention_dry_run=True,
            data_root=data_root,
        )
        assert st_a["status"] == "ok"
        batch_a = st_a["last_good_batch"]["batch_id"]
        rst_a = verify_batch_restore_in_empty_db(
            backup_dir,
            batch_a,
            expected_backend="hash",
            expected_dimension=384,
            expected_signature="hash:384",
        )
        assert rst_a["ok"] is True

        # 2. Switch on a separate root would create its own PG; reuse ep by injecting mgr mock
        #    and mutate messages before switch backup B so B is archive-valid but drifts.
        class _ReuseMgr:
            def initialize_instance(self, **_kwargs: Any):
                return ep

        # Use a clean table state before switching onto ep by mutating inside a wrapper right
        # before backup creation (simulates drift between post-probe baseline and backup B).
        orig_run = pg_bk.run_pg_automatic_backup
        orig_cand = getattr(pg_bk, "create_switch_candidate_backup", None)

        async def _drift_target_msg() -> None:
            teng = create_async_engine(ep.render_url(), poolclass=pool.NullPool)
            try:
                async with teng.begin() as conn:
                    await conn.execute(
                        sa.text("UPDATE messages SET content = 'drift-before-b' WHERE id = 'eq-m1'")
                    )
            finally:
                await teng.dispose()

        from concurrent.futures import ThreadPoolExecutor

        def _sync_drift() -> None:
            with ThreadPoolExecutor(max_workers=1) as pool_ex:
                pool_ex.submit(lambda: asyncio.run(_drift_target_msg())).result()

        if orig_cand is None:
            def _run_with_drift(settings: Any, **kwargs: Any):
                _sync_drift()
                return orig_run(settings, **kwargs)

            monkeypatch.setattr(pg_bk, "run_pg_automatic_backup", _run_with_drift)
        else:
            def _cand_with_drift(settings: Any, operation_id: str, **kwargs: Any):
                _sync_drift()
                return orig_cand(settings, operation_id, **kwargs)

            monkeypatch.setattr(pg_bk, "create_switch_candidate_backup", _cand_with_drift)

        with pytest.raises(DesktopPostgresError) as exc:
            await execute_desktop_sqlite_to_pg_switch(
                data_root,
                source_sqlite_path=src_db,
                kb_dir=kb_dir,
                verify_spec=spec,
                embedding_backend="hash",
                embedding_dimension=384,
                expected_signature="hash:384",
                pg_manager=_ReuseMgr(),  # type: ignore[arg-type]
                app_readback_verifier=lambda _e, _r: True,
            )
        assert exc.value.code == "SWITCH_RESTORE_CHECK_FAILED"

        # Formal registry and last_good_batch MUST stay strictly on batch A!
        reg = load_pg_backup_registry(backup_dir)
        assert [item["batch_id"] for item in reg] == [batch_a]
        assert reg[0]["restore_verified"] is True and reg[0]["recoverable"] is True
        st_after = load_pg_backup_state(backup_dir)
        assert (st_after.get("last_good_batch") or {}).get("batch_id") == batch_a
        for _ in range(2):
            chk = spot_check_pg_registry(
                backup_dir, database_url=ep.render_url(), data_root=data_root
            )
            assert chk["ok"] is True
            assert (chk.get("last_good_batch") or {}).get("batch_id") == batch_a
    finally:
        if (data_root / ".desktop" / "postgres-instance.json").is_file():
            cleanup = destroy_managed_instance(data_root)
            assert cleanup["ok"] is True, cleanup
        shutil.rmtree(data_root, ignore_errors=True)


def test_r2_edge_a_dual_volume_m1_swapped_during_m2_parse(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Edge A: replacing M1 while parsing M2 MUST fail whole batch with KB_SOURCE_UNSTABLE."""
    import support_agent.services.knowledge_base as kb_mod

    kb_dir = tmp_path / "kb_dual"
    _, m1, _m2 = _write_dual_volume_kb(kb_dir, "A" * 40, "B" * 40)
    orig_split = kb_mod.split_markdown_sections
    calls = {"n": 0}

    def _swap_m1_on_m2(text: str):
        calls["n"] += 1
        out = orig_split(text)
        if calls["n"] == 2:
            m1.write_text("# M1\n\n## 甲节\n\n" + ("Z" * 40) + "\n", encoding="utf-8")
        return out

    monkeypatch.setattr(kb_mod, "split_markdown_sections", _swap_m1_on_m2)
    with pytest.raises(ValueError, match="KB_SOURCE_UNSTABLE"):
        load_smartpv_corpus_documents(kb_dir)


def test_r2_edge_b_duplicate_receipt_with_foreign_session_rejected() -> None:
    """Edge B: duplicating one receipt twice with a foreign session MUST be rejected."""
    now = datetime.now(UTC)
    tok_ok = "a" * 64
    tok_foreign = "b" * 64
    rcp = ProbeLoginReceipt(
        username="u1",
        user_id="u1",
        token_hash=tok_ok,
        started_at=now - timedelta(seconds=1),
        finished_at=now + timedelta(seconds=1),
    )
    sess_ok = {
        "token_hash": tok_ok,
        "user_id": "u1",
        "expires_at": int(now.timestamp()) + SESSION_SECONDS,
        "created_at": now.isoformat(),
    }
    sess_foreign = {
        "token_hash": tok_foreign,
        "user_id": "u1",
        "expires_at": int(now.timestamp()) + SESSION_SECONDS,
        "created_at": now.isoformat(),
    }
    audits = [
        {
            "id": "aud-1",
            "actor": "u1",
            "action": "login",
            "resource": "session",
            "detail": "{}",
            "created_at": now.isoformat(),
        },
        {
            "id": "aud-2",
            "actor": "u1",
            "action": "login",
            "resource": "session",
            "detail": "{}",
            "created_at": now.isoformat(),
        },
    ]
    with pytest.raises(DesktopPostgresError) as exc:
        _match_receipts_to_new_rows([sess_ok, sess_foreign], audits, (rcp, rcp))
    assert exc.value.code == "SWITCH_POST_PROBE_DRIFT"


def test_r2_edge_c_bidirectional_path_isolation_and_managed_kb_ownership(tmp_path: Path) -> None:
    """Edge C: source KB inside .backups/child and relpath '.' MUST both be rejected."""
    root = tmp_path / "iso_root"
    root.mkdir()
    src = root / "src.db"
    src.write_bytes(b"SQLITE")
    nested_kb = root / ".backups" / "child_kb"
    nested_kb.mkdir(parents=True)
    with pytest.raises(DesktopPostgresError) as exc_path:
        _validate_isolated_paths_and_space(root, src, nested_kb)
    assert exc_path.value.code == "SWITCH_PRECHECK_INVALID"

    dot_ptr = {"kb_evidence": {"kb_runtime_relpath": "."}}
    with pytest.raises(DesktopPostgresError) as exc_dot:
        resolve_managed_kb_dir(root, dot_ptr)
    assert exc_dot.value.code == "DESKTOP_KB_RUNTIME_MISSING"


def test_r2_edge_d_evidence_completeness_and_semantic_conflicts(tmp_path: Path) -> None:
    """Edge D: all 7 reproduced evidence contradictions MUST be rejected even with new digest."""
    target = _target("ed")
    base = _baseline(login_sessions=0)
    bk = _full_backup_ev(base)

    # 1 & 2. Duplicate backup batch / manifest mismatch in verification_evidence.
    for bad_ver_extra in (
        {"backup_batch_id": "other-batch"},
        {"backup_manifest_sha256": "f" * 64},
        {"probe_session_rows": 8},
    ):
        with pytest.raises(DesktopPostgresError):
            build_switch_record(
                operation_id="op-ed",
                switched_at="2026-12-29T00:00:00+00:00",
                target_identity=target,
                source_sqlite_sha256="1" * 64,
                source_wal_sha256=None,
                snapshot_sha256="2" * 64,
                switch_baseline=base,
                kb_runtime_relpath="kb_managed/kb-ed",
                backup_evidence=bk,
                verification_evidence=_evidence("op-ed", target, "1" * 64, **bad_ver_extra),
            )

    # 3 & 4. Missing probe_session_rows or revoked_login_sessions.
    for missing_key in ("probe_session_rows", "revoked_login_sessions"):
        ver_miss = _evidence("op-ed", target, "1" * 64)
        del ver_miss[missing_key]
        with pytest.raises(DesktopPostgresError):
            build_switch_record(
                operation_id="op-ed",
                switched_at="2026-12-29T00:00:00+00:00",
                target_identity=target,
                source_sqlite_sha256="1" * 64,
                source_wal_sha256=None,
                snapshot_sha256="2" * 64,
                switch_baseline=base,
                kb_runtime_relpath="kb_managed/kb-ed",
                backup_evidence=bk,
                verification_evidence=ver_miss,
            )

    # 5. kb_runtime_relpath == "." rejected at record build and validate.
    with pytest.raises(DesktopPostgresError):
        build_switch_record(
            operation_id="op-ed",
            switched_at="2026-12-29T00:00:00+00:00",
            target_identity=target,
            source_sqlite_sha256="1" * 64,
            source_wal_sha256=None,
            snapshot_sha256="2" * 64,
            switch_baseline=base,
            kb_runtime_relpath=".",
            backup_evidence=bk,
            verification_evidence=_evidence("op-ed", target, "1" * 64),
        )

    # 6. Deleting source_wal_sha256 key and recomputing digest MUST be rejected.
    good = build_switch_record(
        operation_id="op-ed-ok",
        switched_at="2026-12-29T00:00:00+00:00",
        target_identity=target,
        source_sqlite_sha256="1" * 64,
        source_wal_sha256=None,
        snapshot_sha256="2" * 64,
        switch_baseline=base,
        kb_runtime_relpath="kb_managed/kb-edok",
        backup_evidence=bk,
        verification_evidence=_evidence("op-ed-ok", target, "1" * 64),
    )
    bad_wal = copy.deepcopy(good)
    del bad_wal["source_evidence"]["source_wal_sha256"]
    bad_wal["record_digest"] = compute_switch_record_digest(bad_wal)
    with pytest.raises(DesktopPostgresError):
        validate_switch_record(bad_wal)

    # Verify read_runtime_pointer and inspect_desktop_switch_state also stop.
    root = tmp_path / "ed_root"
    (root / ".desktop").mkdir(parents=True)
    begin_operation(root, kind="switch", target_identity=target)
    (root / ".desktop" / "runtime-pointer.json").write_text(json.dumps(bad_wal), encoding="utf-8")
    assert inspect_desktop_switch_state(root).action == "stop"
    with pytest.raises(DesktopPostgresError):
        read_runtime_pointer(root)


# ---------------------------------------------------------------------------
# Full repair2 matrix: concurrency, journal modes, candidate lifecycle & crash
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_r2_module1_all_four_publish_points_block_sqlite_writer_and_release(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Module 1: SQLite writer blocked at final read, intent, pointer, completed; freed after."""
    import support_agent.sqlite_pg_migration as mig

    data_root = tmp_path / "r2_4pts"
    kb_dir = data_root / "kb"
    src_db = data_root / "legacy_source.db"
    spec = await _seed_synth_sqlite(src_db, kb_dir, journal_mode="WAL")
    monkeypatch.setenv("SYNTH_R2_PW", "unused-pw")
    monkeypatch.setenv("SYNTH_R2_OT", "unused-ot")

    probe_results: list[tuple[str, bool]] = []

    def _try_write(stage_label: str) -> None:
        conn = sqlite3.connect(str(src_db), timeout=0)
        try:
            conn.execute(
                "UPDATE messages SET content = ? WHERE id = 'eq-m1'",
                (f"blocked-at-{stage_label}",),
            )
            conn.commit()
            probe_results.append((stage_label, False))
        except sqlite3.OperationalError:
            probe_results.append((stage_label, True))
        finally:
            conn.close()

    orig_lock_read = mig.lock_and_read_pg_canonical_dataset
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _wrapped_lock_read(target_url: str, *, expected_dimension: int = 512):
        async with orig_lock_read(target_url, expected_dimension=expected_dimension) as pair:
            _try_write("final_pg_read")
            yield pair

    monkeypatch.setattr(mig, "lock_and_read_pg_canonical_dataset", _wrapped_lock_read)
    try:
        res = await execute_desktop_sqlite_to_pg_switch(
            data_root,
            source_sqlite_path=src_db,
            kb_dir=kb_dir,
            verify_spec=spec,
            embedding_backend="hash",
            embedding_dimension=384,
            expected_signature="hash:384",
            app_readback_verifier=lambda _ep, _recon: True,
            _on_before_publish_stage=_try_write,
        )
        assert res["ok"] is True
        assert res["stop_write_evidence"]["sqlite_write_reservation_held"] is True
        assert res["stop_write_evidence"]["pg_share_lock_used"] is True
        assert probe_results == [
            ("final_pg_read", True),
            ("intent", True),
            ("pointer", True),
            ("completed", True),
        ]
        # After switch exits, write lock MUST be released and WAL mode preserved.
        conn_after = sqlite3.connect(str(src_db), timeout=0)
        try:
            jm = conn_after.execute("PRAGMA journal_mode;").fetchone()[0]
            assert str(jm).lower() == "wal"
            conn_after.execute("UPDATE messages SET content = 'after-switch' WHERE id = 'eq-m1'")
            conn_after.commit()
        finally:
            conn_after.close()
        # Verified candidate backup MUST be promoted and restorable from formal directory!
        batch_id = res["backup_batch"]["batch_id"]
        reg = load_pg_backup_registry(data_root / ".backups")
        assert [b["batch_id"] for b in reg] == [batch_id]
        assert reg[0]["restore_verified"] is True and reg[0]["recoverable"] is True
        rst_formal = verify_batch_restore_in_empty_db(
            data_root / ".backups",
            batch_id,
            expected_backend="hash",
            expected_dimension=384,
            expected_signature="hash:384",
        )
        assert rst_formal["ok"] is True
    finally:
        if (data_root / ".desktop" / "postgres-instance.json").is_file():
            cleanup = destroy_managed_instance(data_root)
            assert cleanup["ok"] is True, cleanup
        shutil.rmtree(data_root, ignore_errors=True)


@pytest.mark.asyncio
async def test_r2_module1_delete_journal_mode_pg_share_lock_conflict_and_readonly_refusal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Module 1: DELETE journal mode works; PG lock conflict aborts; readonly source refused."""
    from support_agent.desktop_switch import _hold_sqlite_write_reservation
    from support_agent.sqlite_pg_migration import (
        MigrationDrillError,
        lock_and_read_pg_canonical_dataset,
    )

    # 1. Read-only source error MUST refuse (never yield False).
    ro_db = tmp_path / "ro.db"
    c = sqlite3.connect(str(ro_db))
    c.execute("CREATE TABLE t (x INT);")
    c.commit()
    c.close()

    import support_agent.desktop_switch as ds_mod

    orig_connect = ds_mod.sqlite3.connect

    def _readonly_connect(*args: Any, **kwargs: Any):
        raise sqlite3.OperationalError("attempt to write a readonly database")

    monkeypatch.setattr(ds_mod.sqlite3, "connect", _readonly_connect)
    with pytest.raises(DesktopPostgresError) as exc_ro:
        with _hold_sqlite_write_reservation(ro_db):
            pass
    assert exc_ro.value.code == "SWITCH_WRITE_RESERVATION_UNAVAILABLE"
    monkeypatch.setattr(ds_mod.sqlite3, "connect", orig_connect)

    # 2. Classic DELETE journal mode keeps mode & row intact under lock.
    data_root = tmp_path / "r2_del_mode"
    kb_dir = data_root / "kb"
    src_db = data_root / "legacy_del.db"
    await _seed_synth_sqlite(src_db, kb_dir, journal_mode="DELETE")
    with _hold_sqlite_write_reservation(src_db) as held:
        assert held is True
        w = sqlite3.connect(str(src_db), timeout=0)
        try:
            with pytest.raises(sqlite3.OperationalError):
                w.execute("UPDATE messages SET content = 'x' WHERE id = 'eq-m1'")
        finally:
            w.close()
    chk = sqlite3.connect(str(src_db))
    try:
        assert str(chk.execute("PRAGMA journal_mode;").fetchone()[0]).lower() == "delete"
        assert (
            chk.execute("SELECT content FROM messages WHERE id = 'eq-m1'").fetchone()[0]
            == "原始消息"
        )
    finally:
        chk.close()

    # 3. Real PG16 SHARE lock conflicts with concurrent ACCESS EXCLUSIVE / write txn.
    mgr = DesktopPostgresManager(data_root)
    ep = mgr.initialize_instance(embedding_backend="hash", embedding_dimension=384)
    try:
        holder = create_async_engine(ep.render_url(), poolclass=pool.NullPool)
        try:
            async with holder.connect() as hconn:
                await hconn.begin()
                await hconn.execute(sa.text('LOCK TABLE "messages" IN ACCESS EXCLUSIVE MODE'))
                with pytest.raises(MigrationDrillError) as exc_lock:
                    async with lock_and_read_pg_canonical_dataset(
                        ep.render_url(), expected_dimension=384, lock_timeout_ms=300
                    ):
                        pass
                assert exc_lock.value.code == "TARGET_PG_WRITE_CONFLICT"
                await hconn.rollback()
        finally:
            await holder.dispose()
    finally:
        cleanup = destroy_managed_instance(data_root)
        assert cleanup["ok"] is True, cleanup
        shutil.rmtree(data_root, ignore_errors=True)


def test_r2_module2_candidate_crash_matrix_conflicts_and_idempotent_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Module 2: real subprocess os._exit across candidate promotion + conflicts + idempotency."""
    import os
    import subprocess
    import sys

    from support_agent.desktop_switch import (
        finalize_pending_backup_registration,
        load_operation_state,
        publish_runtime_pointer,
        recover_incomplete_publish,
    )
    from support_agent.services.pg_continuous_backup import (
        PG_BACKUP_OWNER_TAG,
        PG_BACKUP_REGISTRY,
        PG_CANDIDATE_MANIFEST,
        PG_PENDING_DIRNAME,
        load_pg_backup_registry_strict,
        promote_switch_candidate_backup,
    )

    root_dir = Path(__file__).resolve().parents[1]

    def _mk_fake_owned_batch(batch_dir: Path, batch_id: str, tag: str) -> str:
        import hashlib

        batch_dir.mkdir(parents=True, exist_ok=True)
        dump = b"PGDMP-SYNTH-" + tag.encode("utf-8")
        (batch_dir / "database.dump").write_bytes(dump)
        import zipfile

        kb_zip = batch_dir / "kb_files.zip"
        kb_b = f"# {tag}\n".encode()
        with zipfile.ZipFile(kb_zip, "w") as zf:
            zf.writestr("m.md", kb_b)
        zb = kb_zip.read_bytes()
        mf = {
            "owner_tag": PG_BACKUP_OWNER_TAG,
            "batch_id": batch_id,
            "alembic_revision": "0001_initial_schema",
            "embedding_backend": "onnx",
            "embedding_dimension": 512,
            "embedding_signature": "onnx:512",
            "pg_dump_bytes": len(dump),
            "pg_dump_sha256": hashlib.sha256(dump).hexdigest(),
            "kb_zip_bytes": len(zb),
            "kb_zip_sha256": hashlib.sha256(zb).hexdigest(),
            "kb_file_count": 1,
            "kb_files": {"m.md": {"size": len(kb_b), "sha256": hashlib.sha256(kb_b).hexdigest()}},
            "db_table_counts": {k: 0 for k in Base.metadata.tables},
        }
        raw = json.dumps(mf, sort_keys=True).encode("utf-8")
        (batch_dir / "batch_manifest.json").write_bytes(raw)
        return hashlib.sha256(raw).hexdigest()

    # 1. Corrupt formal registry MUST raise (never treated as empty list).
    corrupt_bk = tmp_path / "corrupt_bk"
    corrupt_bk.mkdir()
    (corrupt_bk / PG_BACKUP_REGISTRY).write_text("{broken-json", encoding="utf-8")
    with pytest.raises(RuntimeError, match="PG_BACKUP_REGISTRY_CORRUPTED"):
        load_pg_backup_registry_strict(corrupt_bk)

    # 2. Candidate promotion crash points via real subprocess os._exit + double recovery.
    child_code = """
import json, os, sys
from pathlib import Path
from support_agent.desktop_switch import finalize_pending_backup_registration
root = Path(sys.argv[1])
stage = sys.argv[2]
try:
    finalize_pending_backup_registration(root, _crash_after_stage=stage)
except RuntimeError:
    os._exit(55)
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join([str(root_dir / "src"), str(root_dir / ".localdeps")])

    for stage in ("after_move", "after_registry", "after_state"):
        data_root = tmp_path / f"cand_crash_{stage}"
        bk_dir = data_root / ".backups"
        target = _target(f"c_{stage}")
        op_id = begin_operation(data_root, kind="switch", target_identity=target)["operation_id"]
        # Seed pre-existing formal batch A to prove concurrent/existing entries are preserved!
        batch_a = "pg-batch-existing-a"
        sha_a = _mk_fake_owned_batch(bk_dir / batch_a, batch_a, "batch-a")
        (bk_dir / PG_BACKUP_REGISTRY).write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "batches": [
                        {
                            "batch_id": batch_a,
                            "manifest_sha256": sha_a,
                            "created_at": "2026-12-28T00:00:00+00:00",
                            "kind": "automatic",
                            "total_bytes": 10,
                            "integrity_verified": True,
                            "restore_verified": True,
                            "recoverable": True,
                            "corrupt": False,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        batch_b = f"pg-batch-cand-{stage}"
        cand_root = bk_dir / PG_PENDING_DIRNAME / op_id
        sha_b = _mk_fake_owned_batch(cand_root / batch_b, batch_b, f"batch-{stage}")
        (cand_root / PG_CANDIDATE_MANIFEST).write_text(
            json.dumps(
                {
                    "owner_tag": PG_BACKUP_OWNER_TAG,
                    "operation_id": op_id,
                    "batch_id": batch_b,
                    "manifest_sha256": sha_b,
                    "restore_verified": True,
                    "recoverable": False,
                    "corrupt": False,
                }
            ),
            encoding="utf-8",
        )
        base = _baseline()
        bk_ev = _full_backup_ev(base, batch_id=batch_b, manifest_sha256=sha_b)
        publish_runtime_pointer(
            data_root,
            operation_id=op_id,
            target_identity=target,
            source_sqlite_sha256="1" * 64,
            source_wal_sha256=None,
            snapshot_sha256="2" * 64,
            switch_baseline=base,
            kb_runtime_relpath=f"kb_managed/kb-{stage}",
            backup_evidence=bk_ev,
            verification_evidence=_evidence(op_id, target, "1" * 64),
            pending_backup_registration={"batch_id": batch_b, "manifest_sha256": sha_b},
        )
        # Before finalization, startup gate MUST refuse business launch.
        dec_pre = inspect_desktop_switch_state(data_root)
        assert dec_pre.action == "recoverable_finalization"
        assert dec_pre.error_code == "DESKTOP_BACKUP_FINALIZATION_PENDING"

        proc = subprocess.run(
            [sys.executable, "-B", "-c", child_code, str(data_root), stage],
            env=env,
            timeout=20,
            check=False,
        )
        assert proc.returncode == 55

        # Recovery #1 finishes promotion; recovery #2 is strictly idempotent with zero duplicates.
        r1 = recover_incomplete_publish(data_root)
        assert r1["status"] == "finalized"
        r2 = recover_incomplete_publish(data_root)
        assert r2["status"] == "already_finalized"
        reg_after = load_pg_backup_registry_strict(bk_dir)
        assert [e["batch_id"] for e in reg_after] == [batch_a, batch_b]
        assert load_operation_state(data_root)["pending_backup_registration"] is None
        assert load_pg_backup_state(bk_dir)["last_good_batch"]["batch_id"] == batch_b
        assert inspect_desktop_switch_state(data_root).action == "start_postgres"

    # 3. Conflict: both candidate dir AND formal dir present -> rejected without deleting either.
    dual_bk = tmp_path / "dual_conflict"
    op_dc = "op-dual-1"
    bid_dc = "pg-batch-dual-1"
    sha_dc = _mk_fake_owned_batch(dual_bk / bid_dc, bid_dc, "formal")
    _mk_fake_owned_batch(dual_bk / PG_PENDING_DIRNAME / op_dc / bid_dc, bid_dc, "cand")
    with pytest.raises(RuntimeError, match="PG_BACKUP_CANDIDATE_CONFLICT"):
        promote_switch_candidate_backup(
            dual_bk, {"operation_id": op_dc, "batch_id": bid_dc, "manifest_sha256": sha_dc}
        )

    # 4. Conflict: same batch_id with different manifest_sha256 in formal registry -> rejected.
    id_bk = tmp_path / "id_conflict"
    op_ic = "op-ic-1"
    bid_ic = "pg-batch-ic-1"
    sha_ic = _mk_fake_owned_batch(id_bk / PG_PENDING_DIRNAME / op_ic / bid_ic, bid_ic, "ic")
    (id_bk / PG_BACKUP_REGISTRY).write_text(
        json.dumps(
            {"schema_version": 1, "batches": [{"batch_id": bid_ic, "manifest_sha256": "0" * 64}]}
        ),
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="PG_BACKUP_REGISTRY_CONFLICT"):
        promote_switch_candidate_backup(
            id_bk, {"operation_id": op_ic, "batch_id": bid_ic, "manifest_sha256": sha_ic}
        )

    # 5. Post-pointer failure (during finalize) MUST preserve pointer, KB & NEVER quarantine target!
    pp_root = tmp_path / "post_ptr_protect"
    target_pp = _target("pp")
    op_pp = begin_operation(pp_root, kind="switch", target_identity=target_pp)["operation_id"]
    kb_pp = pp_root / "kb_managed" / "kb-pp"
    kb_pp.mkdir(parents=True)
    base_pp = _baseline()
    bk_dir_pp = pp_root / ".backups"
    bid_pp = "pg-batch-pp-1"
    sha_pp = _mk_fake_owned_batch(bk_dir_pp / PG_PENDING_DIRNAME / op_pp / bid_pp, bid_pp, "pp")
    publish_runtime_pointer(
        pp_root,
        operation_id=op_pp,
        target_identity=target_pp,
        source_sqlite_sha256="1" * 64,
        source_wal_sha256=None,
        snapshot_sha256="2" * 64,
        switch_baseline=base_pp,
        kb_runtime_relpath="kb_managed/kb-pp",
        backup_evidence=_full_backup_ev(base_pp, batch_id=bid_pp, manifest_sha256=sha_pp),
        verification_evidence=_evidence(op_pp, target_pp, "1" * 64),
        pending_backup_registration={"batch_id": bid_pp, "manifest_sha256": sha_pp},
    )
    with pytest.raises(RuntimeError, match="SIMULATED_CRASH_AFTER_MOVE"):
        finalize_pending_backup_registration(pp_root, _crash_after_stage="after_move")
    assert (pp_root / ".desktop" / "runtime-pointer.json").is_file()
    assert kb_pp.is_dir()
    assert load_operation_state(pp_root)["quarantined_targets"] == {}


def test_r2_module3_extra_edges_kb_paths_junction_and_receipts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Extra coverage for 3A (index/add/del/rename), 3B (0/1/2 accounts), 3C (junction/bidir)."""
    import subprocess
    import sys

    import support_agent.services.knowledge_base as kb_mod

    # 3A: index edit, volume add, volume delete & volume rename all raise KB_SOURCE_UNSTABLE.
    for kind in ("index_edit", "add", "delete", "rename"):
        kb_dir = tmp_path / f"kb_3a_{kind}"
        idx, m1, m2 = _write_dual_volume_kb(kb_dir, "A" * 20, "B" * 20)
        orig_split = kb_mod.split_markdown_sections
        n = {"c": 0}

        def _mut(text: str, _k=kind, _idx=idx, _m1=m1, _m2=m2, _n=n, _os=orig_split):
            _n["c"] += 1
            out = _os(text)
            if _n["c"] == 2:
                if _k == "index_edit":
                    _idx.write_text(_idx.read_text("utf-8") + " ", encoding="utf-8")
                elif _k == "add":
                    (_m2.parent / "M3-多余.md").write_text("# M3\n", encoding="utf-8")
                elif _k == "delete":
                    _m1.unlink()
                elif _k == "rename":
                    _m1.rename(_m1.parent / "M1-改名.md")
            return out

        monkeypatch.setattr(kb_mod, "split_markdown_sections", _mut)
        with pytest.raises(ValueError, match="KB_SOURCE_UNSTABLE"):
            load_smartpv_corpus_documents(kb_dir)

    # 3B: zero-write, single-account & dual-account receipts all pass.
    _match_receipts_to_new_rows([], [], ())
    now = datetime.now(UTC)
    for count in (1, 2):
        rcps = tuple(
            ProbeLoginReceipt(
                username=f"u{i}",
                user_id=f"u{i}",
                token_hash=str(i) * 64,
                started_at=now - timedelta(seconds=1),
                finished_at=now + timedelta(seconds=1),
            )
            for i in range(1, count + 1)
        )
        sessions = [
            {
                "token_hash": r.token_hash,
                "user_id": r.user_id,
                "expires_at": int(now.timestamp()) + SESSION_SECONDS,
                "created_at": now.isoformat(),
            }
            for r in rcps
        ]
        audits = [
            {
                "id": f"a-{i}",
                "actor": f"u{i}",
                "action": "login",
                "resource": "session",
                "detail": "{}",
                "created_at": now.isoformat(),
            }
            for i in range(1, count + 1)
        ]
        _match_receipts_to_new_rows(sessions, audits, rcps)

    # 3C: reverse containment (managed dir inside KB) & Windows junction rejected; sibling OK.
    root = tmp_path / "iso_3c"
    root.mkdir()
    src = root / "s.db"
    src.write_bytes(b"SQLITE")
    sibling_kb = root / "knowledge_base"
    sibling_kb.mkdir()
    (sibling_kb / "ok.md").write_bytes(b"ok")
    _validate_isolated_paths_and_space(root, src, sibling_kb)

    with pytest.raises(DesktopPostgresError) as exc_rev:
        _validate_isolated_paths_and_space(root, src, root)
    assert exc_rev.value.code == "SWITCH_PRECHECK_INVALID"

    if sys.platform == "win32":
        real_target = tmp_path / "real_kb_target"
        real_target.mkdir()
        junc = root / "kb_junction"
        mk = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junc), str(real_target)],
            capture_output=True,
            check=False,
        )
        if mk.returncode == 0:
            try:
                with pytest.raises(DesktopPostgresError) as exc_j:
                    _validate_isolated_paths_and_space(root, src, junc)
                assert exc_j.value.code == "SWITCH_PRECHECK_INVALID"
            finally:
                subprocess.run(["cmd", "/c", "rmdir", str(junc)], capture_output=True, check=False)

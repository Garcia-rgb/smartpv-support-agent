"""PG04-B2.3+B2.4 joint repair tests for modules A, B, and C (self-contained fixtures)."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from support_agent.config import Settings
from support_agent.db import Base
from support_agent.desktop_postgres import DesktopPostgresError
from support_agent.desktop_switch import (
    ProbeLoginReceipt,
    _capture_post_probe_baseline,
    _hold_sqlite_write_reservation,
    begin_operation,
    build_switch_record,
    compute_switch_record_digest,
    execute_desktop_sqlite_to_pg_switch,
    inspect_desktop_switch_state,
    load_operation_state,
    publish_runtime_pointer,
    read_runtime_pointer,
    recover_incomplete_publish,
    target_identity_key,
    validate_switch_record,
)
from support_agent.models import DocumentAccessGrant, DocumentChunk, SourceDocument, UserAccount
from support_agent.services.auth import SESSION_SECONDS
from support_agent.services.cache import MemoryStore, RetrievalCache
from support_agent.services.kb_rebuild import (
    KBRebuildConflictError,
    StagedChunk,
    StagedDocument,
    apply_staged_kb_rebuild,
    fetch_doc_grant_user_ids,
    prepare_staged_smartpv_documents,
)
from support_agent.services.knowledge_base import load_smartpv_corpus_documents
from support_agent.services.rag import RAGService
from support_agent.sqlite_pg_migration import (
    MigrationDrillError,
    _open_sqlite_readonly,
    _sqlite_readonly_uri,
    compute_canonical_content_digest,
    compute_kb_manifest_sha256,
    create_sqlite_readonly_snapshot,
    scan_kb_directory,
)


async def _const_vec(texts: list[str]) -> list[list[float]]:
    return [[0.5] + [0.0] * 383 for _ in texts]


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _target(suffix: str = "r") -> dict:
    return {
        "instance_id": f"inst-{suffix}",
        "volume_name": f"vol-{suffix}",
        "database_name": f"db-{suffix}",
        "embedding_backend": "onnx",
        "embedding_dimension": 512,
        "embedding_signature": "onnx:512",
    }


def _baseline(kb_sha: str | None = None, content_digest: str | None = None) -> dict:
    return {
        "table_counts": {k: 0 for k in Base.metadata.tables},
        "content_digest": content_digest or ("a" * 64),
        "kb_manifest_sha256": kb_sha or ("b" * 64),
    }


def _full_backup_ev(base: dict, **overrides) -> dict:
    ev = {
        "batch_id": "pg-batch-repair-1",
        "manifest_sha256": "c" * 64,
        "restore_verified": True,
        "restored_kb_manifest_sha256": base["kb_manifest_sha256"],
        "restored_content_digest": base["content_digest"],
        "restored_table_count": len(Base.metadata.tables),
        "restored_table_counts": dict(base["table_counts"]),
    }
    ev.update(overrides)
    return ev


def _evidence(op_id: str, target: dict, src_sha: str) -> dict:
    return {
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


def _write_synth_m1_kb(kb_dir: Path, body: str, *, extra_module: bool = False) -> Path:
    vol = kb_dir / "HCSA-SmartPV-V2.0-知识库分卷"
    vol.mkdir(parents=True, exist_ok=True)
    m1 = vol / "M1-合成.md"
    m1.write_text(f"# M1\n\n## 测试节\n\n{body}\n", encoding="utf-8")
    modules = [{"id": "M1", "title": "合成"}]
    if extra_module:
        (vol / "M2-新增.md").write_text("# M2\n\n## 第二节\n\n新模块内容。\n", encoding="utf-8")
        modules.append({"id": "M2", "title": "新增"})
    (kb_dir / "HCSA-SmartPV-V2.0-index.json").write_text(
        json.dumps({"modules": modules, "appendices": []}),
        encoding="utf-8",
    )
    return m1


# ---------------------------------------------------------------------------
# Module A: frozen single-read, disabled public re-chunking & strict scope
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_module_a_disabled_public_rechunk_refused_and_keeps_zero_visible(
    tmp_path: Path,
) -> None:
    """Repair A first-red: 600-char doc public+disabled rechunked 800->300 MUST stay 0 visible."""
    kb_dir = tmp_path / "kb_a"
    body = ("A" * 300) + ("B" * 300)
    _write_synth_m1_kb(kb_dir, body)

    eng = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with eng.begin() as conn:
        await conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(eng, expire_on_commit=False)
    backend = SimpleNamespace(name="hash", signature="hash:384", embed_async=_const_vec)
    cfg = Settings(
        _env_file=None,
        database_url="sqlite+aiosqlite:///:memory:",
        embedding_backend="hash",
        embedding_dimension=384,
        auth_enabled=True,
        knowledge_access_enabled=True,
        retrieval_corpus_min_chunks=1,
    )
    try:
        st800 = await prepare_staged_smartpv_documents(
            kb_dir,
            include_restricted=False,
            chunk_size=800,
            overlap=0,
            backend=backend,
            expected_dimension=384,
        )
        await apply_staged_kb_rebuild(
            factory,
            st800,
            reset=True,
            is_pg=False,
            expected_pg_db=None,
            embedding_signature="hash:384",
        )
        async with factory() as db:
            chk = (await db.scalars(select(DocumentChunk))).one()
            orig_id = chk.id
            orig_doc_id = chk.document_id
            orig_emb = [float(x) for x in chk.embedding]
            chk.chunk_metadata = {
                **(chk.chunk_metadata or {}),
                "visibility": "public",
                "enabled": False,
            }
            await db.commit()

        async def _anon_public_count() -> int:
            async with factory() as db:
                idx = await RAGService(
                    db,
                    backend=backend,
                    cache=RetrievalCache(MemoryStore()),
                    settings=cfg,
                    reader=None,
                ).corpus_index(visibility="public")
                return idx.total_chunks

        assert await _anon_public_count() == 0
        # Same 800-char rebuild succeeds in place and stays 0 visible.
        rep_same = await apply_staged_kb_rebuild(
            factory,
            st800,
            reset=True,
            is_pg=False,
            expected_pg_db=None,
            embedding_signature="hash:384",
        )
        assert rep_same.documents_updated == 1
        assert await _anon_public_count() == 0

        # Re-chunking 800 -> 300 MUST be refused with KB_CHUNK_REMAP_UNSAFE!
        st300 = await prepare_staged_smartpv_documents(
            kb_dir,
            include_restricted=False,
            chunk_size=300,
            overlap=0,
            backend=backend,
            expected_dimension=384,
        )
        with pytest.raises(KBRebuildConflictError) as exc:
            await apply_staged_kb_rebuild(
                factory,
                st300,
                reset=True,
                is_pg=False,
                expected_pg_db=None,
                embedding_signature="hash:384",
            )
        assert exc.value.code == "KB_CHUNK_REMAP_UNSAFE"
        assert await _anon_public_count() == 0
        async with factory() as db:
            chk_after = (await db.scalars(select(DocumentChunk))).one()
            assert chk_after.id == orig_id
            assert chk_after.document_id == orig_doc_id
            assert chk_after.chunk_metadata["enabled"] is False
            assert chk_after.chunk_metadata["visibility"] == "public"
            assert [float(x) for x in chk_after.embedding] == orig_emb
    finally:
        await eng.dispose()


def test_module_a_single_read_detects_mid_parse_file_replacement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mid-parse same-length file swap MUST fail KB_SOURCE_UNSTABLE (no old body + new sha)."""
    import support_agent.services.knowledge_base as kb_mod

    kb_dir = tmp_path / "kb_toctou"
    m1 = _write_synth_m1_kb(kb_dir, ("A" * 100) + ("B" * 100))
    orig_split = kb_mod.split_markdown_sections

    def _swap_during_split(text: str):
        res = orig_split(text)
        m1.write_text(f"# M1\n\n## 测试节\n\n{('X' * 100) + ('Y' * 100)}\n", encoding="utf-8")
        return res

    monkeypatch.setattr(kb_mod, "split_markdown_sections", _swap_during_split)
    with pytest.raises(ValueError, match="KB_SOURCE_UNSTABLE"):
        load_smartpv_corpus_documents(kb_dir)


@pytest.mark.asyncio
async def test_module_a_strict_corpus_id_per_chunk_restricted_and_batch_rollback() -> None:
    """Reject missing/empty corpus_id, 1->2 restricted change, duplicates & roll back batch."""
    eng = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with eng.begin() as conn:
        await conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(eng, expire_on_commit=False)
    vec = [0.1] * 384
    try:
        # 1. Missing corpus_id and empty existing chunks both refused.
        cs_miss = _sha(b"missing-corpus")
        cs_empty = _sha(b"empty-chunks")
        cs_rest = _sha(b"restricted-doc")
        cs_dup = _sha(b"dup-chunks")
        cs_good = _sha(b"good-doc")
        async with factory() as db:
            db.add(UserAccount(id="u1", username="u1", password_hash="s", role="user"))
            db.add_all(
                [
                    SourceDocument(
                        id="d-miss", filename="m.md", content_type="t", checksum=cs_miss
                    ),
                    SourceDocument(
                        id="d-empty", filename="e.md", content_type="t", checksum=cs_empty
                    ),
                    SourceDocument(
                        id="d-rest", filename="r.md", content_type="t", checksum=cs_rest
                    ),
                    SourceDocument(
                        id="d-dup", filename="u.md", content_type="t", checksum=cs_dup
                    ),
                    SourceDocument(
                        id="d-good", filename="g.md", content_type="t", checksum=cs_good
                    ),
                ]
            )
            await db.flush()
            db.add(DocumentAccessGrant(document_id="d-good", user_id="u1"))
            db.add_all(
                [
                    DocumentChunk(
                        id="cm",
                        document_id="d-miss",
                        position=0,
                        page=1,
                        content="no corpus id",
                        chunk_metadata={"visibility": "private", "enabled": True},
                        embedding=vec,
                    ),
                    DocumentChunk(
                        id="cr1",
                        document_id="d-rest",
                        position=0,
                        page=1,
                        content="sec1",
                        chunk_metadata={
                            "corpus_id": "smartpv_v2",
                            "section_title": "S1",
                            "restricted": True,
                            "visibility": "private",
                        },
                        embedding=vec,
                    ),
                    DocumentChunk(
                        id="cr2",
                        document_id="d-rest",
                        position=1,
                        page=1,
                        content="sec2",
                        chunk_metadata={
                            "corpus_id": "smartpv_v2",
                            "section_title": "S2",
                            "restricted": False,
                            "visibility": "private",
                        },
                        embedding=vec,
                    ),
                    DocumentChunk(
                        id="cd1",
                        document_id="d-dup",
                        position=0,
                        page=1,
                        content="same text",
                        chunk_metadata={
                            "corpus_id": "smartpv_v2",
                            "section_title": "S",
                            "restricted": False,
                        },
                        embedding=vec,
                    ),
                    DocumentChunk(
                        id="cd2",
                        document_id="d-dup",
                        position=1,
                        page=1,
                        content="same text",
                        chunk_metadata={
                            "corpus_id": "smartpv_v2",
                            "section_title": "S",
                            "restricted": False,
                        },
                        embedding=vec,
                    ),
                    DocumentChunk(
                        id="cg",
                        document_id="d-good",
                        position=0,
                        page=1,
                        content="good text",
                        chunk_metadata={
                            "corpus_id": "smartpv_v2",
                            "section_title": "G",
                            "restricted": False,
                            "visibility": "private",
                        },
                        embedding=vec,
                    ),
                ]
            )
            await db.commit()

        def _s(fn, cs, items):
            return StagedDocument(
                filename=fn,
                checksum=cs,
                sections_count=len(items),
                chunks=tuple(
                    StagedChunk(position=i, page=p, content=t, metadata=m, embedding=tuple(v))
                    for i, (p, t, m, v) in enumerate(items)
                ),
            )

        for label, doc_obj, exp_code in (
            (
                "missing_corpus",
                _s("m.md", cs_miss, [(1, "no corpus id", {"corpus_id": "smartpv_v2"}, vec)]),
                "KB_IDENTITY_SCOPE_CONFLICT",
            ),
            (
                "empty_existing",
                _s("e.md", cs_empty, [(1, "new", {"corpus_id": "smartpv_v2"}, vec)]),
                "KB_IDENTITY_SCOPE_CONFLICT",
            ),
            (
                "restricted_1_to_2",
                _s(
                    "r.md",
                    cs_rest,
                    [
                        (
                            1,
                            "sec1",
                            {"corpus_id": "smartpv_v2", "section_title": "S1", "restricted": True},
                            vec,
                        ),
                        (
                            1,
                            "sec2",
                            {"corpus_id": "smartpv_v2", "section_title": "S2", "restricted": True},
                            vec,
                        ),
                    ],
                ),
                "KB_RESTRICTED_SCOPE_CHANGED",
            ),
            (
                "duplicate_ambiguous",
                _s(
                    "u.md",
                    cs_dup,
                    [
                        (1, "same text", {"corpus_id": "smartpv_v2", "section_title": "S"}, vec),
                        (1, "same text", {"corpus_id": "smartpv_v2", "section_title": "S"}, vec),
                    ],
                ),
                "KB_CHUNK_REMAP_AMBIGUOUS",
            ),
        ):
            with pytest.raises(KBRebuildConflictError) as exc:
                await apply_staged_kb_rebuild(
                    factory,
                    [doc_obj],
                    reset=True,
                    is_pg=False,
                    expected_pg_db=None,
                    embedding_signature="hash:384",
                )
            assert exc.value.code == exp_code, label

        # Batch containing [valid doc, conflicting doc] MUST roll back valid doc too!
        with pytest.raises(KBRebuildConflictError) as exc_batch:
            await apply_staged_kb_rebuild(
                factory,
                [
                    _s(
                        "g_renamed.md",
                        cs_good,
                        [
                            (
                                1,
                                "good text",
                                {"corpus_id": "smartpv_v2", "section_title": "G"},
                                [0.9] + [0.0] * 383,
                            )
                        ],
                    ),
                    _s("e.md", cs_empty, [(1, "x", {"corpus_id": "smartpv_v2"}, vec)]),
                ],
                reset=True,
                is_pg=False,
                expected_pg_db=None,
                embedding_signature="hash:384",
            )
        assert exc_batch.value.code == "KB_IDENTITY_SCOPE_CONFLICT"
        async with factory() as db:
            gd = await db.get(SourceDocument, "d-good")
            assert gd.filename == "g.md"
            assert await fetch_doc_grant_user_ids(db, "d-good") == {"u1"}
            gc = await db.get(DocumentChunk, "cg")
            assert pytest.approx(float(gc.embedding[0]), abs=1e-5) == 0.1
    finally:
        await eng.dispose()


# ---------------------------------------------------------------------------
# Module B: encoded SQLite URI, exact probe receipts & final content barrier
# ---------------------------------------------------------------------------


def test_module_b_sqlite_readonly_uri_and_special_paths(tmp_path: Path) -> None:
    """Path with #, literal %20, spaces, Chinese & neighbor db vs db#2.db opens exact file."""
    special_dir = tmp_path / "中文 路径 %20 #dir"
    special_dir.mkdir(parents=True)
    p1 = special_dir / "db"
    p2 = special_dir / "db#2.db"
    p_pct = special_dir / "a%20b #c.db"
    for path, marker in ((p1, 1), (p2, 2), (p_pct, 3)):
        conn = sqlite3.connect(str(path))
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("CREATE TABLE t (v INT);")
        conn.execute("INSERT INTO t VALUES (?);", (marker,))
        conn.commit()
        conn.close()

    assert "%23" in _sqlite_readonly_uri(p2)
    assert "%2520" in _sqlite_readonly_uri(p_pct)
    for path, expected in ((p1, 1), (p2, 2), (p_pct, 3)):
        ro = _open_sqlite_readonly(path)
        try:
            assert ro.execute("SELECT v FROM t").fetchone()[0] == expected
        finally:
            ro.close()
        snap_path = tmp_path / f"snap_{expected} #s.db"
        snap = create_sqlite_readonly_snapshot(path, snap_path)
        assert snap.integrity_ok is True
        with _hold_sqlite_write_reservation(path) as held:
            assert held is True

    # Missing source MUST fail without creating a side-effect empty file.
    missing = special_dir / "never_existed.db"
    with pytest.raises(DesktopPostgresError) as exc_miss:
        with _hold_sqlite_write_reservation(missing):
            pass
    assert exc_miss.value.code == "SWITCH_PRECHECK_INVALID"
    assert not missing.exists()
    with pytest.raises(MigrationDrillError) as exc_ro_miss:
        _open_sqlite_readonly(missing)
    assert exc_ro_miss.value.code == "SOURCE_DB_MISSING"


@pytest.mark.asyncio
async def test_module_b_post_probe_baseline_exact_receipt_attribution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reject audit deletion, equal-count edit, foreign session, extra login & non-login audit."""
    import support_agent.sqlite_pg_migration as mig

    now = datetime.now(UTC)
    base_tables = {k: [] for k in Base.metadata.tables}
    base_tables["audit_logs"] = [
        {
            "id": "aud-hist",
            "actor": "u1",
            "action": "old",
            "resource": "doc",
            "detail": "{}",
            "created_at": (now - timedelta(hours=1)).isoformat(),
        }
    ]
    tok_hash = "d" * 64
    receipt = ProbeLoginReceipt(
        username="user1",
        user_id="u1",
        token_hash=tok_hash,
        started_at=now - timedelta(seconds=1),
        finished_at=now + timedelta(seconds=1),
    )
    good_session = {
        "token_hash": tok_hash,
        "user_id": "u1",
        "expires_at": int(now.timestamp()) + SESSION_SECONDS,
        "created_at": now.isoformat(),
    }
    good_audit = {
        "id": "aud-login-1",
        "actor": "u1",
        "action": "login",
        "resource": "session",
        "detail": "{}",
        "created_at": now.isoformat(),
    }

    # Valid exact 1-to-1 login receipt passes.
    valid_after = copy.deepcopy(base_tables)
    valid_after["login_sessions"].append(good_session)
    valid_after["audit_logs"].append(good_audit)
    monkeypatch.setattr(mig, "read_pg_canonical_dataset", AsyncMock(return_value=valid_after))
    baseline, probe_rows = await _capture_post_probe_baseline(
        "postgresql+asyncpg://127.0.0.1:1/x",
        base_tables,
        expected_dimension=512,
        kb_manifest_sha256="b" * 64,
        login_receipts=(receipt,),
    )
    assert probe_rows == 1
    assert baseline["content_digest"] == compute_canonical_content_digest(valid_after)

    # All invalid deltas MUST raise SWITCH_POST_PROBE_DRIFT.
    cases = [
        ("audit_deleted", {**base_tables, "audit_logs": []}, ()),
        (
            "audit_edited_same_count",
            {
                **base_tables,
                "audit_logs": [{**base_tables["audit_logs"][0], "detail": '{"tampered":true}'}],
            },
            (),
        ),
        (
            "foreign_session_empty_receipts",
            {
                **base_tables,
                "login_sessions": [{**good_session, "user_id": "stranger"}],
            },
            (),
        ),
        (
            "extra_login_for_same_user",
            {
                **valid_after,
                "login_sessions": [
                    good_session,
                    {**good_session, "token_hash": "e" * 64},
                ],
                "audit_logs": [
                    *valid_after["audit_logs"],
                    {**good_audit, "id": "aud-login-2"},
                ],
            },
            (receipt,),
        ),
        (
            "non_login_audit",
            {
                **valid_after,
                "audit_logs": [base_tables["audit_logs"][0], {**good_audit, "action": "delete"}],
            },
            (receipt,),
        ),
        (
            "non_empty_audit_detail",
            {
                **valid_after,
                "audit_logs": [base_tables["audit_logs"][0], {**good_audit, "detail": '{"k":1}'}],
            },
            (receipt,),
        ),
        ("no_write_probe_with_login", valid_after, ()),
    ]
    for label, actual_data, rcp in cases:
        monkeypatch.setattr(mig, "read_pg_canonical_dataset", AsyncMock(return_value=actual_data))
        with pytest.raises(DesktopPostgresError) as exc:
            await _capture_post_probe_baseline(
                "postgresql+asyncpg://127.0.0.1:1/x",
                base_tables,
                expected_dimension=512,
                kb_manifest_sha256="b" * 64,
                login_receipts=rcp,
            )
        assert exc.value.code == "SWITCH_POST_PROBE_DRIFT", label


# ---------------------------------------------------------------------------
# Module C: zero backfills, strict typing & unified validation
# ---------------------------------------------------------------------------


def test_module_c_publish_requires_explicit_snapshot_and_backup_evidence(tmp_path: Path) -> None:
    """Omitting snapshot_sha256/backup_evidence/kb_runtime_relpath fails at call boundary."""
    target = _target("strict")
    op = begin_operation(tmp_path, kind="switch", target_identity=target)["operation_id"]
    base = _baseline()
    with pytest.raises(TypeError):
        publish_runtime_pointer(  # type: ignore[call-arg]
            tmp_path,
            operation_id=op,
            target_identity=target,
            source_sqlite_sha256="1" * 64,
            switch_baseline=base,
            verification_evidence=_evidence(op, target, "1" * 64),
        )


def test_module_c_strict_types_and_recomputed_digest_semantic_conflict() -> None:
    """Reject 0/False/18.0/'18'/None and reject semantic conflicts even with recomputed digest."""
    target = _target("sem")
    base = _baseline()
    good_record = build_switch_record(
        operation_id="op-sem",
        switched_at="2026-12-28T00:00:00+00:00",
        target_identity=target,
        source_sqlite_sha256="1" * 64,
        source_wal_sha256=None,
        snapshot_sha256="2" * 64,
        switch_baseline=base,
        kb_runtime_relpath="kb_managed/kb-sem",
        backup_evidence=_full_backup_ev(base),
        verification_evidence=_evidence("op-sem", target, "1" * 64),
    )
    assert validate_switch_record(good_record)["record_digest"] == good_record["record_digest"]

    for bad_val in (0, False, 18.0, "18", None):
        bad_rec = copy.deepcopy(good_record)
        bad_rec["backup_evidence"]["restored_table_count"] = bad_val
        bad_rec["record_digest"] = compute_switch_record_digest(bad_rec)
        with pytest.raises(DesktopPostgresError):
            validate_switch_record(bad_rec)

    # Even with recomputed record_digest, semantic content digest mismatch MUST be rejected.
    conflict_rec = copy.deepcopy(good_record)
    conflict_rec["backup_evidence"]["restored_content_digest"] = "f" * 64
    conflict_rec["record_digest"] = compute_switch_record_digest(conflict_rec)
    with pytest.raises(DesktopPostgresError) as exc:
        validate_switch_record(conflict_rec)
    assert exc.value.code == "DESKTOP_POINTER_DIGEST_MISMATCH"


@pytest.mark.parametrize(
    "bad_restore_override",
    [
        {"table_count": 0},
        {"table_count": None},
        {"table_count": False},
        {"table_count": 18.0},
        {"table_count": "18"},
        {"batch_id": "other-batch"},
        {"manifest_sha256": "9" * 64},
        {"restored_content_digest": "f" * 64},
    ],
)
def test_module_c_orchestration_rejects_bad_restore_without_writing_intent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_restore_override: dict,
) -> None:
    """Orchestration MUST fail SWITCH_RESTORE_CHECK_FAILED without writing pending intent."""
    import support_agent.services.pg_continuous_backup as pg_bk
    import support_agent.sqlite_pg_migration as mig

    root = tmp_path / f"orch_bad_{len(bad_restore_override)}_{list(bad_restore_override)[0]}"
    root.mkdir()
    src_db = root / "source.db"
    kb = root / "kb"
    kb.mkdir()
    (kb / "m.md").write_bytes(b"SYNTH")

    async def _mk() -> None:
        from sqlalchemy.engine import URL as SA_URL

        url = SA_URL.create("sqlite+aiosqlite", database=str(src_db.resolve()))
        e = create_async_engine(url)
        async with e.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await e.dispose()

    asyncio.run(_mk())
    c = sqlite3.connect(str(src_db))
    c.execute("PRAGMA journal_mode=WAL;")
    c.close()

    monkeypatch.setenv("SYNTH_R_PW", "pw")
    monkeypatch.setenv("SYNTH_R_OT", "ot")
    spec = {
        "username": "u",
        "password_env": "SYNTH_R_PW",
        "unauthorized_username": "o",
        "unauthorized_password_env": "SYNTH_R_OT",
        "conv_id": "c1",
        "expected_message_ids": ["m1"],
        "authorized_user_id": "u1",
        "unauthorized_user_id": "u2",
        "restricted_doc_id": "d1",
        "disabled_chunk_id": "ck1",
        "rag_queries": ["绝缘"],
        "probe_vectors_by_query": {"绝缘": {"dim": 512, "values": {"0": 0.5}}},
    }
    ep = SimpleNamespace(
        instance_id="i-rb",
        volume_name="v-rb",
        database_name="d-rb",
        embedding_backend="onnx",
        embedding_dimension=512,
        embedding_signature="onnx:512",
        render_url=lambda: "postgresql+asyncpg://127.0.0.1:1/d-rb",
    )
    mgr = Mock()
    mgr.initialize_instance.return_value = ep
    empty_canon = {k: [] for k in Base.metadata.tables}
    empty_counts = {k: 0 for k in Base.metadata.tables}
    kb_sha = compute_kb_manifest_sha256(scan_kb_directory(kb))
    base_digest = compute_canonical_content_digest(empty_canon)

    restore_payload = {
        "ok": True,
        "batch_id": "b-real",
        "manifest_sha256": "c" * 64,
        "table_count": len(Base.metadata.tables),
        "db_table_counts": dict(empty_counts),
        "restored_content_digest": base_digest,
        "restored_kb_manifest_sha256": kb_sha,
    }
    restore_payload.update(bad_restore_override)

    monkeypatch.setattr(mig, "migrate_dataset_to_pg_url", AsyncMock())
    monkeypatch.setattr(
        mig,
        "verify_pg_against_expected",
        AsyncMock(return_value={"ok": True, "table_counts": empty_counts}),
    )
    monkeypatch.setattr(mig, "read_pg_canonical_dataset", AsyncMock(return_value=empty_canon))
    monkeypatch.setattr(
        mig,
        "verify_rag_and_permissions",
        AsyncMock(
            return_value={
                "top2_by_query": [["ck1"]],
                "authorized_sees_restricted_doc": True,
                "unauthorized_sees_restricted_doc": False,
                "disabled_chunk_visible": False,
            }
        ),
    )
    monkeypatch.setattr(
        pg_bk,
        "create_switch_candidate_backup",
        Mock(
            return_value={
                "status": "candidate_created",
                "candidate": {
                    "batch_id": "b-real",
                    "manifest_sha256": "c" * 64,
                    "created_at": "2026-12-29T00:00:00+00:00",
                },
            }
        ),
    )
    monkeypatch.setattr(
        pg_bk, "verify_switch_candidate_restore", Mock(return_value=restore_payload)
    )

    with pytest.raises(DesktopPostgresError) as exc:
        asyncio.run(
            execute_desktop_sqlite_to_pg_switch(
                root,
                source_sqlite_path=src_db,
                kb_dir=kb,
                verify_spec=spec,
                pg_manager=mgr,
                app_readback_verifier=lambda _e, _r: True,
            )
        )
    assert exc.value.code == "SWITCH_RESTORE_CHECK_FAILED"
    assert not (root / ".desktop" / "runtime-pointer.json").exists()
    state = load_operation_state(root)
    assert state["pending_publish_record"] is None
    assert state["quarantined_targets"]


def test_module_c_incomplete_record_cannot_be_recovered_or_started(tmp_path: Path) -> None:
    """Incomplete pending/pointer record missing restored_content_digest is refused."""
    root = tmp_path / "inc_recover"
    target = _target("inc")
    op = begin_operation(root, kind="switch", target_identity=target)["operation_id"]
    base = _baseline()
    rec = build_switch_record(
        operation_id=op,
        switched_at="2026-12-28T00:00:00+00:00",
        target_identity=target,
        source_sqlite_sha256="1" * 64,
        source_wal_sha256="2" * 64,
        snapshot_sha256="3" * 64,
        switch_baseline=base,
        kb_runtime_relpath="kb_managed/kb-inc",
        backup_evidence=_full_backup_ev(base),
        verification_evidence=_evidence(op, target, "1" * 64),
    )
    # Strip restored_content_digest and recompute digest to simulate legacy incomplete record.
    del rec["backup_evidence"]["restored_content_digest"]
    rec["record_digest"] = compute_switch_record_digest(rec)
    (root / ".desktop").mkdir(parents=True, exist_ok=True)
    (root / ".desktop" / "runtime-pointer.json").write_text(json.dumps(rec), encoding="utf-8")
    assert inspect_desktop_switch_state(root).action == "stop"
    with pytest.raises(DesktopPostgresError):
        read_runtime_pointer(root)
    # Also ensure recover_incomplete_publish does not fabricate completion.
    st_path = root / ".desktop" / "pg-operation-state.json"
    st = json.loads(st_path.read_text(encoding="utf-8"))
    st["pending_publish_record"] = {"schema_version": 2, "record_ref": {"operation_id": op}}
    st_path.write_text(json.dumps(st), encoding="utf-8")
    with pytest.raises(DesktopPostgresError):
        recover_incomplete_publish(root)


# ---------------------------------------------------------------------------
# Real PG16 & combined fault-injection tests (modules A & B)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_module_a_disabled_public_rechunk_via_real_ingest_smartpv_pg16(
    pg_test_db_url,
    tmp_path: Path,
) -> None:
    """Real ingest_smartpv.py CLI on PG16 refuses 800->300 rechunk of disabled public chunk."""
    import os
    import subprocess
    import sys

    from sqlalchemy import pool
    from sqlalchemy.ext.asyncio import create_async_engine as _create_eng

    root = Path(__file__).resolve().parents[1]
    kb_dir = tmp_path / "kb_pg16_rechunk"
    body = ("A" * 300) + ("B" * 300)
    _write_synth_m1_kb(kb_dir, body)

    env = {
        k: os.environ[k]
        for k in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATH", "PATHEXT", "TEMP", "TMP")
        if k in os.environ
    }
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["DISABLE_SQLALCHEMY_CEXT"] = "1"
    env["PYTHONPATH"] = os.pathsep.join(
        [
            str(root / "src"),
            str(root / ".localdeps"),
            str(root / ".localdeps" / "win32"),
            str(root / ".localdeps" / "win32" / "lib"),
            str(root / ".testdeps"),
        ]
    )
    env["DATABASE_URL"] = pg_test_db_url.render_url()
    env["EMBEDDING_BACKEND"] = "hash"
    env["EMBEDDING_DIMENSION"] = "384"

    def _run_ingest(chunk_size: int) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                str(root / "scripts" / "ingest_smartpv.py"),
                "--source",
                str(kb_dir),
                "--reset",
                "--confirm-reset-kb-db",
                pg_test_db_url.db_name,
                "--chunk-size",
                str(chunk_size),
                "--overlap",
                "0",
            ],
            cwd=str(tmp_path),
            env=env,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            text=True,
            timeout=60,
            check=False,
        )

    res_init = _run_ingest(800)
    assert res_init.returncode == 0, res_init.stdout + res_init.stderr

    eng = _create_eng(pg_test_db_url.render_url(), poolclass=pool.NullPool)
    factory = async_sessionmaker(eng, expire_on_commit=False)
    cfg = Settings(
        _env_file=None,
        database_url=pg_test_db_url.render_url(),
        embedding_backend="hash",
        embedding_dimension=384,
        auth_enabled=True,
        knowledge_access_enabled=True,
        retrieval_corpus_min_chunks=1,
    )
    backend = SimpleNamespace(name="hash", signature="hash:384", embed_async=_const_vec)
    try:
        async with factory() as db:
            chk = (await db.scalars(select(DocumentChunk))).one()
            orig_id = chk.id
            orig_emb = [float(x) for x in chk.embedding]
            chk.chunk_metadata = {
                **(chk.chunk_metadata or {}),
                "visibility": "public",
                "enabled": False,
            }
            u_auth = UserAccount(id="pa-u1", username="pa_auth", password_hash="s", role="user")
            u_unauth = UserAccount(
                id="pa-u2", username="pa_unauth", password_hash="s", role="user"
            )
            u_admin = UserAccount(id="pa-adm", username="pa_adm", password_hash="s", role="admin")
            db.add_all([u_auth, u_unauth, u_admin])
            await db.flush()
            db.add(DocumentAccessGrant(document_id=chk.document_id, user_id=u_auth.id))
            await db.commit()

        async def _visible_count(reader: UserAccount | None, *, vis: str = "public") -> int:
            async with factory() as db:
                idx = await RAGService(
                    db,
                    backend=backend,
                    cache=RetrievalCache(MemoryStore()),
                    settings=cfg,
                    reader=reader,
                ).corpus_index(visibility=vis)
                return idx.total_chunks

        assert await _visible_count(None) == 0
        assert await _visible_count(u_auth) == 0
        assert await _visible_count(u_unauth) == 0

        res_same = _run_ingest(800)
        assert res_same.returncode == 0, res_same.stdout + res_same.stderr
        assert await _visible_count(None) == 0

        res_300 = _run_ingest(300)
        assert res_300.returncode != 0
        assert "KB_CHUNK_REMAP_UNSAFE" in (res_300.stdout + res_300.stderr)
        assert await _visible_count(None) == 0
        assert await _visible_count(u_auth) == 0
        assert await _visible_count(u_unauth) == 0

        async with factory() as db:
            chk_after = (await db.scalars(select(DocumentChunk))).one()
            assert chk_after.id == orig_id
            assert chk_after.chunk_metadata["enabled"] is False
            assert chk_after.chunk_metadata["visibility"] == "public"
            assert [float(x) for x in chk_after.embedding] == orig_emb
    finally:
        await eng.dispose()


@pytest.mark.asyncio
async def test_module_b_equal_row_mutation_in_restored_and_target_pg16(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Detect equal-row mutation in restored DB & target DB; drift keeps last_good_batch intact."""
    import shutil

    import sqlalchemy as sa
    from sqlalchemy import pool
    from sqlalchemy.engine import URL as SA_URL
    from sqlalchemy.ext.asyncio import create_async_engine as _create_eng

    from support_agent.desktop_postgres import DesktopPostgresManager, destroy_managed_instance
    from support_agent.models import Conversation, Message
    from support_agent.pg_restore_drill import PgDrillSession
    from support_agent.services import pg_continuous_backup as pg_bk
    from support_agent.sqlite_pg_migration import restore_backup_batch

    data_root = tmp_path / "eq_row_root"
    kb_dir = data_root / "kb"
    kb_dir.mkdir(parents=True)
    (kb_dir / "guide.md").write_text("# 合成指南\n\n## 绝缘\n\n直流绝缘排查。\n", encoding="utf-8")
    src_db = data_root / "legacy_source.db"

    url_sql = SA_URL.create("sqlite+aiosqlite", database=str(src_db.resolve()))
    seng = _create_eng(url_sql)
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
    raw_c = sqlite3.connect(str(src_db))
    raw_c.execute("PRAGMA journal_mode=WAL;")
    raw_c.close()

    monkeypatch.setenv("SYNTH_EQ_PW", "unused-pw")
    monkeypatch.setenv("SYNTH_EQ_OT", "unused-ot")
    spec = {
        "username": "eq_u1",
        "password_env": "SYNTH_EQ_PW",
        "unauthorized_username": "eq_u2",
        "unauthorized_password_env": "SYNTH_EQ_OT",
        "conv_id": "eq-conv",
        "expected_message_ids": ["eq-m1"],
        "authorized_user_id": "eq-u1",
        "unauthorized_user_id": "eq-u2",
        "restricted_doc_id": "eq-d1",
        "disabled_chunk_id": "eq-c-dis",
        "rag_queries": ["绝缘"],
        "probe_vectors_by_query": {"绝缘": {"dim": 384, "values": {"0": 0.8}}},
    }

    target_root = data_root
    orig_verify = pg_bk.verify_switch_candidate_restore
    state_holder: dict[str, object] = {}

    def _tamper_target_after_restore(backup_dir: Path, op_id: str, batch_id: str, **kwargs):
        res = orig_verify(backup_dir, op_id, batch_id, **kwargs)
        assert res["ok"] is True
        state_holder["backup_dir"] = backup_dir
        state_holder["op_id"] = op_id
        state_holder["batch_id"] = batch_id
        state_holder["manifest_sha"] = kwargs["expected_manifest_sha256"]
        state_holder["expected_digest"] = kwargs["expected_content_digest"]
        state_holder["expected_counts"] = kwargs["expected_table_counts"]
        mgr = DesktopPostgresManager(target_root)
        ep = mgr.ensure_ready(embedding_backend="hash", embedding_dimension=384)

        async def _mutate_target() -> None:
            teng = _create_eng(ep.render_url(), poolclass=pool.NullPool)
            try:
                async with teng.begin() as conn:
                    await conn.execute(
                        sa.text(
                            "UPDATE messages SET content = 'target-tampered-same-count' "
                            "WHERE id = 'eq-m1'"
                        )
                    )
            finally:
                await teng.dispose()

        asyncio.run(_mutate_target())
        return res

    monkeypatch.setattr(pg_bk, "verify_switch_candidate_restore", _tamper_target_after_restore)
    try:
        with pytest.raises(DesktopPostgresError) as exc_target:
            await execute_desktop_sqlite_to_pg_switch(
                target_root,
                source_sqlite_path=src_db,
                kb_dir=kb_dir,
                verify_spec=spec,
                embedding_backend="hash",
                embedding_dimension=384,
                expected_signature="hash:384",
                app_readback_verifier=lambda _ep, _recon: True,
            )
        assert exc_target.value.code == "TARGET_MUTATED_BEFORE_PUBLISH"
        assert not (target_root / ".desktop" / "runtime-pointer.json").exists()
        assert load_operation_state(target_root)["quarantined_targets"]

        backup_dir = Path(str(state_holder["backup_dir"]))
        cand_op_id = str(state_holder["op_id"])
        batch_id = str(state_holder["batch_id"])
        manifest_sha = str(state_holder["manifest_sha"])
        expected_digest = str(state_holder["expected_digest"])
        expected_counts = state_holder["expected_counts"]

        # (b) Candidate expectation drift MUST NOT pollute formal registry or last_good_batch.
        drift_res = orig_verify(
            backup_dir,
            cand_op_id,
            batch_id,
            expected_manifest_sha256=manifest_sha,
            expected_backend="hash",
            expected_dimension=384,
            expected_signature="hash:384",
            expected_content_digest="0" * 64,
            expected_table_counts=expected_counts,  # type: ignore[arg-type]
        )
        assert drift_res["ok"] is False
        assert drift_res["error_code"] == "RESTORED_CONTENT_DIGEST_MISMATCH"
        assert pg_bk.load_pg_backup_registry(backup_dir) == []
        assert pg_bk.load_pg_backup_state(backup_dir).get("last_good_batch") is None

        # (a) Equal-row content mutation INSIDE restored DB MUST fail before KB publish.
        target_kb_out = tmp_path / "should_not_publish_kb"
        cand_batch_dir = backup_dir / ".pending" / cand_op_id / batch_id

        def _restore_with_tamper() -> None:
            with PgDrillSession() as drill:

                def _mutate_restored() -> None:
                    drill._scalar_sql(
                        drill.restore_db,
                        "UPDATE messages SET content = 'restored-tampered-same-count' "
                        "WHERE id = 'eq-m1'; SELECT 1;",
                    )

                asyncio.run(
                    restore_backup_batch(
                        drill,
                        cand_batch_dir,
                        drill.restore_db,
                        target_kb_out,
                        expected_batch_id=batch_id,
                        expected_manifest_sha256=manifest_sha,
                        expected_backend="hash",
                        expected_dimension=384,
                        expected_signature="hash:384",
                        expected_content_digest=expected_digest,
                        expected_table_counts=expected_counts,  # type: ignore[arg-type]
                        on_before_publish=_mutate_restored,
                    )
                )

        with pytest.raises(MigrationDrillError) as exc_rst:
            await asyncio.to_thread(_restore_with_tamper)
        assert exc_rst.value.code == "RESTORED_CONTENT_DIGEST_MISMATCH"
        assert not target_kb_out.exists()
    finally:
        if (target_root / ".desktop" / "postgres-instance.json").is_file():
            cleanup = destroy_managed_instance(target_root)
            assert cleanup["ok"] is True, cleanup
        shutil.rmtree(data_root, ignore_errors=True)


def test_module_b_kb_mutation_with_cleanup_failure_preserves_root_cause(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cleanup PermissionError in finally MUST NOT mask KB_MUTATED_DURING_SWITCH root cause."""
    import os

    import support_agent.desktop_switch as ds_mod
    import support_agent.services.pg_continuous_backup as pg_bk
    import support_agent.sqlite_pg_migration as mig

    root = tmp_path / "kb_mut_cleanup_fail"
    root.mkdir()
    src_db = root / "source.db"
    kb = root / "kb"
    kb.mkdir()
    kb_file = kb / "m.md"
    kb_file.write_bytes(b"ALPHA")

    async def _mk() -> None:
        from sqlalchemy.engine import URL as SA_URL

        url = SA_URL.create("sqlite+aiosqlite", database=str(src_db.resolve()))
        e = create_async_engine(url)
        async with e.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await e.dispose()

    asyncio.run(_mk())
    c = sqlite3.connect(str(src_db))
    c.execute("PRAGMA journal_mode=WAL;")
    c.close()

    monkeypatch.setenv("SYNTH_CF_PW", "pw")
    monkeypatch.setenv("SYNTH_CF_OT", "ot")
    monkeypatch.delenv("SMARTPV_LAST_SNAPSHOT_CLEANUP", raising=False)
    spec = {
        "username": "u",
        "password_env": "SYNTH_CF_PW",
        "unauthorized_username": "o",
        "unauthorized_password_env": "SYNTH_CF_OT",
        "conv_id": "c1",
        "expected_message_ids": ["m1"],
        "authorized_user_id": "u1",
        "unauthorized_user_id": "u2",
        "restricted_doc_id": "d1",
        "disabled_chunk_id": "ck1",
        "rag_queries": ["绝缘"],
        "probe_vectors_by_query": {"绝缘": {"dim": 512, "values": {"0": 0.5}}},
    }
    ep = SimpleNamespace(
        instance_id="i-cf",
        volume_name="v-cf",
        database_name="d-cf",
        embedding_backend="onnx",
        embedding_dimension=512,
        embedding_signature="onnx:512",
        render_url=lambda: "postgresql+asyncpg://127.0.0.1:1/d-cf",
    )
    mgr = Mock()
    mgr.initialize_instance.return_value = ep
    empty_canon = {k: [] for k in Base.metadata.tables}
    empty_counts = {k: 0 for k in Base.metadata.tables}
    kb_sha = compute_kb_manifest_sha256(scan_kb_directory(kb))
    base_digest = compute_canonical_content_digest(empty_canon)

    monkeypatch.setattr(mig, "migrate_dataset_to_pg_url", AsyncMock())
    monkeypatch.setattr(
        mig,
        "verify_pg_against_expected",
        AsyncMock(return_value={"ok": True, "table_counts": empty_counts}),
    )
    monkeypatch.setattr(mig, "read_pg_canonical_dataset", AsyncMock(return_value=empty_canon))
    monkeypatch.setattr(
        mig,
        "verify_rag_and_permissions",
        AsyncMock(
            return_value={
                "top2_by_query": [["ck1"]],
                "authorized_sees_restricted_doc": True,
                "unauthorized_sees_restricted_doc": False,
                "disabled_chunk_visible": False,
            }
        ),
    )
    monkeypatch.setattr(
        pg_bk,
        "create_switch_candidate_backup",
        Mock(
            return_value={
                "status": "candidate_created",
                "candidate": {
                    "batch_id": "b-cf",
                    "manifest_sha256": "c" * 64,
                    "created_at": "2026-12-29T00:00:00+00:00",
                },
            }
        ),
    )
    monkeypatch.setattr(
        pg_bk,
        "verify_switch_candidate_restore",
        Mock(
            return_value={
                "ok": True,
                "batch_id": "b-cf",
                "manifest_sha256": "c" * 64,
                "table_count": len(Base.metadata.tables),
                "db_table_counts": dict(empty_counts),
                "restored_content_digest": base_digest,
                "restored_kb_manifest_sha256": kb_sha,
            }
        ),
    )

    def _boom_rmtree(_path, **_kwargs):
        raise PermissionError("simulated cleanup locked")

    monkeypatch.setattr(ds_mod.shutil, "rmtree", _boom_rmtree)

    def _mutate_kb_and_pass(_ep, _recon) -> bool:
        kb_file.write_bytes(b"BRAVO")
        return True

    try:
        with pytest.raises(DesktopPostgresError) as exc:
            asyncio.run(
                execute_desktop_sqlite_to_pg_switch(
                    root,
                    source_sqlite_path=src_db,
                    kb_dir=kb,
                    verify_spec=spec,
                    pg_manager=mgr,
                    app_readback_verifier=_mutate_kb_and_pass,
                )
            )
        assert exc.value.code == "KB_MUTATED_DURING_SWITCH"
        assert os.environ.get("SMARTPV_LAST_SNAPSHOT_CLEANUP") == "residual"
    finally:
        os.environ.pop("SMARTPV_LAST_SNAPSHOT_CLEANUP", None)

"""PG04-B2.3+B2.4 design module 1: KB document identity, ACL preservation & citation safety."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from support_agent.config import Settings
from support_agent.models import (
    Base,
    Conversation,
    DocumentAccessGrant,
    DocumentChunk,
    Message,
    ReviewedCase,
    ServiceCase,
    SourceDocument,
    UserAccount,
)
from support_agent.services.cache import MemoryStore, RetrievalCache
from support_agent.services.kb_rebuild import (
    KBRebuildConflictError,
    StagedChunk,
    StagedDocument,
    apply_staged_kb_rebuild,
    fetch_doc_grant_user_ids,
)
from support_agent.services.knowledge_access import (
    readable_citation_ids,
    require_readable_history,
)
from support_agent.services.rag import RAGService


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _staged_doc(
    filename: str,
    checksum: str,
    chunks: list[tuple[int | None, str, dict, list[float]]],
) -> StagedDocument:
    return StagedDocument(
        filename=filename,
        checksum=checksum,
        sections_count=len(chunks),
        chunks=tuple(
            StagedChunk(
                position=idx,
                page=page,
                content=content,
                metadata=meta,
                embedding=tuple(vec),
            )
            for idx, (page, content, meta, vec) in enumerate(chunks)
        ),
    )


async def _seed_two_same_name_docs(factory: async_sessionmaker[AsyncSession]) -> dict[str, str]:
    cs_a = _sha(b"doc-A-content")
    cs_b = _sha(b"doc-B-content")
    async with factory() as db:
        db.add_all(
            [
                UserAccount(id="u-A", username="user_a", password_hash="synth", role="user"),
                UserAccount(id="u-B", username="user_b", password_hash="synth", role="user"),
                UserAccount(id="u-admin", username="admin_x", password_hash="synth", role="admin"),
                SourceDocument(
                    id="doc-A",
                    filename="manual.md",
                    content_type="text/markdown",
                    checksum=cs_a,
                ),
                SourceDocument(
                    id="doc-B",
                    filename="manual.md",
                    content_type="text/markdown",
                    checksum=cs_b,
                ),
            ]
        )
        db.add(Conversation(id="conv-A", user_id="u-A"))
        await db.flush()
        db.add_all(
            [
                DocumentAccessGrant(document_id="doc-A", user_id="u-A"),
                DocumentAccessGrant(document_id="doc-B", user_id="u-B"),
                DocumentChunk(
                    id="chk-A",
                    document_id="doc-A",
                    position=0,
                    page=1,
                    content="逆变器直流绝缘排查指南A",
                    chunk_metadata={
                        "corpus_id": "smartpv_v2",
                        "visibility": "private",
                        "enabled": True,
                        "restricted": False,
                    },
                    embedding=[0.8] + [0.0] * 383,
                ),
                DocumentChunk(
                    id="chk-B",
                    document_id="doc-B",
                    position=0,
                    page=1,
                    content="电站并网验收规范B",
                    chunk_metadata={
                        "corpus_id": "smartpv_v2",
                        "visibility": "private",
                        "enabled": True,
                        "restricted": False,
                    },
                    embedding=[0.0, 0.8] + [0.0] * 382,
                ),
                DocumentChunk(
                    id="chk-A-dis",
                    document_id="doc-A",
                    position=1,
                    page=2,
                    content="停用历史片段A",
                    chunk_metadata={
                        "corpus_id": "smartpv_v2",
                        "visibility": "private",
                        "enabled": False,
                        "restricted": False,
                    },
                    embedding=[0.5] + [0.0] * 383,
                ),
            ]
        )
        db.add(
            Message(
                id="msg-A",
                session_id="conv-A",
                role="assistant",
                content="答复A",
                citations=[{"chunk_id": "chk-A"}],
            )
        )
        db.add(
            ServiceCase(
                id="case-A",
                user_id="u-A",
                symptom="绝缘低",
                citations=[{"chunk_id": "chk-A"}],
            )
        )
        await db.flush()
        db.add(ReviewedCase(id="rev-A", service_case_id="case-A", document_id="doc-A"))
        await db.commit()
    return {"cs_a": cs_a, "cs_b": cs_b}


async def _run_identity_matrix(
    factory: async_sessionmaker[AsyncSession],
    *,
    is_pg: bool,
    pg_db_name: str | None,
) -> None:
    meta = await _seed_two_same_name_docs(factory)
    cs_a, cs_b = meta["cs_a"], meta["cs_b"]
    vec_a_new = [0.9] + [0.0] * 383

    # 1. Rebuild ONLY doc-A (same checksum) -> doc-A keeps ID/grants/chunks/disabled/citations;
    #    doc-B stays untouched; user B NEVER gains doc-A grant.
    rep1 = await apply_staged_kb_rebuild(
        factory,
        [
            _staged_doc(
                "manual.md",
                cs_a,
                [
                    (
                        1,
                        "逆变器直流绝缘排查指南A",
                        {"corpus_id": "smartpv_v2", "restricted": False, "visibility": "public"},
                        vec_a_new,
                    ),
                    (
                        2,
                        "停用历史片段A",
                        {"corpus_id": "smartpv_v2", "restricted": False, "enabled": True},
                        [0.4] + [0.0] * 383,
                    ),
                ],
            )
        ],
        reset=True,
        is_pg=is_pg,
        expected_pg_db=pg_db_name,
        embedding_signature="hash:384",
    )
    assert rep1.documents_updated == 1 and rep1.documents_created == 0

    async with factory() as db:
        assert await fetch_doc_grant_user_ids(db, "doc-A") == {"u-A"}
        assert await fetch_doc_grant_user_ids(db, "doc-B") == {"u-B"}
        assert (await db.get(SourceDocument, "doc-B")) is not None
        assert (await db.get(ReviewedCase, "rev-A")).document_id == "doc-A"
        chk_a = await db.get(DocumentChunk, "chk-A")
        chk_a_dis = await db.get(DocumentChunk, "chk-A-dis")
        assert chk_a is not None and chk_a.chunk_metadata["visibility"] == "private"
        assert chk_a_dis is not None and chk_a_dis.chunk_metadata["enabled"] is False
        assert pytest.approx(float(chk_a.embedding[0]), abs=1e-5) == 0.9

        u_a = await db.get(UserAccount, "u-A")
        u_b = await db.get(UserAccount, "u-B")
        u_admin = await db.get(UserAccount, "u-admin")
        await require_readable_history(db, True, u_a, "conv-A")
        with pytest.raises(HTTPException) as exc403:
            await require_readable_history(db, True, u_b, "conv-A")
        assert exc403.value.status_code == 403
        assert await readable_citation_ids(
            db, True, u_a, [{"chunk_id": "chk-A"}, {"chunk_id": "chk-B"}]
        ) == {"chk-A"}
        assert await readable_citation_ids(
            db, True, u_b, [{"chunk_id": "chk-A"}, {"chunk_id": "chk-B"}]
        ) == {"chk-B"}
        assert await readable_citation_ids(
            db, True, u_admin, [{"chunk_id": "chk-A"}, {"chunk_id": "chk-B"}]
        ) is None

    # 2. Rename doc-A (same checksum) -> keeps doc-A ID, grants, chunks, ReviewedCase.
    for _ in range(2):
        rep_ren = await apply_staged_kb_rebuild(
            factory,
            [
                _staged_doc(
                    "manual_renamed.md",
                    cs_a,
                    [
                        (
                            1,
                            "逆变器直流绝缘排查指南A",
                            {"corpus_id": "smartpv_v2", "restricted": False},
                            vec_a_new,
                        ),
                        (
                            2,
                            "停用历史片段A",
                            {"corpus_id": "smartpv_v2", "restricted": False},
                            [0.4] + [0.0] * 383,
                        ),
                    ],
                )
            ],
            reset=True,
            is_pg=is_pg,
            expected_pg_db=pg_db_name,
            embedding_signature="hash:384",
        )
        assert rep_ren.documents_updated == 1
    async with factory() as db:
        assert (await db.get(SourceDocument, "doc-A")).filename == "manual_renamed.md"
        assert await fetch_doc_grant_user_ids(db, "doc-A") == {"u-A"}
        assert (await db.get(ReviewedCase, "rev-A")).document_id == "doc-A"

    # 3. Same-name different-content (matching doc-B's filename) MUST be rejected!
    with pytest.raises(KBRebuildConflictError) as exc_fn:
        await apply_staged_kb_rebuild(
            factory,
            [
                _staged_doc(
                    "manual.md",
                    _sha(b"doc-C-different-content"),
                    [
                        (
                            1,
                            "完全不同的内容C",
                            {"corpus_id": "smartpv_v2", "restricted": False},
                            vec_a_new,
                        )
                    ],
                )
            ],
            reset=True,
            is_pg=is_pg,
            expected_pg_db=pg_db_name,
            embedding_signature="hash:384",
        )
    assert exc_fn.value.code == "KB_FILENAME_CONTENT_CONFLICT"

    # 4. Restricted scope flip MUST be rejected!
    with pytest.raises(KBRebuildConflictError) as exc_res:
        await apply_staged_kb_rebuild(
            factory,
            [
                _staged_doc(
                    "manual_renamed.md",
                    cs_a,
                    [
                        (
                            1,
                            "逆变器直流绝缘排查指南A",
                            {"corpus_id": "smartpv_v2", "restricted": False},
                            vec_a_new,
                        ),
                        (
                            2,
                            "停用历史片段A",
                            {"corpus_id": "smartpv_v2", "restricted": True},
                            [0.4] + [0.0] * 383,
                        ),
                    ],
                )
            ],
            reset=True,
            is_pg=is_pg,
            expected_pg_db=pg_db_name,
            embedding_signature="hash:384",
        )
    assert exc_res.value.code == "KB_RESTRICTED_SCOPE_CHANGED"

    # 5. Re-chunking losing cited chunk text MUST be rejected (no reassigning chk-A)!
    with pytest.raises(KBRebuildConflictError) as exc_cit:
        await apply_staged_kb_rebuild(
            factory,
            [
                _staged_doc(
                    "manual_renamed.md",
                    cs_a,
                    [
                        (
                            1,
                            "已被改写的不同正文内容",
                            {"corpus_id": "smartpv_v2", "restricted": False},
                            vec_a_new,
                        ),
                    ],
                )
            ],
            reset=True,
            is_pg=is_pg,
            expected_pg_db=pg_db_name,
            embedding_signature="hash:384",
        )
    assert exc_cit.value.code == "KB_CITATION_REMAP_DENIED"
    async with factory() as db:
        assert (await db.get(DocumentChunk, "chk-A")).content == "逆变器直流绝缘排查指南A"

    # 6. Truly new unambiguous doc defaults to private with ZERO inherited grants.
    cs_new = _sha(b"brand-new-doc-D")
    rep_new = await apply_staged_kb_rebuild(
        factory,
        [
            _staged_doc(
                "new_guide.md",
                cs_new,
                [
                    (
                        1,
                        "新建私有资料内容D",
                        {"corpus_id": "smartpv_v2", "restricted": False, "visibility": "public"},
                        [0.0, 0.0, 0.9] + [0.0] * 381,
                    )
                ],
            )
        ],
        reset=True,
        is_pg=is_pg,
        expected_pg_db=pg_db_name,
        embedding_signature="hash:384",
    )
    assert rep_new.documents_created == 1
    async with factory() as db:
        new_doc = await db.scalar(select(SourceDocument).where(SourceDocument.checksum == cs_new))
        assert new_doc is not None
        assert await fetch_doc_grant_user_ids(db, new_doc.id) == set()
        new_chk = await db.scalar(
            select(DocumentChunk).where(DocumentChunk.document_id == new_doc.id)
        )
        assert new_chk.chunk_metadata["visibility"] == "private"

        # Verify RAG search respects ACL for u-A, u-B, and admin.
        settings = Settings(
            _env_file=None,
            database_url="sqlite+aiosqlite:///:memory:",
            embedding_backend="hash",
            embedding_dimension=384,
            auth_enabled=True,
            knowledge_access_enabled=True,
            retrieval_corpus_min_chunks=1,
        )
        probe = SimpleNamespace(
            name="hash",
            signature="hash:384",
            semantic_trust_floor=0.0,
            embed_async=lambda _texts: _async_vec(vec_a_new),
        )
        for uid, expect_doc in (("u-A", True), ("u-B", False)):
            usr = await db.get(UserAccount, uid)
            hits = await RAGService(
                db,
                backend=probe,
                cache=RetrievalCache(MemoryStore()),
                settings=settings,
                reader=usr,
            ).search("直流绝缘", top_k=5, min_score=0.0)
            assert any(h.document.id == "doc-A" for h in hits) is expect_doc
        adm = await db.get(UserAccount, "u-admin")
        adm_hits = await RAGService(
            db,
            backend=probe,
            cache=RetrievalCache(MemoryStore()),
            settings=settings,
            reader=adm,
        ).search("新建私有", top_k=5, min_score=0.0)
        assert any(h.document.id == new_doc.id for h in adm_hits)

    # 7. Revoking u-A grant is NEVER resurrected by subsequent rebuild.
    async with factory() as db:
        grant = await db.get(DocumentAccessGrant, ("doc-A", "u-A"))
        await db.delete(grant)
        await db.commit()
    await apply_staged_kb_rebuild(
        factory,
        [
            _staged_doc(
                "manual_renamed.md",
                cs_a,
                [
                    (
                        1,
                        "逆变器直流绝缘排查指南A",
                        {"corpus_id": "smartpv_v2", "restricted": False},
                        vec_a_new,
                    ),
                    (
                        2,
                        "停用历史片段A",
                        {"corpus_id": "smartpv_v2", "restricted": False},
                        [0.4] + [0.0] * 383,
                    ),
                ],
            )
        ],
        reset=True,
        is_pg=is_pg,
        expected_pg_db=pg_db_name,
        embedding_signature="hash:384",
    )
    async with factory() as db:
        assert await fetch_doc_grant_user_ids(db, "doc-A") == set()
        assert await fetch_doc_grant_user_ids(db, "doc-B") == {"u-B"}

    # 8. Duplicate non-reset ingest skips existing checksum cleanly.
    rep_skip = await apply_staged_kb_rebuild(
        factory,
        [
            _staged_doc(
                "manual.md",
                cs_b,
                [(1, "电站并网验收规范B", {"corpus_id": "smartpv_v2"}, [0.0, 0.8] + [0.0] * 382)],
            )
        ],
        reset=False,
        is_pg=is_pg,
        expected_pg_db=pg_db_name,
        embedding_signature="hash:384",
    )
    assert rep_skip.documents_skipped == 1 and rep_skip.documents_created == 0


async def _async_vec(vec: list[float]) -> list[list[float]]:
    return [vec]


@pytest.mark.asyncio
async def test_kb_identity_matrix_sqlite_fk() -> None:
    """No-Docker verification using real SQLAlchemy models & SQLite PRAGMA foreign_keys=ON."""
    eng = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with eng.begin() as conn:
        await conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(eng, expire_on_commit=False)
    try:
        await _run_identity_matrix(factory, is_pg=False, pg_db_name=None)
    finally:
        await eng.dispose()


@pytest.mark.asyncio
async def test_kb_identity_matrix_real_pg16(pg_test_db_url) -> None:
    """Full PostgreSQL 16 integration verification with row locks & target DB verification."""
    eng = create_async_engine(pg_test_db_url.render_url())
    factory = async_sessionmaker(eng, expire_on_commit=False)
    try:
        # Wrong confirmation DB name rejected inside transaction before any writes.
        with pytest.raises(KBRebuildConflictError) as exc_db:
            await apply_staged_kb_rebuild(
                factory,
                [
                    _staged_doc(
                        "x.md",
                        _sha(b"x"),
                        [(1, "x", {"corpus_id": "smartpv_v2"}, [0.1] * 384)],
                    )
                ],
                reset=True,
                is_pg=True,
                expected_pg_db="wrong_db_name",
                embedding_signature="hash:384",
            )
        assert exc_db.value.code == "KB_TARGET_DB_MISMATCH"
        await _run_identity_matrix(factory, is_pg=True, pg_db_name=pg_test_db_url.db_name)
    finally:
        await eng.dispose()


@pytest.mark.asyncio
async def test_kb_rebuild_cross_scope_and_invalid_input_reject(tmp_path: Path) -> None:
    """Reject cross-corpus overwrite and keep non-corpus uploaded documents untouched."""
    eng = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with eng.begin() as conn:
        await conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(eng, expire_on_commit=False)
    try:
        cs_upload = _sha(b"user-upload-content")
        async with factory() as db:
            db.add(UserAccount(id="u1", username="u1", password_hash="synth", role="user"))
            db.add(
                SourceDocument(
                    id="up-1",
                    filename="upload.md",
                    content_type="text/markdown",
                    checksum=cs_upload,
                )
            )
            await db.flush()
            db.add(DocumentAccessGrant(document_id="up-1", user_id="u1"))
            db.add(
                DocumentChunk(
                    id="up-chk",
                    document_id="up-1",
                    position=0,
                    page=1,
                    content="用户上传资料",
                    chunk_metadata={"corpus_id": "user_uploads", "visibility": "private"},
                    embedding=[0.1] * 384,
                )
            )
            await db.commit()

        with pytest.raises(KBRebuildConflictError) as exc_scope:
            await apply_staged_kb_rebuild(
                factory,
                [
                    _staged_doc(
                        "upload.md",
                        cs_upload,
                        [(1, "用户上传资料", {"corpus_id": "smartpv_v2"}, [0.2] * 384)],
                    )
                ],
                reset=True,
                is_pg=False,
                expected_pg_db=None,
                embedding_signature="hash:384",
            )
        assert exc_scope.value.code == "KB_IDENTITY_SCOPE_CONFLICT"
        async with factory() as db:
            assert await fetch_doc_grant_user_ids(db, "up-1") == {"u1"}

        # Duplicate checksum in same staged batch rejected.
        with pytest.raises(KBRebuildConflictError) as exc_dup:
            await apply_staged_kb_rebuild(
                factory,
                [
                    _staged_doc("a.md", _sha(b"same"), [(1, "s", {}, [0.1] * 384)]),
                    _staged_doc("b.md", _sha(b"same"), [(1, "s", {}, [0.1] * 384)]),
                ],
                reset=True,
                is_pg=False,
                expected_pg_db=None,
                embedding_signature="hash:384",
            )
        assert exc_dup.value.code == "KB_INPUT_DUPLICATE_CHECKSUM"

        # Invalid vector (NaN) rejected before DB transaction in prepare stage.
        kb_dir = tmp_path / "kb"
        vol = kb_dir / "HCSA-SmartPV-V2.0-知识库分卷"
        vol.mkdir(parents=True)
        (vol / "M1-合成.md").write_text("# M1\n\n## 节\n\n内容。\n", encoding="utf-8")
        (kb_dir / "HCSA-SmartPV-V2.0-index.json").write_text(
            json.dumps({"modules": [{"id": "M1", "title": "合成"}], "appendices": []}),
            encoding="utf-8",
        )
        from support_agent.services.kb_rebuild import prepare_staged_smartpv_documents

        bad_backend = SimpleNamespace(
            signature="hash:384",
            embed_async=lambda texts: _async_vec([float("nan")] * 384),
        )
        with pytest.raises(KBRebuildConflictError) as exc_nan:
            await prepare_staged_smartpv_documents(
                kb_dir,
                include_restricted=False,
                chunk_size=300,
                overlap=50,
                backend=bad_backend,
                expected_dimension=384,
            )
        assert exc_nan.value.code == "KB_VECTOR_INVALID"
    finally:
        await eng.dispose()

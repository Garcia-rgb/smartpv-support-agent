"""PG04-B2.3+B2.4 R2: atomic KB reset, failure preservation, permissions & experiment safety."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy import pool
from sqlalchemy.ext.asyncio import create_async_engine

from support_agent.config import Settings, get_settings
from support_agent.db import DatabaseStartupError, create_schema, dispose_engine
from support_agent.models import (
    Conversation,
    DocumentAccessGrant,
    DocumentChunk,
    Message,
    SourceDocument,
    UserAccount,
)

ROOT = Path(__file__).resolve().parents[1]


def _load_script(name: str, alias: str):
    path = ROOT / "scripts" / name
    spec = importlib.util.spec_from_file_location(alias, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _base_env(extra: dict[str, str] | None = None) -> dict[str, str]:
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
            str(ROOT / "src"),
            str(ROOT / ".localdeps"),
            str(ROOT / ".localdeps" / "win32"),
            str(ROOT / ".localdeps" / "win32" / "lib"),
            str(ROOT / ".testdeps"),
        ]
    )
    if extra:
        env.update(extra)
    return env


def test_create_schema_requires_explicit_legacy_sqlite_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_file = tmp_path / "unauth_create.db"
    monkeypatch.delenv("SUPPORT_AGENT_ALLOW_LEGACY_SQLITE", raising=False)
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_file.as_posix()}")
    get_settings.cache_clear()
    try:
        with pytest.raises(DatabaseStartupError) as exc:
            asyncio.run(create_schema())
        assert exc.value.code == "SQLITE_NOT_ALLOWED"
        assert not db_file.exists()

        monkeypatch.setenv("SUPPORT_AGENT_ALLOW_LEGACY_SQLITE", "1")
        get_settings.cache_clear()
        asyncio.run(create_schema())
        assert db_file.is_file()
    finally:
        asyncio.run(dispose_engine())
        get_settings.cache_clear()


async def test_chunking_worker_refuses_business_pg_and_preserves_rows(
    pg_test_db_url,
    db_session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = UserAccount(username="r1_keep_user", password_hash="unused", role="user")
    db_session.add(user)
    await db_session.flush()
    conv = Conversation(user_id=user.id)
    db_session.add(conv)
    await db_session.flush()
    db_session.add(Message(session_id=conv.id, role="user", content="保留的业务消息", citations=[]))
    await db_session.commit()

    mod = _load_script("chunking_experiment.py", "chunking_experiment_r2")
    source_dir = tmp_path / "src_kb"
    source_dir.mkdir()
    dataset = tmp_path / "eval.jsonl"
    dataset.write_text('{"question":"绝缘","expect_keyword":"绝缘"}\n', encoding="utf-8")

    monkeypatch.setenv("DATABASE_URL", pg_test_db_url.render_url())
    monkeypatch.setenv("EMBEDDING_BACKEND", "hash")
    monkeypatch.delenv("SUPPORT_AGENT_EXPERIMENT_TOKEN", raising=False)
    get_settings.cache_clear()

    with pytest.raises(RuntimeError, match="EXPERIMENT_TARGET_UNTRUSTED"):
        await mod._worker(source_dir, dataset, 300, 50, tmp_path / "out.json")

    fake_claim = tmp_path / "claim.json"
    fake_claim.write_text(
        json.dumps(
            {
                "owner_tag": mod.EXPERIMENT_OWNER_TAG,
                "database_name": pg_test_db_url.db_name,
                "ownership_token": "tok-123",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("SUPPORT_AGENT_EXPERIMENT_TOKEN", "tok-123")
    with pytest.raises(RuntimeError, match="EXPERIMENT_TARGET_UNTRUSTED"):
        await mod._worker(
            source_dir, dataset, 300, 50, tmp_path / "out.json", ownership_file=fake_claim
        )

    eng = create_async_engine(pg_test_db_url.render_url(), poolclass=pool.NullPool)
    try:
        async with eng.connect() as conn:
            u_cnt = await conn.scalar(sa.select(sa.func.count()).select_from(UserAccount))
            m_cnt = await conn.scalar(sa.select(sa.func.count()).select_from(Message))
            assert u_cnt == 1 and m_cnt == 1
    finally:
        await eng.dispose()


def test_chunking_run_config_uses_isolated_disposable_pg(tmp_path: Path) -> None:
    mod = _load_script("chunking_experiment.py", "chunking_experiment_r2_run")
    kb_dir = tmp_path / "kb"
    vol_dir = kb_dir / "HCSA-SmartPV-V2.0-知识库分卷"
    vol_dir.mkdir(parents=True)
    (vol_dir / "M1-合成.md").write_text(
        "# M1 合成\n\n## 绝缘检测\n\n直流侧绝缘阻抗低故障排查步骤。\n", encoding="utf-8"
    )
    (kb_dir / "HCSA-SmartPV-V2.0-index.json").write_text(
        json.dumps(
            {"modules": [{"id": "M1", "title": "合成", "pages": "p1-5"}], "appendices": []},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    dataset = tmp_path / "eval.jsonl"
    dataset.write_text(
        json.dumps(
            {"question": "直流侧绝缘故障怎么查", "expect_keyword": "绝缘"}, ensure_ascii=False
        )
        + "\n",
        encoding="utf-8",
    )
    out_path = mod.run_config(
        kb_dir,
        dataset,
        300,
        50,
        extras=(),
        workdir=tmp_path / "exp_out",
        embedding_backend="hash",
        embedding_dimension=384,
    )
    assert out_path.is_file()
    payload = json.loads(out_path.read_text(encoding="utf-8"))
    assert payload["samples"] == 1 and payload["chunks"] >= 1


async def test_ingest_smartpv_reset_atomic_preserves_data_and_grants_on_failures(
    pg_test_db_url,
    db_session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 blocking 4: bad source, embed error preserve originals; atomic reset keeps grants."""
    auth_user = UserAccount(username="kb_auth", password_hash="unused", role="user")
    unauth_user = UserAccount(username="kb_unauth", password_hash="unused", role="user")
    db_session.add_all([auth_user, unauth_user])
    await db_session.flush()
    conv = Conversation(user_id=auth_user.id)
    db_session.add(conv)
    await db_session.flush()
    db_session.add(Message(session_id=conv.id, role="user", content="历史会话", citations=[]))
    old_doc = SourceDocument(
        filename="M1-新.md", content_type="text/markdown", checksum="1" * 64
    )
    db_session.add(old_doc)
    await db_session.flush()
    vec = [0.0] * 384
    vec[0] = 1.0
    db_session.add(
        DocumentChunk(
            document_id=old_doc.id,
            position=0,
            content="原始受保护语料",
            chunk_metadata={"visibility": "private", "enabled": True},
            embedding=vec,
        )
    )
    db_session.add(DocumentAccessGrant(document_id=old_doc.id, user_id=auth_user.id))
    await db_session.commit()

    mod = _load_script("ingest_smartpv.py", "ingest_smartpv_r2")
    monkeypatch.setenv("DATABASE_URL", pg_test_db_url.render_url())
    monkeypatch.setenv("EMBEDDING_BACKEND", "hash")
    monkeypatch.setenv("EMBEDDING_DIMENSION", "384")
    get_settings.cache_clear()
    settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url.render_url(),
        embedding_backend="hash",
        embedding_dimension=384,
    )

    async def _snapshot_state() -> tuple[int, int, list[str], int, int]:
        eng = create_async_engine(pg_test_db_url.render_url(), poolclass=pool.NullPool)
        try:
            async with eng.connect() as conn:
                u_cnt = int(await conn.scalar(sa.select(sa.func.count()).select_from(UserAccount)))
                m_cnt = int(await conn.scalar(sa.select(sa.func.count()).select_from(Message)))
                docs = list(
                    (await conn.execute(sa.select(SourceDocument.checksum))).scalars().all()
                )
                c_cnt = int(
                    await conn.scalar(sa.select(sa.func.count()).select_from(DocumentChunk))
                )
                g_cnt = int(
                    await conn.scalar(sa.select(sa.func.count()).select_from(DocumentAccessGrant))
                )
                return u_cnt, m_cnt, docs, c_cnt, g_cnt
        finally:
            await eng.dispose()

    # 1. Missing source directory WITH exact confirmation -> ZERO deletes!
    with pytest.raises(ValueError, match="知识库目录不存在"):
        await mod.ingest_corpus_atomic(
            tmp_path / "does_not_exist",
            reset=True,
            confirm_reset_kb_db=pg_test_db_url.db_name,
            settings=settings,
        )
    assert await _snapshot_state() == (2, 1, ["1" * 64], 1, 1)

    # Prepare valid KB with a restricted appendix (excluded by default).
    kb_dir = tmp_path / "kb"
    vol_dir = kb_dir / "HCSA-SmartPV-V2.0-知识库分卷"
    vol_dir.mkdir(parents=True)
    (vol_dir / "M1-新.md").write_text("# M1 新手册\n\n## 并网\n\n新语料内容。\n", encoding="utf-8")
    (vol_dir / "附录A-速查.md").write_text(
        "# 附录 A\n\n## A4 账号、密码与默认值\n\n受限内容。\n", encoding="utf-8"
    )
    (kb_dir / "HCSA-SmartPV-V2.0-index.json").write_text(
        json.dumps(
            {
                "modules": [{"id": "M1", "title": "新手册", "pages": "p1-2"}],
                "appendices": [{"id": "A", "title": "速查"}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # 2. Embedding failure BEFORE transaction -> ZERO deletes!
    class _BoomBackend:
        name = "hash"
        signature = "hash:384"

        async def embed_async(self, _texts: list[str]):
            raise RuntimeError("EMBED_BOOM")

    with pytest.raises(RuntimeError, match="EMBED_BOOM"):
        await mod.ingest_corpus_atomic(
            kb_dir,
            reset=True,
            confirm_reset_kb_db=pg_test_db_url.db_name,
            backend=_BoomBackend(),
            settings=settings,
        )
    assert await _snapshot_state() == (2, 1, ["1" * 64], 1, 1)

    # 3. Missing confirmation via CLI -> refused
    env = _base_env(
        {
            "DATABASE_URL": pg_test_db_url.render_url(),
            "EMBEDDING_BACKEND": "hash",
            "EMBEDDING_DIMENSION": "384",
        }
    )
    no_confirm = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "ingest_smartpv.py"),
            "--source",
            str(kb_dir),
            "--reset",
        ],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        text=True,
        timeout=30,
        check=False,
    )
    assert no_confirm.returncode != 0
    assert await _snapshot_state() == (2, 1, ["1" * 64], 1, 1)

    # 4. Same-name different-content MUST be rejected (no filename-based grant inheritance!).
    from support_agent.services.kb_rebuild import KBRebuildConflictError

    with pytest.raises(KBRebuildConflictError) as exc_conflict:
        await mod.ingest_corpus_atomic(
            kb_dir,
            reset=True,
            confirm_reset_kb_db=pg_test_db_url.db_name,
            settings=settings,
        )
    assert exc_conflict.value.code == "KB_FILENAME_CONTENT_CONFLICT"
    assert await _snapshot_state() == (2, 1, ["1" * 64], 1, 1)

    # 5. Update the seeded doc to match M1-新.md checksum (same content identity), then test
    #    mid-transaction DB failure rollback & safe in-place --reset preserving doc ID and grant!
    import hashlib

    m1_bytes = (vol_dir / "M1-新.md").read_bytes()
    m1_sha = hashlib.sha256(m1_bytes).hexdigest()
    eng_upd = create_async_engine(pg_test_db_url.render_url(), poolclass=pool.NullPool)
    try:
        async with eng_upd.begin() as conn:
            await conn.execute(
                sa.update(SourceDocument.__table__)
                .where(SourceDocument.checksum == "1" * 64)
                .values(checksum=m1_sha)
            )
            await conn.execute(
                sa.update(DocumentChunk.__table__)
                .where(DocumentChunk.content == "原始受保护语料")
                .values(
                    page=1,
                    content="## 并网\n新语料内容。",
                    metadata={
                        "corpus_id": "smartpv_v2",
                        "section_title": "并网",
                        "restricted": False,
                        "visibility": "private",
                        "enabled": True,
                    },
                )
            )
    finally:
        await eng_upd.dispose()

    snap_before_tx_fail = await _snapshot_state()
    from support_agent.services import kb_rebuild as kb_mod

    orig_chunk_cls = kb_mod.DocumentChunk

    def _boom_chunk(**_kwargs):
        raise RuntimeError("MID_TX_INSERT_BOOM")

    monkeypatch.setattr(kb_mod, "DocumentChunk", _boom_chunk)
    with pytest.raises(RuntimeError, match="MID_TX_INSERT_BOOM"):
        await mod.ingest_corpus_atomic(
            kb_dir,
            reset=True,
            confirm_reset_kb_db=pg_test_db_url.db_name,
            settings=settings,
        )
    monkeypatch.setattr(kb_mod, "DocumentChunk", orig_chunk_cls)
    assert await _snapshot_state() == snap_before_tx_fail

    # 6. Safe in-place --reset succeeds, excludes restricted, preserves doc ID & grant!
    ok_res = await mod.ingest_corpus_atomic(
        kb_dir,
        reset=True,
        confirm_reset_kb_db=pg_test_db_url.db_name,
        settings=settings,
    )
    assert ok_res["documents_updated"] == 1
    assert ok_res["documents_created"] == 0
    u_cnt, m_cnt, docs, c_cnt, g_cnt = await _snapshot_state()
    assert u_cnt == 2 and m_cnt == 1 and docs == [m1_sha] and c_cnt >= 1 and g_cnt == 1

    # Verify post-reset RAG permission boundary: auth sees M1-新.md, unauth sees 0, A4 excluded!
    from support_agent.services.cache import MemoryStore, RetrievalCache
    from support_agent.services.rag import RAGService
    from support_agent.services.semantic import get_embedding_backend

    rag_settings = Settings(
        _env_file=None,
        database_url=pg_test_db_url.render_url(),
        embedding_backend="hash",
        embedding_dimension=384,
        auth_enabled=True,
        knowledge_access_enabled=True,
        retrieval_corpus_min_chunks=1,
    )
    emb = get_embedding_backend(rag_settings)
    eng_perm = create_async_engine(pg_test_db_url.render_url(), poolclass=pool.NullPool)
    try:
        from sqlalchemy.ext.asyncio import AsyncSession

        async with AsyncSession(eng_perm, expire_on_commit=False) as perm_sess:
            auth_hits = await RAGService(
                perm_sess,
                backend=emb,
                cache=RetrievalCache(MemoryStore()),
                settings=rag_settings,
                reader=auth_user,
            ).search("新语料", top_k=5, min_score=0.0)
            unauth_hits = await RAGService(
                perm_sess,
                backend=emb,
                cache=RetrievalCache(MemoryStore()),
                settings=rag_settings,
                reader=unauth_user,
            ).search("新语料", top_k=5, min_score=0.0)
            restricted_hits = await RAGService(
                perm_sess,
                backend=emb,
                cache=RetrievalCache(MemoryStore()),
                settings=rag_settings,
                reader=auth_user,
            ).search("账号、密码", top_k=5, min_score=0.0)
            assert any(h.document.filename == "M1-新.md" for h in auth_hits)
            assert unauth_hits == []
            assert not any("附录A" in h.document.filename for h in restricted_hits)
    finally:
        await eng_perm.dispose()

    # 7. Repeat non-reset ingest skips unchanged document cleanly
    repeat_res = await mod.ingest_corpus_atomic(kb_dir, reset=False, settings=settings)
    assert repeat_res["documents_created"] == 0
    assert repeat_res["documents_skipped"] == 1

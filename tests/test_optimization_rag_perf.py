"""Regression tests for RAG performance optimization and real business-route cache invalidation."""

import logging

from support_agent.admin_routes import require_admin
from support_agent.config import Settings, get_settings
from support_agent.main import app
from support_agent.models import DocumentAccessGrant, UserAccount
from support_agent.services.cache import get_retrieval_cache, reset_store
from support_agent.services.rag import RAGService


async def test_rag_optimization_preserves_ranking_and_permission_isolation(db_session, caplog):
    reset_store()
    user_a = UserAccount(id="opt-user-a", username="opt_a", password_hash="x", role="user")
    user_b = UserAccount(id="opt-user-b", username="opt_b", password_hash="x", role="user")
    admin = UserAccount(id="opt-admin", username="opt_admin", password_hash="x", role="admin")
    db_session.add_all([user_a, user_b, admin])
    await db_session.commit()

    settings = Settings(
        _env_file=None,
        auth_enabled=False,
        embedding_backend="hash",
        knowledge_access_enabled=True,
        chunk_size=200,
        chunk_overlap=20,
    )
    shared_cache = get_retrieval_cache(settings)
    rag_admin = RAGService(db_session, settings=settings, cache=shared_cache, reader=admin)
    pub_doc, _, _ = await rag_admin.ingest(
        "opt_public_iec104.md",
        "text/markdown",
        "# IEC 104 规约\nGAMMA-104 默认端口 2404，用于站控层遥信遥测遥控遥调传输。\n".encode(),
        visibility="public",
    )
    priv_doc, _, _ = await rag_admin.ingest(
        "opt_private_station.md",
        "text/markdown",
        (
            "# 内部站点秘钥调试\n"
            "内部电站 ALPHA-99 设备仅授权用户可见，主站遥调参数为 C_SE_NC。\n"
        ).encode(),
        visibility="private",
    )
    db_session.add(DocumentAccessGrant(document_id=priv_doc.id, user_id=user_a.id))
    await db_session.commit()
    await shared_cache.invalidate()

    rag_a = RAGService(db_session, settings=settings, cache=shared_cache, reader=user_a)
    rag_b = RAGService(db_session, settings=settings, cache=shared_cache, reader=user_b)

    with caplog.at_level(logging.INFO, logger="support_agent"):
        hits_a = await rag_a.search("ALPHA-99 C_SE_NC 参数")
        hits_b = await rag_b.search("ALPHA-99 C_SE_NC 参数")
        hits_a_warm = await rag_a.search("ALPHA-99 C_SE_NC 参数")

    assert [h.document.id for h in hits_a] == [priv_doc.id]
    assert [h.document.id for h in hits_a_warm] == [priv_doc.id]
    assert priv_doc.id not in [h.document.id for h in hits_b]
    assert "rag_search_profile" in caplog.text
    assert "ALPHA-99" not in caplog.text
    assert pub_doc.id != priv_doc.id

    # New document with a distinct filename is immediately searchable after ingest.
    new_doc, _, dup = await rag_admin.ingest(
        "opt_public_iec104_v2.md",
        "text/markdown",
        "# IEC 104 V2 更新\nBETA-777 新版规约新增品质位失效校验策略。\n".encode(),
        visibility="public",
    )
    assert dup is False
    hits_pub = await rag_b.search("BETA-777 品质位失效")
    assert hits_pub and hits_pub[0].document.id == new_doc.id


async def test_real_admin_revocation_and_disable_invalidate_warm_cache(client, db_session):
    """Revoke permission and disable document via real admin endpoints without manual invalidate."""
    reset_store()
    user_a = UserAccount(id="real-ua", username="real_ua", password_hash="x", role="user")
    user_b = UserAccount(id="real-ub", username="real_ub", password_hash="x", role="user")
    admin = UserAccount(id="real-admin", username="real_admin", password_hash="x", role="admin")
    db_session.add_all([user_a, user_b, admin])
    await db_session.commit()

    settings = Settings(
        _env_file=None,
        auth_enabled=False,
        embedding_backend="hash",
        knowledge_access_enabled=True,
        chunk_size=200,
        chunk_overlap=20,
    )
    shared_cache = get_retrieval_cache(settings)
    rag_admin = RAGService(db_session, settings=settings, cache=shared_cache, reader=admin)
    priv_doc, _, _ = await rag_admin.ingest(
        "real_private.md",
        "text/markdown",
        "# 授权站点说明\n站点 ZETA-88 仅授权账号可见，遥调端口 2404。\n".encode(),
        visibility="private",
    )
    pub_doc, _, _ = await rag_admin.ingest(
        "real_public.md",
        "text/markdown",
        "# 公开说明\n公开规约 OMEGA-55 用于测试停用后立即可见性消失。\n".encode(),
        visibility="public",
    )

    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[require_admin] = lambda: admin

    # Grant via real endpoint, then warm cache for user_a and user_b.
    grant_res = await client.put(
        f"/admin/documents/{priv_doc.id}/access", json={"usernames": ["real_ua"]}
    )
    assert grant_res.status_code == 200

    rag_a = RAGService(db_session, settings=settings, cache=shared_cache, reader=user_a)
    rag_b = RAGService(db_session, settings=settings, cache=shared_cache, reader=user_b)

    assert [h.document.id for h in await rag_a.search("ZETA-88 遥调端口")] == [priv_doc.id]
    assert [h.document.id for h in await rag_a.search("ZETA-88 遥调端口")] == [priv_doc.id]
    assert [h.document.id for h in await rag_b.search("OMEGA-55 公开规约")] == [pub_doc.id]
    assert [h.document.id for h in await rag_b.search("OMEGA-55 公开规约")] == [pub_doc.id]

    # Revoke access through real admin route WITHOUT calling cache.invalidate() in test code.
    revoke_res = await client.put(
        f"/admin/documents/{priv_doc.id}/access", json={"usernames": []}
    )
    assert revoke_res.status_code == 200
    assert priv_doc.id not in [h.document.id for h in await rag_a.search("ZETA-88 遥调端口")]

    # Disable document through real PATCH route WITHOUT calling cache.invalidate() in test code.
    disable_res = await client.patch(
        f"/admin/documents/{pub_doc.id}", json={"enabled": False}
    )
    assert disable_res.status_code == 200
    assert pub_doc.id not in [h.document.id for h in await rag_b.search("OMEGA-55 公开规约")]


def test_synthetic_rag_scorer_uses_topic_id_not_filename():
    import importlib.util
    from pathlib import Path

    bench_path = Path(__file__).resolve().parents[1] / "scripts" / "bench_rag_synthetic.py"
    spec = importlib.util.spec_from_file_location("bench_rag_synthetic", bench_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)

    doc_topics = {
        "doc-renamed-storage": "storage_meter_dtsu666",  # e.g., filename = unrelated_abc.md
        "doc-wrong-with-dtsu-name": "iec104_telemetry_quality",  # e.g., filename = DTSU666_exact.md
    }
    acceptable = {"storage_meter_dtsu666"}

    # Positive: right topic ID scores True even when filename carries no keyword at all.
    assert mod.score_retrieval_hits(["doc-renamed-storage"], doc_topics, acceptable) == (True, True)
    # Negative: wrong topic ID scores False even if filename pretends to match query keyword.
    assert mod.score_retrieval_hits(["doc-wrong-with-dtsu-name"], doc_topics, acceptable) == (
        False,
        False,
    )
    # Mixed: right topic in position 2 -> recall_at_3=True, top_1=False.
    assert mod.score_retrieval_hits(
        ["doc-wrong-with-dtsu-name", "doc-renamed-storage"], doc_topics, acceptable
    ) == (True, False)

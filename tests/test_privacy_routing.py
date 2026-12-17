"""分库检索与远程调用的边界回归。"""

from unittest.mock import AsyncMock

import pytest

from support_agent.config import Settings
from support_agent.services.agent import SupportAgent
from support_agent.services.privacy import safe_web_query
from support_agent.services.rag import RAGService


def routed_settings(**overrides):
    base = {
        "privacy_routing_enabled": True,
        "allow_remote_llm": True,
        "llm_base_url": "https://example.invalid/v1",
        "llm_api_key": "test-only",
        "llm_model": "test-model",
        "local_llm_base_url": "http://127.0.0.1:11434/v1",
        "local_llm_model": "local-test",
    }
    return Settings(**(base | overrides))


async def test_public_question_uses_only_public_chunks_and_no_private_history(db_session):
    rag = RAGService(db_session)
    await rag.ingest(
        "public-manual.md", "text/markdown",
        "SUN2000 绝缘阻抗低告警如何排查？先检查组件和接线。".encode(),
        visibility="public",
    )
    await rag.ingest(
        "private-record.md", "text/markdown",
        "内部客户秘密：现场绝缘阻抗低，联系人张三。".encode(),
    )
    agent = SupportAgent(db_session, routed_settings())
    agent.llm.answer = AsyncMock(return_value="公开资料回答")
    agent.local_llm.answer = AsyncMock(return_value="本地回答")

    first = await agent.respond("客户甲电站内部记录请帮我看", None, "u1")
    second = await agent.respond("SUN2000 绝缘阻抗低告警如何排查？", first.session_id, "u1")

    assert first.privacy_scope == "private"
    assert second.privacy_scope == "public"
    assert second.answer == "公开资料回答"
    sent_question, sent_contexts = agent.llm.answer.await_args.args
    assert sent_question == "SUN2000 绝缘阻抗低告警如何排查？"
    assert all("内部客户秘密" not in chunk for chunk in sent_contexts)
    assert all("客户甲" not in chunk for chunk in sent_contexts)


async def test_private_question_sends_current_question_and_matched_chunks(db_session):
    rag = RAGService(db_session)
    await rag.ingest(
        "private-record.md", "text/markdown",
        "客户甲电站内部记录：SUN2000 绝缘阻抗低告警，检查直流接线。".encode(),
    )
    agent = SupportAgent(db_session, routed_settings())
    agent.llm.answer = AsyncMock(return_value="远程整理回答")
    agent.local_llm.answer = AsyncMock(return_value="本地资料回答")

    result = await agent.respond("客户甲电站的SUN2000绝缘阻抗低怎么查？", None, "u1")

    assert result.privacy_scope == "private"
    assert result.answer == "远程整理回答"
    sent_question, sent_contexts = agent.llm.answer.await_args.args
    assert sent_question == "客户甲电站的SUN2000绝缘阻抗低怎么查？"
    assert any("客户甲电站内部记录" in chunk for chunk in sent_contexts)
    agent.local_llm.answer.assert_not_awaited()


async def test_auto_public_routing_never_sends_retrieved_documents_to_remote(db_session):
    rag = RAGService(db_session)
    await rag.ingest(
        "synthetic-private.md", "text/markdown",
        "客户甲电站内部记录：SUN2000 绝缘阻抗低告警，检查直流接线。".encode(),
    )
    agent = SupportAgent(db_session, routed_settings(
        auto_public_chat=True, approved_remote_payloads=(),
        llm_base_url="https://api.deepseek.com",
    ))
    agent.llm.answer = AsyncMock()
    agent.llm.answer_general = AsyncMock()
    agent.local_llm.answer = AsyncMock(return_value="本地资料回答")

    result = await agent.respond("客户甲电站的SUN2000绝缘阻抗低怎么查？", None, "u1")

    assert result.privacy_scope == "private"
    assert result.answer == "本地资料回答"
    assert result.citations[0].filename == "synthetic-private.md"
    _, contexts = agent.local_llm.answer.await_args.args
    assert any("客户甲电站内部记录" in chunk for chunk in contexts)
    agent.llm.answer.assert_not_awaited()
    agent.llm.answer_general.assert_not_awaited()


async def test_public_and_private_retrieval_caches_stay_separate(db_session):
    rag = RAGService(db_session)
    await rag.ingest(
        "public.md", "text/markdown", "SUN2000 绝缘阻抗低公开说明".encode(),
        visibility="public",
    )
    await rag.ingest("private.md", "text/markdown", "SUN2000 绝缘阻抗低内部记录".encode())

    public = await rag.search("SUN2000 绝缘阻抗低", visibility="public")
    private = await rag.search("SUN2000 绝缘阻抗低", visibility="private")
    public_cached = await rag.search("SUN2000 绝缘阻抗低", visibility="public")

    assert {h.document.filename for h in public} == {"public.md"}
    assert {h.document.filename for h in private} == {"private.md"}
    assert {h.document.filename for h in public_cached} == {"public.md"}


def test_web_query_rebuilds_generic_terms_without_identifiers():
    query = safe_web_query("杭州客户张三 SN-2024-000123 的 SUN2000-100KTL-M1 绝缘阻抗低怎么处理？")
    assert query == "SUN2000-100KTL-M1 绝缘阻抗低 绝缘阻抗"
    assert safe_web_query("客户张三住在哪里？") is None


def test_local_endpoint_must_be_loopback():
    assert routed_settings().local_llm_enabled
    assert not routed_settings(local_llm_base_url="https://external.invalid/v1").local_llm_enabled


async def test_private_miss_searches_only_sanitized_public_terms(db_session, monkeypatch):
    search = AsyncMock(return_value=[{
        "title": "公开手册", "url": "https://example.org/manual", "description": "绝缘阻抗说明",
    }])
    monkeypatch.setattr("support_agent.services.agent.search_public_web", search)
    agent = SupportAgent(db_session, routed_settings(public_search_api_key="test-only"))
    agent.llm.answer = AsyncMock(return_value="请核对设备手册")
    agent.local_llm.answer = AsyncMock(return_value="请核对设备手册")

    result = await agent.respond(
        "客户甲 SN-2024-000123 的 SUN2000-100KTL-M1 绝缘阻抗低怎么办？",
        None, "u1",
    )

    assert result.privacy_scope == "private"
    assert "公开检索来源" in result.answer
    assert search.await_args.args[0] == "SUN2000-100KTL-M1 绝缘阻抗低 绝缘阻抗"
    assert agent.llm.answer.await_count == 1
    agent.local_llm.answer.assert_not_awaited()


async def test_deepseek_knowledge_disables_thinking_unless_reasoner_or_approved(monkeypatch):
    from support_agent.services.llm import OpenAICompatibleClient

    sent_payloads = []

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": "测试回答"}}], "usage": {}}

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, *, json, headers):
            sent_payloads.append(json)
            return FakeResponse()

    monkeypatch.setattr("support_agent.services.llm.httpx.AsyncClient", lambda **kw: FakeClient())

    flash_client = OpenAICompatibleClient(routed_settings(llm_model="deepseek-v4-flash"))
    await flash_client.answer("Q", ["ctx"])
    assert sent_payloads[-1].get("thinking") == {"type": "disabled"}

    reasoner_client = OpenAICompatibleClient(routed_settings(llm_model="deepseek-reasoner"))
    await reasoner_client.answer("Q", ["ctx"])
    assert "thinking" not in sent_payloads[-1]

    approved_client = OpenAICompatibleClient(
        routed_settings(llm_model="deepseek-v4-flash", approved_remote_payloads=("0" * 64,))
    )
    with pytest.raises(Exception, match="未获准外发"):
        await approved_client.answer("Q", ["ctx"])


def test_shucai_e_retrieval_guards_and_short_query_variants():
    from support_agent.services.retrieval_quality import identity_adjustment, query_variants

    for q in (
        "电压分母为什么是4000或15000？日电量公式不能多除10吗？",
        "为什么B相电流是0、很多点是空的，甚至提示定义缺失？",
        "数采E通过MQTT转发到第三方平台怎么填Topic？",
    ):
        assert "平台 实时数据 设备信息 数据查询 指标关联" not in query_variants(q)

    assert (
        identity_adjustment(
            "数采E通过MQTT转发到第三方平台怎么填Topic？",
            "【用能托管】区域智慧能源综合服务平台 实时数据 设备信息",
        )
        < 0
    )
    q1 = "遥调是哪些？搜不到，还有什么其他遥调的点能搜？"
    q2 = "为什么在设备数据页搜不到64001和AGC投退？"
    q3 = "主站明细有日电量总电量，为什么首页汇总还是0或NaN？"
    assert any("64001" in v for v in query_variants(q1))
    assert any("64001" in v for v in query_variants(q2))
    assert any("日电量" in v or "日发电量" in v for v in query_variants(q3))
    q4 = "用数采E旧备份包还原时，可以直接导入离线改好的tar.gz整包吗？还是必须先连上上位机？"
    assert any("离线改包" in v and "ETH2" in v for v in query_variants(q4))


def test_low_evidence_fallback_never_emits_pv_hints_for_non_pv_weak_hits(db_session):
    from support_agent.models import DocumentChunk, SourceDocument
    from support_agent.services.agent import _low_evidence_fallback
    from support_agent.services.rag import SearchHit

    doc = SourceDocument(filename="周报.md", content_type="text/markdown", checksum="x")
    chunk = DocumentChunk(document_id="d1", position=0, page=1, content="例会纪要")
    hit = SearchHit(chunk=chunk, document=doc, score=0.25)
    ans = _low_evidence_fallback(
        "在实际企业应用中，一个 Agent 如果同时有 200 人使用，需要考虑哪些并发和限流？",
        [hit],
    )
    assert "串口参数" not in ans
    assert "资料不足以确定答案" in ans


async def test_deepseek_thinking_and_history_messages_when_enabled(monkeypatch):
    from support_agent.services.llm import OpenAICompatibleClient

    sent_payloads = []

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": "测试回答"}}], "usage": {}}

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, *, json, headers):
            sent_payloads.append(json)
            return FakeResponse()

    monkeypatch.setattr("support_agent.services.llm.httpx.AsyncClient", lambda **kw: FakeClient())
    client = OpenAICompatibleClient(
        routed_settings(
            llm_model="deepseek-v4-flash",
            llm_enable_thinking=True,
            llm_max_output_tokens=1536,
        )
    )
    await client.answer(
        "台数为什么对不上？",
        ["ctx"],
        history=[
            {"role": "user", "content": "12台阳光逆变器"},
            {"role": "assistant", "content": "请补充每台容量和地址。"},
        ],
    )
    payload = sent_payloads[-1]
    assert "thinking" not in payload
    assert payload["max_tokens"] == 1536
    assert [m["role"] for m in payload["messages"]] == ["system", "user", "assistant", "user"]
    assert payload["messages"][1]["content"] == "12台阳光逆变器"


async def test_remote_agent_loop_enabled_routes_to_agent_loop(db_session, monkeypatch):
    from support_agent.services.agent import SupportAgent
    from support_agent.services.llm import AssistantTurn, OpenAICompatibleClient

    called_messages = []

    async def fake_chat_with_tools(self, messages, tools=None):
        called_messages.append((messages, tools))
        return AssistantTurn(content="1+1+1+6+6 共 15 台，与通信地址 1-12（12 个地址）不一致。")

    monkeypatch.setattr(OpenAICompatibleClient, "chat_with_tools", fake_chat_with_tools)
    agent = SupportAgent(
        db_session,
        Settings(
            _env_file=None,
            privacy_routing_enabled=True,
            remote_agent_loop_enabled=True,
            llm_enable_thinking=True,
            allow_remote_llm=True,
            approved_remote_payloads=None,
            auto_public_chat=False,
            llm_base_url="https://api.deepseek.com",
            llm_api_key="fake-ds",
            llm_model="deepseek-v4-flash",
        ),
    )
    outcome = await agent.run_turn(
        "型号阳光 容量1台20 1台400 1台50 6台1000 6台1100 通信地址1-12",
        [{"role": "user", "content": "12台阳光逆变器"}],
    )
    assert outcome.status == "completed"
    assert outcome.loop is not None
    assert "15 台" in outcome.answer
    assert len(called_messages) == 1
    assert called_messages[0][1]  # tools schema provided

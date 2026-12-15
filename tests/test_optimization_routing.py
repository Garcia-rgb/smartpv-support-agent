"""Regression tests for unified business-skill routing without answer-text inference."""

from unittest.mock import AsyncMock, patch

from support_agent.config import Settings
from support_agent.services.agent import SupportAgent, TurnOutcome
from support_agent.services.business_skills import decide_skill, select_skill
from support_agent.services.input_routing import is_quiz
from support_agent.services.rag import RAGService


async def test_run_turn_and_respond_agree_on_site_troubleshooting_skill(db_session, client):
    rag = RAGService(db_session, settings=Settings(_env_file=None, embedding_backend="hash"))
    await rag.ingest(
        "synth_troubleshoot.md",
        "text/markdown",
        (
            "# 现场排查手册\n"
            "主站收不到遥信、现场挂不上且通信中断时，请先检查 RS485 线序 A/B 极性与南向地址。\n"
        ).encode(),
        visibility="private",
    )
    settings = Settings(
        _env_file=None,
        auth_enabled=False,
        allow_remote_llm=False,
        privacy_routing_enabled=True,
        embedding_backend="hash",
    )
    agent = SupportAgent(db_session, settings)
    question = "主站收不到遥信，现场挂不上且通信中断，已检查RS485线序。"

    outcome = await agent.run_turn(question, [])
    assert outcome.answer_source == "knowledge"
    assert outcome.skill_id == "site_troubleshooting"

    reply = await agent.respond(question, None, "demo-user")
    assert reply.answer_source == "knowledge"
    assert reply.skill_id == "site_troubleshooting"


def test_cross_scenario_skill_priorities_and_quiz_separation():
    assert decide_skill("数采 E 北向点表").skill.identifier == "oam_pack"
    assert decide_skill("制作光伏逆变器北向点表").skill.identifier == "point_table"
    assert (
        decide_skill("逆变器通信中断怎么排查，已经断联离线").skill.identifier
        == "site_troubleshooting"
    )
    assert select_skill("数采 E 北向点表").identifier == "oam_pack"

    quiz_text = "单选题：IEC 104 默认端口是哪个？\nA. 502\nB. 2404\nC. 8080\nD. 443"
    assert is_quiz(quiz_text) is True


async def test_respond_does_not_infer_skill_from_model_answer_text(db_session):
    settings = Settings(_env_file=None, allow_remote_llm=False, privacy_routing_enabled=True)
    agent = SupportAgent(db_session, settings)
    fake_outcome = TurnOutcome(
        status="completed",
        answer="点表制作：北向，示例回复里包含数采E改包字样，但实际路由未选中任何技能。",
        answer_source="knowledge",
        privacy_scope="private",
        skill_id=None,
    )
    with patch.object(agent, "run_turn", new=AsyncMock(return_value=fake_outcome)):
        reply = await agent.respond("普通逆变器功率参数是多少？", None, "demo-user")
    assert reply.skill_id is None


async def test_llm_answer_respects_explicit_none_skill_id():
    import json
    from unittest.mock import patch

    import httpx

    from support_agent.services.llm import OpenAICompatibleClient

    payloads = []
    original_client = httpx.AsyncClient

    def handler(request):
        payloads.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    settings = Settings(
        _env_file=None, local_llm_base_url="http://127.0.0.1:8001/v1", local_llm_model="qwen3"
    )
    with patch(
        "support_agent.services.llm.httpx.AsyncClient",
        side_effect=lambda **options: original_client(
            transport=httpx.MockTransport(handler), **options
        ),
    ):
        client_llm = OpenAICompatibleClient(settings, local=True)
        # Explicit skill_id=None must NOT re-infer site_troubleshooting instructions.
        await client_llm.answer("逆变器通信中断怎么排查", ["资料"], skill_id=None)
        # Omitting skill_id preserves legacy fallback for standalone callers.
        await client_llm.answer("逆变器通信中断怎么排查", ["资料"])

    assert "业务处理规范" not in payloads[0]["messages"][0]["content"]
    assert "业务处理规范" in payloads[1]["messages"][0]["content"]


async def test_point_table_routing_remains_consistent_via_http(client):
    res = await client.post("/chat", json={"message": "帮我制作北向点表"})
    assert res.status_code == 200
    body = res.json()
    assert body["skill_id"] == "point_table"
    assert body["next_action"] == "point_table"

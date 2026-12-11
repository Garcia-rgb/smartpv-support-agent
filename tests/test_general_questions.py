from unittest.mock import AsyncMock

import pytest
from support_agent.config import Settings, get_settings
from support_agent.main import app
from support_agent.models import UserAccount
from support_agent.services.auth import hash_password
from support_agent.services.general_questions import app_answer
from support_agent.services.llm import OpenAICompatibleClient


@pytest.mark.parametrize("question", ["你现在用的是什么模型？", "你在用什么大模型", "模型是什么"])
def test_model_question_reports_configuration(question):
    settings = Settings(
        _env_file=None, local_llm_base_url="http://127.0.0.1:8001/v1",
        local_llm_model="qwen3-8b",
    )
    assert "qwen3-8b" in app_answer(question, settings)
    assert "没有启用" in app_answer(question, Settings(_env_file=None))


async def test_normal_follow_up_uses_local_history_and_keeps_internal_queries_grounded(
    client, monkeypatch,
):
    app.dependency_overrides[get_settings] = lambda: Settings(
        _env_file=None, auth_enabled=False, privacy_routing_enabled=True,
        approved_remote_payloads=(), local_llm_base_url="http://127.0.0.1:8001/v1",
        local_llm_model="qwen3-8b",
    )
    generate = AsyncMock(return_value="测试回答")
    monkeypatch.setattr(OpenAICompatibleClient, "answer_general", generate)

    first = (await client.post("/input", data={"message": "帮我写一封邮件给同学"})).json()["chat"]
    assert first["answer_source"] == "general"
    assert first["privacy_scope"] is None
    follow_up = (await client.post(
        "/input", data={"message": "改短一点", "session_id": first["session_id"]},
    )).json()["chat"]
    assert follow_up["answer_source"] == "general"
    question, history = generate.await_args.args
    assert question == "改短一点"
    assert any(message["content"] == first["answer"] for message in history)

    missing = (await client.post(
        "/input", data={"message": "我司内部津贴制度的审批要求是什么？"},
    )).json()["chat"]
    assert missing["status"] == "failed"
    assert missing["privacy_scope"] == "private"
    assert generate.await_count == 2


async def test_auto_public_routing_keeps_private_sessions_and_images_local(
    client, db_session, monkeypatch,
):
    app.dependency_overrides[get_settings] = lambda: Settings(
        _env_file=None, auth_enabled=True, confirmation_secret="test-secret",
        privacy_routing_enabled=True, approved_remote_payloads=(), auto_public_chat=True,
        llm_base_url="https://api.deepseek.com", llm_api_key="fake-api-key",
        llm_model="deepseek-flash", local_llm_base_url="http://127.0.0.1:8001/v1",
        local_llm_model="qwen3-8b",
    )
    db_session.add(UserAccount(
        username="privacytest", password_hash=hash_password("test-password"), role="user"
    ))
    await db_session.commit()
    login = await client.post(
        "/auth/login", json={"username": "privacytest", "password": "test-password"}
    )
    headers = {"X-CSRF-Token": login.json()["csrf_token"]}
    judge = AsyncMock(side_effect=[True, False])
    monkeypatch.setattr(OpenAICompatibleClient, "classify_public", judge)
    outbound = []

    async def answer(model, question, history=None, *, routed_public=False):
        if routed_public:
            assert not model.local
            assert history is None
            outbound.append(question)
        return "模型回复"

    monkeypatch.setattr(OpenAICompatibleClient, "answer_general", answer)

    async def ask(message, session_id=None, files=None):
        data = {"message": message}
        if session_id:
            data["session_id"] = session_id
        response = await client.post("/input", data=data, headers=headers, files=files)
        assert response.status_code == 200
        return response.json()["chat"]

    first = await ask("法国首都是哪里？")
    assert first["answer_source"] == "general_remote"
    private = await ask("通用：帮我写给客户的现场日志摘要", first["session_id"])
    assert private["answer_source"] == "general"
    assert (await ask("通用：这封邮件改短", first["session_id"]))["answer_source"] == "general"
    assert (await ask("通用：解释圆周率", first["session_id"]))["answer_source"] == "general"
    assert (await ask("通用：帮我看看是否合适"))["answer_source"] == "general"
    monkeypatch.setattr("support_agent.main.recognize_image", lambda _: "France")
    assert (await ask(
        "通用：法国首都是哪里？",
        files={"file": ("fixture.png", b"image", "image/png")},
    ))["answer_source"] == "general"
    assert judge.await_count == 2
    assert outbound == ["法国首都是哪里？"]

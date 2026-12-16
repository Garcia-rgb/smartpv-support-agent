import json
import time
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from support_agent.config import Settings, get_settings
from support_agent.observability import RequestTrace, request_trace
from support_agent.services.agent import SupportAgent
from support_agent.services.agent_loop import build_tool_registry, execute_tool_call
from support_agent.services.llm import LLMError, OpenAICompatibleClient
from support_agent.services.model_limits import CircuitBreaker


def settings(**overrides):
    options = {
        "llm_base_url": "https://guardrail.test/v1", "llm_model": "test-model",
        "llm_api_key": "fake-secret-key", "allow_remote_llm": True,
        "local_llm_base_url": "http://127.0.0.1:8001/v1", "local_llm_model": "qwen3-8b",
        "llm_max_output_tokens": 16,
    }
    return Settings(_env_file=None, **(options | overrides))


def response(code, data=None, headers=None):
    req = httpx.Request("POST", "https://guardrail.test/v1/chat/completions")
    return httpx.Response(code, request=req, json=data, headers=headers)


def test_separated_credential_profiles_do_not_fall_back_to_environment(monkeypatch, tmp_path):
    fake_key = "dummy-pilot-key"
    pilot = tmp_path / "pilot"
    pilot.mkdir(mode=0o700)
    path = pilot / "llm_api_key"
    path.write_text(fake_key, encoding="utf-8")
    path.chmod(0o600)
    monkeypatch.setenv("SMARTPV_SECRETS_DIR", str(tmp_path))
    monkeypatch.setenv("SMARTPV_CREDENTIAL_PROFILE", "pilot")
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("LLM_API_KEY", "another-fake-key")
    try:
        get_settings.cache_clear()
        assert get_settings().llm_api_key.get_secret_value() == fake_key
        assert fake_key not in repr(get_settings())
        monkeypatch.setenv("APP_ENV", "production")
        get_settings.cache_clear()
        with pytest.raises(ValueError, match="production"):
            get_settings()
        monkeypatch.setenv("SMARTPV_CREDENTIAL_PROFILE", "production")
        get_settings.cache_clear()
        assert get_settings().llm_api_key is None
        assert not get_settings().public_chat_enabled
    finally:
        get_settings.cache_clear()


async def test_budget_limits_request_retry_and_redacts_trace(caplog):
    payload = {"model": "test-model", "messages": [{"role": "user", "content": "客户手机号假样本"}]}
    reserve = len(json.dumps({**payload, "max_tokens": 16}, ensure_ascii=False).encode()) + 16
    client = OpenAICompatibleClient(settings(model_turn_token_budget=reserve * 2 - 1))
    token = request_trace.set(RequestTrace("one-test-trace", time.monotonic()))
    try:
        with (
            caplog.at_level("INFO", logger="support_agent"),
            patch("support_agent.services.llm.asyncio.sleep", new_callable=AsyncMock) as sleep,
            patch("support_agent.services.llm.httpx.AsyncClient") as transport,
        ):
            post = transport.return_value.__aenter__.return_value.post
            post.return_value = response(429, headers={"Retry-After": "4"})
            with pytest.raises(LLMError) as error:
                await client._chat(payload)
            assert error.value.category == "budget"
            assert post.await_count == 1
            sleep.assert_awaited_once_with(4)
            await execute_tool_call("private-tool-name", payload, build_tool_registry())
    finally:
        request_trace.reset(token)
    assert "one-test-trace" in caplog.text
    assert "estimated_input_tokens" in caplog.text
    for secret in ("fake-secret-key", "客户手机号假样本", "private-tool-name"):
        assert secret not in caplog.text


async def test_model_circuits_are_independent_and_usage_is_reported(caplog):
    config = settings(model_breaker_failures=1)
    remote, local = OpenAICompatibleClient(config), OpenAICompatibleClient(config, local=True)
    with (
        caplog.at_level("INFO", logger="support_agent"),
        patch("support_agent.services.llm.asyncio.sleep", new_callable=AsyncMock),
        patch("support_agent.services.llm.httpx.AsyncClient") as transport,
    ):
        post = transport.return_value.__aenter__.return_value.post
        post.side_effect = [
            response(503),
            response(200, {
                "choices": [{"message": {"content": "本地回退"}}],
                "usage": {"prompt_tokens": 41, "completion_tokens": 4},
            }),
        ]
        with pytest.raises(LLMError, match="恢复探测"):
            await remote.answer_general("公开测试")
        assert await local.answer_general("公开测试") == "本地回退"
        assert post.await_count == 2
    assert '"prompt_tokens": 41' in caplog.text
    assert '"completion_tokens": 4' in caplog.text


def test_half_open_allows_only_one_probe():
    breaker = CircuitBreaker()
    ticket = breaker.acquire()
    breaker.finish(ticket, "failure", threshold=1, cooldown=5)
    assert breaker.acquire() is None
    breaker.next_probe = time.monotonic() - 1
    probe = breaker.acquire()
    assert probe is not None
    assert breaker.acquire() is None
    breaker.finish(probe, "success", threshold=1, cooldown=5)
    assert breaker.acquire() is not None


async def test_public_failure_recovers_without_sending_history(caplog):
    config = settings(
        llm_base_url="https://api.deepseek.com", auto_public_chat=True,
        privacy_routing_enabled=True, approved_remote_payloads=(),
    )
    history = [{"role": "user", "content": "synthetic-private-history"}]
    payloads = [
        response(200, {"choices": [{"message": {"content": "PUBLIC"}}]}),
        response(401),
        response(200, {"choices": [{"message": {"content": "本地回退"}}]}),
    ]
    token = request_trace.set(RequestTrace("fallback-synthetic", time.monotonic()))
    try:
        with (
            caplog.at_level("INFO", logger="support_agent"),
            patch("support_agent.services.llm.httpx.AsyncClient") as transport,
        ):
            post = transport.return_value.__aenter__.return_value.post
            post.side_effect = payloads
            agent = SupportAgent(None, config)
            outcome = await agent.run_turn("通用：解释圆周率", history, public_candidate=True)
    finally:
        request_trace.reset(token)
    assert outcome.answer == "本地回退"
    assert outcome.answer_source == "general"
    assert post.await_count == 3
    remote = post.await_args_list[1]
    assert remote.args[0].startswith("https://api.deepseek.com/")
    assert "synthetic-private-history" not in str(remote.kwargs["json"])
    assert "synthetic-private-history" not in caplog.text
    for event in ("privacy_decision", "model_attempt", "model_fallback"):
        assert any(
            event in line and "fallback-synthetic" in line for line in caplog.text.splitlines()
        )


async def test_managed_runtime_never_offers_mock_device_state():
    config = settings(knowledge_access_enabled=True)
    agent = SupportAgent(None, config)
    result = await agent.run_turn("查看设备 SN-2024-000123 的运行状态", [])
    assert result.answer == "当前未接入实时设备档案。"
    assert "query_device" not in build_tool_registry(demo_device=agent.demo_device)

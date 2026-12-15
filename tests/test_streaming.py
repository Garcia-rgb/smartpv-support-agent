import asyncio
import json
from unittest.mock import patch

import httpx
import pytest

from support_agent.config import Settings
from support_agent.observability import stream_emitter
from support_agent.services.llm import OpenAICompatibleClient
from support_agent.streaming import stream_response


def parse_events(body: str) -> list[tuple[str, dict]]:
    return [
        (event.removeprefix("event: "), json.loads(data.removeprefix("data: ")))
        for frame in body.strip().split("\n\n")
        if frame and not frame.startswith(":")
        for event, data in [frame.split("\n", 1)]
    ]


@pytest.mark.parametrize("path", ["/chat/stream", "/input/stream"])
async def test_stream_finishes_with_saved_response(client, path):
    params = {"message": "计算 17+25"}
    response = await client.post(path, **({"json": params} if "chat" in path else {"data": params}))
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    events = parse_events(response.text)
    assert events[-2][0] == "token"
    assert events[-1][0] == "done"
    result = events[-1][1]
    turn = result.get("chat", result)
    assert "42" in turn["answer"]
    assert result["request_id"] == response.headers["x-request-id"]
    saved = await client.get(f"/sessions/{turn['session_id']}")
    assert saved.json()["messages"][-1]["content"] == turn["answer"]


async def test_invalid_stream_has_error_without_done(client):
    response = await client.post("/input/stream", data={})
    events = parse_events(response.text)
    assert [event for event, _ in events] == ["error"]
    assert events[0][1]["status"] == 400


async def test_stream_reuses_input_receipt(client):
    params = {"data": {"message": "计算 17+25"}, "headers": {"X-Request-Id": "stream-receipt-001"}}
    first = parse_events((await client.post("/input/stream", **params)).text)[-1][1]
    repeated = parse_events((await client.post("/input/stream", **params)).text)[-1][1]
    assert first["chat"]["message_id"] == repeated["chat"]["message_id"]


async def test_stream_disconnect_cancels_work():
    cancelled = asyncio.Event()

    async def work():
        stream_emitter.get()("stage", {"stage": "privacy"})
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    stream = stream_response(work).body_iterator
    assert "event: stage" in await anext(stream)
    await stream.aclose()
    assert cancelled.is_set()


async def test_local_model_stream_deltas_and_usage():
    payloads = []
    events = []
    original_client = httpx.AsyncClient

    def handler(request):
        payloads.append(json.loads(request.content))
        return httpx.Response(200, text=(
            'data: {"choices":[{"delta":{"content":"现场"}}]}\n\n'
            'data: {"choices":[{"delta":{"content":"核查"}}]}\n\n'
            'data: {"choices":[],"usage":{"prompt_tokens":10,"completion_tokens":2}}\n\n'
            'data: [DONE]\n\n'
        ))

    settings = Settings(
        _env_file=None, local_llm_base_url="http://127.0.0.1:8001/v1", local_llm_model="qwen3",
    )
    token = stream_emitter.set(lambda name, data: events.append((name, data)))
    try:
        with patch("support_agent.services.llm.httpx.AsyncClient", side_effect=lambda **options:
                   original_client(transport=httpx.MockTransport(handler), **options)):
            model = OpenAICompatibleClient(settings, local=True)
            assert await model.answer_general("现场情况如何") == "现场核查"
            assert await model.answer("现场情况如何", ["试验资料"]) == "现场核查"
    finally:
        stream_emitter.reset(token)
    assert all(payload["stream"] for payload in payloads)
    assert [data["delta"] for name, data in events if name == "token"] == [
        "现场", "核查", "现场", "核查",
    ]


async def test_private_stream_does_not_call_remote(client, monkeypatch):
    from support_agent.config import get_settings
    from support_agent.main import app

    settings = Settings(
        _env_file=None, auth_enabled=False, privacy_routing_enabled=True,
        auto_public_chat=True, approved_remote_payloads=(), allow_remote_llm=True,
        llm_base_url="https://api.deepseek.com/v1", llm_model="deepseek-chat",
        llm_api_key="mock-for-test",
    )
    monkeypatch.setitem(app.dependency_overrides, get_settings, lambda: settings)
    with patch("support_agent.services.llm.httpx.AsyncClient.stream",
               side_effect=AssertionError("private stream reached model transport")) as stream:
        response = await client.post("/chat/stream", json={
            "message": "现场数采 E 的序列号 SN-123456 读取失败怎么办？",
        })
    result = parse_events(response.text)[-1]
    assert result[0] == "done"
    assert result[1]["privacy_scope"] == "private"
    stream.assert_not_called()


async def test_remote_deepseek_streams_general_and_safe_knowledge():
    payloads = []
    events = []
    original_client = httpx.AsyncClient

    def handler(request):
        payloads.append(json.loads(request.content))
        return httpx.Response(200, text=(
            'data: {"choices":[{"delta":{"content":"远程"}}]}\n\n'
            'data: {"choices":[{"delta":{"content":"流式"}}]}\n\n'
            'data: {"choices":[],"usage":{"prompt_tokens":12,"completion_tokens":2}}\n\n'
            'data: [DONE]\n\n'
        ))

    settings = Settings(
        _env_file=None, allow_remote_llm=True, llm_base_url="https://api.deepseek.com/v1",
        llm_model="deepseek-chat", llm_api_key="mock-for-test", approved_remote_payloads=None,
    )
    token = stream_emitter.set(lambda name, data: events.append((name, data)))
    try:
        with patch("support_agent.services.llm.httpx.AsyncClient", side_effect=lambda **options:
                   original_client(transport=httpx.MockTransport(handler), **options)):
            model = OpenAICompatibleClient(settings, local=False)
            assert await model.answer_general("什么是 IEC 104") == "远程流式"
            assert await model.answer("主站如何排查", ["无失败记录的资料"]) == "远程流式"
    finally:
        stream_emitter.reset(token)
    assert len(payloads) == 2
    assert all(payload["stream"] is True for payload in payloads)
    assert [data["delta"] for name, data in events if name == "token"] == [
        "远程", "流式", "远程", "流式",
    ]


async def test_knowledge_with_failed_attempt_buffers_until_guarded():
    payloads = []
    events = []
    original_client = httpx.AsyncClient

    def handler(request):
        payloads.append(json.loads(request.content))
        return httpx.Response(200, text=(
            'data: {"choices":[{"delta":{"content":"建议直接恢复出厂处理。"}}]}\n\n'
            'data: {"choices":[],"usage":{"prompt_tokens":15,"completion_tokens":8}}\n\n'
            'data: [DONE]\n\n'
        ))

    settings = Settings(
        _env_file=None, allow_remote_llm=True, llm_base_url="https://api.deepseek.com/v1",
        llm_model="deepseek-chat", llm_api_key="mock-for-test", approved_remote_payloads=None,
    )
    token = stream_emitter.set(lambda name, data: events.append((name, data)))
    try:
        with patch("support_agent.services.llm.httpx.AsyncClient", side_effect=lambda **options:
                   original_client(transport=httpx.MockTransport(handler), **options)):
            model = OpenAICompatibleClient(settings, local=False)
            answer = await model.answer("怎么处理", ["现场尝试恢复出厂后无效，仍未解决"])
    finally:
        stream_emitter.reset(token)
    assert payloads[0]["stream"] is True
    assert [name for name, _ in events if name == "token"] == []
    assert "失败尝试或未解决记录" in answer

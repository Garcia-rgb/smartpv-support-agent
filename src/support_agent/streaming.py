"""SSE transport for existing chat and input operations."""

import asyncio
import json
from collections.abc import Awaitable, Callable

from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from .observability import request_trace, start_span, stream_emitter, trace_event


def stream_response(operation: Callable[[], Awaitable[BaseModel]]) -> StreamingResponse:
    trace = request_trace.get()

    async def events():
        queue: asyncio.Queue[tuple[str, dict]] = asyncio.Queue()
        emitted = False
        buffer_until_done = False
        request_id = trace.request_id if trace else None

        def emit(event: str, payload: dict) -> None:
            nonlocal emitted, buffer_until_done
            if event == "stage" and payload.get("stage") == "generating" and emitted:
                buffer_until_done = True
            if event == "token":
                if buffer_until_done:
                    return
                emitted = True
            queue.put_nowait((event, payload))

        async def run():
            trace_token = request_trace.set(trace)
            stream_token = stream_emitter.set(emit)
            try:
                with start_span("smartpv.chat.turn", request_id=request_id):
                    result = (await operation()).model_dump(mode="json")
                turn = result.get("chat") or result.get("quiz") or result
                if not emitted and isinstance(turn.get("answer"), str):
                    emit("token", {"delta": turn["answer"]})
                emit("done", {**result, "request_id": request_id})
            except HTTPException as exc:
                emit("error", {
                    "detail": exc.detail, "status": exc.status_code,
                    "request_id": request_id, "retryable": exc.status_code in {409, 429, 503, 504},
                })
            except Exception as exc:
                trace_event("stream_error", error_kind=type(exc).__name__)
                emit("error", {
                    "detail": "处理失败，请先查看会话历史", "status": 500,
                    "request_id": request_id, "retryable": True,
                })
            finally:
                stream_emitter.reset(stream_token)
                request_trace.reset(trace_token)

        task = asyncio.create_task(run())
        try:
            while True:
                try:
                    event, payload = await asyncio.wait_for(queue.get(), timeout=15)
                except TimeoutError:
                    yield ": ping\n\n"
                    continue
                yield f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
                if event in {"done", "error"}:
                    break
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    return StreamingResponse(
        events(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-store", "X-Accel-Buffering": "no"},
    )

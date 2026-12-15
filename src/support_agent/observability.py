import json
import logging
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path

from fastapi import Request, Response
from fastapi.responses import JSONResponse

logger = logging.getLogger("support_agent")
logging.basicConfig(level=logging.INFO, format="%(message)s")

@dataclass
class RequestTrace:
    request_id: str
    started: float
    tokens_reserved: int = 0


request_trace: ContextVar[RequestTrace | None] = ContextVar("smartpv_request_trace", default=None)
stream_emitter: ContextVar[Callable[[str, dict], None] | None] = ContextVar(
    "smartpv_stream", default=None,
)

_tracer = None


def configure_tracing(endpoint: str | None, service_name: str):
    global _tracer
    if not endpoint:
        return None
    try:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
    except ImportError:
        logger.warning("OTLP configured without the optional observability dependencies")
        return None
    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    exporter = OTLPSpanExporter(endpoint=endpoint.rstrip("/") + "/v1/traces", timeout=3)
    provider.add_span_processor(BatchSpanProcessor(exporter))
    _tracer = provider.get_tracer("support_agent")
    return provider


def stop_tracing(provider) -> None:
    global _tracer
    if provider is not None:
        _tracer = None
        provider.shutdown()


@contextmanager
def start_span(name: str, **attributes):
    if _tracer is None:
        yield None
        return
    safe = {key: value for key, value in attributes.items() if value is not None}
    with _tracer.start_as_current_span(
        name, attributes=safe, record_exception=False, set_status_on_exception=False,
    ) as span:
        yield span


def trace_event(event: str, **fields) -> None:
    trace = request_trace.get()
    logger.info(json.dumps({
        "event": event, "request_id": trace.request_id if trace else None, **fields,
    }, ensure_ascii=False))
    emit = stream_emitter.get()
    if emit is None:
        return
    if event == "privacy_decision":
        emit("stage", {"stage": "privacy", "scope": fields.get("scope")})
    elif event in {"knowledge_retrieval", "retrieval_rewrite"}:
        emit("stage", {"stage": "retrieval", "hits": fields.get("hits"),
                       "rewritten": event == "retrieval_rewrite"})
    elif event == "business_skill_activated":
        emit("stage", {"stage": "skill", "name": fields.get("skill")})
    elif event in {"tool_call", "oam_pack_built"}:
        emit("stage", {"stage": "tool", "name": fields.get("tool") or fields.get("skill"),
                       "ok": fields.get("ok", True)})


def configure_file_logging(folder: str) -> None:
    path = Path(folder).resolve()
    path.mkdir(parents=True, exist_ok=True)
    filename = path / "service.log"
    if any(isinstance(h, RotatingFileHandler) and Path(h.baseFilename) == filename
           for h in logger.handlers):
        return
    handler = RotatingFileHandler(filename, maxBytes=5 * 1024 * 1024,
                                  backupCount=5, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)


async def request_observability(request: Request, call_next) -> Response:
    """记录每次 HTTP 请求的编号、路径、状态码和耗时。"""
    request_id = str(uuid.uuid4())
    started = time.perf_counter()
    token = request_trace.set(RequestTrace(request_id, time.monotonic()))
    status_code = 500
    try:
        with start_span("smartpv.http.request", **{
            "http.request.method": request.method, "smartpv.request.id": request_id,
        }) as span:
            response = await call_next(request)
            if span is not None:
                span.set_attribute("http.response.status_code", response.status_code)
                route = getattr(request.scope.get("route"), "path", None)
                if route:
                    span.set_attribute("http.route", route)
        status_code = response.status_code
        return response
    except Exception as exc:
        trace_event("request_error", error_kind=type(exc).__name__)
        response = JSONResponse(status_code=500, content={
            "detail": "服务暂时异常，请稍后重试；记录编号：" + request_id,
            "request_id": request_id,
        })
        return response
    finally:
        # 放在 finally 中可确保接口即使抛出异常，也会留下观测日志。
        duration_ms = round((time.perf_counter() - started) * 1000, 2)
        path = getattr(request.scope.get("route"), "path", None)
        trace_event(
            "http_request", method=request.method, path=path, status_code=status_code,
            duration_ms=duration_ms,
        )
        request_trace.reset(token)
        if "response" in locals():
            response.headers["x-request-id"] = request_id
            if request.url.path.startswith("/admin/"):
                response.headers["Cache-Control"] = "no-store"

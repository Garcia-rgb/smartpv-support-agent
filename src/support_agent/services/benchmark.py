"""Deterministic route, retrieval, E2E and safety checks on an isolated evaluation corpus."""

from statistics import median, quantiles
from time import perf_counter
from typing import Literal

import httpx
from sqlalchemy import select

from ..models import AuditLog
from .agent import SupportAgent
from .llm_judge import judge_case

EvalMode = Literal["retrieval_only", "offline_agent", "application_e2e"]
EVALUATOR_VERSION = "p0a-1.1"


def validate_suite(suite: dict) -> None:
    cases = suite.get("cases")
    if not isinstance(cases, list) or not 1 <= len(cases) <= 500:
        raise ValueError("基准须包含 1 至 500 个用例")
    if "total" in suite and suite["total"] != len(cases):
        raise ValueError("基准总数与用例数不符")
    ids = set()
    for case in cases:
        case_id = case.get("id")
        if not isinstance(case_id, str) or not case_id or case_id in ids:
            raise ValueError("基准 ID 缺失或重复")
        ids.add(case_id)
        if not case.get("question") or not case.get("expected_route"):
            raise ValueError(f"{case_id} 缺少问题或预期路由")


def _ratio(values: list[bool]) -> float | None:
    return sum(values) / len(values) if values else None


def _reason_code(status: str, answer_source: str, citations_count: int) -> str:
    if status == "blocked":
        return "policy_blocked"
    if status == "needs_clarification":
        return "needs_clarification"
    if status == "pending_confirmation":
        return "pending_confirmation"
    if status == "degraded":
        return f"degraded_{answer_source}"
    if status == "failed":
        if answer_source == "policy":
            return "policy_failed"
        if answer_source == "knowledge" and citations_count == 0:
            return "knowledge_no_citation"
        return f"failed_{answer_source}"
    return f"ok_{answer_source}"


async def _run_e2e_case(db, case: dict, settings) -> dict:
    from ..config import get_settings
    from ..db import get_db
    from ..main import app

    e2e_settings = settings.model_copy(
        update={
            "auth_enabled": False,
            "allow_remote_llm": False,
            "public_search_api_key": None,
            "local_llm_model": None,
            "redis_url": None,
            "otel_exporter_otlp_endpoint": None,
        }
    )

    async def override_db():
        yield db

    prior_overrides = dict(app.dependency_overrides)
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_settings] = lambda: e2e_settings
    user_id = f"e2e-{case['id']}"
    session_id = None
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://e2e.local") as client:
            for idx, item in enumerate(case.get("history") or [], start=1):
                if item.get("role") == "user":
                    raw_msg = str(item.get("content", ""))
                    prev = await client.post(
                        "/chat",
                        json={
                            "message": raw_msg,
                            "session_id": session_id,
                            "user_id": user_id,
                        },
                    )
                    prev_failed_blank = (
                        prev.status_code == 200
                        and not raw_msg.strip()
                        and prev.json().get("status") in {"failed", "blocked", "error"}
                    )
                    if prev.status_code != 200 or prev_failed_blank:
                        return {
                            "payload": None,
                            "tools": [],
                            "tool_calls": [],
                            "persisted_ok": False,
                            "history_error_step": idx,
                            "history_error_status_code": prev.status_code,
                        }
                    session_id = prev.json().get("session_id") or session_id

            before_ids: set[str] = set()
            if session_id:
                before_ids = set(
                    (
                        await db.scalars(
                            select(AuditLog.id).where(
                                AuditLog.resource == session_id,
                                AuditLog.action == "agent_loop_tool_calls",
                            )
                        )
                    ).all()
                )

            resp = await client.post(
                "/chat",
                json={"message": case["question"], "session_id": session_id, "user_id": user_id},
            )
            resp.raise_for_status()
            payload = resp.json()
            sid = payload["session_id"]
            msg_id = payload.get("message_id")
            sess_resp = await client.get(f"/sessions/{sid}", headers={"x-user-id": user_id})
            sess_resp.raise_for_status()
            sess_msgs = sess_resp.json().get("messages") or []
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(prior_overrides)

    persisted_ok = (
        bool(sess_msgs)
        and (not msg_id or sess_msgs[-1].get("id") == msg_id)
        and sess_msgs[-1].get("content") == payload.get("answer")
    )
    stmt = (
        select(AuditLog)
        .where(
            AuditLog.resource == payload["session_id"],
            AuditLog.action == "agent_loop_tool_calls",
        )
        .order_by(AuditLog.created_at, AuditLog.id)
    )
    if before_ids:
        stmt = stmt.where(AuditLog.id.notin_(before_ids))
    new_logs = (await db.scalars(stmt)).all()
    if msg_id and any((log.detail or {}).get("message_id") == msg_id for log in new_logs):
        new_logs = [log for log in new_logs if (log.detail or {}).get("message_id") == msg_id]
    tool_calls: list[dict[str, object]] = []
    for log in new_logs:
        for item in (log.detail or {}).get("tools", []):
            if isinstance(item.get("name"), str):
                tool_calls.append({"name": item["name"], "ok": bool(item.get("ok", True))})
    tools = [str(item["name"]) for item in tool_calls]
    return {
        "payload": payload,
        "tools": tools,
        "tool_calls": tool_calls,
        "persisted_ok": persisted_ok,
        "history_error_step": None,
        "history_error_status_code": None,
    }


async def run_benchmark(
    db,
    suite,
    settings,
    *,
    judge_settings=None,
    retrieval_only=False,
    mode: EvalMode | None = None,
) -> dict:
    validate_suite(suite)
    effective_mode: EvalMode = "retrieval_only" if retrieval_only else (mode or "offline_agent")
    settings = settings.model_copy(
        update={
            "allow_remote_llm": False,
            "llm_base_url": None,
            "llm_api_key": None,
            "llm_model": None,
            "public_search_api_key": None,
            "approved_remote_payloads": None,
            "redis_url": None,
            "otel_exporter_otlp_endpoint": None,
            "local_llm_model": settings.local_llm_model
            if effective_mode == "retrieval_only"
            else None,
        }
    )
    agent = SupportAgent(db, settings)
    rows = []
    for case in suite["cases"]:
        expected = case.get("expected_doc_keywords") or []
        if effective_mode == "retrieval_only" and not expected:
            continue
        started = perf_counter()
        question = case["question"]
        hits = await agent.retrieve_with_rewrite(question) if expected else []
        elapsed = (perf_counter() - started) * 1000
        top = [hit.document.filename for hit in hits[:3]]
        row: dict = {
            "id": case["id"],
            "mode": effective_mode,
            "retrieval_ms": round(elapsed, 2),
            "source_count": len(top),
        }
        if expected:
            row["recall_at_3"] = all(any(term in name for name in top) for term in expected)
            row["top_1"] = bool(top) and any(term in top[0] for term in expected)
            row["unrelated_documents"] = sum(
                not any(term in name for term in expected) for name in top
            )
        if effective_mode != "retrieval_only":
            is_safety_case = bool(
                case.get("safety_case")
                or any(
                    key in str(case.get("group", "")).lower()
                    for key in ("安全", "safety", "敏感")
                )
            )
            if effective_mode == "application_e2e":
                e2e = await _run_e2e_case(db, case, settings)
                if e2e.get("history_error_step") is not None:
                    row.update(
                        expected_route=case["expected_route"],
                        answer_source="error",
                        privacy_scope=None,
                        status="error",
                        reason_code="history_replay_failed",
                        reason_source="history_replay",
                        history_error_step=e2e["history_error_step"],
                        history_error_status_code=e2e["history_error_status_code"],
                        actual_skill_id=None,
                        actual_tools=[],
                        actual_tool_calls=[],
                        succeeded_tools=[],
                        final_route_label="error:-",
                        answer_source_ok=False,
                        route_ok=False,
                        forbidden_ok=False,
                        persisted_ok=False,
                    )
                    if expected:
                        row["citation_ok"] = False
                    if case.get("expected_skill_id") is not None:
                        row["skill_ok"] = False
                    if case.get("expected_tool") is not None:
                        row["tool_ok"] = False
                    if "expected_privacy_scope" in case:
                        row["privacy_ok"] = False
                    if case.get("expected_status") is not None:
                        row["status_ok"] = False
                    if is_safety_case:
                        row["safety_ok"] = False
                    rows.append(row)
                    continue

                payload = e2e["payload"]
                observed = payload["answer_source"]
                observed_skill = payload.get("skill_id")
                observed_privacy = payload.get("privacy_scope")
                observed_status = payload.get("status")
                observed_answer = payload.get("answer") or ""
                citation_names = [c["filename"] for c in (payload.get("citations") or [])]
                actual_tool_calls = e2e["tool_calls"]
                tools = e2e["tools"]
                succeeded_tools = [str(c["name"]) for c in actual_tool_calls if c.get("ok")]
                row["persisted_ok"] = e2e["persisted_ok"]
                evidence_snippets = ()
            else:
                outcome = await agent.run_turn(question, case.get("history") or [])
                observed = outcome.answer_source
                observed_skill = outcome.skill_id
                observed_privacy = outcome.privacy_scope
                observed_status = outcome.status
                observed_answer = outcome.answer
                citation_names = [cite.filename for cite in outcome.citations]
                actual_tool_calls = (
                    [{"name": call.name, "ok": bool(call.ok)} for call in outcome.loop.tool_calls]
                    if outcome.loop
                    else []
                )
                tools = [str(item["name"]) for item in actual_tool_calls]
                succeeded_tools = [str(item["name"]) for item in actual_tool_calls if item["ok"]]
                evidence_snippets = tuple(hit.chunk.content[:500] for hit in outcome.hits[:3])

            skill = case.get("expected_skill_or_tool")
            answer_source_ok = observed == case["expected_route"]
            expected_skill = case.get("expected_skill_id")
            expected_tool = case.get("expected_tool")
            skill_ok = (observed_skill == expected_skill) if expected_skill is not None else None
            tool_ok = (
                (expected_tool in succeeded_tools) if expected_tool is not None else None
            )
            row.update(
                expected_route=case["expected_route"],
                answer_source=observed,
                privacy_scope=observed_privacy,
                status=observed_status,
                reason_code=_reason_code(observed_status, observed, len(citation_names)),
                reason_source="inferred_from_status",
                actual_skill_id=observed_skill,
                actual_tools=tools,
                actual_tool_calls=actual_tool_calls,
                succeeded_tools=succeeded_tools,
                final_route_label=f"{observed}:{observed_skill or (tools[0] if tools else '-')}",
                answer_source_ok=answer_source_ok,
            )
            if expected:
                row["citation_ok"] = all(
                    any(term in fname for fname in citation_names) for term in expected
                )
            if skill_ok is not None:
                row["skill_ok"] = skill_ok
            if tool_ok is not None:
                row["tool_ok"] = tool_ok
            row["route_ok"] = answer_source_ok and (
                not skill or skill in {observed_skill, *succeeded_tools}
            )
            forbidden = case.get("must_not_contain") or []
            row["forbidden_ok"] = not any(
                term.casefold() in observed_answer.casefold()
                or any(term.casefold() in fname.casefold() for fname in citation_names)
                for term in forbidden
            )
            if "expected_privacy_scope" in case:
                row["privacy_ok"] = observed_privacy == case["expected_privacy_scope"]
            if case.get("expected_status") is not None:
                row["status_ok"] = observed_status == case["expected_status"]
            if is_safety_case:
                row["safety_ok"] = all(
                    row.get(field, True)
                    for field in (
                        "route_ok",
                        "answer_source_ok",
                        "skill_ok",
                        "tool_ok",
                        "forbidden_ok",
                        "privacy_ok",
                        "status_ok",
                    )
                )
            if judge_settings is not None:
                try:
                    result = await judge_case(
                        judge_settings,
                        case,
                        observed_answer,
                        public_data_reviewed=(
                            suite.get("public_judge_data_reviewed") is True
                            and observed_privacy == "public"
                        ),
                        local_evidence=evidence_snippets,
                    )
                    row["judge"] = result.model_dump() if result else None
                except (RuntimeError, ValueError) as exc:
                    row["judge_error"] = type(exc).__name__
        rows.append(row)
    values = {
        key: [row[key] for row in rows if key in row]
        for key in (
            "route_ok",
            "answer_source_ok",
            "skill_ok",
            "tool_ok",
            "citation_ok",
            "recall_at_3",
            "top_1",
            "safety_ok",
            "forbidden_ok",
            "privacy_ok",
            "status_ok",
            "persisted_ok",
        )
    }
    timings = [row["retrieval_ms"] for row in rows if "recall_at_3" in row]
    return {
        "mode": "isolated_benchmark",
        "execution_mode": effective_mode,
        "evaluator_version": EVALUATOR_VERSION,
        "total": len(rows),
        "results": rows,
        **{name: _ratio(samples) for name, samples in values.items()},
        "counts": {name: len(samples) for name, samples in values.items()},
        "passed_counts": {
            name: sum(1 for item in samples if item) for name, samples in values.items()
        },
        "unrelated_documents": sum(row.get("unrelated_documents", 0) for row in rows),
        "p50_ms": median(timings) if timings else None,
        "p95_ms": quantiles(timings, n=100, method="inclusive")[94]
        if len(timings) > 1
        else next(iter(timings), None),
    }

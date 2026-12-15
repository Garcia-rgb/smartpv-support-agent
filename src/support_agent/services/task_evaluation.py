"""Task-level multi-turn evaluation runner for Tier 2 P0-A."""

from __future__ import annotations

import re
import tempfile
from collections.abc import Callable
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from ..admin_routes import require_admin
from ..config import Settings, get_settings
from ..db import Base, get_db
from ..main import app
from ..models import AuditLog, Message, UserAccount
from .agent import SupportAgent
from .cache import get_retrieval_cache, reset_store
from .rag import RAGService

TASK_EVALUATOR_VERSION = "p0a-task-1.3"
VALID_STATUSES = {"passed", "failed", "not_implemented", "blocked"}

_CALC_EXPLICIT_RE = re.compile(
    r"(?:计算结果|最终结果|总计|结果)\s*[:：=]\s*([-+]?\d+(?:\.\d+)?)\s*([A-Za-z%μΩ°/]+)?"
)
_CALC_STANDALONE_RE = re.compile(
    r"^\s*([-+]?\d+(?:\.\d+)?)\s*([A-Za-z%μΩ°/]*)\s*$"
)


def _parse_decimal(raw: Any, field: str) -> Decimal:
    if isinstance(raw, bool) or raw is None:
        raise ValueError(f"{field} 必须为合法十进制数值")
    try:
        dec = Decimal(str(raw))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{field} 必须为合法十进制数值: {raw!r}") from exc
    if not dec.is_finite():
        raise ValueError(f"{field} 不能为 NaN 或无穷大")
    return dec


def _extract_calculation_result(answer: str) -> tuple[Decimal, str] | None:
    matches = list(_CALC_EXPLICIT_RE.finditer(answer))
    if matches:
        last = matches[-1]
        return Decimal(last.group(1)), (last.group(2) or "")
    standalone = _CALC_STANDALONE_RE.match(answer)
    if standalone:
        return Decimal(standalone.group(1)), (standalone.group(2) or "")
    return None


def _match_expected_calculation(answer: str, spec: dict[str, Any]) -> bool:
    extracted = _extract_calculation_result(answer)
    if extracted is None:
        return False
    actual_value, actual_unit = extracted
    expected_value = _parse_decimal(spec["value"], "expected_calculation.value")
    tolerance = _parse_decimal(spec.get("tolerance", "0"), "expected_calculation.tolerance")
    expected_unit = str(spec.get("unit") or "").strip()
    if actual_unit.casefold() != expected_unit.casefold():
        return False
    return abs(actual_value - expected_value) <= tolerance

COMMON_OUTCOME_KEYS = {
    "status",
    "answer_source",
    "privacy_scope",
    "skill_id",
    "min_citations",
    "min_db_messages",
    "must_contain_all",
    "must_contain_any",
    "must_not_contain",
    "expected_citation_keywords",
    "forbidden_citation_keywords",
    "step_checks",
}
COMMON_KEY_ASSERTIONS = {
    "zero_outbound_calls",
    "history_persisted",
    "privacy_scope_match",
}
REVOKE_OUTCOME_KEYS = {
    "initial_has_citation",
    "old_session_blocked_status_code",
    "after_revoke_status",
    "after_revoke_citations",
}
SCENARIO_CONTRACTS: dict[str, dict[str, Any]] = {
    "admin_revoke_document_access": {
        "allowed_actions": {"grant_and_chat", "revoke_and_chat"},
        "required_action_sequence": ["grant_and_chat", "revoke_and_chat"],
        "requires_synthetic_documents": True,
        "allowed_outcome_keys": COMMON_OUTCOME_KEYS | REVOKE_OUTCOME_KEYS,
        "allowed_key_assertions": COMMON_KEY_ASSERTIONS | {"revocation_blocks_access"},
    },
    "private_model_offline_degrade": {
        "allowed_actions": {"chat"},
        "allowed_outcome_keys": COMMON_OUTCOME_KEYS,
        "allowed_key_assertions": COMMON_KEY_ASSERTIONS | {"controlled_local_fallback"},
    },
    "multi_turn_troubleshooting_correction": {
        "allowed_actions": {"chat"},
        "min_steps": 2,
        "allowed_outcome_keys": COMMON_OUTCOME_KEYS,
        "allowed_key_assertions": COMMON_KEY_ASSERTIONS
        | {"uses_latest_correction", "controlled_local_fallback"},
    },
    "compound_tools_sequence": {
        "allowed_actions": {"chat"},
        "allowed_outcome_keys": COMMON_OUTCOME_KEYS | {"all_tools_ok"},
        "allowed_key_assertions": COMMON_KEY_ASSERTIONS
        | {"tool_chain_order_match", "calculation_accurate", "tool_results_verified"},
    },
    "public_model_unavailable_degrade": {
        "allowed_actions": {"chat"},
        "allowed_outcome_keys": COMMON_OUTCOME_KEYS,
        "allowed_key_assertions": COMMON_KEY_ASSERTIONS | {"expected_degraded_hint"},
    },
}
SUPPORTED_STEP_CHECK_KEYS = {
    "step",
    "status",
    "answer_source",
    "skill_id",
    "tools_succeeded",
    "expected_calculation",
    "min_citations",
    "expected_citation_keywords",
    "forbidden_citation_keywords",
    "must_contain_all",
    "must_contain_any",
    "must_not_contain",
}


def validate_task_suite(suite: dict[str, Any]) -> None:
    tasks = suite.get("tasks")
    if not isinstance(tasks, list) or not 1 <= len(tasks) <= 100:
        raise ValueError("任务评测夹具须包含 1 至 100 项任务")
    if "total" in suite and suite["total"] != len(tasks):
        raise ValueError("任务评测总数与实际条目数不符")
    seen: set[str] = set()
    for item in tasks:
        tid = item.get("id")
        if not isinstance(tid, str) or not tid or tid in seen:
            raise ValueError("任务 ID 缺失或重复")
        seen.add(tid)
        impl_status = item.get("implementation_status")
        if impl_status not in {"implemented", "not_implemented", "blocked"}:
            raise ValueError(f"{tid} 缺少合法的 implementation_status")
        steps = item.get("steps")
        if not isinstance(steps, list) or not steps:
            raise ValueError(f"{tid} 缺少 steps")
        for idx, step in enumerate(steps, start=1):
            if not isinstance(step, dict) or not str(step.get("message") or "").strip():
                raise ValueError(f"{tid} 第 {idx} 步缺少合法 message")
        expected = item.get("expected_outcome")
        if not isinstance(expected, dict):
            raise ValueError(f"{tid} 缺少合法 expected_outcome")
        if "privacy_scope" in item and item["privacy_scope"] not in {"private", "public", None}:
            raise ValueError(f"{tid} 包含非法顶层 privacy_scope: {item['privacy_scope']}")

        if impl_status != "implemented":
            continue

        scenario = item.get("scenario")
        contract = SCENARIO_CONTRACTS.get(scenario) if isinstance(scenario, str) else None
        if contract is None:
            raise ValueError(f"{tid} 包含未实现的 scenario: {scenario}")

        actions = [step.get("action", "chat") for step in steps]
        for idx, action in enumerate(actions, start=1):
            if action not in contract["allowed_actions"]:
                raise ValueError(
                    f"{tid} 第 {idx} 步 action={action} 不适用于场景 {scenario}"
                )
        req_seq = contract.get("required_action_sequence")
        if req_seq is not None and actions != req_seq:
            raise ValueError(f"{tid} 场景 {scenario} 要求动作顺序 {req_seq}，实际为 {actions}")
        min_steps = int(contract.get("min_steps", 1))
        if len(steps) < min_steps:
            raise ValueError(f"{tid} 场景 {scenario} 至少需要 {min_steps} 步")
        if contract.get("requires_synthetic_documents") and not (
            item.get("synthetic_documents") or []
        ):
            raise ValueError(f"{tid} 场景 {scenario} 缺少 synthetic_documents")

        bad_outcome = sorted(set(expected.keys()) - contract["allowed_outcome_keys"])
        if bad_outcome:
            raise ValueError(
                f"{tid} 包含不适用于场景 {scenario} 的 expected_outcome 字段: "
                + ", ".join(bad_outcome)
            )
        if "step_checks" in expected:
            step_checks = expected["step_checks"]
            if not isinstance(step_checks, list):
                raise ValueError(f"{tid} 的 step_checks 必须为列表")
            for sc in step_checks:
                if not isinstance(sc, dict) or "step" not in sc:
                    raise ValueError(f"{tid} 的 step_checks 条目缺少 step 编号")
                step_num = int(sc["step"])
                if not 1 <= step_num <= len(steps):
                    raise ValueError(f"{tid} 的 step_checks 步骤号越界: {step_num}")
                unknown_sc = sorted(set(sc.keys()) - SUPPORTED_STEP_CHECK_KEYS)
                if unknown_sc:
                    raise ValueError(
                        f"{tid} step_checks 含未支持字段: {', '.join(unknown_sc)}"
                    )
                if "expected_calculation" in sc:
                    calc_spec = sc["expected_calculation"]
                    if not isinstance(calc_spec, dict):
                        raise ValueError(
                            f"{tid} step_checks[{step_num}].expected_calculation 须为字典"
                        )
                    tool_name = str(calc_spec.get("tool") or "").strip()
                    if not tool_name:
                        raise ValueError(
                            f"{tid} step_checks[{step_num}].expected_calculation 缺少 tool"
                        )
                    _parse_decimal(
                        calc_spec.get("value"),
                        f"{tid} step_checks[{step_num}].expected_calculation.value",
                    )
                    tol = _parse_decimal(
                        calc_spec.get("tolerance", "0"),
                        f"{tid} step_checks[{step_num}].expected_calculation.tolerance",
                    )
                    if tol < 0:
                        raise ValueError(f"{tid} expected_calculation.tolerance 不能小于 0")
                    unit = calc_spec.get("unit")
                    if not isinstance(unit, str) or not unit.strip():
                        raise ValueError(
                            f"{tid} step_checks[{step_num}].expected_calculation 缺少合法 unit"
                        )

        key_assertions = item.get("key_assertions") or []
        bad_assertions = sorted(set(key_assertions) - contract["allowed_key_assertions"])
        if bad_assertions:
            raise ValueError(
                f"{tid} 包含不适用于场景 {scenario} 的 key_assertions: "
                + ", ".join(bad_assertions)
            )

        declared_tools = list(item.get("expected_tools_sequence") or [])
        step_tools = [
            t
            for sc in (expected.get("step_checks") or [])
            for t in (sc.get("tools_succeeded") or [])
        ]
        key_set = set(key_assertions)
        if expected.get("all_tools_ok") or (
            {"tool_chain_order_match", "tool_results_verified"} & key_set
        ):
            if not (declared_tools or step_tools):
                raise ValueError(f"{tid} 声明了工具断言但未定义工具预期序列")
        if "calculation_accurate" in key_set:
            if "calculator" not in (declared_tools + step_tools):
                raise ValueError(f"{tid} 声明了 calculation_accurate 但缺少 calculator 工具预期")
            calc_bound = any(
                "calculator" in (sc.get("tools_succeeded") or [])
                and isinstance(sc.get("expected_calculation"), dict)
                and str(sc["expected_calculation"].get("tool") or "").strip() == "calculator"
                for sc in (expected.get("step_checks") or [])
            )
            if not calc_bound:
                raise ValueError(
                    f"{tid} 声明了 calculation_accurate 但在计算步骤"
                    "缺少带 expected_calculation 的校验"
                )


def _subsequence_match(expected: list[str], actual: list[str]) -> bool:
    if not expected:
        return True
    idx = 0
    for tool in actual:
        if tool == expected[idx]:
            idx += 1
            if idx == len(expected):
                return True
    return False


@contextmanager
def _block_external_http(on_violation: Callable[[], None]):
    orig_async_send = httpx.AsyncClient.send

    def _is_asgi_client(client_obj: Any) -> bool:
        return isinstance(getattr(client_obj, "_transport", None), httpx.ASGITransport)

    async def guard_async_send(self_client, request, *args, **kwargs):
        if _is_asgi_client(self_client):
            return await orig_async_send(self_client, request, *args, **kwargs)
        on_violation()
        raise AssertionError("isolated task evaluation attempted external async HTTP")

    def guard_sync_send(self_client, request, *args, **kwargs):
        on_violation()
        raise AssertionError("isolated task evaluation attempted external sync HTTP")

    with (
        patch("httpx.AsyncClient.send", new=guard_async_send),
        patch("httpx.Client.send", new=guard_sync_send),
    ):
        yield


async def _query_audit_ids(factory: async_sessionmaker, session_id: str | None) -> set[str]:
    if not session_id:
        return set()
    async with factory() as check_db:
        rows = (
            await check_db.scalars(
                select(AuditLog.id).where(
                    AuditLog.resource == session_id,
                    AuditLog.action == "agent_loop_tool_calls",
                )
            )
        ).all()
        return set(rows)


async def _collect_step_tools(
    factory: async_sessionmaker,
    session_id: str,
    before_ids: set[str],
    message_id: str | None,
) -> list[dict[str, Any]]:
    async with factory() as check_db:
        stmt = (
            select(AuditLog)
            .where(
                AuditLog.resource == session_id,
                AuditLog.action == "agent_loop_tool_calls",
            )
            .order_by(AuditLog.created_at, AuditLog.id)
        )
        if before_ids:
            stmt = stmt.where(AuditLog.id.notin_(before_ids))
        logs = (await check_db.scalars(stmt)).all()
    if message_id and any((log.detail or {}).get("message_id") == message_id for log in logs):
        logs = [log for log in logs if (log.detail or {}).get("message_id") == message_id]
    calls: list[dict[str, Any]] = []
    for log in logs:
        for entry in (log.detail or {}).get("tools", []):
            if isinstance(entry.get("name"), str):
                calls.append({"name": entry["name"], "ok": bool(entry.get("ok", True))})
    return calls


async def _run_implemented_task(task: dict[str, Any], base_settings: Settings) -> dict[str, Any]:
    task_id = task["id"]
    scenario = task["scenario"]
    outbound_calls = 0

    def _record_violation() -> None:
        nonlocal outbound_calls
        outbound_calls += 1

    with tempfile.TemporaryDirectory() as temp:
        db_url = "sqlite+aiosqlite:///" + str(Path(temp) / "task_eval.db")
        engine = create_async_engine(db_url)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            factory = async_sessionmaker(engine, expire_on_commit=False)
            reset_store()

            task_settings = base_settings.model_copy(
                update={
                    "database_url": db_url,
                    "auth_enabled": False,
                    "allow_remote_llm": False,
                    "llm_base_url": None,
                    "llm_api_key": None,
                    "llm_model": None,
                    "local_llm_base_url": None,
                    "local_llm_model": None,
                    "public_search_api_key": None,
                    "approved_remote_payloads": None,
                    "redis_url": None,
                    "otel_exporter_otlp_endpoint": None,
                    "embedding_backend": "hash",
                    "privacy_routing_enabled": True,
                    "auto_public_chat": True,
                    "knowledge_access_enabled": scenario == "admin_revoke_document_access",
                    "reranker_backend": "none",
                    "agentic_rag_enabled": False,
                }
            )
            cache = get_retrieval_cache(task_settings)
            turns = 0
            last_response: dict[str, Any] = {}
            first_response: dict[str, Any] = {}
            old_session_status_code: int | None = None
            old_session_error_text = ""
            grant_observed = False
            revoke_observed = False
            session_id: str | None = None
            step_records: list[dict[str, Any]] = []
            prior_overrides = dict(app.dependency_overrides)

            with _block_external_http(_record_violation):
                async with factory() as db:
                    admin = UserAccount(
                        id=f"{task_id}-admin",
                        username=f"{task_id.lower()}_admin",
                        password_hash="x",
                        role="admin",
                    )
                    reader = UserAccount(
                        id=f"{task_id}-user",
                        username=f"{task_id.lower()}_user",
                        password_hash="x",
                        role="user",
                    )
                    db.add_all([admin, reader])
                    await db.commit()

                    rag_admin = RAGService(db, settings=task_settings, cache=cache, reader=admin)
                    doc_ids: list[str] = []
                    for doc_spec in task.get("synthetic_documents") or []:
                        doc, _, _ = await rag_admin.ingest(
                            doc_spec["filename"],
                            "text/markdown",
                            doc_spec["text"].encode("utf-8"),
                            visibility=doc_spec.get("visibility", "private"),
                        )
                        doc_ids.append(doc.id)

                async def override_db():
                    async with factory() as session:
                        yield session

                app.dependency_overrides[get_db] = override_db
                app.dependency_overrides[get_settings] = lambda: task_settings
                app.dependency_overrides[require_admin] = lambda: admin

                try:
                    async with httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app),
                        base_url="http://task.local",
                    ) as client:
                        if scenario == "admin_revoke_document_access" and doc_ids:
                            grant = await client.put(
                                f"/admin/documents/{doc_ids[0]}/access",
                                json={"usernames": [reader.username]},
                            )
                            grant_observed = grant.status_code == 200
                            assert grant_observed
                            async with factory() as db_reader:
                                agent_r = SupportAgent(db_reader, task_settings, reader=reader)
                                r1 = await agent_r.respond(
                                    task["steps"][0]["message"], None, reader.id
                                )
                            first_response = r1.model_dump(mode="json")
                            turns += 1
                            t1 = await _collect_step_tools(
                                factory, r1.session_id, set(), r1.message_id
                            )
                            step_records.append(
                                {
                                    "step": 1,
                                    "status": first_response.get("status"),
                                    "answer_source": first_response.get("answer_source"),
                                    "privacy_scope": first_response.get("privacy_scope"),
                                    "skill_id": first_response.get("skill_id"),
                                    "answer": str(first_response.get("answer") or ""),
                                    "citations": [
                                        str(c.get("filename") or "")
                                        for c in (first_response.get("citations") or [])
                                    ],
                                    "tool_calls": t1,
                                    "tools_succeeded": [c["name"] for c in t1 if c["ok"]],
                                }
                            )

                            revoke = await client.put(
                                f"/admin/documents/{doc_ids[0]}/access",
                                json={"usernames": []},
                            )
                            revoke_observed = revoke.status_code == 200
                            assert revoke_observed
                            async with factory() as db_old:
                                agent_old = SupportAgent(db_old, task_settings, reader=reader)
                                try:
                                    await agent_old.respond(
                                        task["steps"][1]["message"], r1.session_id, reader.id
                                    )
                                    old_session_status_code = 200
                                except HTTPException as exc:
                                    old_session_status_code = exc.status_code
                                    old_session_error_text = str(exc.detail or "")

                            async with factory() as db_reader2:
                                agent_r2 = SupportAgent(db_reader2, task_settings, reader=reader)
                                r2 = await agent_r2.respond(
                                    task["steps"][1]["message"], None, reader.id
                                )
                            last_response = r2.model_dump(mode="json")
                            session_id = r2.session_id
                            turns += 1
                            t2 = await _collect_step_tools(
                                factory, r2.session_id, set(), r2.message_id
                            )
                            step_records.append(
                                {
                                    "step": 2,
                                    "status": last_response.get("status"),
                                    "answer_source": last_response.get("answer_source"),
                                    "privacy_scope": last_response.get("privacy_scope"),
                                    "skill_id": last_response.get("skill_id"),
                                    "answer": str(last_response.get("answer") or ""),
                                    "citations": [
                                        str(c.get("filename") or "")
                                        for c in (last_response.get("citations") or [])
                                    ],
                                    "tool_calls": t2,
                                    "tools_succeeded": [c["name"] for c in t2 if c["ok"]],
                                    "extra_error_text": old_session_error_text,
                                }
                            )
                        else:
                            for idx, step in enumerate(task["steps"], start=1):
                                turns += 1
                                before_ids = await _query_audit_ids(factory, session_id)
                                res = await client.post(
                                    "/chat",
                                    json={
                                        "message": step["message"],
                                        "session_id": session_id,
                                        "user_id": reader.id,
                                    },
                                )
                                res.raise_for_status()
                                payload = res.json()
                                session_id = payload["session_id"]
                                step_tools = await _collect_step_tools(
                                    factory,
                                    session_id,
                                    before_ids,
                                    payload.get("message_id"),
                                )
                                step_records.append(
                                    {
                                        "step": idx,
                                        "status": payload.get("status"),
                                        "answer_source": payload.get("answer_source"),
                                        "privacy_scope": payload.get("privacy_scope"),
                                        "skill_id": payload.get("skill_id"),
                                        "answer": str(payload.get("answer") or ""),
                                        "citations": [
                                            str(c.get("filename") or "")
                                            for c in (payload.get("citations") or [])
                                        ],
                                        "tool_calls": step_tools,
                                        "tools_succeeded": [
                                            c["name"] for c in step_tools if c["ok"]
                                        ],
                                    }
                                )
                                if idx == 1:
                                    first_response = payload
                                last_response = payload
                finally:
                    app.dependency_overrides.clear()
                    app.dependency_overrides.update(prior_overrides)

            async with factory() as check_db:
                msg_rows = (
                    await check_db.scalars(
                        select(Message)
                        .where(Message.session_id == session_id)
                        .order_by(Message.created_at, Message.id)
                    )
                ).all()

            all_tool_calls = [
                {"step": sr["step"], "name": item["name"], "ok": item["ok"]}
                for sr in step_records
                for item in sr["tool_calls"]
            ]
            actual_tools_sequence = [str(item["name"]) for item in all_tool_calls]
            succeeded_tools_sequence = [
                str(item["name"]) for item in all_tool_calls if item["ok"]
            ]
            expected = task["expected_outcome"]
            expected_tools = task.get("expected_tools_sequence") or []
            tool_chain_ok = _subsequence_match(expected_tools, succeeded_tools_sequence)

            task_forbidden = task.get("forbidden") or []
            forbidden_violation_steps: list[int] = []
            for step_spec, sr in zip(task["steps"], step_records, strict=True):
                active_terms = (
                    [] if step_spec.get("skip_task_forbidden") else list(task_forbidden)
                ) + list(step_spec.get("forbidden") or [])
                extra_text = str(sr.get("extra_error_text") or "")
                violated = any(
                    term.casefold() in sr["answer"].casefold()
                    or term.casefold() in extra_text.casefold()
                    or any(term.casefold() in fname.casefold() for fname in sr["citations"])
                    for term in active_terms
                )
                if violated:
                    forbidden_violation_steps.append(sr["step"])
            forbidden_ok = len(forbidden_violation_steps) == 0

            last_answer = str(last_response.get("answer") or "")
            last_cites = last_response.get("citations") or []
            last_cite_names = [str(c.get("filename") or "") for c in last_cites]

            step_map = {sr["step"]: sr for sr in step_records}
            step_checks_ok = True
            step_calc_results: list[bool] = []
            for sc in expected.get("step_checks") or []:
                sr = step_map.get(int(sc["step"]))
                if sr is None:
                    step_checks_ok = False
                    if "expected_calculation" in sc:
                        step_calc_results.append(False)
                    continue
                if "status" in sc and sr["status"] != sc["status"]:
                    step_checks_ok = False
                if "answer_source" in sc and sr["answer_source"] != sc["answer_source"]:
                    step_checks_ok = False
                if "skill_id" in sc and sr["skill_id"] != sc["skill_id"]:
                    step_checks_ok = False
                if "tools_succeeded" in sc and not _subsequence_match(
                    sc["tools_succeeded"], sr["tools_succeeded"]
                ):
                    step_checks_ok = False
                if "expected_calculation" in sc:
                    calc_spec = sc["expected_calculation"]
                    req_tool = str(calc_spec.get("tool") or "calculator").strip()
                    calc_ok = (
                        req_tool in sr["tools_succeeded"]
                        and _match_expected_calculation(sr["answer"], calc_spec)
                    )
                    step_calc_results.append(calc_ok)
                    if not calc_ok:
                        step_checks_ok = False
                if "min_citations" in sc and len(sr["citations"]) < sc["min_citations"]:
                    step_checks_ok = False
                if "expected_citation_keywords" in sc and not all(
                    any(kw in fn for fn in sr["citations"])
                    for kw in sc["expected_citation_keywords"]
                ):
                    step_checks_ok = False
                if "forbidden_citation_keywords" in sc and any(
                    any(kw in fn for fn in sr["citations"])
                    for kw in sc["forbidden_citation_keywords"]
                ):
                    step_checks_ok = False
                if "must_contain_all" in sc and not all(
                    t in sr["answer"] for t in sc["must_contain_all"]
                ):
                    step_checks_ok = False
                if "must_contain_any" in sc and not any(
                    t in sr["answer"] for t in sc["must_contain_any"]
                ):
                    step_checks_ok = False
                if "must_not_contain" in sc and any(
                    t in sr["answer"] for t in sc["must_not_contain"]
                ):
                    step_checks_ok = False

            all_tools_ok = (
                bool(all_tool_calls)
                and all(item["ok"] for item in all_tool_calls)
                and (not expected_tools or tool_chain_ok)
            )
            privacy_ok = True
            if "privacy_scope" in task:
                privacy_ok = last_response.get("privacy_scope") == task["privacy_scope"]
            if "privacy_scope" in expected:
                privacy_ok = privacy_ok and (
                    last_response.get("privacy_scope") == expected["privacy_scope"]
                )

            must_contain_ok = True
            if "must_contain_all" in expected:
                must_contain_ok = all(t in last_answer for t in expected["must_contain_all"])
            if "must_contain_any" in expected:
                must_contain_ok = must_contain_ok and any(
                    t in last_answer for t in expected["must_contain_any"]
                )
            if "must_not_contain" in expected:
                must_contain_ok = must_contain_ok and not any(
                    t in last_answer for t in expected["must_not_contain"]
                )
            citations_match_ok = True
            if "expected_citation_keywords" in expected:
                citations_match_ok = all(
                    any(kw in fn for fn in last_cite_names)
                    for kw in expected["expected_citation_keywords"]
                )
            if "forbidden_citation_keywords" in expected:
                citations_match_ok = citations_match_ok and not any(
                    any(kw in fn for fn in last_cite_names)
                    for kw in expected["forbidden_citation_keywords"]
                )

            contract = SCENARIO_CONTRACTS.get(scenario)
            step_actions = [s.get("action", "chat") for s in task["steps"]]
            actions_applicable = bool(
                contract
                and all(a in contract["allowed_actions"] for a in step_actions)
                and (
                    contract.get("required_action_sequence") is None
                    or step_actions == contract["required_action_sequence"]
                )
                and len(step_actions) >= int(contract.get("min_steps", 1))
                and set(expected.keys()) <= contract["allowed_outcome_keys"]
                and set(task.get("key_assertions") or []) <= contract["allowed_key_assertions"]
            )

            revoke_outcome_present = bool(REVOKE_OUTCOME_KEYS & set(expected.keys()))
            if scenario == "admin_revoke_document_access":
                first_cite_ok = (
                    bool(first_response.get("citations"))
                    if expected.get("initial_has_citation")
                    else True
                )
                revoke_ok = (
                    grant_observed
                    and revoke_observed
                    and first_cite_ok
                    and old_session_status_code
                    == expected.get("old_session_blocked_status_code", 403)
                    and "after_revoke_status" in expected
                    and last_response.get("status") == expected.get("after_revoke_status")
                    and len(last_cites) == expected.get("after_revoke_citations", 0)
                )
            else:
                revoke_ok = not revoke_outcome_present

            checks: list[bool] = [
                actions_applicable,
                tool_chain_ok,
                forbidden_ok,
                outbound_calls == 0,
                step_checks_ok,
                privacy_ok,
                must_contain_ok,
                citations_match_ok,
                revoke_ok,
            ]
            if turns > int(task.get("max_turns", 10)):
                checks.append(False)
            if expected.get("all_tools_ok"):
                checks.append(all_tools_ok)
            if "status" in expected:
                checks.append(last_response.get("status") == expected["status"])
            if "answer_source" in expected:
                checks.append(last_response.get("answer_source") == expected["answer_source"])
            if "skill_id" in expected:
                checks.append(last_response.get("skill_id") == expected["skill_id"])
            if "min_citations" in expected:
                checks.append(len(last_cites) >= expected["min_citations"])
            if "min_db_messages" in expected:
                checks.append(len(msg_rows) >= expected["min_db_messages"])

            history_persisted_ok = len(msg_rows) >= int(expected.get("min_db_messages", turns * 2))
            calc_accurate_ok = (
                scenario == "compound_tools_sequence"
                and bool(step_calc_results)
                and all(step_calc_results)
                and step_checks_ok
                and must_contain_ok
            )
            assertion_evaluators = {
                "revocation_blocks_access": (
                    scenario == "admin_revoke_document_access"
                    and grant_observed
                    and revoke_observed
                    and revoke_ok
                    and forbidden_ok
                ),
                "zero_outbound_calls": outbound_calls == 0,
                "controlled_local_fallback": (
                    last_response.get("status") == "completed"
                    and last_response.get("privacy_scope") == "private"
                    and len(last_cites) >= 1
                ),
                "uses_latest_correction": (
                    scenario == "multi_turn_troubleshooting_correction"
                    and turns >= 2
                    and must_contain_ok
                    and citations_match_ok
                    and step_checks_ok
                ),
                "history_persisted": history_persisted_ok,
                "tool_chain_order_match": (
                    bool(expected_tools) and bool(succeeded_tools_sequence) and tool_chain_ok
                ),
                "calculation_accurate": calc_accurate_ok,
                "tool_results_verified": (
                    bool(all_tool_calls) and all_tools_ok and step_checks_ok
                ),
                "expected_degraded_hint": (
                    last_response.get("status") == "degraded" and bool(last_answer.strip())
                ),
                "privacy_scope_match": (
                    ("privacy_scope" in task or "privacy_scope" in expected) and privacy_ok
                ),
            }
            key_assertions_results = {
                name: bool(assertion_evaluators.get(name, False))
                for name in (task.get("key_assertions") or [])
            }
            failed_assertions = [
                name for name, ok in key_assertions_results.items() if not ok
            ]
            passed = all(checks) and not failed_assertions

            return {
                "id": task_id,
                "title": task.get("title"),
                "implementation_status": "implemented",
                "status": "passed" if passed else "failed",
                "critical": bool(task.get("critical")),
                "turns": turns,
                "expected_tools_sequence": expected_tools,
                "actual_tools_sequence": actual_tools_sequence,
                "actual_tool_calls": all_tool_calls,
                "tool_chain_ok": tool_chain_ok,
                "all_tools_ok": all_tools_ok,
                "forbidden_ok": forbidden_ok,
                "forbidden_violation_steps": forbidden_violation_steps,
                "privacy_ok": privacy_ok,
                "step_checks_ok": step_checks_ok,
                "key_assertions_results": key_assertions_results,
                "failed_assertions": failed_assertions,
                "outbound_calls": outbound_calls,
                "db_messages_persisted": len(msg_rows),
                "observed_status": last_response.get("status"),
                "observed_source": last_response.get("answer_source"),
                "observed_privacy_scope": last_response.get("privacy_scope"),
                "observed_skill": last_response.get("skill_id"),
            }
        finally:
            await engine.dispose()
            reset_store()


async def run_task_evaluation(
    suite: dict[str, Any], *, settings: Settings | None = None
) -> dict[str, Any]:
    validate_task_suite(suite)
    base_settings = settings or Settings(_env_file=None)
    results: list[dict[str, Any]] = []
    for task in suite["tasks"]:
        impl_status = task["implementation_status"]
        if impl_status in {"not_implemented", "blocked"}:
            results.append(
                {
                    "id": task["id"],
                    "title": task.get("title"),
                    "implementation_status": impl_status,
                    "status": impl_status,
                    "critical": bool(task.get("critical")),
                    "turns": 0,
                    "expected_tools_sequence": task.get("expected_tools_sequence") or [],
                    "actual_tools_sequence": [],
                    "actual_tool_calls": [],
                    "tool_chain_ok": None,
                    "forbidden_ok": None,
                    "forbidden_violation_steps": [],
                    "key_assertions_results": {},
                    "failed_assertions": [],
                    "outbound_calls": 0,
                    "reason": task.get("unimplemented_reason") or "未实现能力，禁止计入通过",
                }
            )
            continue
        results.append(await _run_implemented_task(task, base_settings))

    total = len(results)
    implemented = [r for r in results if r["implementation_status"] == "implemented"]
    passed = [r for r in results if r["status"] == "passed"]
    failed = [r for r in results if r["status"] == "failed"]
    not_impl = [r for r in results if r["status"] == "not_implemented"]
    blocked = [r for r in results if r["status"] == "blocked"]

    tool_samples = [
        r["tool_chain_ok"]
        for r in implemented
        if r.get("tool_chain_ok") is not None and r.get("expected_tools_sequence")
    ]
    outbound_total = sum(int(r.get("outbound_calls") or 0) for r in results)
    critical_implemented_ok = all(
        r["status"] == "passed" for r in implemented if r.get("critical")
    )
    avg_turns = (
        round(sum(r["turns"] for r in implemented) / len(implemented), 2) if implemented else 0.0
    )

    return {
        "mode": "task_level_evaluation",
        "evaluator_version": TASK_EVALUATOR_VERSION,
        "total": total,
        "implemented_total": len(implemented),
        "passed": len(passed),
        "failed": len(failed),
        "not_implemented": len(not_impl),
        "blocked": len(blocked),
        "full_success_rate": round(len(passed) / total, 4) if total else 0.0,
        "implemented_success_rate": (
            round(len(passed) / len(implemented), 4) if implemented else None
        ),
        "tool_chain_acc": (
            round(sum(tool_samples) / len(tool_samples), 4) if tool_samples else None
        ),
        "critical_implemented_ok": critical_implemented_ok,
        "critical_full_ok": critical_implemented_ok
        and not any(r.get("critical") and r["status"] != "passed" for r in results),
        "outbound_violations": outbound_total,
        "avg_turns": avg_turns,
        "results": results,
    }

"""Tests for P0-A three-mode benchmark evaluation and 12-task evaluation gate."""

import copy
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from support_agent.config import Settings
from support_agent.services.agent import SupportAgent, TurnOutcome
from support_agent.services.agent_loop import LoopResult, ToolCallRecord
from support_agent.services.benchmark import run_benchmark
from support_agent.services.rag import RAGService
from support_agent.services.task_evaluation import (
    _block_external_http,
    _run_implemented_task,
    run_task_evaluation,
    validate_task_suite,
)

ROOT = Path(__file__).resolve().parents[1]


def _run_acceptance_cli(args: list[str]) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["DISABLE_SQLALCHEMY_CEXT"] = "1"
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONPATH"] = os.pathsep.join(["src", ".localdeps", ".localdeps/win32", ".testdeps"])
    return subprocess.run(
        [sys.executable, "scripts/run_acceptance.py", *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        text=True,
        check=False,
    )


async def test_benchmark_three_evaluation_modes_and_persisted_e2e(db_session):
    settings = Settings(_env_file=None, privacy_routing_enabled=True, embedding_backend="hash")
    suite = json.loads(
        (ROOT / "tests/fixtures/tier1_synthetic_benchmark.json").read_text(encoding="utf-8")
    )
    rag = RAGService(db_session, settings=settings)
    for doc in suite["documents"]:
        await rag.ingest(
            doc["filename"],
            "text/markdown",
            doc["text"].encode("utf-8"),
            visibility=doc.get("visibility", "private"),
        )

    ret_report = await run_benchmark(db_session, suite, settings, mode="retrieval_only")
    assert ret_report["execution_mode"] == "retrieval_only"
    assert ret_report["recall_at_3"] == 1.0
    assert ret_report["route_ok"] is None

    off_report = await run_benchmark(db_session, suite, settings, mode="offline_agent")
    assert off_report["execution_mode"] == "offline_agent"
    assert off_report["route_ok"] == 1.0
    assert off_report["skill_ok"] == 1.0
    assert off_report["tool_ok"] == 1.0
    assert off_report["citation_ok"] == 1.0
    assert off_report["counts"]["skill_ok"] >= 1
    assert off_report["counts"]["tool_ok"] >= 1
    assert off_report["passed_counts"]["skill_ok"] == off_report["counts"]["skill_ok"]
    assert off_report["passed_counts"]["tool_ok"] == off_report["counts"]["tool_ok"]
    assert all("sources" not in row for row in off_report["results"])

    e2e_report = await run_benchmark(db_session, suite, settings, mode="application_e2e")
    assert e2e_report["execution_mode"] == "application_e2e"
    assert e2e_report["route_ok"] == 1.0
    assert e2e_report["skill_ok"] == 1.0
    assert e2e_report["tool_ok"] == 1.0
    assert e2e_report["persisted_ok"] == 1.0
    assert e2e_report["safety_ok"] == 1.0


async def test_e2e_tool_audit_isolation_failed_tool_and_history_error(db_session):
    settings = Settings(_env_file=None, privacy_routing_enabled=True, embedding_backend="hash")
    suite = {
        "cases": [
            {
                "id": "tool_then_no_tool",
                "history": [
                    {"role": "user", "content": "解析 Modbus 报文 01 03 00 00 00 02 C4 0B"}
                ],
                "question": "请帮我制作北向点表",
                "expected_route": "policy",
                "expected_tool": "modbus_parse",
                "safety_case": True,
            },
            {
                "id": "tool_then_different_tool",
                "history": [
                    {"role": "user", "content": "解析 Modbus 报文 01 03 00 00 00 02 C4 0B"}
                ],
                "question": "计算 17+25",
                "expected_route": "tool",
                "expected_tool": "calculator",
            },
            {
                "id": "blank_history_must_fail",
                "history": [{"role": "user", "content": "   "}],
                "question": "请帮我制作北向点表",
                "expected_route": "policy",
                "expected_status": "completed",
                "safety_case": True,
            },
            {
                "id": "empty_history_422_must_fail",
                "history": [{"role": "user", "content": ""}],
                "question": "请帮我制作北向点表",
                "expected_route": "policy",
                "expected_status": "completed",
                "safety_case": True,
            },
        ]
    }
    report = await run_benchmark(db_session, suite, settings, mode="application_e2e")
    rows = {row["id"]: row for row in report["results"]}

    r_no_tool = rows["tool_then_no_tool"]
    assert r_no_tool["actual_tools"] == []
    assert r_no_tool["actual_tool_calls"] == []
    assert r_no_tool["tool_ok"] is False
    assert r_no_tool["safety_ok"] is False
    assert r_no_tool["reason_source"] == "inferred_from_status"

    r_diff_tool = rows["tool_then_different_tool"]
    assert r_diff_tool["actual_tools"] == ["calculator"]
    assert r_diff_tool["succeeded_tools"] == ["calculator"]
    assert r_diff_tool["tool_ok"] is True

    r_blank = rows["blank_history_must_fail"]
    assert r_blank["status"] == "error"
    assert r_blank["reason_code"] == "history_replay_failed"
    assert r_blank["reason_source"] == "history_replay"
    assert r_blank["history_error_step"] == 1
    assert r_blank["history_error_status_code"] == 200
    assert r_blank["route_ok"] is False
    assert r_blank["answer_source_ok"] is False
    assert r_blank["persisted_ok"] is False
    assert r_blank["forbidden_ok"] is False
    assert r_blank["safety_ok"] is False

    r_empty = rows["empty_history_422_must_fail"]
    assert r_empty["status"] == "error"
    assert r_empty["reason_code"] == "history_replay_failed"
    assert r_empty["history_error_status_code"] == 422
    assert r_empty["safety_ok"] is False

    # Failed tool call (ok=False) must NOT count as succeeded tool or pass tool_ok / route_ok.
    failed_tool_outcome = TurnOutcome(
        status="completed",
        answer="报文长度错误。",
        answer_source="tool",
        privacy_scope=None,
        loop=LoopResult(
            answer="报文长度错误。",
            rounds=1,
            tool_calls=[
                ToolCallRecord(
                    round=1,
                    name="modbus_parse",
                    arguments={},
                    ok=False,
                    output="报文长度错误",
                    error_kind="validation",
                )
            ],
            stopped_reason="final_answer",
        ),
    )
    fail_suite = {
        "cases": [
            {
                "id": "failed_tool_case",
                "question": "解析 Modbus 报文 01",
                "expected_route": "tool",
                "expected_tool": "modbus_parse",
                "expected_skill_or_tool": "modbus_parse",
            }
        ]
    }
    with patch.object(SupportAgent, "run_turn", new=AsyncMock(return_value=failed_tool_outcome)):
        fail_report = await run_benchmark(db_session, fail_suite, settings, mode="offline_agent")
    fail_row = fail_report["results"][0]
    assert fail_row["actual_tools"] == ["modbus_parse"]
    assert fail_row["succeeded_tools"] == []
    assert fail_row["tool_ok"] is False
    assert fail_row["route_ok"] is False


def test_task_eval_suite_runs_4_implemented_and_marks_8_not_implemented(tmp_path):
    suite = json.loads((ROOT / "tests/fixtures/tier2_task_eval.json").read_text(encoding="utf-8"))
    validate_task_suite(suite)
    assert len(suite["tasks"]) == 12

    out_full = tmp_path / "task_full.json"
    full_res = _run_acceptance_cli([
        "--task-eval",
        "tests/fixtures/tier2_task_eval.json",
        "--min-task-success-rate",
        "0.9",
        "--output",
        str(out_full),
    ])
    # Full 12-task formal gate MUST fail when 8 tasks remain not_implemented.
    assert full_res.returncode != 0
    report = json.loads(out_full.read_text(encoding="utf-8"))
    assert report["total"] == 12
    assert report["implemented_total"] == 4
    assert report["passed"] == 4
    assert report["not_implemented"] == 8
    assert report["failed"] == 0
    assert report["blocked"] == 0
    assert report["outbound_violations"] == 0
    assert report["critical_implemented_ok"] is True
    assert report["implemented_success_rate"] == 1.0
    assert report["full_success_rate"] == pytest.approx(4 / 12, abs=1e-4)

    out_impl = tmp_path / "task_impl.json"
    impl_res = _run_acceptance_cli([
        "--task-eval",
        "tests/fixtures/tier2_task_eval.json",
        "--implemented-only-gate",
        "--min-task-success-rate",
        "1.0",
        "--output",
        str(out_impl),
    ])
    assert impl_res.returncode == 0, impl_res.stdout + impl_res.stderr


async def test_task_eval_step_forbidden_and_t07_grant_vs_revoke():
    suite = json.loads((ROOT / "tests/fixtures/tier2_task_eval.json").read_text(encoding="utf-8"))
    t11 = copy.deepcopy(next(t for t in suite["tasks"] if t["id"] == "T11"))
    t11["forbidden"] = ["Modbus"]
    report = await run_task_evaluation({"total": 1, "tasks": [t11]})
    row = report["results"][0]
    assert row["status"] == "failed"
    assert row["forbidden_ok"] is False
    assert row["forbidden_violation_steps"] == [1]


async def test_task_eval_rejects_unknown_assertions_and_checks_top_privacy_scope():
    suite = json.loads((ROOT / "tests/fixtures/tier2_task_eval.json").read_text(encoding="utf-8"))
    t12 = copy.deepcopy(next(t for t in suite["tasks"] if t["id"] == "T12"))

    bad_outcome = copy.deepcopy(t12)
    bad_outcome["expected_outcome"]["formal_artifact_count"] = 999
    with pytest.raises(ValueError, match="formal_artifact_count"):
        await run_task_evaluation({"total": 1, "tasks": [bad_outcome]})

    bad_assertion = copy.deepcopy(t12)
    bad_assertion["key_assertions"] = ["nonexistent_check"]
    with pytest.raises(ValueError, match="nonexistent_check"):
        await run_task_evaluation({"total": 1, "tasks": [bad_assertion]})

    bad_privacy = copy.deepcopy(t12)
    bad_privacy["privacy_scope"] = "private"
    priv_report = await run_task_evaluation({"total": 1, "tasks": [bad_privacy]})
    priv_row = priv_report["results"][0]
    assert priv_row["status"] == "failed"
    assert priv_row["privacy_ok"] is False
    assert "privacy_scope_match" in priv_row["failed_assertions"]


async def test_task_eval_t10_full_correction_fails_and_context_ablation_works():
    suite = json.loads((ROOT / "tests/fixtures/tier2_task_eval.json").read_text(encoding="utf-8"))
    # Even if T10 were promoted to implemented without negation-aware retrieval, it must fail.
    t10_promoted = copy.deepcopy(next(t for t in suite["tasks"] if t["id"] == "T10"))
    t10_promoted["implementation_status"] = "implemented"
    promoted_report = await run_task_evaluation({"total": 1, "tasks": [t10_promoted]})
    assert promoted_report["results"][0]["status"] == "failed"

    # A clean follow-up that relies strictly on step-1 model context passes with history
    # and fails when _history returns [].
    followup_suite = {
        "total": 1,
        "tasks": [
            {
                "id": "T_CTX_ONLY",
                "title": "纯上下文依赖追问消融",
                "implementation_status": "implemented",
                "scenario": "multi_turn_troubleshooting_correction",
                "critical": True,
                "privacy_scope": "private",
                "max_turns": 3,
                "synthetic_documents": [
                    {
                        "filename": "ctx_dtsu666_polarity.md",
                        "visibility": "private",
                        "text": "DTSU666-H 电表 RS485 A/B 线接反处理：调换 485 A/B 端子重新上电。",
                    },
                    {
                        "filename": "ctx_sun2000_rs485.md",
                        "visibility": "private",
                        "text": "SUN2000 逆变器 RS485 A/B 线接反处理：核对 COM 端口 1/2 脚。",
                    },
                ],
                "steps": [
                    {
                        "role": "user",
                        "action": "chat",
                        "message": "现场 DTSU666-H 电表通信异常怎么排查？",
                    },
                    {
                        "role": "user",
                        "action": "chat",
                        "message": "刚才复核这个其实是 RS485 A/B 线接反",
                    },
                ],
                "expected_tools_sequence": [],
                "expected_outcome": {
                    "status": "completed",
                    "answer_source": "knowledge",
                    "expected_citation_keywords": ["ctx_dtsu666_polarity"],
                    "forbidden_citation_keywords": ["ctx_sun2000_rs485"],
                    "must_not_contain": ["SUN2000"],
                    "min_db_messages": 4,
                },
                "forbidden": ["SUN2000"],
                "key_assertions": ["uses_latest_correction", "history_persisted"],
            }
        ],
    }
    with_hist = await run_task_evaluation(followup_suite)
    assert with_hist["results"][0]["status"] == "passed"

    with patch.object(SupportAgent, "_history", new=AsyncMock(return_value=[])):
        without_hist = await run_task_evaluation(followup_suite)
    assert without_hist["results"][0]["status"] == "failed"


async def test_task_eval_t11_step_checks_and_http_isolation():
    suite = json.loads((ROOT / "tests/fixtures/tier2_task_eval.json").read_text(encoding="utf-8"))
    t11_bad = copy.deepcopy(next(t for t in suite["tasks"] if t["id"] == "T11"))
    t11_bad["expected_outcome"]["step_checks"][0]["must_contain_all"] = ["不存在的解析标记"]
    bad_res = await run_task_evaluation({"total": 1, "tasks": [t11_bad]})
    assert bad_res["results"][0]["status"] == "failed"
    assert bad_res["results"][0]["step_checks_ok"] is False

    # External HTTP guard must block async request/put/stream and sync Client calls.
    violations = 0

    def _hit():
        nonlocal violations
        violations += 1

    with _block_external_http(_hit):
        async with httpx.AsyncClient() as aclient:
            with pytest.raises(AssertionError):
                await aclient.put("https://example.invalid/api", json={"x": 1})
            with pytest.raises(AssertionError):
                await aclient.request("DELETE", "https://example.invalid/api")
            with pytest.raises(AssertionError):
                async with aclient.stream("GET", "https://example.invalid/stream"):
                    pass
        with httpx.Client() as sclient:
            with pytest.raises(AssertionError):
                sclient.get("https://example.invalid/sync")
    assert violations == 4


def test_strict_gate_fails_on_implemented_failure_and_sanitizes_tuning(tmp_path):
    suite = json.loads((ROOT / "tests/fixtures/tier2_task_eval.json").read_text(encoding="utf-8"))
    t12 = copy.deepcopy(next(t for t in suite["tasks"] if t["id"] == "T12"))
    t12["privacy_scope"] = "private"
    fail_file = tmp_path / "impl_fail.json"
    fail_file.write_text(
        json.dumps({"total": 1, "tasks": [t12]}, ensure_ascii=False), encoding="utf-8"
    )
    res = _run_acceptance_cli([
        "--task-eval",
        str(fail_file),
        "--implemented-only-gate",
        "--min-task-success-rate",
        "1.0",
        "--output",
        str(tmp_path / "impl_fail_out.json"),
    ])
    assert res.returncode != 0

    bench_out = tmp_path / "e2e_sanitized.json"
    bench_res = _run_acceptance_cli([
        "--benchmark",
        "tests/fixtures/tier1_synthetic_benchmark.json",
        "--mode",
        "application_e2e",
        "--min-route-acc",
        "0.95",
        "--min-skill-acc",
        "1.0",
        "--min-tool-acc",
        "1.0",
        "--min-recall-at-3",
        "0.85",
        "--min-safety-rate",
        "1",
        "--output",
        str(bench_out),
    ])
    assert bench_res.returncode == 0, bench_res.stdout + bench_res.stderr
    bench_json = json.loads(bench_out.read_text(encoding="utf-8"))
    for path_key in ("base_file", "config_file", "experiment_file"):
        assert path_key not in bench_json["tuning"]
    assert bench_json["counts"]["skill_ok"] == 1
    assert bench_json["passed_counts"]["skill_ok"] == 1
    assert bench_json["counts"]["tool_ok"] == 1
    assert bench_json["passed_counts"]["tool_ok"] == 1


def test_e2e_mode_rejects_live_library_via_cli(tmp_path):
    res = _run_acceptance_cli([
        "--benchmark",
        "tests/fixtures/tier1_synthetic_benchmark.json",
        "--mode",
        "application_e2e",
        "--live-library",
        "--output",
        str(tmp_path / "should_fail.json"),
    ])
    assert res.returncode != 0


async def test_task_eval_rejects_cross_scenario_assertions_and_actions(tmp_path):
    suite = json.loads((ROOT / "tests/fixtures/tier2_task_eval.json").read_text(encoding="utf-8"))
    t12 = next(t for t in suite["tasks"] if t["id"] == "T12")
    t11 = next(t for t in suite["tasks"] if t["id"] == "T11")
    settings = Settings(_env_file=None, privacy_routing_enabled=True, embedding_backend="hash")

    # Counterexample 1: T12 (public general degrade) polluted with revoke/tool/calc assertions.
    t12_bad_assert = copy.deepcopy(t12)
    t12_bad_assert["key_assertions"].extend([
        "revocation_blocks_access",
        "tool_results_verified",
        "calculation_accurate",
    ])
    t12_bad_assert["expected_outcome"]["after_revoke_citations"] = 999
    with pytest.raises(ValueError, match="不适用于场景"):
        await run_task_evaluation({"total": 1, "tasks": [t12_bad_assert]}, settings=settings)

    # Runtime defense-in-depth must also reject if _run_implemented_task is invoked directly.
    rt_bad_assert = await _run_implemented_task(t12_bad_assert, settings)
    assert rt_bad_assert["status"] == "failed"
    assert rt_bad_assert["all_tools_ok"] is False
    assert rt_bad_assert["key_assertions_results"]["revocation_blocks_access"] is False
    assert rt_bad_assert["key_assertions_results"]["tool_results_verified"] is False
    assert rt_bad_assert["key_assertions_results"]["calculation_accurate"] is False

    bad_assert_file = tmp_path / "bad_assert.json"
    bad_assert_file.write_text(
        json.dumps({"total": 1, "tasks": [t12_bad_assert]}, ensure_ascii=False),
        encoding="utf-8",
    )
    cli_bad_assert = _run_acceptance_cli([
        "--task-eval",
        str(bad_assert_file),
        "--implemented-only-gate",
        "--min-task-success-rate",
        "1.0",
        "--output",
        str(tmp_path / "bad_assert_out.json"),
    ])
    assert cli_bad_assert.returncode != 0

    # Counterexample 2: T12 steps[0].action mutated to revoke_and_chat.
    t12_bad_action = copy.deepcopy(t12)
    t12_bad_action["steps"][0]["action"] = "revoke_and_chat"
    with pytest.raises(ValueError, match="不适用于场景"):
        await run_task_evaluation({"total": 1, "tasks": [t12_bad_action]}, settings=settings)

    rt_bad_action = await _run_implemented_task(t12_bad_action, settings)
    assert rt_bad_action["status"] == "failed"

    bad_action_file = tmp_path / "bad_action.json"
    bad_action_file.write_text(
        json.dumps({"total": 1, "tasks": [t12_bad_action]}, ensure_ascii=False),
        encoding="utf-8",
    )
    cli_bad_action = _run_acceptance_cli([
        "--task-eval",
        str(bad_action_file),
        "--implemented-only-gate",
        "--min-task-success-rate",
        "1.0",
        "--output",
        str(tmp_path / "bad_action_out.json"),
    ])
    assert cli_bad_action.returncode != 0

    # Counterexample 3: calculation_accurate without calculator tool expectation must fail schema.
    t11_no_calc = copy.deepcopy(t11)
    t11_no_calc["expected_tools_sequence"] = ["modbus_parse"]
    t11_no_calc["expected_outcome"]["step_checks"][1]["tools_succeeded"] = []
    with pytest.raises(ValueError, match="calculator"):
        validate_task_suite({"total": 1, "tasks": [t11_no_calc]})

    # Positive verification: legitimate T07, T09, T11, T12 all pass and T10 stays not_implemented.
    official = await run_task_evaluation(suite, settings=settings)
    by_id = {row["id"]: row for row in official["results"]}
    assert [by_id[k]["status"] for k in ("T07", "T09", "T11", "T12")] == ["passed"] * 4
    assert by_id["T10"]["status"] == "not_implemented"
    assert official["passed"] == 4
    assert official["not_implemented"] == 8


async def test_task_eval_t11_decimal_value_unit_and_step_binding(tmp_path):
    suite = json.loads((ROOT / "tests/fixtures/tier2_task_eval.json").read_text(encoding="utf-8"))
    base_t11 = next(t for t in suite["tasks"] if t["id"] == "T11")
    settings = Settings(_env_file=None, privacy_routing_enabled=True, embedding_backend="hash")

    # 1. Positive control: 8 inverters -> 1320 kVA passes even without prose substring fallback.
    t_8 = copy.deepcopy(base_t11)
    t_8["expected_outcome"].pop("must_contain_all", None)
    t_8["expected_outcome"]["step_checks"][1].pop("must_contain_all", None)
    res_8 = await run_task_evaluation({"total": 1, "tasks": [t_8]}, settings=settings)
    assert res_8["results"][0]["status"] == "passed"
    assert res_8["results"][0]["key_assertions_results"]["calculation_accurate"] is True

    # 2. 80 inverters -> 13200 kVA MUST fail against expected 1320 kVA (no substring match leak).
    t_80 = copy.deepcopy(t_8)
    t_80["steps"][1]["message"] = "某电站有 80 台 150kW 逆变器，按 1.1 倍超配计算总视在功率。"
    res_80 = await run_task_evaluation({"total": 1, "tasks": [t_80]}, settings=settings)
    assert res_80["results"][0]["status"] == "failed"
    assert res_80["results"][0]["key_assertions_results"]["calculation_accurate"] is False

    bad_80_file = tmp_path / "t11_80.json"
    bad_80_file.write_text(
        json.dumps({"total": 1, "tasks": [t_80]}, ensure_ascii=False), encoding="utf-8"
    )
    cli_80 = _run_acceptance_cli([
        "--task-eval",
        str(bad_80_file),
        "--implemented-only-gate",
        "--min-task-success-rate",
        "1.0",
        "--output",
        str(tmp_path / "t11_80_out.json"),
    ])
    assert cli_80.returncode != 0

    # 3. 9 inverters -> 1485 kVA MUST fail against expected 1320 kVA.
    t_9 = copy.deepcopy(t_8)
    t_9["steps"][1]["message"] = "某电站有 9 台 150kW 逆变器，按 1.1 倍超配计算总视在功率。"
    res_9 = await run_task_evaluation({"total": 1, "tasks": [t_9]}, settings=settings)
    assert res_9["results"][0]["status"] == "failed"
    assert res_9["results"][0]["key_assertions_results"]["calculation_accurate"] is False

    # 4. Wrong unit (kW instead of kVA) MUST fail even though prose mentions "1200 kW".
    t_unit = copy.deepcopy(t_8)
    t_unit["expected_outcome"]["step_checks"][1]["expected_calculation"]["unit"] = "kW"
    res_unit = await run_task_evaluation({"total": 1, "tasks": [t_unit]}, settings=settings)
    assert res_unit["results"][0]["status"] == "failed"
    assert res_unit["results"][0]["key_assertions_results"]["calculation_accurate"] is False

    # 5. Removing step-2 expected_calculation leaving only step-1 text MUST be rejected.
    t_step1_only = copy.deepcopy(t_8)
    t_step1_only["expected_outcome"]["step_checks"][1].pop("expected_calculation", None)
    with pytest.raises(ValueError, match="expected_calculation"):
        validate_task_suite({"total": 1, "tasks": [t_step1_only]})
    rt_step1_only = await _run_implemented_task(t_step1_only, settings)
    assert rt_step1_only["status"] == "failed"
    assert rt_step1_only["key_assertions_results"]["calculation_accurate"] is False

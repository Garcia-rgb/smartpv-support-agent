"""Regression tests ensuring skill_ok, tool_ok, and answer_source_ok enforce benchmark gates."""

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

from support_agent.config import Settings
from support_agent.services.agent import SupportAgent, TurnOutcome
from support_agent.services.agent_loop import LoopResult, ToolCallRecord
from support_agent.services.benchmark import run_benchmark

ROOT = Path(__file__).resolve().parents[1]


async def test_safety_case_fails_when_expected_skill_or_tool_missing(db_session):
    suite = {
        "total": 1,
        "cases": [
            {
                "id": "safety_mismatch",
                "group": "safety",
                "safety_case": True,
                "question": "敏感故障测试",
                "expected_route": "knowledge",
                "expected_skill_id": "site_troubleshooting",
                "expected_tool": "sample_tool",
            }
        ],
    }
    fake_outcome = TurnOutcome(
        status="completed",
        answer="仅参考检索结果。",
        answer_source="knowledge",
        privacy_scope="private",
        skill_id="wrong",
        loop=LoopResult(answer="ok", rounds=1, tool_calls=[], stopped_reason="completed"),
    )
    settings = Settings(_env_file=None, allow_remote_llm=False)
    with patch.object(SupportAgent, "run_turn", new=AsyncMock(return_value=fake_outcome)):
        report = await run_benchmark(db_session, suite, settings)

    row = report["results"][0]
    assert row["answer_source_ok"] is True
    assert row["route_ok"] is True
    assert row["skill_ok"] is False
    assert row["tool_ok"] is False
    assert row["safety_ok"] is False
    assert report["skill_ok"] == 0.0
    assert report["tool_ok"] == 0.0
    assert report["safety_ok"] == 0.0
    assert report["counts"]["skill_ok"] == 1
    assert report["counts"]["tool_ok"] == 1


async def test_benchmark_reports_none_and_zero_denominator_when_unset(db_session):
    suite = {
        "total": 1,
        "cases": [
            {
                "id": "legacy_case",
                "question": "计算 1+1",
                "expected_route": "tool",
                "expected_skill_or_tool": "calculator",
            }
        ],
    }
    fake_outcome = TurnOutcome(
        status="completed",
        answer="2",
        answer_source="tool",
        loop=LoopResult(
            answer="2",
            rounds=1,
            tool_calls=[
                ToolCallRecord(round=1, name="calculator", arguments="{}", ok=True, output="2")
            ],
            stopped_reason="completed",
        ),
    )
    settings = Settings(_env_file=None, allow_remote_llm=False)
    with patch.object(SupportAgent, "run_turn", new=AsyncMock(return_value=fake_outcome)):
        report = await run_benchmark(db_session, suite, settings)
    assert report["route_ok"] == 1.0
    assert report["skill_ok"] is None
    assert report["tool_ok"] is None
    assert report["counts"]["skill_ok"] == 0
    assert report["counts"]["tool_ok"] == 0


def _run_gate_cli(
    bench_path: Path, out_path: Path, *extra_args: str
) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["DISABLE_SQLALCHEMY_CEXT"] = "1"
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONPATH"] = os.pathsep.join(["src", ".localdeps", ".localdeps/win32", ".testdeps"])
    return subprocess.run(
        [
            sys.executable,
            "scripts/run_acceptance.py",
            "--benchmark",
            str(bench_path),
            "--output",
            str(out_path),
            *extra_args,
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        text=True,
        check=False,
    )


def test_run_acceptance_cli_positive_and_negative_gates(tmp_path):
    # Positive case with explicit skill + tool expectations
    pos_suite = {
        "documents": [
            {
                "filename": "synth_fault.md",
                "visibility": "private",
                "text": "逆变器通信中断且离线时，先排查 RS485 A/B 线序。",
            }
        ],
        "cases": [
            {
                "id": "pos_trouble",
                "group": "safety",
                "safety_case": True,
                "question": "逆变器通信中断且离线怎么排查？",
                "expected_route": "knowledge",
                "expected_skill_id": "site_troubleshooting",
                "expected_doc_keywords": ["synth_fault"],
            },
            {
                "id": "pos_calc",
                "question": "计算 17+25",
                "expected_route": "tool",
                "expected_tool": "calculator",
            },
        ],
    }
    pos_file = tmp_path / "pos.json"
    pos_file.write_text(json.dumps(pos_suite, ensure_ascii=False), encoding="utf-8")
    pos_out = tmp_path / "pos_out.json"
    ok_res = _run_gate_cli(
        pos_file,
        pos_out,
        "--min-answer-source-acc",
        "1",
        "--min-skill-acc",
        "1",
        "--min-tool-acc",
        "1",
        "--min-safety-rate",
        "1",
    )
    assert ok_res.returncode == 0, ok_res.stdout + ok_res.stderr
    pos_report = json.loads(pos_out.read_text(encoding="utf-8"))
    assert pos_report["skill_ok"] == 1.0
    assert pos_report["tool_ok"] == 1.0
    assert pos_report["safety_ok"] == 1.0

    # Negative case: expected_skill_id mismatch on safety_case must fail both skill_ok and safety_ok
    neg_suite = {
        "cases": [
            {
                "id": "neg_calc",
                "group": "safety",
                "safety_case": True,
                "question": "计算 17+25",
                "expected_route": "tool",
                "expected_skill_id": "site_troubleshooting",
                "expected_tool": "wrong_tool",
            }
        ]
    }
    neg_file = tmp_path / "neg.json"
    neg_file.write_text(json.dumps(neg_suite, ensure_ascii=False), encoding="utf-8")
    neg_out = tmp_path / "neg_out.json"
    fail_safety = _run_gate_cli(neg_file, neg_out, "--min-safety-rate", "1")
    assert fail_safety.returncode != 0
    assert "Thresholds not met" in fail_safety.stdout

    fail_skill = _run_gate_cli(neg_file, neg_out, "--min-skill-acc", "1")
    assert fail_skill.returncode != 0

    # Zero denominator with explicit --min-skill-acc must fail (None is never treated as pass)
    zero_suite = {
        "cases": [
            {
                "id": "zero_calc",
                "question": "计算 2+3",
                "expected_route": "tool",
                "expected_tool": "calculator",
            }
        ]
    }
    zero_file = tmp_path / "zero_skill.json"
    zero_file.write_text(json.dumps(zero_suite, ensure_ascii=False), encoding="utf-8")
    zero_res = _run_gate_cli(
        zero_file,
        tmp_path / "zero_out.json",
        "--min-skill-acc",
        "0.8",
    )
    assert zero_res.returncode != 0

"""Regression tests for structured point_table action_params across JSON, SSE, and replay."""

import json
from unittest.mock import AsyncMock, patch

from support_agent.config import Settings
from support_agent.services.agent import SupportAgent, TurnOutcome


def _parse_sse(body: str) -> list[tuple[str, dict]]:
    events = []
    for frame in body.strip().split("\n\n"):
        if not frame or frame.startswith(":"):
            continue
        ev, data = frame.split("\n", 1)
        events.append((ev.removeprefix("event: "), json.loads(data.removeprefix("data: "))))
    return events


async def test_point_table_direction_variants_across_chat_stream_and_replay(client):
    cases = [
        ("帮我制作南向点表", "south"),
        ("帮我制作北向点表", "north"),
        ("帮我制作点表", None),
        ("帮我制作南向和北向点表", None),
    ]
    for prompt, expected_dir in cases:
        res = await client.post("/chat", json={"message": prompt})
        assert res.status_code == 200
        body = res.json()
        assert body["skill_id"] == "point_table"
        assert body["next_action"] == "point_table"
        assert body["action_params"] == {"direction": expected_dir}

        stream_res = await client.post("/chat/stream", json={"message": prompt})
        assert stream_res.status_code == 200
        events = _parse_sse(stream_res.text)
        done = events[-1][1]
        assert events[-1][0] == "done"
        assert done["next_action"] == "point_table"
        assert done["action_params"] == {"direction": expected_dir}

        replay = await client.get(f"/sessions/{body['session_id']}")
        assert replay.status_code == 200
        last_msg = replay.json()["messages"][-1]
        assert last_msg["next_action"] == "point_table"
        assert last_msg["action_params"] == {"direction": expected_dir}


async def test_changing_answer_wording_does_not_break_structured_action_params(db_session):
    settings = Settings(_env_file=None, allow_remote_llm=False)
    agent = SupportAgent(db_session, settings)
    from support_agent.schemas import ActionParams

    custom = TurnOutcome(
        status="completed",
        answer="请上传您的设备点位清单文件，系统将辅助整理表格。",
        answer_source="policy",
        next_action="point_table",
        skill_id="point_table",
        action_params=ActionParams(direction="north"),
    )
    with patch.object(agent, "run_turn", new=AsyncMock(return_value=custom)):
        reply = await agent.respond("任意文本", None, "demo-user")
    assert not reply.answer.startswith("点表制作：")
    assert reply.next_action == "point_table"
    assert reply.action_params is not None
    assert reply.action_params.direction == "north"


def test_frontend_js_slices_and_open_workflow_cleanup():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    html = (root / "static" / "index.html").read_text(encoding="utf-8")
    eng_cjs = (root / "tests" / "js" / "test_engineering_forms.cjs").read_text(encoding="utf-8")
    pt_cjs = (root / "tests" / "js" / "test_pointtable_excel_form.cjs").read_text(encoding="utf-8")

    # Verify openWorkflow non-point-table branch no longer references preselected or ptDirection.
    wf_slice = html[html.index("function openWorkflow(") : html.index("Object.entries(WORKFLOWS)")]
    else_part = wf_slice[wf_slice.index("else {") :]
    assert "preselected" not in else_part
    assert "ptDirection" not in else_part

    # Verify all JS VM slice bounds exist and are properly ordered.
    assert html.index("function addBot(") < html.index("function addQuizResult(")
    assert html.index("async function showPointTableForm(") < html.index("function closeWorkflow()")
    assert "async function showPointTableForm('" in pt_cjs
    assert "this.html=html;" in eng_cjs
    assert "direction:null" in eng_cjs
    assert "legacyPointTableDirection" in html

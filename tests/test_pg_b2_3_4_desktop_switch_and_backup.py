"""PG04-B2.3 + B2.4 R1: desktop PG isolation, switch/quarantine, rollback guard, and backups."""

from __future__ import annotations

import hashlib
import json
import os
import runpy
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from support_agent import models  # noqa: F401
from support_agent.config import Settings
from support_agent.db import Base
from support_agent.desktop_postgres import DesktopPostgresError
from support_agent.desktop_runtime import redact_desktop_text
from support_agent.desktop_switch import (
    OperationState,
    begin_operation,
    check_switch_preconditions,
    evaluate_desktop_startup_state,
    evaluate_rollback_safety,
    is_target_quarantined,
    load_operation_state,
    mark_operation_state,
    publish_runtime_pointer,
    quarantine_target,
    read_runtime_pointer,
    reconcile_unfinished_operation,
    recover_incomplete_publish,
    target_identity_key,
)
from support_agent.services.automatic_backup import automatic_backup
from support_agent.services.backups import BackupError, backup_path, list_backups
from support_agent.services.file_lock import file_lock
from support_agent.services.pg_continuous_backup import (
    PG_BACKUP_OWNER_TAG,
    list_pg_backups,
    load_pg_backup_state,
    run_pg_automatic_backup,
    spot_check_pg_registry,
)

ROOT = Path(__file__).resolve().parents[1]


def _full_baseline(
    *,
    messages: int = 2,
    content_digest: str | None = None,
    kb_sha: str | None = None,
) -> dict[str, Any]:
    counts = {name: 0 for name in Base.metadata.tables}
    counts["messages"] = messages
    return {
        "table_counts": counts,
        "content_digest": content_digest or ("a" * 64),
        "kb_manifest_sha256": kb_sha or ("b" * 64),
    }


def _bound_evidence(
    op_id: str,
    target: dict[str, Any],
    source_sha: str,
) -> dict[str, Any]:
    return {
        "operation_id": op_id,
        "target_key": target_identity_key(target),
        "source_sqlite_sha256": source_sha,
        "reconciliation_ok": True,
        "rag_permissions_ok": True,
        "backup_restore_verified": True,
        "app_readback_ok": True,
        "revoked_login_sessions": 0,
        "probe_session_rows": 0,
    }


def _bound_backup_ev(baseline: dict[str, Any]) -> dict[str, Any]:
    return {
        "batch_id": "pg-batch-r1r2-test",
        "manifest_sha256": "e" * 64,
        "restore_verified": True,
        "restored_kb_manifest_sha256": baseline["kb_manifest_sha256"],
        "restored_content_digest": baseline["content_digest"],
        "restored_table_count": len(Base.metadata.tables),
        "restored_table_counts": dict(baseline["table_counts"]),
    }


def _publish_v2(
    root: Path,
    operation_id: str,
    target: dict[str, Any],
    src_sha: str,
    baseline: dict[str, Any],
    **kwargs: Any,
) -> dict[str, Any]:
    backup_evidence = (
        kwargs.pop("backup_evidence")
        if "backup_evidence" in kwargs
        else _bound_backup_ev(baseline)
    )
    return publish_runtime_pointer(
        root,
        operation_id=operation_id,
        target_identity=target,
        source_sqlite_sha256=src_sha,
        source_wal_sha256=kwargs.pop("source_wal_sha256", "7" * 64),
        snapshot_sha256=kwargs.pop("snapshot_sha256", "8" * 64),
        switch_baseline=baseline,
        kb_runtime_relpath=kwargs.pop("kb_runtime_relpath", "kb_managed/kb-test"),
        backup_evidence=backup_evidence,
        verification_evidence=_bound_evidence(operation_id, target, src_sha),
        **kwargs,
    )


def _desktop_child_env(data_root: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        k: os.environ[k]
        for k in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATH", "PATHEXT", "TEMP", "TMP")
        if k in os.environ
    }
    env["SUPPORT_AGENT_DATA_DIR"] = str(data_root)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["DISABLE_SQLALCHEMY_CEXT"] = "1"
    env["PYTHONPATH"] = os.pathsep.join(
        [
            str(ROOT / "src"),
            str(ROOT / ".localdeps"),
            str(ROOT / ".localdeps" / "win32"),
            str(ROOT / ".localdeps" / "win32" / "lib"),
        ]
    )
    if extra:
        env.update(extra)
    return env


def _write_real_synthetic_batch(
    batch_dir: Path,
    batch_id: str,
    *,
    tag: str = "one",
    backend: str = "onnx",
    dimension: int = 512,
) -> dict[str, Any]:
    """Write a complete B2.2-valid PG batch (PGDMP dump + kb_files.zip + manifest)."""
    from support_agent.migrations_support import get_head_revision

    batch_dir.mkdir(parents=True, exist_ok=True)
    dump_bytes = b"PGDMP-SYNTHETIC-BATCH-" + tag.encode("utf-8")
    dump_path = batch_dir / "database.dump"
    dump_path.write_bytes(dump_bytes)

    kb_content = f"# 合成资料 {tag}\n".encode()
    kb_zip_path = batch_dir / "kb_files.zip"
    with zipfile.ZipFile(kb_zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manual.md", kb_content)
    kb_zip_bytes = kb_zip_path.read_bytes()

    counts = {name: 0 for name in Base.metadata.tables}
    manifest = {
        "owner_tag": PG_BACKUP_OWNER_TAG,
        "batch_id": batch_id,
        "alembic_revision": get_head_revision(),
        "embedding_backend": backend,
        "embedding_dimension": dimension,
        "embedding_signature": f"{backend}:{dimension}",
        "pg_dump_bytes": len(dump_bytes),
        "pg_dump_sha256": hashlib.sha256(dump_bytes).hexdigest(),
        "kb_zip_bytes": len(kb_zip_bytes),
        "kb_zip_sha256": hashlib.sha256(kb_zip_bytes).hexdigest(),
        "kb_file_count": 1,
        "kb_files": {
            "manual.md": {
                "size": len(kb_content),
                "sha256": hashlib.sha256(kb_content).hexdigest(),
            }
        },
        "db_table_counts": counts,
    }
    raw = json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
    (batch_dir / "batch_manifest.json").write_bytes(raw)
    return {**manifest, "manifest_sha256": hashlib.sha256(raw).hexdigest()}


def _synthetic_catalog_lister(dump_bytes: bytes) -> str:
    """Simulated pg_restore --list that accepts ONLY valid synthetic batch archives."""
    if not dump_bytes.startswith(b"PGDMP-SYNTHETIC-BATCH-"):
        raise RuntimeError("PG_BACKUP_ARCHIVE_CORRUPT")
    tables = sorted(set(Base.metadata.tables.keys()) | {"alembic_version"})
    lines = [
        f"{idx}; 1234 5678 TABLE DATA public {name} smartpv"
        for idx, name in enumerate(tables, start=1)
    ]
    return "\n".join(lines)


class _FakeEvent:
    def __init__(self) -> None:
        self._handlers: list[Any] = []
        self._is_set = False

    def __iadd__(self, fn: Any) -> _FakeEvent:
        self._handlers.append(fn)
        return self

    def is_set(self) -> bool:
        return self._is_set


def _run_headless_desktop(
    monkeypatch: pytest.MonkeyPatch,
    data_root: Path,
    pg_manager: Any = None,
) -> tuple[dict[str, Any], list[str], list[dict[str, str]]]:
    monkeypatch.setenv("SUPPORT_AGENT_DATA_DIR", str(data_root))
    monkeypatch.delenv("SUPPORT_AGENT_DESKTOP_PG", raising=False)
    monkeypatch.delenv("SUPPORT_AGENT_ALLOW_LEGACY_SQLITE", raising=False)
    html_pages: list[str] = []
    popen_envs: list[dict[str, str]] = []

    def _fake_popen(*_args: Any, **kwargs: Any) -> Any:
        popen_envs.append(dict(kwargs.get("env") or {}))
        proc = Mock()
        proc.pid = 424242
        proc.poll.return_value = None
        proc.wait.return_value = 0
        return proc

    window = SimpleNamespace(
        events=SimpleNamespace(loaded=_FakeEvent(), shown=_FakeEvent()),
        restore=Mock(),
        show=Mock(),
        load_url=Mock(),
        load_html=html_pages.append,
        evaluate_js=Mock(return_value=None),
    )

    def _fake_start(init_fn: Any, **_kwargs: Any) -> None:
        init_fn()

    fake_webview = SimpleNamespace(
        settings={},
        create_window=Mock(return_value=window),
        start=_fake_start,
    )
    monkeypatch.setitem(sys.modules, "webview", fake_webview)
    monkeypatch.setattr(subprocess, "Popen", _fake_popen)
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    prev_cwd = os.getcwd()
    try:
        module = runpy.run_path(str(ROOT / "scripts" / "start_desktop.py"))
        module["main"](pg_manager=pg_manager)
    finally:
        os.chdir(prev_cwd)
    startup = json.loads((data_root / ".desktop" / "startup.json").read_text("utf-8"))
    return startup, html_pages, popen_envs


@pytest.mark.parametrize(
    ("thinking", "agent_loop"),
    [("true", "true"), ("false", "false")],
)
def test_desktop_pg_preserves_unmanaged_dotenv_and_blocks_managed_overrides(
    tmp_path: Path,
    thinking: str,
    agent_loop: str,
) -> None:
    """Behavior 3 & 7fc5232: keep non-DB .env settings and block DB/dim/auto_create overrides."""
    kb_dir = (tmp_path / "synth_kb").resolve()
    kb_dir.mkdir()
    secret_pg_pw = "SYN_PG_PASS_SHOULD_NOT_LEAK_77"
    dotenv_text = "\n".join(
        [
            "ALLOW_REMOTE_LLM=true",
            "LLM_BASE_URL=https://example-synth.local/v1",
            "LLM_MODEL=synth-deepseek-v3",
            "LLM_API_KEY=synth-key-only-for-test",
            f"LLM_ENABLE_THINKING={thinking}",
            f"REMOTE_AGENT_LOOP_ENABLED={agent_loop}",
            f"KNOWLEDGE_BASE_DIR={kb_dir}",
            "PRIVACY_ROUTING_ENABLED=true",
            "APPROVED_REMOTE_PAYLOADS=[]",
            "DATABASE_URL=sqlite+aiosqlite:///./evil_override.db",
            "EMBEDDING_BACKEND=hash",
            "EMBEDDING_DIMENSION=384",
            "AUTO_CREATE_SCHEMA=true",
        ]
    )
    (tmp_path / ".env").write_text(dotenv_text, encoding="utf-8")

    managed_url = (
        f"postgresql+asyncpg://smartpv_synth:{secret_pg_pw}@127.0.0.1:54399/smartpv_desktop_test"
    )
    probe_code = (
        "import json, os\n"
        "from pathlib import Path\n"
        "from support_agent.config import Settings, get_settings\n"
        "from support_agent.desktop_runtime import install_desktop_pg_env_isolation\n"
        "install_desktop_pg_env_isolation(Settings, Path(os.environ['SUPPORT_AGENT_DATA_DIR']))\n"
        "get_settings.cache_clear()\n"
        "s = get_settings()\n"
        "print(json.dumps({\n"
        "  'database_url_prefix': s.database_url.split('://', 1)[0],\n"
        "  'embedding_backend': s.embedding_backend,\n"
        "  'vector_dimension': s.vector_dimension,\n"
        "  'auto_create_schema': s.auto_create_schema,\n"
        "  'llm_base_url': s.llm_base_url,\n"
        "  'llm_model': s.llm_model,\n"
        "  'has_llm_key': bool(s.llm_api_key),\n"
        "  'llm_enable_thinking': s.llm_enable_thinking,\n"
        "  'remote_agent_loop_enabled': s.remote_agent_loop_enabled,\n"
        "  'knowledge_base_dir': s.knowledge_base_dir,\n"
        "  'privacy_routing_enabled': s.privacy_routing_enabled,\n"
        "  'approved_remote_payloads': (\n"
        "      list(s.approved_remote_payloads)\n"
        "      if s.approved_remote_payloads is not None else None\n"
        "  ),\n"
        "  'llm_enabled': s.llm_enabled,\n"
        "}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-u", "-c", probe_code],
        cwd=str(tmp_path),
        env=_desktop_child_env(
            tmp_path,
            {
                "SUPPORT_AGENT_DESKTOP_PG": "1",
                "DATABASE_URL": managed_url,
                "AUTO_CREATE_SCHEMA": "false",
                "EMBEDDING_BACKEND": "onnx",
                "EMBEDDING_DIMENSION": "512",
            },
        ),
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert secret_pg_pw not in proc.stdout + proc.stderr
    payload = json.loads(proc.stdout.strip())
    assert payload["database_url_prefix"] == "postgresql+asyncpg"
    assert payload["embedding_backend"] == "onnx"
    assert payload["vector_dimension"] == 512
    assert payload["auto_create_schema"] is False
    assert payload["llm_base_url"] == "https://example-synth.local/v1"
    assert payload["llm_model"] == "synth-deepseek-v3"
    assert payload["has_llm_key"] is True
    assert payload["llm_enable_thinking"] is (thinking == "true")
    assert payload["remote_agent_loop_enabled"] is (agent_loop == "true")
    assert Path(payload["knowledge_base_dir"]).resolve() == kb_dir
    assert payload["privacy_routing_enabled"] is True
    assert payload["approved_remote_payloads"] == []
    assert payload["llm_enabled"] is False


def test_desktop_pg_defaults_thinking_and_agent_loop_off(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("LLM_MODEL=synth\n", encoding="utf-8")
    probe_code = (
        "import json, os\n"
        "from pathlib import Path\n"
        "from support_agent.config import Settings, get_settings\n"
        "from support_agent.desktop_runtime import install_desktop_pg_env_isolation\n"
        "install_desktop_pg_env_isolation(Settings, Path(os.environ['SUPPORT_AGENT_DATA_DIR']))\n"
        "get_settings.cache_clear()\n"
        "s = get_settings()\n"
        "print(json.dumps({"
        "'thinking': s.llm_enable_thinking, "
        "'loop': s.remote_agent_loop_enabled}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-u", "-c", probe_code],
        cwd=str(tmp_path),
        env=_desktop_child_env(
            tmp_path,
            {
                "SUPPORT_AGENT_DESKTOP_PG": "1",
                "DATABASE_URL": "postgresql+asyncpg://u:p@127.0.0.1:54399/d",
                "AUTO_CREATE_SCHEMA": "false",
                "EMBEDDING_BACKEND": "onnx",
                "EMBEDDING_DIMENSION": "512",
            },
        ),
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert json.loads(proc.stdout.strip()) == {"thinking": False, "loop": False}


def test_redact_desktop_text_strips_dsn_credentials() -> None:
    raw = "Error connecting to postgresql+asyncpg://user1:SuperSecret123@127.0.0.1:54399/db"
    redacted = redact_desktop_text(raw)
    assert "SuperSecret123" not in redacted
    assert "postgresql+asyncpg://***:***@" in redacted


def test_publish_runtime_pointer_rejects_missing_or_unbound_evidence(tmp_path: Path) -> None:
    """R1 blocking 2: empty sha, incomplete baseline, or unbound evidence cannot publish."""
    target = {
        "instance_id": "inst-e1",
        "volume_name": "vol-e1",
        "database_name": "db-e1",
        "embedding_backend": "onnx",
        "embedding_dimension": 512,
    }
    src_sha = "c" * 64
    baseline = _full_baseline()

    with pytest.raises(DesktopPostgresError) as exc1:
        _publish_v2(tmp_path, "op-none", target, "", _full_baseline())
    assert exc1.value.code == "DESKTOP_SWITCH_EVIDENCE_INVALID"

    with pytest.raises(DesktopPostgresError) as exc2:
        _publish_v2(
            tmp_path,
            "op-none",
            target,
            src_sha,
            {"table_counts": {"messages": 1}},
            backup_evidence=_bound_backup_ev(baseline),
        )
    assert exc2.value.code == "DESKTOP_SWITCH_EVIDENCE_INVALID"

    # Without an active operation matching operation_id, even full evidence is refused.
    with pytest.raises(DesktopPostgresError) as exc3:
        _publish_v2(tmp_path, "op-missing", target, src_sha, baseline)
    assert exc3.value.code == "DESKTOP_OPERATION_NOT_FOUND"


def test_persistent_operation_journal_quarantine_lock_and_empty_retry(tmp_path: Path) -> None:
    target = {
        "instance_id": "inst-a1",
        "volume_name": "vol-a1",
        "database_name": "db-a1",
        "embedding_backend": "onnx",
        "embedding_dimension": 512,
    }
    for kwargs, expected_code in (
        ({"has_pending_tasks": True}, "SWITCH_BLOCKED_PENDING_TASKS"),
        ({"has_unsent_drafts": True}, "SWITCH_BLOCKED_UNSENT_DRAFTS"),
        ({"source_writer_active": True}, "SWITCH_BLOCKED_SOURCE_ACTIVE"),
    ):
        with pytest.raises(DesktopPostgresError) as exc:
            check_switch_preconditions(**kwargs)
        assert exc.value.code == expected_code

    # Concurrent mutex lock rejects competing begin_operation
    lock_file = tmp_path / ".desktop" / "desktop-switch.lock"
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(lock_file):
        with pytest.raises(DesktopPostgresError) as busy_exc:
            begin_operation(tmp_path, kind="switch", target_identity=target, pid=999999)
        assert busy_exc.value.code == "DESKTOP_SWITCH_BUSY"

    op = begin_operation(tmp_path, kind="restore", target_identity=target, pid=999999)
    res_local = reconcile_unfinished_operation(
        tmp_path,
        pid_alive_fn=lambda _pid: True,
        active_pg_writers_fn=lambda _t: 0,
        inspect_target_empty_fn=lambda _t: True,
    )
    assert res_local["decision"] == "wait_in_flight"
    assert not res_local["can_retry"]
    assert not res_local["can_publish"]
    assert not res_local["auto_delete_volume"]

    res_pg = reconcile_unfinished_operation(
        tmp_path,
        pid_alive_fn=lambda _pid: False,
        active_pg_writers_fn=lambda _t: 2,
        inspect_target_empty_fn=lambda _t: True,
    )
    assert res_pg["decision"] == "wait_in_flight"
    assert res_pg["reason_code"] == "PG_WRITER_STILL_ACTIVE"

    mark_operation_state(tmp_path, op["operation_id"], OperationState.COMMITTED_UNCONFIRMED)
    res_committed = reconcile_unfinished_operation(
        tmp_path,
        pid_alive_fn=lambda _pid: False,
        active_pg_writers_fn=lambda _t: 0,
        inspect_target_empty_fn=lambda _t: False,
    )
    assert res_committed["decision"] == "quarantined"
    assert not res_committed["can_publish"]
    assert not res_committed["can_retry"]
    assert not res_committed["auto_delete_volume"]
    assert is_target_quarantined(tmp_path, target)

    # Fresh target with zero writers allows empty retry, then publishes with bound evidence.
    root2 = tmp_path / "root2"
    target2 = {
        **target,
        "instance_id": "inst-b2",
        "volume_name": "vol-b2",
        "database_name": "db-b2",
    }
    begin_operation(root2, kind="migrate", target_identity=target2, pid=999998)
    retry_res = reconcile_unfinished_operation(
        root2,
        pid_alive_fn=lambda _pid: False,
        active_pg_writers_fn=lambda _t: 0,
        inspect_target_empty_fn=lambda _t: True,
    )
    assert retry_res["decision"] == "retry_allowed"

    op2 = begin_operation(root2, kind="switch", target_identity=target2)
    src_sha = "d" * 64
    pointer = _publish_v2(root2, op2["operation_id"], target2, src_sha, _full_baseline(messages=3))
    assert pointer["mode"] == "postgres"
    assert pointer["schema_version"] == 2
    assert read_runtime_pointer(root2)["target_identity"]["instance_id"] == "inst-b2"

    (root2 / ".desktop" / "runtime-pointer.json").write_text("{corrupt-json", encoding="utf-8")
    with pytest.raises(DesktopPostgresError) as corr_exc:
        read_runtime_pointer(root2)
    assert corr_exc.value.code == "DESKTOP_POINTER_CORRUPTED"


def test_start_desktop_blocks_quarantined_lost_pointer_and_allows_never_switched(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R1 blocking 3: quarantined or lost pointer NEVER spawns Popen or enables legacy SQLite."""
    target = {
        "instance_id": "inst-q1",
        "volume_name": "vol-q1",
        "database_name": "db-q1",
        "embedding_backend": "onnx",
        "embedding_dimension": 512,
    }
    matching_ep = SimpleNamespace(**target)

    # 1. Published then quarantined same identity -> 0 Popen, DESKTOP_TARGET_QUARANTINED
    root_q = tmp_path / "pub_then_q"
    op = begin_operation(root_q, kind="switch", target_identity=target)
    src_sha = "1" * 64
    _publish_v2(root_q, op["operation_id"], target, src_sha, _full_baseline())
    quarantine_target(root_q, target, reason_code="TEST_QUARANTINE")
    fake_mgr = Mock()
    fake_mgr.ensure_ready.return_value = matching_ep
    startup_q, html_q, envs_q = _run_headless_desktop(monkeypatch, root_q, pg_manager=fake_mgr)
    assert startup_q["stage"] == "failed"
    assert startup_q["error_code"] == "DESKTOP_TARGET_QUARANTINED"
    assert envs_q == []
    assert html_q and "数据库未就绪" in html_q[-1]

    # 2. Remove pointer while quarantine record stays -> 0 Popen, NEVER legacy SQLite fallback!
    (root_q / ".desktop" / "runtime-pointer.json").unlink()
    startup_lp, _html_lp, envs_lp = _run_headless_desktop(monkeypatch, root_q, pg_manager=None)
    assert startup_lp["stage"] == "failed"
    assert startup_lp["error_code"] == "DESKTOP_POINTER_MISSING_AFTER_SWITCH"
    assert envs_lp == []

    # 3. Clean never-switched directory -> legacy SQLite allowed explicitly
    root_clean = tmp_path / "never_switched"
    root_clean.mkdir()
    mode, ptr = evaluate_desktop_startup_state(root_clean, env_requests_pg=False)
    assert mode == "never_switched" and ptr is None


def test_start_desktop_rejects_corrupted_and_mismatched_pointer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root_corrupt = tmp_path / "corrupt"
    (root_corrupt / ".desktop").mkdir(parents=True)
    (root_corrupt / ".desktop" / "runtime-pointer.json").write_text("{bad-json", encoding="utf-8")
    startup_c, html_c, envs_c = _run_headless_desktop(monkeypatch, root_corrupt, pg_manager=Mock())
    assert startup_c["stage"] == "failed"
    assert startup_c["error_code"] == "DESKTOP_POINTER_CORRUPTED"
    assert envs_c == []
    assert html_c and "数据库未就绪" in html_c[-1] and "重试" in html_c[-1]

    root_mismatch = tmp_path / "mismatch"
    (root_mismatch / "kb_managed" / "kb-test").mkdir(parents=True)
    target = {
        "instance_id": "expected-inst",
        "volume_name": "expected-vol",
        "database_name": "expected-db",
        "embedding_backend": "onnx",
        "embedding_dimension": 512,
    }
    op = begin_operation(root_mismatch, kind="switch", target_identity=target)
    src_sha = "2" * 64
    _publish_v2(root_mismatch, op["operation_id"], target, src_sha, _full_baseline())
    fake_mgr = Mock()
    fake_mgr.ensure_ready.return_value = SimpleNamespace(
        instance_id="other-inst",
        volume_name="other-vol",
        database_name="other-db",
        embedding_backend="onnx",
        embedding_dimension=512,
    )
    startup_m, html_m, envs_m = _run_headless_desktop(
        monkeypatch, root_mismatch, pg_manager=fake_mgr
    )
    assert startup_m["stage"] == "failed"
    assert startup_m["error_code"] == "DESKTOP_POINTER_IDENTITY_MISMATCH"
    assert envs_m == []
    assert html_m and "数据库未就绪" in html_m[-1] and "重试" in html_m[-1]


def test_rollback_guard_requires_complete_evidence_and_detects_all_mutations() -> None:
    """R1 blocking 3: empty/incomplete evidence, same-count mutation, and KB change all block."""
    # Empty or missing digest -> blocked
    assert evaluate_rollback_safety({}, {})["reason_code"] == "ROLLBACK_EVIDENCE_INCOMPLETE"
    assert (
        evaluate_rollback_safety(
            {"table_counts": {"messages": 1}},
            {"table_counts": {"messages": 1}},
        )["reason_code"]
        == "ROLLBACK_EVIDENCE_INCOMPLETE"
    )
    base = _full_baseline(messages=4, content_digest="a" * 64, kb_sha="b" * 64)
    assert evaluate_rollback_safety(base, base)["safe_to_repoint_old_sqlite"] is True

    # Missing one side's digest -> blocked
    no_digest = {**base, "content_digest": ""}
    assert (
        evaluate_rollback_safety(base, no_digest)["reason_code"]
        == "ROLLBACK_EVIDENCE_INCOMPLETE"
    )

    # Count changed -> blocked
    count_changed = _full_baseline(messages=5, content_digest="c" * 64, kb_sha="b" * 64)
    res_cnt = evaluate_rollback_safety(base, count_changed)
    assert res_cnt["safe_to_repoint_old_sqlite"] is False
    assert res_cnt["reason_code"] == "NEW_WRITES_DETECTED"
    assert res_cnt["changed_tables"] == ["messages"]

    # Same row count but mutated body/owner/attachment digest -> blocked
    content_changed = _full_baseline(messages=4, content_digest="d" * 64, kb_sha="b" * 64)
    res_mut = evaluate_rollback_safety(base, content_changed)
    assert res_mut["safe_to_repoint_old_sqlite"] is False
    assert res_mut["reason_code"] == "CONTENT_MUTATED_DETECTED"

    # KB manifest mutated -> blocked
    kb_changed = _full_baseline(messages=4, content_digest="a" * 64, kb_sha="e" * 64)
    res_kb = evaluate_rollback_safety(base, kb_changed)
    assert res_kb["safe_to_repoint_old_sqlite"] is False
    assert res_kb["reason_code"] == "KB_MUTATED_DETECTED"


def test_pg_backup_rejects_empty_manifest_persists_corruption_and_handles_faults(
    tmp_path: Path,
) -> None:
    """R1 blocking 4: mandatory integrity check, persistent corruption exclusion, and dry-run."""
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    legacy_zip = backup_dir / "backup-2026-12-20T00-00-00Z-deadbeef.zip"
    with zipfile.ZipFile(legacy_zip, "w") as zf:
        zf.writestr("manifest.json", '{"format": 1, "kind": "automatic", "files": {}}')

    settings = Settings(
        _env_file=None,
        database_url="postgresql+asyncpg://u:p@127.0.0.1:54399/d",
        backup_dir=str(backup_dir),
        embedding_backend="onnx",
        embedding_dimension=512,
        automatic_backup_enabled=True,
        automatic_backup_interval_hours=24,
        automatic_backup_keep=1,
    )
    assert list_backups(settings) == []
    with pytest.raises(BackupError):
        backup_path(settings, legacy_zip.name)

    # Without pg_dump or registered container, automatic_backup fails cleanly (never ok).
    real_attempt = automatic_backup(settings, force=True)
    assert real_attempt["status"] == "failed"
    assert real_attempt["alert"] is True
    assert list_backups(settings) == []

    # Empty JSON manifest creator WITHOUT custom verifier MUST fail!
    def _empty_creator(batch_dir: Path, batch_id: str) -> dict[str, Any]:
        batch_dir.mkdir(parents=True, exist_ok=True)
        (batch_dir / "batch_manifest.json").write_text("{}", encoding="utf-8")
        return {"batch_id": batch_id}

    fake_res = run_pg_automatic_backup(settings, batch_creator=_empty_creator, force=True)
    assert fake_res["status"] == "failed"
    assert fake_res["alert"] is True
    assert list_backups(settings) == []

    # Real B2.2-valid batches with controlled clock & dry-run retention
    now = [1_700_000_000.0]
    first = run_pg_automatic_backup(
        settings,
        batch_creator=lambda d, bid: _write_real_synthetic_batch(d, bid, tag="one"),
        clock=lambda: now[0],
        retention_dry_run=True,
        force=True,
        archive_lister=_synthetic_catalog_lister,
    )
    assert first["status"] == "ok"
    first_id = first["backup"]
    first_listed = list_pg_backups(
        backup_dir,
        archive_lister=_synthetic_catalog_lister,
        require_archive_catalog=True,
    )
    assert first_listed[0]["integrity_verified"] is True
    assert first_listed[0]["restore_verified"] is False

    # Fake PGDMP-only archive with valid SHA-256 MUST fail catalog validation!
    fake_pgdmp_res = run_pg_automatic_backup(
        settings,
        batch_creator=lambda d, bid: _write_real_synthetic_batch(d, bid, tag="fake"),
        clock=lambda: now[0] + 10.0,
        retention_dry_run=True,
        force=True,
        archive_lister=lambda _b: "; empty catalog without TABLE DATA",
    )
    assert fake_pgdmp_res["status"] == "failed"
    assert fake_pgdmp_res["primary_error"] == "PG_BACKUP_ARCHIVE_INVALID"
    assert [item["batch_id"] for item in list_backups(settings)] == [first_id]

    now[0] += 3600.0
    assert (
        run_pg_automatic_backup(
            settings,
            batch_creator=lambda d, bid: _write_real_synthetic_batch(d, bid, tag="skip"),
            clock=lambda: now[0],
            archive_lister=_synthetic_catalog_lister,
        )["status"]
        == "not_due"
    )

    with file_lock(backup_dir / "pg-automatic.lock"):
        assert (
            run_pg_automatic_backup(
                settings,
                batch_creator=lambda d, bid: _write_real_synthetic_batch(d, bid, tag="busy"),
                clock=lambda: now[0] + 90_000.0,
                archive_lister=_synthetic_catalog_lister,
            )["status"]
            == "busy"
        )

    now[0] += 90_000.0
    second = run_pg_automatic_backup(
        settings,
        batch_creator=lambda d, bid: _write_real_synthetic_batch(d, bid, tag="two"),
        clock=lambda: now[0],
        retention_dry_run=True,
        archive_lister=_synthetic_catalog_lister,
    )
    assert second["status"] == "ok"
    second_id = second["backup"]
    assert second["prune_candidates"] == [first_id]
    assert second["pruned"] == []
    assert len(list_backups(settings)) == 2

    # Combined fault 1: KB mutation + cleanup failure preserves primary error & last good batch.
    second_ts = now[0]

    def _mutated_kb_creator(batch_dir: Path, _batch_id: str) -> dict[str, Any]:
        batch_dir.mkdir(parents=True, exist_ok=True)
        raise RuntimeError("KB_DIRECTORY_MUTATED: changed")

    now[0] += 90_000.0
    fault1 = run_pg_automatic_backup(
        settings,
        batch_creator=_mutated_kb_creator,
        clock=lambda: now[0],
        cleanup_fn=lambda _d: (_ for _ in ()).throw(OSError("disk busy")),
        archive_lister=_synthetic_catalog_lister,
    )
    assert fault1["status"] == "failed"
    assert fault1["primary_error"] == "KB_DIRECTORY_MUTATED"
    assert fault1["cleanup_status"] == "CLEANUP_FAILED"
    assert fault1["last_good_batch"]["batch_id"] == second_id

    # Combined fault 2: corrupt latest batch, trigger not_due directly WITHOUT manual spot check!
    (backup_dir / second_id / "database.dump").write_bytes(b"CORRUPTED")
    now[0] = second_ts + 60.0
    not_due_after_corrupt = run_pg_automatic_backup(
        settings,
        batch_creator=lambda d, bid: _write_real_synthetic_batch(d, bid, tag="skip2"),
        clock=lambda: now[0],
        archive_lister=_synthetic_catalog_lister,
    )
    assert not_due_after_corrupt["status"] == "not_due"
    assert not_due_after_corrupt["alert"] is True
    assert not_due_after_corrupt["last_good_batch"]["batch_id"] == first_id
    remaining = list_backups(settings)
    assert [item["batch_id"] for item in remaining] == [first_id]

    spot = spot_check_pg_registry(backup_dir, archive_lister=_synthetic_catalog_lister)
    assert spot["ok"] is False
    assert spot["corrupt_count"] == 1
    assert spot["last_good_batch"]["batch_id"] == first_id
    persisted_state = load_pg_backup_state(backup_dir)
    assert persisted_state["last_good_batch"]["batch_id"] == first_id
    assert persisted_state["alert"] is True


def test_r2_blocking2_op_target_binding_minimal_pointer_and_publish_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 blocking 2: strict op/target binding, reject minimal/manifest-only, recover crash."""
    target_a = {
        "instance_id": "inst-a",
        "volume_name": "vol-a",
        "database_name": "db-a",
        "embedding_backend": "onnx",
        "embedding_dimension": 512,
    }
    target_b = {
        "instance_id": "inst-b",
        "volume_name": "vol-b",
        "database_name": "db-b",
        "embedding_backend": "onnx",
        "embedding_dimension": 512,
    }
    src_sha = "f" * 64
    base = _full_baseline()

    # 1. Cross-target publish with same op_id MUST fail.
    r_cross = tmp_path / "cross"
    op_a = begin_operation(r_cross, kind="switch", target_identity=target_a)
    with pytest.raises(DesktopPostgresError) as exc_target:
        _publish_v2(r_cross, op_a["operation_id"], target_b, src_sha, base)
    assert exc_target.value.code == "DESKTOP_OPERATION_TARGET_MISMATCH"

    # Non-switch kind MUST fail.
    r_kind = tmp_path / "kind"
    op_k = begin_operation(r_kind, kind="migrate", target_identity=target_a)
    with pytest.raises(DesktopPostgresError) as exc_kind:
        _publish_v2(r_kind, op_k["operation_id"], target_a, src_sha, base)
    assert exc_kind.value.code == "DESKTOP_OPERATION_KIND_MISMATCH"

    # Non-IN_PROGRESS state MUST fail.
    mark_operation_state(r_kind, op_k["operation_id"], OperationState.COMMITTED_UNCONFIRMED)
    op_s_root = tmp_path / "state"
    op_s = begin_operation(op_s_root, kind="switch", target_identity=target_a)
    mark_operation_state(op_s_root, op_s["operation_id"], OperationState.COMMITTED_UNCONFIRMED)
    with pytest.raises(DesktopPostgresError) as exc_state:
        _publish_v2(op_s_root, op_s["operation_id"], target_a, src_sha, base)
    assert exc_state.value.code == "DESKTOP_OPERATION_STATE_INVALID"

    # 2. Minimal pointer (mode + target_identity only) rejected with 0 Popen.
    r_min = tmp_path / "minimal"
    (r_min / ".desktop").mkdir(parents=True)
    (r_min / ".desktop" / "runtime-pointer.json").write_text(
        json.dumps({"mode": "postgres", "target_identity": target_a}),
        encoding="utf-8",
    )
    with pytest.raises(DesktopPostgresError) as exc_min:
        read_runtime_pointer(r_min)
    assert exc_min.value.code == "DESKTOP_POINTER_CORRUPTED"
    fake_mgr = Mock()
    fake_mgr.ensure_ready.return_value = SimpleNamespace(**target_a)
    startup_min, _h_min, envs_min = _run_headless_desktop(monkeypatch, r_min, pg_manager=fake_mgr)
    assert startup_min["stage"] == "failed"
    assert startup_min["error_code"] == "DESKTOP_POINTER_CORRUPTED"
    assert envs_min == []

    # 3. Valid pointer with missing or mismatched switch_completed_record rejected with 0 Popen.
    r_rec = tmp_path / "bad_record"
    op_r = begin_operation(r_rec, kind="switch", target_identity=target_a)
    _publish_v2(r_rec, op_r["operation_id"], target_a, src_sha, base)
    st_path = r_rec / ".desktop" / "pg-operation-state.json"
    st_data = json.loads(st_path.read_text(encoding="utf-8"))
    st_data["switch_completed_record"] = None
    st_path.write_text(json.dumps(st_data), encoding="utf-8")
    with pytest.raises(DesktopPostgresError) as exc_miss_rec:
        evaluate_desktop_startup_state(r_rec, env_requests_pg=True)
    assert exc_miss_rec.value.code == "DESKTOP_SWITCH_RECORD_MISSING"
    startup_mr, _h_mr, envs_mr = _run_headless_desktop(monkeypatch, r_rec, pg_manager=fake_mgr)
    assert startup_mr["error_code"] == "DESKTOP_SWITCH_RECORD_MISSING"
    assert envs_mr == []

    st_data["switch_completed_record"] = {
        "operation_id": "op-other",
        "target_identity": target_b,
    }
    st_path.write_text(json.dumps(st_data), encoding="utf-8")
    with pytest.raises(DesktopPostgresError) as exc_mis_rec:
        evaluate_desktop_startup_state(r_rec, env_requests_pg=True)
    assert exc_mis_rec.value.code == "DESKTOP_SWITCH_RECORD_MISMATCH"

    # 4. Manifest-only & desktop_switch crash-before-begin vs B2.1 managed compat.
    r_man = tmp_path / "manifest_only"
    (r_man / ".desktop").mkdir(parents=True)
    (r_man / ".desktop" / "postgres-instance.json").write_text(
        json.dumps({"initialized": True, "origin": "desktop_switch"}),
        encoding="utf-8",
    )
    with pytest.raises(DesktopPostgresError) as exc_unv:
        evaluate_desktop_startup_state(r_man, env_requests_pg=False)
    assert exc_unv.value.code == "DESKTOP_UNVERIFIED_INSTANCE_PRESENT"
    startup_unv, _h_u, envs_unv = _run_headless_desktop(monkeypatch, r_man, pg_manager=None)
    assert startup_unv["error_code"] == "DESKTOP_UNVERIFIED_INSTANCE_PRESENT"
    assert envs_unv == []

    with pytest.raises(DesktopPostgresError) as exc_inc:
        evaluate_desktop_startup_state(r_man, env_requests_pg=True)
    assert exc_inc.value.code == "DESKTOP_SWITCH_INCOMPLETE"
    startup_inc, _h_i, envs_inc = _run_headless_desktop(monkeypatch, r_man, pg_manager=fake_mgr)
    assert startup_inc["error_code"] == "DESKTOP_SWITCH_INCOMPLETE"
    assert envs_inc == []

    # B2.1 managed instance compatibility preserved when env explicitly requests PG.
    (r_man / ".desktop" / "postgres-instance.json").write_text(
        json.dumps({"initialized": True, "origin": "b2_1_managed"}),
        encoding="utf-8",
    )
    assert evaluate_desktop_startup_state(r_man, env_requests_pg=True) == ("postgres", None)

    # 5. Crash after pointer write -> blocked until recover_incomplete_publish finalizes.
    r_crash = tmp_path / "crash_publish"
    op_c = begin_operation(r_crash, kind="switch", target_identity=target_a)
    with pytest.raises(RuntimeError, match="SIMULATED_CRASH_AFTER_POINTER_WRITE"):
        _publish_v2(
            r_crash,
            op_c["operation_id"],
            target_a,
            src_sha,
            base,
            _crash_after_pointer_write=True,
        )
    startup_cr, _h_c, envs_cr = _run_headless_desktop(monkeypatch, r_crash, pg_manager=fake_mgr)
    assert startup_cr["error_code"] == "DESKTOP_PUBLISH_INCOMPLETE"
    assert envs_cr == []

    rec = recover_incomplete_publish(r_crash)
    assert rec["status"] == "finalized"
    assert rec["operation_id"] == op_c["operation_id"]
    after_state = load_operation_state(r_crash)
    assert after_state["pending_publish_record"] is None
    assert after_state["active_operation"] is None
    assert after_state["switch_completed_record"]["operation_id"] == op_c["operation_id"]
    mode_ok, ptr_ok = evaluate_desktop_startup_state(
        r_crash,
        resolved_endpoint=SimpleNamespace(**target_a),
        env_requests_pg=True,
    )
    assert mode_ok == "postgres" and ptr_ok is not None

    # Conflict between pending_publish_record and pointer quarantines target.
    r_conf = tmp_path / "conflict_publish"
    op_cf = begin_operation(r_conf, kind="switch", target_identity=target_a)
    _publish_v2(r_conf, op_cf["operation_id"], target_a, src_sha, base)
    cf_path = r_conf / ".desktop" / "pg-operation-state.json"
    cf_data = json.loads(cf_path.read_text(encoding="utf-8"))
    cf_data["pending_publish_record"] = {
        "schema_version": 2,
        "record_ref": {
            "operation_id": "op-conflicting",
            "target_identity": target_b,
            "source_sqlite_sha256": "9" * 64,
        },
    }
    cf_path.write_text(json.dumps(cf_data), encoding="utf-8")
    with pytest.raises(DesktopPostgresError) as exc_q:
        recover_incomplete_publish(r_conf)
    assert exc_q.value.code == "DESKTOP_TARGET_QUARANTINED"
    assert is_target_quarantined(r_conf, target_b)

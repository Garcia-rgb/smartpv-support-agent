"""PG04-B2.3+B2.4 design modules 2 & 3 (no-Docker): freeze, barriers, v2 record & crash exit."""

from __future__ import annotations

import asyncio
import copy
import json
import os
import runpy
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from support_agent import models  # noqa: F401
from support_agent.db import Base
from support_agent.desktop_postgres import DesktopPostgresError
from support_agent.desktop_runtime import filter_unmanaged_dotenv_values
from support_agent.desktop_switch import (
    MANAGED_KB_OWNER_TAG,
    SWITCH_RECORD_SCHEMA_VERSION,
    _hold_sqlite_write_reservation,
    _source_sqlite_fingerprint,
    acquire_desktop_instance_lock,
    begin_operation,
    build_switch_record_ref,
    compute_switch_record_digest,
    evaluate_desktop_startup_state,
    evaluate_rollback_safety,
    execute_desktop_sqlite_to_pg_switch,
    inspect_desktop_switch_state,
    load_operation_state,
    publish_runtime_pointer,
    read_runtime_pointer,
    recover_incomplete_publish,
    resolve_managed_kb_dir,
    target_identity_key,
)
from support_agent.sqlite_pg_migration import compute_kb_manifest_sha256, scan_kb_directory

ROOT = Path(__file__).resolve().parents[1]


def _target(suffix: str = "1") -> dict:
    return {
        "instance_id": f"inst-{suffix}",
        "volume_name": f"vol-{suffix}",
        "database_name": f"db-{suffix}",
        "embedding_backend": "onnx",
        "embedding_dimension": 512,
        "embedding_signature": "onnx:512",
    }


def _baseline(kb_sha: str | None = None, content_digest: str | None = None) -> dict:
    return {
        "table_counts": {k: 0 for k in Base.metadata.tables},
        "content_digest": content_digest or ("a" * 64),
        "kb_manifest_sha256": kb_sha or ("b" * 64),
    }


def _evidence(op_id: str, target: dict, src_sha: str) -> dict:
    return {
        "operation_id": op_id,
        "target_key": target_identity_key(target),
        "source_sqlite_sha256": src_sha,
        "reconciliation_ok": True,
        "rag_permissions_ok": True,
        "backup_restore_verified": True,
        "app_readback_ok": True,
        "revoked_login_sessions": 0,
        "probe_session_rows": 0,
    }


def _backup_ev(base: dict) -> dict:
    return {
        "batch_id": "pg-batch-v2-test",
        "manifest_sha256": "c" * 64,
        "restore_verified": True,
        "restored_kb_manifest_sha256": base["kb_manifest_sha256"],
        "restored_content_digest": base["content_digest"],
        "restored_table_count": len(Base.metadata.tables),
        "restored_table_counts": dict(base["table_counts"]),
    }


def _publish_v2(root: Path, target: dict, src_sha: str = "1" * 64, **kwargs) -> dict:
    op = begin_operation(root, kind="switch", target_identity=target)
    kb_sha = kwargs.pop("kb_sha", "b" * 64)
    base = kwargs.pop("switch_baseline", _baseline(kb_sha=kb_sha))
    return publish_runtime_pointer(
        root,
        operation_id=op["operation_id"],
        target_identity=target,
        source_sqlite_sha256=src_sha,
        source_wal_sha256=kwargs.pop("source_wal_sha256", "2" * 64),
        snapshot_sha256=kwargs.pop("snapshot_sha256", "3" * 64),
        switch_baseline=base,
        kb_runtime_relpath=kwargs.pop("kb_runtime_relpath", "kb_managed/kb-v2"),
        backup_evidence=kwargs.pop("backup_evidence", _backup_ev(base)),
        verification_evidence=_evidence(op["operation_id"], target, src_sha),
        **kwargs,
    )


class _FakeEvent:
    def __init__(self) -> None:
        self._handlers: list = []

    def __iadd__(self, fn):
        self._handlers.append(fn)
        return self

    def is_set(self) -> bool:
        return False


def _run_start_desktop_zero_popen(
    monkeypatch: pytest.MonkeyPatch,
    data_root: Path,
    pg_manager=None,
) -> tuple[dict, list]:
    monkeypatch.setenv("SUPPORT_AGENT_DATA_DIR", str(data_root))
    monkeypatch.delenv("SUPPORT_AGENT_DESKTOP_PG", raising=False)
    monkeypatch.delenv("SUPPORT_AGENT_ALLOW_LEGACY_SQLITE", raising=False)
    popen_calls: list = []
    window = SimpleNamespace(
        events=SimpleNamespace(loaded=_FakeEvent(), shown=_FakeEvent()),
        restore=Mock(),
        show=Mock(),
        load_url=Mock(),
        load_html=Mock(),
        evaluate_js=Mock(return_value=None),
    )
    fake_webview = SimpleNamespace(
        settings={},
        create_window=Mock(return_value=window),
        start=lambda init_fn, **_kw: init_fn(),
    )
    monkeypatch.setitem(sys.modules, "webview", fake_webview)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: popen_calls.append((a, kw)))
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    prev_cwd = os.getcwd()
    try:
        mod = runpy.run_path(str(ROOT / "scripts" / "start_desktop.py"))
        mod["main"](pg_manager=pg_manager)
    finally:
        os.chdir(prev_cwd)
    startup = json.loads((data_root / ".desktop" / "startup.json").read_text("utf-8"))
    return startup, popen_calls


def test_v2_record_mutation_matrix_and_v1_rejection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every single pointer field and journal ref field mutation (incl. source sha) stops."""
    root = tmp_path / "v2_matrix"
    target = _target("m1")
    ptr = _publish_v2(root, target)
    assert ptr["schema_version"] == SWITCH_RECORD_SCHEMA_VERSION
    assert ptr["record_digest"] == compute_switch_record_digest(ptr)

    # Normal start succeeds (even with matching endpoint on a DIFFERENT port).
    ep_other_port = SimpleNamespace(**target, port=59999)
    dec_ok = inspect_desktop_switch_state(root, resolved_endpoint=ep_other_port)
    assert dec_ok.action == "start_postgres"

    ptr_file = root / ".desktop" / "runtime-pointer.json"
    st_file = root / ".desktop" / "pg-operation-state.json"
    orig_ptr = json.loads(ptr_file.read_text("utf-8"))
    orig_st = json.loads(st_file.read_text("utf-8"))

    # 1. Mutate EVERY top-level field of pointer independently -> ALWAYS stop + 0 Popen!
    for key in list(orig_ptr.keys()):
        bad = copy.deepcopy(orig_ptr)
        bad[key] = 99 if isinstance(bad[key], int) else ("f" * 64 if key != "mode" else "sqlite")
        ptr_file.write_text(json.dumps(bad), encoding="utf-8")
        dec = inspect_desktop_switch_state(root)
        assert dec.action == "stop", f"pointer mutation on {key} was NOT stopped"

    # Restore valid pointer, mutate EVERY field of switch_completed_record incl. source sha!
    ptr_file.write_text(json.dumps(orig_ptr), encoding="utf-8")
    for key in list(orig_st["switch_completed_record"].keys()):
        bad_st = copy.deepcopy(orig_st)
        if key == "target_identity":
            bad_st["switch_completed_record"][key]["instance_id"] = "tampered-inst"
        else:
            bad_st["switch_completed_record"][key] = (
                99 if isinstance(bad_st["switch_completed_record"][key], int) else "9" * 64
            )
        st_file.write_text(json.dumps(bad_st), encoding="utf-8")
        dec = inspect_desktop_switch_state(root)
        assert dec.action == "stop", f"journal ref mutation on {key} was NOT stopped"

    # Specifically verify source_sqlite_sha256 mutation via start_desktop.main() -> 0 Popen!
    bad_src = copy.deepcopy(orig_st)
    bad_src["switch_completed_record"]["source_sqlite_sha256"] = "2" * 64
    st_file.write_text(json.dumps(bad_src), encoding="utf-8")
    startup, popens = _run_start_desktop_zero_popen(monkeypatch, root, pg_manager=Mock())
    assert startup["stage"] == "failed"
    assert startup["error_code"] == "DESKTOP_SWITCH_RECORD_MISMATCH"
    assert popens == []

    # Old v1 pointer explicitly rejected with DESKTOP_POINTER_VERSION_UNSUPPORTED.
    st_file.write_text(json.dumps(orig_st), encoding="utf-8")
    v1_ptr = copy.deepcopy(orig_ptr)
    v1_ptr["schema_version"] = 1
    ptr_file.write_text(json.dumps(v1_ptr), encoding="utf-8")
    with pytest.raises(DesktopPostgresError) as exc_v1:
        read_runtime_pointer(root)
    assert exc_v1.value.code == "DESKTOP_POINTER_VERSION_UNSUPPORTED"


def test_real_subprocess_abrupt_exit_at_each_publish_stage_and_idempotent_recovery(
    tmp_path: Path,
) -> None:
    """Real child process os._exit() after intent, pointer, and completed stages."""
    child_code = """
import json, os, sys
from pathlib import Path
from support_agent.desktop_switch import _atomic_write_json as put
stage = int(sys.argv[1])
root = Path(sys.argv[2])
pending_state, pointer, done_state = json.loads(sys.stdin.read())
put(root / ".desktop" / "pg-operation-state.json", pending_state)
if stage == 1:
    os._exit(41)
put(root / ".desktop" / "runtime-pointer.json", pointer)
if stage == 2:
    os._exit(42)
put(root / ".desktop" / "pg-operation-state.json", done_state)
os._exit(43)
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join([str(ROOT / "src"), str(ROOT / ".localdeps")])

    for stage, expected_action in ((1, "stop"), (2, "recoverable_publish"), (3, "start_postgres")):
        root = tmp_path / f"exit_stage_{stage}"
        root.mkdir()
        seed_root = tmp_path / f"seed_{stage}"
        target = _target(f"s{stage}")
        pointer = _publish_v2(seed_root, target)
        op_id = pointer["operation_id"]
        ref = build_switch_record_ref(pointer)
        pending_state = {
            "schema_version": 2,
            "active_operation": {
                "operation_id": op_id,
                "kind": "switch",
                "state": "in_progress",
                "pid": 999999,
                "target_identity": target,
            },
            "pending_publish_record": {
                "schema_version": 2,
                "record_ref": ref,
                "previous_pointer_ref": None,
                "started_at": pointer["switched_at"],
            },
            "switch_completed_record": None,
            "quarantined_targets": {},
            "history": [],
        }
        done_state = {
            "schema_version": 2,
            "active_operation": None,
            "pending_publish_record": None,
            "switch_completed_record": ref,
            "quarantined_targets": {},
            "history": [],
        }
        proc = subprocess.run(
            [sys.executable, "-B", "-c", child_code, str(stage), str(root)],
            input=json.dumps([pending_state, pointer, done_state]),
            env=env,
            text=True,
            encoding="utf-8",
            timeout=20,
            check=False,
        )
        assert proc.returncode == 40 + stage
        dec = inspect_desktop_switch_state(root)
        assert dec.action == expected_action

        if stage == 1:
            rec = recover_incomplete_publish(root)
            assert rec["status"] == "rolled_back_intent"
            assert not (root / ".desktop" / "runtime-pointer.json").exists()
        elif stage == 2:
            rec1 = recover_incomplete_publish(root)
            assert rec1["status"] == "finalized"
            rec2 = recover_incomplete_publish(root)
            assert rec2["status"] == "already_finalized"
            assert inspect_desktop_switch_state(root).action == "start_postgres"
        elif stage == 3:
            assert recover_incomplete_publish(root)["status"] == "already_finalized"


def test_intent_crash_preserves_old_pointer(tmp_path: Path) -> None:
    """Crash after writing Phase-1 intent when an old v2 pointer exists keeps old pointer intact."""
    root = tmp_path / "old_ptr_safe"
    old_target = _target("old")
    old_ptr = _publish_v2(root, old_target, src_sha="1" * 64)
    new_target = _target("new")
    op_new = begin_operation(root, kind="switch", target_identity=new_target)
    new_base = _baseline(kb_sha="d" * 64)
    with pytest.raises(RuntimeError, match="SIMULATED_CRASH_AFTER_INTENT"):
        publish_runtime_pointer(
            root,
            operation_id=op_new["operation_id"],
            target_identity=new_target,
            source_sqlite_sha256="4" * 64,
            source_wal_sha256="5" * 64,
            snapshot_sha256="6" * 64,
            switch_baseline=new_base,
            kb_runtime_relpath="kb_managed/kb-new",
            backup_evidence=_backup_ev(new_base),
            verification_evidence=_evidence(op_new["operation_id"], new_target, "4" * 64),
            _crash_after_stage="intent",
        )
    assert inspect_desktop_switch_state(root).action == "stop"
    rec = recover_incomplete_publish(root)
    assert rec["status"] == "rolled_back_intent" and rec["old_pointer_preserved"] is True
    assert read_runtime_pointer(root)["record_digest"] == old_ptr["record_digest"]


def test_wal_reservation_cross_process_instance_lock_and_wal_only_mutation(tmp_path: Path) -> None:
    """Separate BEGIN IMMEDIATE blocks concurrent writers & WAL-only change is detected."""
    db_path = tmp_path / "wal_src.db"
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA wal_autocheckpoint=0;")
    conn.execute("CREATE TABLE notes (v TEXT);")
    conn.commit()
    conn.close()

    writer = sqlite3.connect(db_path, timeout=0)
    try:
        with acquire_desktop_instance_lock(tmp_path):
            # Cross-process instance.lock must be held!
            probe = (
                "from pathlib import Path; import sys; "
                "from support_agent.services.file_lock import file_lock\n"
                "try:\n"
                f" with file_lock(Path({str(tmp_path / '.desktop' / 'instance.lock')!r})): pass\n"
                "except OSError: raise SystemExit(17)\n"
            )
            env = os.environ.copy()
            env["PYTHONPATH"] = os.pathsep.join([str(ROOT / "src"), str(ROOT / ".localdeps")])
            assert (
                subprocess.run([sys.executable, "-B", "-c", probe], env=env, timeout=10).returncode
                == 17
            )
            with _hold_sqlite_write_reservation(db_path) as locked:
                assert locked is True
                fp_before = _source_sqlite_fingerprint(db_path)
                with pytest.raises(sqlite3.OperationalError, match="locked"):
                    writer.execute("INSERT INTO notes VALUES ('blocked')")
                assert _source_sqlite_fingerprint(db_path) == fp_before
        # After release, WAL-only write leaves main hash unchanged while WAL hash changes.
        writer.execute("INSERT INTO notes VALUES ('after-release')")
        writer.commit()
        fp_after = _source_sqlite_fingerprint(db_path)
        assert fp_after[0] == fp_before[0]
        assert fp_after[1] != fp_before[1]
    finally:
        writer.close()


@pytest.mark.parametrize("mutation_kind", ["same_len_edit", "delete", "add", "rename"])
def test_kb_mutation_during_readback_blocks_publish_and_cleans_frozen_copy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutation_kind: str,
) -> None:
    """Any KB change (edit/delete/add/rename) before publish blocks and leaves old pointer safe."""
    import support_agent.services.pg_continuous_backup as pg_bk
    import support_agent.sqlite_pg_migration as mig

    root = tmp_path / f"kb_mut_{mutation_kind}"
    root.mkdir()
    src_db = root / "source.db"
    kb = root / "knowledge_base"
    kb.mkdir()
    kb_file = kb / "manual.md"
    kb_file.write_bytes(b"ORIGINAL-BYTES-0001")

    # Seed empty 18-table WAL SQLite source.
    async def _mk_db() -> None:
        from sqlalchemy.engine import URL as SA_URL
        from sqlalchemy.ext.asyncio import create_async_engine

        url = SA_URL.create("sqlite+aiosqlite", database=str(src_db.resolve()))
        eng = create_async_engine(url)
        async with eng.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await eng.dispose()

    asyncio.run(_mk_db())
    c = sqlite3.connect(src_db)
    c.execute("PRAGMA journal_mode=WAL;")
    c.close()

    monkeypatch.setenv("SYNTH_V2_PW", "pw-synth")
    monkeypatch.setenv("SYNTH_V2_OT", "ot-synth")
    spec = {
        "username": "u",
        "password_env": "SYNTH_V2_PW",
        "unauthorized_username": "o",
        "unauthorized_password_env": "SYNTH_V2_OT",
        "conv_id": "c1",
        "expected_message_ids": ["m1"],
        "authorized_user_id": "u1",
        "unauthorized_user_id": "u2",
        "restricted_doc_id": "d1",
        "disabled_chunk_id": "ck1",
        "rag_queries": ["绝缘"],
        "probe_vectors_by_query": {"绝缘": {"dim": 512, "values": {"0": 0.5}}},
    }
    ep = SimpleNamespace(
        instance_id="i-kbm",
        volume_name="v-kbm",
        database_name="d-kbm",
        embedding_backend="onnx",
        embedding_dimension=512,
        embedding_signature="onnx:512",
        render_url=lambda: "postgresql+asyncpg://127.0.0.1:1/d-kbm",
    )
    mgr = Mock()
    mgr.initialize_instance.return_value = ep
    counts = {k: 0 for k in Base.metadata.tables}
    init_kb_sha = compute_kb_manifest_sha256(scan_kb_directory(kb))

    monkeypatch.setattr(mig, "migrate_dataset_to_pg_url", AsyncMock())
    monkeypatch.setattr(
        mig,
        "verify_pg_against_expected",
        AsyncMock(return_value={"ok": True, "table_counts": counts}),
    )
    monkeypatch.setattr(
        mig,
        "read_pg_canonical_dataset",
        AsyncMock(return_value={k: [] for k in Base.metadata.tables}),
    )
    monkeypatch.setattr(
        mig,
        "verify_rag_and_permissions",
        AsyncMock(
            return_value={
                "top2_by_query": [["ck1"]],
                "authorized_sees_restricted_doc": True,
                "unauthorized_sees_restricted_doc": False,
                "disabled_chunk_visible": False,
            }
        ),
    )
    monkeypatch.setattr(
        pg_bk,
        "create_switch_candidate_backup",
        Mock(
            return_value={
                "status": "candidate_created",
                "candidate": {
                    "batch_id": "b1",
                    "manifest_sha256": "c" * 64,
                    "created_at": "2026-12-29T00:00:00+00:00",
                },
            }
        ),
    )
    from support_agent.sqlite_pg_migration import compute_canonical_content_digest

    empty_canon = {k: [] for k in Base.metadata.tables}
    empty_digest = compute_canonical_content_digest(empty_canon)
    monkeypatch.setattr(
        pg_bk,
        "verify_switch_candidate_restore",
        Mock(
            return_value={
                "ok": True,
                "batch_id": "b1",
                "manifest_sha256": "c" * 64,
                "table_count": len(Base.metadata.tables),
                "db_table_counts": dict(counts),
                "restored_content_digest": empty_digest,
                "restored_kb_manifest_sha256": init_kb_sha,
            }
        ),
    )

    def _mutate_on_readback(_ep, _recon) -> bool:
        if mutation_kind == "same_len_edit":
            raw = kb_file.read_bytes()
            kb_file.write_bytes(raw[:-1] + b"X")
        elif mutation_kind == "delete":
            kb_file.unlink()
        elif mutation_kind == "add":
            (kb / "extra.md").write_bytes(b"new")
        elif mutation_kind == "rename":
            kb_file.rename(kb / "manual_renamed.md")
        return True

    with pytest.raises(DesktopPostgresError) as exc:
        asyncio.run(
            execute_desktop_sqlite_to_pg_switch(
                root,
                source_sqlite_path=src_db,
                kb_dir=kb,
                verify_spec=spec,
                pg_manager=mgr,
                app_readback_verifier=_mutate_on_readback,
            )
        )
    assert exc.value.code == "KB_MUTATED_DURING_SWITCH"
    assert not (root / ".desktop" / "runtime-pointer.json").exists()
    assert load_operation_state(root)["quarantined_targets"]
    # Unpublished frozen KB copy MUST be cleaned up.
    assert not (root / "kb_managed").exists() or list((root / "kb_managed").iterdir()) == []


def test_insufficient_disk_space_refuses_before_creating_resources(tmp_path: Path) -> None:
    root = tmp_path / "low_disk"
    root.mkdir()
    src = root / "s.db"
    src.write_bytes(b"0" * 1024)
    kb = root / "kb"
    kb.mkdir()
    (kb / "m.md").write_bytes(b"1" * 1024)
    mgr = Mock()
    with pytest.raises(DesktopPostgresError) as exc:
        asyncio.run(
            execute_desktop_sqlite_to_pg_switch(
                root,
                source_sqlite_path=src,
                kb_dir=kb,
                verify_spec={},
                pg_manager=mgr,
                disk_usage_fn=lambda _p: SimpleNamespace(free=10),
            )
        )
    assert exc.value.code == "SWITCH_INSUFFICIENT_DISK_SPACE"
    mgr.initialize_instance.assert_not_called()


def test_managed_kb_dir_locks_dotenv_and_resolves_safely(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Unswitched runtime keeps KNOWLEDGE_BASE_DIR from .env.
    monkeypatch.delenv("SUPPORT_AGENT_MANAGED_KB_DIR", raising=False)
    assert "KNOWLEDGE_BASE_DIR" in filter_unmanaged_dotenv_values(
        {"KNOWLEDGE_BASE_DIR": "/x", "DATABASE_URL": "sqlite:///a"}
    )
    # Switched runtime locks KNOWLEDGE_BASE_DIR out of .env overrides.
    monkeypatch.setenv("SUPPORT_AGENT_MANAGED_KB_DIR", str(tmp_path / "kb_managed" / "kb-1"))
    assert "KNOWLEDGE_BASE_DIR" not in filter_unmanaged_dotenv_values(
        {"KNOWLEDGE_BASE_DIR": "/evil", "LLM_MODEL": "ok"}
    )
    assert "LLM_MODEL" in filter_unmanaged_dotenv_values(
        {"KNOWLEDGE_BASE_DIR": "/evil", "LLM_MODEL": "ok"}
    )

    good_kb = tmp_path / "kb_managed" / "kb-1"
    good_kb.mkdir(parents=True)
    (tmp_path / "kb_managed" / ".kb-1.owner.json").write_text(
        json.dumps(
            {
                "owner_tag": MANAGED_KB_OWNER_TAG,
                "kb_runtime_relpath": "kb_managed/kb-1",
                "kb_manifest_sha256": "b" * 64,
                "operation_id": "op-kb1",
            }
        ),
        encoding="utf-8",
    )
    ptr = {
        "operation_id": "op-kb1",
        "kb_evidence": {
            "kb_runtime_relpath": "kb_managed/kb-1",
            "kb_manifest_sha256": "b" * 64,
            "kb_owner_tag": MANAGED_KB_OWNER_TAG,
        },
    }
    assert resolve_managed_kb_dir(tmp_path, ptr) == good_kb.resolve()

    for bad_rel in ("../escape", ".", "kb_managed/kb-other"):
        bad_ptr = {
            "operation_id": "op-kb1",
            "kb_evidence": {"kb_runtime_relpath": bad_rel, "kb_manifest_sha256": "b" * 64},
        }
        with pytest.raises(DesktopPostgresError) as exc:
            resolve_managed_kb_dir(tmp_path, bad_ptr)
        assert exc.value.code == "DESKTOP_KB_RUNTIME_MISSING"

    # Rollback guard still rejects new writes while normal startup ignores live writes.
    base = _baseline(content_digest="a" * 64, kb_sha="b" * 64)
    new_stats = copy.deepcopy(base)
    new_stats["table_counts"]["messages"] = 1
    new_stats["content_digest"] = "f" * 64
    assert evaluate_rollback_safety(base, new_stats)["reason_code"] == "NEW_WRITES_DETECTED"
    root = tmp_path / "live_ok"
    _publish_v2(root, _target("live"))
    assert evaluate_desktop_startup_state(root)[0] == "postgres"

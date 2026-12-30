"""PG04-B2.5: Local desktop PostgreSQL switch, recovery point, routing & rollback tests."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import runpy
import secrets
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy import pool
from sqlalchemy.ext.asyncio import create_async_engine

from support_agent.desktop_local_switch import (
    apply_local_desktop_switch,
    check_local_desktop_rollback,
    create_persistent_recovery_point,
    execute_local_desktop_rollback,
    preflight_local_desktop_switch,
    recover_local_desktop_switch,
    trial_restore_recovery_point,
)
from support_agent.desktop_postgres import (
    DesktopPostgresError,
    DesktopPostgresManager,
    destroy_managed_instance,
)
from support_agent.desktop_switch import (
    evaluate_desktop_startup_state,
    inspect_desktop_switch_state,
    load_operation_state,
    quarantine_target,
    read_runtime_pointer,
)
from support_agent.services.auth import hash_password
from support_agent.services.pg_continuous_backup import load_pg_backup_registry

ROOT = Path(__file__).resolve().parents[1]
LOCAL_SWITCH_CLI = ROOT / "scripts" / "switch_local_desktop_pg.py"
ISOLATED_SWITCH_CLI = ROOT / "scripts" / "switch_desktop_pg.py"
START_DESKTOP_SCRIPT = ROOT / "scripts" / "start_desktop.py"


class _FakeWebviewEvent:
    def __init__(self) -> None:
        self.callbacks: list[Any] = []
        self._set = True

    def __iadd__(self, cb: Any) -> _FakeWebviewEvent:
        self.callbacks.append(cb)
        return self

    def is_set(self) -> bool:
        return self._set


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _make_synth_probe_backend(dim: int = 512) -> Any:
    """Explicitly labeled synthetic embedding double for isolated offline tests only."""
    vec = [0.0] * dim
    vec[0] = 0.85
    vec[1] = 0.25
    vec[dim - 1] = 0.1

    class _SynthOnnx512Double:
        name = "onnx"
        signature = f"onnx:{dim}"
        semantic_trust_floor = 1.0

        async def embed_async(self, texts: list[str]) -> list[list[float]]:
            return [list(vec) for _ in texts]

    return _SynthOnnx512Double()


def _outside_temp_dir(prefix: str = "smartpv-b25-rp-") -> Path:
    return Path(tempfile.mkdtemp(prefix=prefix))


def _run_headless_start_desktop(
    data_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    pg_manager: Any = None,
    after_ready_callback: Any = None,
) -> dict[str, Any]:
    """Run real scripts/start_desktop.py main() with headless webview double & real server."""
    monkeypatch.setenv("SUPPORT_AGENT_DATA_DIR", str(data_root))
    monkeypatch.delenv("SUPPORT_AGENT_DESKTOP_PG", raising=False)
    monkeypatch.delenv("SUPPORT_AGENT_ALLOW_LEGACY_SQLITE", raising=False)
    module = runpy.run_path(str(START_DESKTOP_SCRIPT))
    scope = module["main"].__globals__
    html_pages: list[str] = []
    window = SimpleNamespace(
        events=SimpleNamespace(loaded=_FakeWebviewEvent(), shown=_FakeWebviewEvent()),
        load_url=Mock(),
        load_html=html_pages.append,
        restore=Mock(),
        show=Mock(),
    )
    observed: dict[str, Any] = {"window": window, "html_pages": html_pages, "after_ready": None}

    def fake_start(initialize: Any, **_kwargs: Any) -> None:
        for cb in window.events.shown.callbacks:
            cb()
        initialize()
        if after_ready_callback is not None and window.load_url.called:
            base_url = window.load_url.call_args.args[0].split("/?")[0]
            observed["after_ready"] = after_ready_callback(base_url)

    monkeypatch.setitem(scope, "DATA_ROOT", data_root.resolve())
    monkeypatch.setitem(
        sys.modules,
        "webview",
        SimpleNamespace(settings={}, create_window=Mock(return_value=window), start=fake_start),
    )
    monkeypatch.setitem(
        sys.modules,
        "start_client",
        SimpleNamespace(
            HOST="127.0.0.1",
            pick_port=_free_loopback_port,
            reachable=lambda *_a: False,
        ),
    )
    prev_cwd = os.getcwd()
    try:
        observed["returncode"] = module["main"](pg_manager=pg_manager)
    finally:
        os.chdir(prev_cwd)
    startup_path = data_root / ".desktop" / "startup.json"
    observed["startup"] = (
        json.loads(startup_path.read_text(encoding="utf-8")) if startup_path.is_file() else {}
    )
    return observed


def _run_headless_start_desktop_mock_popen(
    data_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    pg_manager: Any = None,
) -> tuple[dict[str, Any], list[str], list[dict[str, str]]]:
    html_pages: list[str] = []
    popen_envs: list[dict[str, str]] = []

    def _fake_popen(*_args: Any, **kwargs: Any) -> Any:
        popen_envs.append(dict(kwargs.get("env") or {}))
        proc = Mock()
        proc.pid = 515151
        proc.poll.return_value = None
        proc.wait.return_value = 0
        return proc

    window = SimpleNamespace(
        events=SimpleNamespace(loaded=_FakeWebviewEvent(), shown=_FakeWebviewEvent()),
        load_url=Mock(),
        load_html=html_pages.append,
        restore=Mock(),
        show=Mock(),
    )
    module = runpy.run_path(str(START_DESKTOP_SCRIPT))
    scope = module["main"].__globals__
    with monkeypatch.context() as mp:
        mp.setenv("SUPPORT_AGENT_DATA_DIR", str(data_root))
        mp.delenv("SUPPORT_AGENT_DESKTOP_PG", raising=False)
        mp.delenv("SUPPORT_AGENT_ALLOW_LEGACY_SQLITE", raising=False)
        mp.setitem(scope, "DATA_ROOT", data_root.resolve())
        mp.setitem(
            sys.modules,
            "webview",
            SimpleNamespace(
                settings={},
                create_window=Mock(return_value=window),
                start=lambda init_fn, **_kw: init_fn(),
            ),
        )
        mp.setitem(
            sys.modules,
            "start_client",
            SimpleNamespace(
                HOST="127.0.0.1",
                pick_port=_free_loopback_port,
                reachable=lambda *_a: False,
            ),
        )
        mp.setattr(subprocess, "Popen", _fake_popen)
        prev_cwd = os.getcwd()
        try:
            module["main"](pg_manager=pg_manager)
        finally:
            os.chdir(prev_cwd)
    startup = json.loads((data_root / ".desktop" / "startup.json").read_text(encoding="utf-8"))
    return startup, html_pages, popen_envs


def _mini_oam_tar(tag: str) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        data = f"<Device id='{tag}'/>".encode()
        info = tarfile.TarInfo("backup/device/south_device.xml")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


_SEED_LOCAL_WAL_SCRIPT = r"""
import asyncio, base64, hashlib, json, sqlite3, sys
from datetime import UTC, datetime
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from support_agent.db import Base
from support_agent.models import (
    AuditLog, Conversation, DocumentChunk, Feedback,
    LoginSession, Message, MessageImage, OamPackageArtifact, OamSessionContext,
    SourceDocument, UserAccount,
)

cfg = json.loads(sys.argv[1])

async def run():
    eng = create_async_engine(cfg["sqlite_url"])
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(eng, expire_on_commit=False)
    ts = datetime(2026, 12, 29, 1, 2, 3, 456789, tzinfo=UTC)
    img_b = base64.b64decode(cfg["img_b64"])
    oam_b = base64.b64decode(cfg["oam_b64"])
    north_b = base64.b64decode(cfg["north_b64"])
    vec = [0.0] * 512
    vec[0] = 0.85
    vec[1] = 0.25
    vec[511] = 0.1
    tag = cfg["tag"]
    async with factory() as db:
        db.add(UserAccount(
            id=cfg["admin_id"], username=cfg["admin_username"],
            password_hash=cfg["admin_pw_hash"], role="admin", active=True,
        ))
        db.add(UserAccount(
            id=cfg["user_id"], username=cfg["user_username"],
            password_hash=cfg["user_pw_hash"], role="user", active=True,
        ))
        db.add(LoginSession(
            token_hash=cfg["old_token_hash"],
            user_id=cfg["admin_id"],
            expires_at=int(ts.timestamp()) + 7200,
        ))
        db.add(Conversation(id=cfg["conv_id"], user_id=cfg["admin_id"], created_at=ts))
        db.add(Conversation(id=cfg["empty_conv_id"], user_id=cfg["admin_id"], created_at=ts))
        db.add(Message(
            id=cfg["msg_a_id"], session_id=cfg["conv_id"], role="user",
            content=f"直流绝缘故障怎么排查-{tag}", citations=[], created_at=ts,
        ))
        db.add(Message(
            id=cfg["msg_b_id"], session_id=cfg["conv_id"], role="assistant",
            content=f"建议先检测正负对地电阻-{tag}",
            citations=[{"doc_id": cfg["doc_id"], "chunk_id": cfg["chunk_id"], "page": 1}],
            created_at=ts,
        ))
        db.add(MessageImage(
            message_id=cfg["msg_a_id"], position=0, content_type="image/png", data=img_b,
        ))
        db.add(SourceDocument(
            id=cfg["doc_id"], filename=cfg["kb_filename"],
            content_type="text/markdown",
            checksum=hashlib.sha256(b"local-doc-" + tag.encode()).hexdigest(),
        ))
        db.add(DocumentChunk(
            id=cfg["chunk_id"], document_id=cfg["doc_id"], position=0,
            content="直流绝缘故障排查步骤：断开支路逐路测量对地电阻。",
            chunk_metadata={
                "visibility": "public", "enabled": True, "embedding_signature": "onnx:512",
            },
            embedding=vec,
        ))
        db.add(OamSessionContext(
            session_id=cfg["conv_id"], user_id=cfg["admin_id"],
            base_backup_name="base.tar.gz", base_backup_data=oam_b,
            north_name="north.xlsx", north_data=north_b,
        ))
        db.add(OamPackageArtifact(
            session_id=cfg["conv_id"], message_id=cfg["msg_b_id"], user_id=cfg["admin_id"],
            filename="pkg.tar.gz", size_bytes=len(oam_b), summary={"ok": True}, data=oam_b,
        ))
        db.add(Feedback(message_id=cfg["msg_b_id"], rating=1, comment="有效"))
        db.add(AuditLog(
            actor=cfg["admin_id"],
            action="seed",
            resource=cfg["conv_id"],
            detail={"source": "local"},
        ))
        await db.commit()
    await eng.dispose()

    # Keep committed data inside WAL so snapshots MUST preserve uncheckpointed WAL pages.
    conn = sqlite3.connect(cfg["sqlite_path"])
    if hasattr(sqlite3, "SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE"):
        conn.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA wal_autocheckpoint=0;")
    conn.execute(
        "INSERT INTO audit_logs (id, actor, action, resource, detail, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (
            cfg["wal_audit_id"],
            cfg["admin_id"],
            "wal_only_marker",
            cfg["conv_id"],
            json.dumps({"wal": True}),
            "2026-12-29T01:05:00.000000+00:00",
        ),
    )
    conn.commit()
    conn.close()

asyncio.run(run())
"""


def _build_synth_model_dir(model_dir: Path) -> Path:
    (model_dir / "onnx").mkdir(parents=True, exist_ok=True)
    (model_dir / "tokenizer.json").write_text('{"version": "1.0"}', encoding="utf-8")
    (model_dir / "onnx" / "model.onnx").write_bytes(b"SYNTH-ONNX-PLACEHOLDER")
    return model_dir


def _seed_sim_desktop(
    sim_root: Path,
    *,
    model_dir: Path,
    knowledge_access_enabled: bool = False,
    extra_env_lines: list[str] | None = None,
) -> dict[str, Any]:
    sim_root.mkdir(parents=True, exist_ok=True)
    kb_dir = sim_root / "knowledge_base"
    kb_dir.mkdir(parents=True, exist_ok=True)
    tag = secrets.token_hex(4)
    kb_file = kb_dir / f"manual_{tag}.md"
    kb_file.write_text(
        f"# 合成现场手册 {tag}\n\n## 绝缘\n\n直流绝缘故障排查步骤：逐路测量对地电阻。\n",
        encoding="utf-8",
    )

    sqlite_path = sim_root / "support_agent.db"
    admin_username = f"admin_{tag}"
    user_username = f"user_{tag}"
    admin_password = f"Ad_{secrets.token_hex(6)}"
    user_password = f"Us_{secrets.token_hex(6)}"
    admin_id = f"uid-admin-{tag}"
    user_id = f"uid-user-{tag}"
    conv_id = f"conv-hist-{tag}"
    empty_conv_id = f"conv-empty-{tag}"
    msg_a_id = f"msg-a-{tag}"
    msg_b_id = f"msg-b-{tag}"
    doc_id = f"doc-{tag}"
    chunk_id = f"chk-{tag}"
    wal_audit_id = f"audit-wal-{tag}"
    old_token_raw = f"old-session-token-{tag}"
    old_token_hash = hashlib.sha256(old_token_raw.encode("utf-8")).hexdigest()
    img_bytes = f"PNG-LOCAL-{tag}".encode()
    oam_bytes = _mini_oam_tar(tag)
    north_bytes = f"NORTH-LOCAL-{tag}".encode()

    env_lines = [
        "DATABASE_URL=sqlite+aiosqlite:///./support_agent.db",
        "KNOWLEDGE_BASE_DIR=knowledge_base",
        "BACKUP_DIR=.backups",
        "EMBEDDING_BACKEND=onnx",
        "EMBEDDING_DIMENSION=512",
        f"EMBEDDING_MODEL_PATH={model_dir}",
        "AUTH_ENABLED=true",
        f"KNOWLEDGE_ACCESS_ENABLED={'true' if knowledge_access_enabled else 'false'}",
        "LLM_API_KEY=synth-secret-must-not-leak",
    ]
    if extra_env_lines:
        env_lines.extend(extra_env_lines)
    (sim_root / ".env").write_text("\n".join(env_lines) + "\n", encoding="utf-8")

    seed_env = os.environ.copy()
    seed_env["PYTHONUTF8"] = "1"
    seed_env["PYTHONIOENCODING"] = "utf-8"
    seed_env["DISABLE_SQLALCHEMY_CEXT"] = "1"
    seed_env["PYTHONPATH"] = os.pathsep.join(
        [
            str(ROOT / "src"),
            str(ROOT / ".localdeps"),
            str(ROOT / ".localdeps" / "win32"),
            str(ROOT / ".localdeps" / "win32" / "lib"),
        ]
    )
    seed_env["DATABASE_URL"] = f"sqlite+aiosqlite:///{sqlite_path.as_posix()}"
    seed_env["EMBEDDING_BACKEND"] = "onnx"
    seed_env["EMBEDDING_DIMENSION"] = "512"
    seed_env["SUPPORT_AGENT_ALLOW_LEGACY_SQLITE"] = "1"

    payload = {
        "sqlite_url": seed_env["DATABASE_URL"],
        "sqlite_path": str(sqlite_path),
        "tag": tag,
        "admin_id": admin_id,
        "admin_username": admin_username,
        "admin_pw_hash": hash_password(admin_password),
        "user_id": user_id,
        "user_username": user_username,
        "user_pw_hash": hash_password(user_password),
        "old_token_hash": old_token_hash,
        "conv_id": conv_id,
        "empty_conv_id": empty_conv_id,
        "msg_a_id": msg_a_id,
        "msg_b_id": msg_b_id,
        "doc_id": doc_id,
        "chunk_id": chunk_id,
        "wal_audit_id": wal_audit_id,
        "kb_filename": kb_file.name,
        "img_b64": base64.b64encode(img_bytes).decode("ascii"),
        "oam_b64": base64.b64encode(oam_bytes).decode("ascii"),
        "north_b64": base64.b64encode(north_bytes).decode("ascii"),
    }
    proc = subprocess.run(
        [sys.executable, "-u", "-c", _SEED_LOCAL_WAL_SCRIPT, json.dumps(payload)],
        env=seed_env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    wal_path = Path(f"{sqlite_path}-wal")
    assert wal_path.is_file() and wal_path.stat().st_size > 0
    return {
        "tag": tag,
        "sqlite_path": sqlite_path,
        "kb_dir": kb_dir,
        "admin_id": admin_id,
        "admin_username": admin_username,
        "admin_password": admin_password,
        "user_id": user_id,
        "user_username": user_username,
        "user_password": user_password,
        "old_token_raw": old_token_raw,
        "old_token_hash": old_token_hash,
        "conv_id": conv_id,
        "empty_conv_id": empty_conv_id,
        "msg_a_id": msg_a_id,
        "msg_b_id": msg_b_id,
        "doc_id": doc_id,
        "chunk_id": chunk_id,
        "wal_audit_id": wal_audit_id,
        "img_sha256": hashlib.sha256(img_bytes).hexdigest(),
        "oam_sha256": hashlib.sha256(oam_bytes).hexdigest(),
    }


def _cli_env(data_root: Path) -> dict[str, str]:
    env = os.environ.copy()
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
    return env


def test_b2_5_red_first_local_preflight_readonly_and_isolated_rejects_repo_root(
    tmp_path: Path,
) -> None:
    """First red test: new local CLI preflight is read-only & accepts realistic SQLite shape."""
    sim_root = tmp_path / "sim_desktop"
    model_dir = _build_synth_model_dir(tmp_path / "synth_onnx_512")
    outside_base = _outside_temp_dir("smartpv-b25-preflight-")
    recovery_root = outside_base / "outside_recovery"
    try:
        _seed_sim_desktop(sim_root, model_dir=model_dir)

        proc = subprocess.run(
            [
                sys.executable,
                str(LOCAL_SWITCH_CLI),
                "--recovery-root",
                str(recovery_root),
            ],
            cwd=str(tmp_path),
            env=_cli_env(sim_root),
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            text=True,
            timeout=60,
            check=False,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "synth-secret-must-not-leak" not in (proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        assert report["action"] == "preflight"
        assert report["read_only"] is True
        assert report["ok"] is True
        assert report["plan_digest"]
        assert report["dataset_profile"]["empty_conversations"] == 1
        assert report["dataset_profile"]["regular_user_conversations"] == 0
        assert report["dataset_profile"]["explicit_grants"] == 0
        assert report["dataset_profile"]["disabled_chunks"] == 0
        assert report["dataset_profile"]["wal_present"] is True

        # Zero side effects: no lock/state/backup/managed/recovery directories created.
        assert not (sim_root / ".desktop").exists()
        assert not (sim_root / ".backups").exists()
        assert not (sim_root / "kb_managed").exists()
        assert not recovery_root.exists()

        # Original isolated switch CLI must still refuse repository root.
        iso_proc = subprocess.run(
            [
                sys.executable,
                str(ISOLATED_SWITCH_CLI),
                "--isolated-root",
                str(ROOT),
                "--source-sqlite",
                str(sim_root / "support_agent.db"),
                "--kb-dir",
                str(sim_root / "knowledge_base"),
            ],
            cwd=str(tmp_path),
            env=_cli_env(tmp_path),
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            text=True,
            timeout=60,
            check=False,
        )
        assert iso_proc.returncode != 0
        assert "SAFETY_BLOCKED" in (iso_proc.stdout + iso_proc.stderr)
    finally:
        shutil.rmtree(outside_base, ignore_errors=True)


def test_b2_5_preflight_blocks_in_repo_recovery_and_missing_onnx(tmp_path: Path) -> None:
    """Negative preflight checks: in-repo recovery root & missing ONNX weights/tokenizer."""
    sim_root = tmp_path / "sim_bad"
    missing_model = tmp_path / "missing_onnx"
    _seed_sim_desktop(sim_root, model_dir=missing_model)

    in_repo_rp = ROOT / ".pytest-runs" / "should_be_rejected_rp"
    report = preflight_local_desktop_switch(
        sim_root,
        recovery_root=in_repo_rp,
        check_onnx_imports=True,
        probe_docker=False,
    )
    assert report["ok"] is False
    codes = {item["code"] for item in report["blockers"]}
    assert "LOCAL_RECOVERY_ROOT_INVALID" in codes
    assert "ONNX_MODEL_FILES_INCOMPLETE" in codes
    assert not in_repo_rp.exists()


def test_b2_5_recovery_point_trial_restore_and_corruption_blocks_pg(tmp_path: Path) -> None:
    """Persistent out-of-repo recovery point preserves original sessions & catches corruption."""
    sim_root = tmp_path / "sim_rp"
    model_dir = _build_synth_model_dir(tmp_path / "onnx_512")
    outside_base = _outside_temp_dir("smartpv-b25-rpcheck-")
    try:
        seed = _seed_sim_desktop(sim_root, model_dir=model_dir)
        pre = preflight_local_desktop_switch(
            sim_root, recovery_root=outside_base, check_onnx_imports=False, probe_docker=False
        )
        assert pre["ok"] is True

        rp = create_persistent_recovery_point(
            sim_root,
            recovery_root=outside_base,
            operation_id="op-b25-rp-01",
            source_sqlite_path=seed["sqlite_path"],
            kb_dir=seed["kb_dir"],
            settings_summary=pre["settings"],
            embedding_dimension=512,
            embedding_signature="onnx:512",
        )
        trial = trial_restore_recovery_point(Path(rp["recovery_point_dir"]))
        assert trial["ok"] is True
        assert trial["table_count"] == 18
        assert trial["original_snapshot_login_sessions"] == 1
        assert trial["trial_restored_login_sessions"] == 0

        # Tamper snapshot in recovery point -> trial restore must fail before PG creation.
        snap_file = Path(rp["snapshot_path"])
        data = bytearray(snap_file.read_bytes())
        data[0] ^= 0xFF
        snap_file.write_bytes(bytes(data))
        with pytest.raises(DesktopPostgresError) as exc_info:
            trial_restore_recovery_point(Path(rp["recovery_point_dir"]))
        assert exc_info.value.code == "RECOVERY_POINT_SNAPSHOT_CORRUPTED"
        assert not (sim_root / ".desktop" / "postgres-instance.json").exists()
    finally:
        shutil.rmtree(outside_base, ignore_errors=True)


def test_b2_5_cli_apply_requires_confirmation_and_interactive_tty_creds(tmp_path: Path) -> None:
    """Production CLI rejects unconfirmed write actions and non-TTY password prompting."""
    sim_root = tmp_path / "sim_cli_guard"
    model_dir = _build_synth_model_dir(tmp_path / "onnx_512")
    outside_base = _outside_temp_dir("smartpv-b25-cliguard-")
    try:
        _seed_sim_desktop(sim_root, model_dir=model_dir)
        no_confirm = subprocess.run(
            [
                sys.executable,
                str(LOCAL_SWITCH_CLI),
                "apply",
                "--recovery-root",
                str(outside_base),
                "--operation-id",
                "op-guard-1",
                "--confirm-operation-id",
                "op-guard-2",
                "--confirm-plan-digest",
                "0" * 64,
                "--confirm-no-pending-tasks",
                "--confirm-no-unsent-drafts",
            ],
            cwd=str(tmp_path),
            env=_cli_env(sim_root),
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            text=True,
            timeout=30,
            check=False,
        )
        assert no_confirm.returncode != 0
        assert "LOCAL_CONFIRMATION_REQUIRED" in no_confirm.stderr

        # Non-TTY stdin with --verify-user must fail closed (no password CLI arg exists).
        no_tty = subprocess.run(
            [
                sys.executable,
                str(LOCAL_SWITCH_CLI),
                "apply",
                "--recovery-root",
                str(outside_base),
                "--operation-id",
                "op-guard-1",
                "--confirm-operation-id",
                "op-guard-1",
                "--confirm-plan-digest",
                "0" * 64,
                "--confirm-no-pending-tasks",
                "--confirm-no-unsent-drafts",
                "--verify-user",
                "admin_test",
            ],
            cwd=str(tmp_path),
            env=_cli_env(sim_root),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            text=True,
            timeout=30,
            check=False,
        )
        assert no_tty.returncode != 0
        assert "LOCAL_CREDENTIALS_REQUIRED" in no_tty.stderr
    finally:
        shutil.rmtree(outside_base, ignore_errors=True)


def test_b2_5_pre_publish_failure_recovery_and_pg_unavailable_no_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pre-publish failure closes via explicit recover; switched PG down refuses fallback."""
    sim_root = tmp_path / "sim_prepub"
    model_dir = _build_synth_model_dir(tmp_path / "onnx_512")
    seed = _seed_sim_desktop(sim_root, model_dir=model_dir)

    fake_target = {
        "instance_id": "prepub123",
        "volume_name": "smartpv-desktop-pgdata-prepub123",
        "database_name": "smartpv_desktop_prepub123",
        "embedding_backend": "onnx",
        "embedding_dimension": 512,
        "embedding_signature": "onnx:512",
    }
    (sim_root / ".desktop").mkdir(parents=True, exist_ok=True)
    (sim_root / ".desktop" / "postgres-instance.json").write_text(
        json.dumps({**fake_target, "origin": "desktop_switch", "initialized": False}),
        encoding="utf-8",
    )
    quarantine_target(
        sim_root,
        fake_target,
        reason_code="SWITCH_RECONCILIATION_FAILED",
        operation_id="op-prepub-1",
    )
    # Before explicit recover, startup MUST stop and never launch legacy SQLite.
    startup_blk, _html, popens = _run_headless_start_desktop_mock_popen(sim_root, monkeypatch)
    assert startup_blk["stage"] == "failed"
    assert popens == []

    # Explicit recover safely closes pre-publish failure while archiving manifest.
    closed = recover_local_desktop_switch(
        sim_root, operation_id="op-prepub-1", confirm_operation_id="op-prepub-1"
    )
    assert closed["status"] == "pre_publish_closed"
    assert closed["source_sqlite_verified"] is True
    assert closed["source_kb_verified"] is True
    assert not (sim_root / ".desktop" / "postgres-instance.json").exists()
    assert inspect_desktop_switch_state(sim_root).action == "start_legacy"
    assert seed["sqlite_path"].is_file()


@pytest.mark.asyncio
async def test_b2_5_real_pg16_full_lifecycle_stop_restart_rollback_and_faults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Full isolated real PG16 positive flow + zero-write restart + rollback + refusal + recover."""
    sim_root = tmp_path / "sim_pg16_full"
    model_dir = _build_synth_model_dir(tmp_path / "onnx_512")
    outside_base = _outside_temp_dir("smartpv-b25-pg16-")
    cleanup_ok = False
    try:
        seed = _seed_sim_desktop(sim_root, model_dir=model_dir, knowledge_access_enabled=False)
        pre = preflight_local_desktop_switch(
            sim_root, recovery_root=outside_base, check_onnx_imports=False, probe_docker=True
        )
        assert pre["ok"] is True
        assert pre["dataset_profile"]["wal_present"] is True
        assert pre["dataset_profile"]["empty_conversations"] == 1
        assert pre["dataset_profile"]["regular_user_conversations"] == 0
        assert pre["dataset_profile"]["explicit_grants"] == 0
        assert pre["dataset_profile"]["disabled_chunks"] == 0

        # 1. Switch WAL SQLite -> persistent recovery point -> trial restore -> isolated PG16
        #    -> candidate backup restore -> 3-phase publish -> formal registration.
        switch_op_id = "op-b25-switch-01"
        res = await apply_local_desktop_switch(
            sim_root,
            recovery_root=outside_base,
            operation_id=switch_op_id,
            confirm_operation_id=switch_op_id,
            expected_plan_digest=pre["plan_digest"],
            confirm_no_pending_tasks=True,
            confirm_no_unsent_drafts=True,
            login_credentials=[
                (seed["admin_username"], seed["admin_password"]),
                (seed["user_username"], seed["user_password"]),
            ],
            queries=["直流绝缘"],
            embedding_probe_backend=_make_synth_probe_backend(512),
            allow_missing_onnx_imports=True,
        )
        assert res["ok"] is True
        assert res["snapshot_cleanup_status"] == "cleaned"
        endpoint = res["endpoint"]
        rp_dir = Path(res["recovery_point"]["recovery_point_dir"])
        assert rp_dir.is_dir()
        assert list((sim_root / ".desktop").glob("switch-work-*")) == []
        assert len(load_pg_backup_registry(sim_root / ".backups")) == 1

        # Verify no plaintext secrets leaked into .desktop/*.json or .logs/*.log
        for chk_file in list((sim_root / ".desktop").glob("*.json")) + list(
            (sim_root / ".logs").glob("*.log")
        ):
            if chk_file.name == "postgres-credentials.json":
                continue
            txt = chk_file.read_text(encoding="utf-8", errors="replace")
            assert endpoint._password not in txt
            assert "synth-secret-must-not-leak" not in txt
            assert seed["admin_password"] not in txt

        # 2. Verify idempotent re-run of apply returns already_switched without creating PG.
        again = await apply_local_desktop_switch(
            sim_root,
            recovery_root=outside_base,
            operation_id="op-b25-switch-02",
            confirm_operation_id="op-b25-switch-02",
            expected_plan_digest=pre["plan_digest"],
            confirm_no_pending_tasks=True,
            confirm_no_unsent_drafts=True,
            embedding_probe_backend=_make_synth_probe_backend(512),
            allow_missing_onnx_imports=True,
        )
        assert again["status"] == "already_switched"

        # 3. Stop ONLY this dedicated PG16 container, then launch via real start_desktop.py
        #    with a ZERO-WRITE /ready probe + direct read-only DB verification.
        stop_proc = subprocess.run(
            ["docker", "stop", endpoint.container_id],
            capture_output=True,
            text=True,
            check=False,
        )
        assert stop_proc.returncode == 0, stop_proc.stderr

        ro_verified: dict[str, Any] = {}

        def _zero_write_ready_probe(base_url: str) -> dict[str, Any]:
            with httpx.Client(base_url=base_url, timeout=10.0) as client:
                r = client.get("/ready")
                assert r.status_code == 200
                return r.json()

        boot_pg = _run_headless_start_desktop(
            sim_root, monkeypatch, after_ready_callback=_zero_write_ready_probe
        )
        assert boot_pg["returncode"] == 0
        assert boot_pg["after_ready"]["status"] == "ready"
        restarted_ep = DesktopPostgresManager(sim_root).ensure_ready(
            embedding_backend="onnx", embedding_dimension=512
        )
        # Verify WAL-only marker, empty conversation, citations, image/OAM binary & 512 vector.
        eng = create_async_engine(restarted_ep.render_url(), poolclass=pool.NullPool)
        try:
            async with eng.connect() as conn:
                ro_verified["wal_audit"] = (
                    await conn.execute(
                        sa.text("SELECT COUNT(*) FROM audit_logs WHERE id = :id"),
                        {"id": seed["wal_audit_id"]},
                    )
                ).scalar_one()
                ro_verified["empty_conv"] = (
                    await conn.execute(
                        sa.text("SELECT COUNT(*) FROM conversations WHERE id = :id"),
                        {"id": seed["empty_conv_id"]},
                    )
                ).scalar_one()
                ro_verified["img_len"] = (
                    await conn.execute(
                        sa.text("SELECT octet_length(data) FROM message_images LIMIT 1")
                    )
                ).scalar_one()
                ro_verified["oam_len"] = (
                    await conn.execute(
                        sa.text(
                            "SELECT octet_length(base_backup_data) "
                            "FROM oam_session_contexts LIMIT 1"
                        )
                    )
                ).scalar_one()
                ro_verified["dim"] = (
                    await conn.execute(
                        sa.text(
                            "SELECT format_type(a.atttypid, a.atttypmod) FROM pg_attribute a "
                            "JOIN pg_class c ON a.attrelid = c.oid "
                            "WHERE c.relname='document_chunks' AND a.attname='embedding'"
                        )
                    )
                ).scalar_one()
        finally:
            await eng.dispose()
        assert ro_verified["wal_audit"] == 1
        assert ro_verified["empty_conv"] == 1
        assert ro_verified["img_len"] > 0
        assert ro_verified["oam_len"] > 0
        assert ro_verified["dim"] == "vector(512)"

        # 4. Simulated PG unavailable -> Chinese error, zero Popen, NO SQLite fallback!
        class _DownPgMgr:
            def ensure_ready(self, **_kw: Any) -> Any:
                raise DesktopPostgresError(
                    "DESKTOP_PG_NOT_READY", "模拟专属 PostgreSQL 不可用。"
                )

        down_startup, down_html, down_popens = _run_headless_start_desktop_mock_popen(
            sim_root, monkeypatch, pg_manager=_DownPgMgr()
        )
        assert down_startup["stage"] == "failed"
        assert down_startup["error_code"] == "DESKTOP_PG_NOT_READY"
        assert down_popens == []
        assert any("数据库未就绪" in page for page in down_html)

        # 5. Simulated dynamic port change -> start_desktop.py re-resolves & injects new port.
        class _PortChangedMgr:
            def ensure_ready(self, **_kw: Any) -> Any:
                return SimpleNamespace(
                    instance_id=restarted_ep.instance_id,
                    volume_name=restarted_ep.volume_name,
                    database_name=restarted_ep.database_name,
                    embedding_backend="onnx",
                    embedding_dimension=512,
                    embedding_signature="onnx:512",
                    render_url=lambda: (
                        f"postgresql+asyncpg://u:p@127.0.0.1:59999/{restarted_ep.database_name}"
                    ),
                )

        _st, _hp, port_popens = _run_headless_start_desktop_mock_popen(
            sim_root, monkeypatch, pg_manager=_PortChangedMgr()
        )
        assert len(port_popens) == 1
        assert ":59999/" in port_popens[0]["DATABASE_URL"]
        assert "SUPPORT_AGENT_ALLOW_LEGACY_SQLITE" not in port_popens[0]

        # 6. Manual pointer deletion MUST block startup & never fall back to SQLite.
        ptr_path = sim_root / ".desktop" / "runtime-pointer.json"
        ptr_backup = ptr_path.read_text(encoding="utf-8")
        ptr_path.unlink()
        lost_startup, _lh, lost_popens = _run_headless_start_desktop_mock_popen(
            sim_root, monkeypatch
        )
        assert lost_startup["stage"] == "failed"
        assert lost_startup["error_code"] == "DESKTOP_POINTER_MISSING_AFTER_SWITCH"
        assert lost_popens == []
        ptr_path.write_text(ptr_backup, encoding="utf-8")

        # 7. Read-only rollback-check MUST report NO_NEW_WRITES before any mutation.
        rb_chk_ok = check_local_desktop_rollback(sim_root)
        assert rb_chk_ok["read_only"] is True
        assert rb_chk_ok["safe_to_repoint_old_sqlite"] is True, rb_chk_ok
        assert rb_chk_ok["reason_code"] == "NO_NEW_WRITES"
        rb_cli = subprocess.run(
            [sys.executable, str(LOCAL_SWITCH_CLI), "rollback-check"],
            cwd=str(tmp_path),
            env=_cli_env(sim_root),
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            text=True,
            timeout=60,
            check=False,
        )
        assert rb_cli.returncode == 0, rb_cli.stdout + rb_cli.stderr
        rb_cli_json = json.loads(rb_cli.stdout)
        assert rb_cli_json["read_only"] is True
        assert rb_cli_json["safe_to_repoint_old_sqlite"] is True
        assert rb_cli_json["reason_code"] == "NO_NEW_WRITES"

        # 8. Negative rollback checks: same-count content mutation & managed KB mutation.
        managed_kb_rel = read_runtime_pointer(sim_root)["kb_evidence"]["kb_runtime_relpath"]
        extra_kb_file = sim_root / managed_kb_rel / "mutated.md"
        extra_kb_file.write_text("mutation", encoding="utf-8")
        rb_chk_kb = check_local_desktop_rollback(sim_root)
        assert rb_chk_kb["safe_to_repoint_old_sqlite"] is False
        assert rb_chk_kb["reason_code"] == "KB_MUTATED_DETECTED"
        with pytest.raises(DesktopPostgresError) as kb_exc:
            execute_local_desktop_rollback(
                sim_root,
                recovery_root=outside_base,
                operation_id="rb-deny-kb",
                confirm_operation_id="rb-deny-kb",
                confirm_switch_operation_id=switch_op_id,
            )
        assert kb_exc.value.code == "KB_MUTATED_DETECTED"
        extra_kb_file.unlink()

        eng_mut = create_async_engine(restarted_ep.render_url(), poolclass=pool.NullPool)
        orig_content = f"直流绝缘故障怎么排查-{seed['tag']}"
        try:
            async with eng_mut.begin() as conn:
                await conn.execute(
                    sa.text("UPDATE messages SET content = :c WHERE id = :id"),
                    {"c": "同数篡改内容", "id": seed["msg_a_id"]},
                )
            rb_chk_mut = check_local_desktop_rollback(sim_root)
            assert rb_chk_mut["safe_to_repoint_old_sqlite"] is False
            assert rb_chk_mut["reason_code"] == "CONTENT_MUTATED_DETECTED"
        finally:
            async with eng_mut.begin() as conn:
                await conn.execute(
                    sa.text("UPDATE messages SET content = :c WHERE id = :id"),
                    {"c": orig_content, "id": seed["msg_a_id"]},
                )
            await eng_mut.dispose()

        # 9. Interrupted rollback at 'pointer' stage -> startup blocked (0 Popen) ->
        #    direct real recover_local_desktop_switch finalizes & repeats idempotently.
        #    ('intent' and 'clear_sessions' direct real recovery are verified in dedicated tests.)
        with pytest.raises(RuntimeError, match="SIMULATED_CRASH_AFTER_ROLLBACK_POINTER"):
            execute_local_desktop_rollback(
                sim_root,
                recovery_root=outside_base,
                operation_id="rb-b25-01",
                confirm_operation_id="rb-b25-01",
                confirm_switch_operation_id=switch_op_id,
                _crash_after_rollback_stage="pointer",
            )
        assert inspect_desktop_switch_state(sim_root).action == "recoverable_rollback"
        rb_blk, _rh, rb_popens = _run_headless_start_desktop_mock_popen(sim_root, monkeypatch)
        assert rb_blk["stage"] == "failed"
        assert rb_blk["error_code"] == "DESKTOP_ROLLBACK_INCOMPLETE"
        assert rb_popens == []

        rec1 = recover_local_desktop_switch(
            sim_root, operation_id="rb-b25-01", confirm_operation_id="rb-b25-01"
        )
        assert rec1["status"] == "finalized"
        rec2 = recover_local_desktop_switch(
            sim_root, operation_id="rb-b25-01", confirm_operation_id="rb-b25-01"
        )
        assert rec2["status"] == "already_finalized"

        # PG container/volume/manifest/backup MUST all remain intact after rollback!
        # (A background automatic backup may also have registered a newer valid batch on restart.)
        assert (sim_root / ".desktop" / "postgres-instance.json").is_file()
        assert len(load_pg_backup_registry(sim_root / ".backups")) >= 1
        assert Path(rec1["pointer"]["archived_pg_recovery_point"]["recovery_point_dir"]).is_dir()
        # Original snapshot in recovery point still preserves old session count = 1.
        assert load_operation_state(sim_root)["rollback_completed_record"] is not None

        # 10. Start desktop again via original route -> auto-routes back to SQLite + original KB!
        #     Old revoked session cookie MUST return 401; fresh login works & reads history;
        #     subsequent SQLite write does NOT break the next startup!
        def _probe_rolled_back(base_url: str) -> dict[str, Any]:
            with httpx.Client(base_url=base_url, timeout=10.0) as client:
                assert client.get("/ready").status_code == 200
                stale = client.get(
                    f"/sessions/{seed['conv_id']}",
                    cookies={"session": seed["old_token_raw"]},
                )
                assert stale.status_code == 401
                lo = client.post(
                    "/auth/login",
                    json={"username": seed["admin_username"], "password": seed["admin_password"]},
                )
                assert lo.status_code == 200
                sess = client.get(f"/sessions/{seed['conv_id']}")
                assert sess.status_code == 200
                msg_ids = [m["id"] for m in sess.json()["messages"]]
                assert msg_ids == [seed["msg_a_id"], seed["msg_b_id"]]
                empty_s = client.get(f"/sessions/{seed['empty_conv_id']}")
                assert empty_s.status_code == 200
                assert empty_s.json()["messages"] == []
                att = client.get(
                    f"/sessions/{seed['conv_id']}/attachments",
                    params={"filename": "base.tar.gz"},
                )
                assert att.status_code == 200
                assert hashlib.sha256(att.content).hexdigest() == seed["oam_sha256"]
                return {"relogin_ok": True, "old_cookie_status": stale.status_code}

        boot_rb = _run_headless_start_desktop(
            sim_root, monkeypatch, after_ready_callback=_probe_rolled_back
        )
        assert boot_rb["returncode"] == 0
        assert boot_rb["after_ready"]["relogin_ok"] is True

        # Subsequent SQLite write (login session + audit above) must still allow next launch!
        mode_after_write, _ptr = evaluate_desktop_startup_state(sim_root)
        assert mode_after_write == "rolled_back_legacy"
    finally:
        if (sim_root / ".desktop" / "postgres-instance.json").is_file():
            cleanup = destroy_managed_instance(sim_root)
            cleanup_ok = bool(cleanup.get("ok"))
        else:
            cleanup_ok = True
        shutil.rmtree(outside_base, ignore_errors=True)
        assert cleanup_ok is True


@pytest.mark.asyncio
async def test_b2_5_post_switch_login_write_blocks_direct_rollback(tmp_path: Path) -> None:
    """Any post-switch write (including login_sessions + audit_logs) MUST block direct rollback."""
    sim_root = tmp_path / "sim_login_deny"
    model_dir = _build_synth_model_dir(tmp_path / "onnx_512")
    outside_base = _outside_temp_dir("smartpv-b25-logindeny-")
    cleanup_ok = False
    try:
        seed = _seed_sim_desktop(sim_root, model_dir=model_dir, knowledge_access_enabled=False)
        pre = preflight_local_desktop_switch(
            sim_root, recovery_root=outside_base, check_onnx_imports=False, probe_docker=True
        )
        assert pre["ok"] is True
        res = await apply_local_desktop_switch(
            sim_root,
            recovery_root=outside_base,
            operation_id="op-b25-login-01",
            confirm_operation_id="op-b25-login-01",
            expected_plan_digest=pre["plan_digest"],
            confirm_no_pending_tasks=True,
            confirm_no_unsent_drafts=True,
            login_credentials=[
                (seed["admin_username"], seed["admin_password"]),
                (seed["user_username"], seed["user_password"]),
            ],
            queries=["直流绝缘"],
            embedding_probe_backend=_make_synth_probe_backend(512),
            allow_missing_onnx_imports=True,
        )
        assert res["ok"] is True
        endpoint = res["endpoint"]

        # Simulate a real user login writing one row to login_sessions + audit_logs.
        eng = create_async_engine(endpoint.render_url(), poolclass=pool.NullPool)
        try:
            async with eng.begin() as conn:
                await conn.execute(
                    sa.text(
                        "INSERT INTO login_sessions (token_hash, user_id, expires_at, created_at) "
                        "VALUES (:tok, :uid, :exp, NOW())"
                    ),
                    {"tok": "f" * 64, "uid": seed["admin_id"], "exp": 2000000000},
                )
        finally:
            await eng.dispose()

        chk = check_local_desktop_rollback(sim_root)
        assert chk["safe_to_repoint_old_sqlite"] is False
        assert chk["reason_code"] == "NEW_WRITES_DETECTED"
        assert "login_sessions" in chk["changed_tables"]

        with pytest.raises(DesktopPostgresError) as exc_info:
            execute_local_desktop_rollback(
                sim_root,
                recovery_root=outside_base,
                operation_id="rb-deny-login",
                confirm_operation_id="rb-deny-login",
                confirm_switch_operation_id="op-b25-login-01",
            )
        assert exc_info.value.code == "NEW_WRITES_DETECTED"
        assert read_runtime_pointer(sim_root)["mode"] == "postgres"
    finally:
        if (sim_root / ".desktop" / "postgres-instance.json").is_file():
            cleanup = destroy_managed_instance(sim_root)
            cleanup_ok = bool(cleanup.get("ok"))
        else:
            cleanup_ok = True
        shutil.rmtree(outside_base, ignore_errors=True)
        assert cleanup_ok is True


def _dir_snapshot(folder: Path) -> dict[str, str]:
    return {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(folder.iterdir())
        if p.is_file()
    }


def _seed_checkpointed_sqlite_no_sidecar(
    sim_root: Path, *, model_dir: Path
) -> dict[str, Any]:
    """Seed a quiescent SQLite DB with NO -wal/-shm/-journal sidecar files on disk."""
    import sqlite3 as _sq

    seed = _seed_sim_desktop(sim_root, model_dir=model_dir)
    conn = _sq.connect(str(seed["sqlite_path"]))
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        conn.execute("PRAGMA journal_mode=DELETE;")
        conn.commit()
    finally:
        conn.close()
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(f"{seed['sqlite_path']}{suffix}")
        assert not sidecar.exists(), f"unexpected sidecar {sidecar}"
    return seed


def test_b2_5_repair_c_preflight_zero_sidecar_default_layout_and_strict_acl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Module C: zero sidecar mutation, default layout enforcement & fail-closed ACL."""
    import support_agent.desktop_local_switch as dls
    from support_agent import desktop_runtime as dr
    from support_agent.desktop_switch import _archive_pg_before_rollback

    # 1. Quiescent no-sidecar DB -> zero new -wal/-shm, bytes unchanged.
    clean_root = tmp_path / "sim_clean_no_sidecar"
    model_dir = _build_synth_model_dir(tmp_path / "onnx_clean")
    _seed_checkpointed_sqlite_no_sidecar(clean_root, model_dir=model_dir)
    before_clean = _dir_snapshot(clean_root)
    pre_clean = preflight_local_desktop_switch(
        clean_root, check_onnx_imports=False, probe_docker=False
    )
    assert pre_clean["ok"] is True, pre_clean
    assert pre_clean["dataset_profile"]["table_count"] == 18
    assert pre_clean["dataset_profile"]["wal_present"] is False
    assert _dir_snapshot(clean_root) == before_clean

    # 2. WAL DB with uncheckpointed rows -> zero sidecar/SHM mutation & WAL row read.
    wal_root = tmp_path / "sim_wal_ro"
    wal_seed = _seed_sim_desktop(wal_root, model_dir=model_dir)
    before_wal = _dir_snapshot(wal_root)
    pre_wal = preflight_local_desktop_switch(
        wal_root, check_onnx_imports=False, probe_docker=False
    )
    assert pre_wal["ok"] is True, pre_wal
    assert pre_wal["dataset_profile"]["wal_present"] is True
    assert pre_wal["dataset_profile"]["table_counts"]["audit_logs"] == 2
    assert _dir_snapshot(wal_root) == before_wal
    assert wal_seed["sqlite_path"].is_file()

    # 3. Non-default DATABASE_URL / KNOWLEDGE_BASE_DIR / BACKUP_DIR MUST be blocked
    #    BEFORE opening any business file.
    ext_dir = tmp_path / "outside_db_dir"
    ext_dir.mkdir()
    ext_db = ext_dir / "other.db"
    shutil.copy2(wal_seed["sqlite_path"], ext_db)
    for bad_key, bad_val in (
        ("DATABASE_URL", f"sqlite+aiosqlite:///{ext_db.as_posix()}"),
        ("DATABASE_URL", "sqlite+aiosqlite:///./custom_name.db"),
        ("KNOWLEDGE_BASE_DIR", "custom_kb"),
        ("BACKUP_DIR", "custom_backups"),
    ):
        bad_root = tmp_path / f"sim_bad_{bad_key}_{abs(hash(bad_val)) % 9999}"
        bad_root.mkdir()
        (bad_root / ".env").write_text(
            "\n".join(
                [
                    (
                        f"DATABASE_URL={bad_val}"
                        if bad_key == "DATABASE_URL"
                        else "DATABASE_URL=sqlite+aiosqlite:///./support_agent.db"
                    ),
                    (
                        f"KNOWLEDGE_BASE_DIR={bad_val}"
                        if bad_key == "KNOWLEDGE_BASE_DIR"
                        else "KNOWLEDGE_BASE_DIR=knowledge_base"
                    ),
                    (
                        f"BACKUP_DIR={bad_val}"
                        if bad_key == "BACKUP_DIR"
                        else "BACKUP_DIR=.backups"
                    ),
                    "EMBEDDING_BACKEND=onnx",
                    "EMBEDDING_DIMENSION=512",
                    f"EMBEDDING_MODEL_PATH={model_dir}",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        bad_pre = preflight_local_desktop_switch(
            bad_root, check_onnx_imports=False, probe_docker=False
        )
        assert bad_pre["ok"] is False
        assert any(b["code"] == "LOCAL_LAYOUT_UNSUPPORTED" for b in bad_pre["blockers"]), bad_pre
        assert bad_pre["dataset_profile"] is None

    # Equivalent absolute path to default layout MUST still pass.
    equiv_root = tmp_path / "sim_equiv_layout"
    _seed_checkpointed_sqlite_no_sidecar(
        equiv_root,
        model_dir=model_dir,
    )
    env_text = (equiv_root / ".env").read_text(encoding="utf-8")
    env_text = env_text.replace(
        "DATABASE_URL=sqlite+aiosqlite:///./support_agent.db",
        f"DATABASE_URL=sqlite+aiosqlite:///{(equiv_root / 'support_agent.db').as_posix()}",
    ).replace(
        "KNOWLEDGE_BASE_DIR=knowledge_base",
        f"KNOWLEDGE_BASE_DIR={(equiv_root / 'knowledge_base').resolve()}",
    ).replace(
        "BACKUP_DIR=.backups",
        f"BACKUP_DIR={(equiv_root / '.backups').resolve()}",
    )
    (equiv_root / ".env").write_text(env_text, encoding="utf-8")
    equiv_pre = preflight_local_desktop_switch(
        equiv_root, check_onnx_imports=False, probe_docker=False
    )
    assert equiv_pre["ok"] is True, equiv_pre

    # 4. Simulated ACL failure MUST stop BEFORE writing any snapshot/config/KB/PG archive,
    #    and real ACL creation on host temp dir restricts ONLY the new child directory.
    outside_base = _outside_temp_dir("smartpv-b25-acl-")
    try:
        parent_sddl_before = None
        if os.name == "nt":
            sddl_proc = subprocess.run(
                ["icacls", str(outside_base)],
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                text=True,
                check=False,
            )
            parent_sddl_before = sddl_proc.stdout

        with monkeypatch.context() as mp:
            def _fail_acl(*_a: Any, **_kw: Any) -> Any:
                raise DesktopPostgresError(
                    "RECOVERY_POINT_PERMISSION_FAILED", "simulated ACL failure"
                )

            mp.setattr(dr, "create_restricted_directory", _fail_acl, raising=False)
            mp.setattr(dls, "create_restricted_directory", _fail_acl, raising=False)
            with pytest.raises(DesktopPostgresError) as rp_exc:
                create_persistent_recovery_point(
                    wal_root,
                    recovery_root=outside_base,
                    operation_id="op-acl-fail-1",
                    source_sqlite_path=wal_seed["sqlite_path"],
                    kb_dir=wal_seed["kb_dir"],
                    settings_summary=pre_wal["settings"],
                    embedding_dimension=512,
                    embedding_signature="onnx:512",
                )
            assert rp_exc.value.code == "RECOVERY_POINT_PERMISSION_FAILED"
            assert list(outside_base.rglob("*")) == []

            with pytest.raises(DesktopPostgresError) as rb_acl_exc:
                _archive_pg_before_rollback(
                    wal_root,
                    SimpleNamespace(
                        render_url=lambda: "postgresql+asyncpg://u:p@127.0.0.1:1/d",
                        embedding_backend="onnx",
                        embedding_dimension=512,
                    ),
                    {"operation_id": "op-x"},
                    wal_seed["kb_dir"],
                    outside_base / "pg-arch-fail",
                    rollback_operation_id="rb-acl-fail-1",
                    pg_content_digest="a" * 64,
                    running_kb_sha="b" * 64,
                )
            assert rb_acl_exc.value.code == "RECOVERY_POINT_PERMISSION_FAILED"
            assert list(outside_base.rglob("*")) == []

        # Real success path writes only into the newly restricted child directory;
        # parent ACL remains completely unchanged.
        rp_ok = create_persistent_recovery_point(
            wal_root,
            recovery_root=outside_base,
            operation_id="op-acl-ok-1",
            source_sqlite_path=wal_seed["sqlite_path"],
            kb_dir=wal_seed["kb_dir"],
            settings_summary=pre_wal["settings"],
            embedding_dimension=512,
            embedding_signature="onnx:512",
        )
        rp_dir = Path(rp_ok["recovery_point_dir"])
        assert rp_dir.is_dir()
        if os.name == "nt":
            sddl_after = subprocess.run(
                ["icacls", str(outside_base)],
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                text=True,
                check=False,
            ).stdout
            assert sddl_after == parent_sddl_before
    finally:
        shutil.rmtree(outside_base, ignore_errors=True)


def test_b2_5_cli_and_service_reject_data_root_junction_or_symlink(tmp_path: Path) -> None:
    """CLI & direct service entrypoints must reject junction/symlink data roots pre-open."""
    holder = tmp_path / "holder"
    holder.mkdir()
    normal_root = holder / "sim_clean_no_sidecar"
    model_dir = _build_synth_model_dir(tmp_path / "onnx_junc")
    _seed_checkpointed_sqlite_no_sidecar(normal_root, model_dir=model_dir)
    before_snap = _dir_snapshot(normal_root)

    link_root = tmp_path / "sim_junction_root"
    parent_link = tmp_path / "parent_junction"
    via_parent_root = parent_link / "sim_clean_no_sidecar"
    outside_base = _outside_temp_dir("smartpv-b25-junc-")
    created_links: list[Path] = []

    try:
        if os.name == "nt":
            for link_path, target_path in (
                (link_root, normal_root),
                (parent_link, holder),
            ):
                mk = subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(link_path), str(target_path)],
                    capture_output=True,
                    encoding="utf-8",
                    errors="replace",
                    text=True,
                    timeout=15,
                    check=False,
                )
                assert mk.returncode == 0, mk.stdout + mk.stderr
                created_links.append(link_path)
            assert os.path.isjunction(link_root) is True
            assert os.path.isjunction(parent_link) is True
        else:
            link_root.symlink_to(normal_root, target_is_directory=True)
            created_links.append(link_root)
            parent_link.symlink_to(holder, target_is_directory=True)
            created_links.append(parent_link)

        # No PYTHONPATH assistance: the local CLI must prefer src over a stale .localdeps.
        ok_proc = subprocess.run(
            [sys.executable, "-I", str(LOCAL_SWITCH_CLI)],
            cwd=str(tmp_path),
            env=_cli_env(normal_root),
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            text=True,
            timeout=60,
            check=False,
        )
        assert ok_proc.returncode == 0, ok_proc.stdout + ok_proc.stderr
        ok_report = json.loads(ok_proc.stdout)
        assert ok_report["ok"] is True
        assert ok_report["dataset_profile"]["table_count"] == 18

        # Negative controls: direct junction & ancestor junction must fail before opening DB.
        for bad_root in (link_root, via_parent_root):
            bad_proc = subprocess.run(
                [sys.executable, str(LOCAL_SWITCH_CLI)],
                cwd=str(tmp_path),
                env=_cli_env(bad_root),
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                text=True,
                timeout=60,
                check=False,
            )
            assert bad_proc.returncode != 0, bad_proc.stdout + bad_proc.stderr
            bad_report = json.loads(bad_proc.stdout)
            assert bad_report["ok"] is False
            assert bad_report["dataset_profile"] is None
            assert bad_report["settings"] is None
            assert any(
                b["code"] == "LOCAL_LAYOUT_UNSUPPORTED" for b in bad_report["blockers"]
            ), bad_report

        # Remaining 4 CLI actions must also refuse junction data root pre-open.
        rb_chk_proc = subprocess.run(
            [sys.executable, str(LOCAL_SWITCH_CLI), "rollback-check"],
            cwd=str(tmp_path),
            env=_cli_env(link_root),
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            text=True,
            timeout=30,
            check=False,
        )
        assert rb_chk_proc.returncode != 0, rb_chk_proc.stdout + rb_chk_proc.stderr
        rb_chk_report = json.loads(rb_chk_proc.stdout)
        assert rb_chk_report["safe_to_repoint_old_sqlite"] is False
        assert rb_chk_report["reason_code"] == "LOCAL_LAYOUT_UNSUPPORTED"

        apply_proc = subprocess.run(
            [
                sys.executable,
                str(LOCAL_SWITCH_CLI),
                "apply",
                "--recovery-root",
                str(outside_base),
                "--operation-id",
                "op-junc-1",
                "--confirm-operation-id",
                "op-junc-1",
                "--confirm-plan-digest",
                "0" * 64,
                "--confirm-no-pending-tasks",
                "--confirm-no-unsent-drafts",
                "--verify-user",
                "admin_test",
            ],
            cwd=str(tmp_path),
            env=_cli_env(link_root),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            text=True,
            timeout=30,
            check=False,
        )
        assert apply_proc.returncode != 0
        assert "LOCAL_LAYOUT_UNSUPPORTED" in apply_proc.stderr

        recover_proc = subprocess.run(
            [
                sys.executable,
                str(LOCAL_SWITCH_CLI),
                "recover",
                "--operation-id",
                "op-junc-1",
                "--confirm-operation-id",
                "op-junc-1",
            ],
            cwd=str(tmp_path),
            env=_cli_env(link_root),
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            text=True,
            timeout=30,
            check=False,
        )
        assert recover_proc.returncode != 0
        assert "LOCAL_LAYOUT_UNSUPPORTED" in recover_proc.stderr

        rollback_proc = subprocess.run(
            [
                sys.executable,
                str(LOCAL_SWITCH_CLI),
                "rollback",
                "--recovery-root",
                str(outside_base),
                "--operation-id",
                "rb-junc-1",
                "--confirm-operation-id",
                "rb-junc-1",
                "--confirm-switch-operation-id",
                "op-junc-1",
            ],
            cwd=str(tmp_path),
            env=_cli_env(link_root),
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            text=True,
            timeout=30,
            check=False,
        )
        assert rollback_proc.returncode != 0
        assert "LOCAL_LAYOUT_UNSUPPORTED" in rollback_proc.stderr

        # Direct service entrypoints must refuse junction data root before reading files.
        svc_pre = preflight_local_desktop_switch(
            link_root, check_onnx_imports=False, probe_docker=False
        )
        assert svc_pre["ok"] is False
        assert svc_pre["dataset_profile"] is None
        assert svc_pre["settings"] is None
        assert any(b["code"] == "LOCAL_LAYOUT_UNSUPPORTED" for b in svc_pre["blockers"])

        svc_rb_chk = check_local_desktop_rollback(link_root)
        assert svc_rb_chk["safe_to_repoint_old_sqlite"] is False
        assert svc_rb_chk["reason_code"] == "LOCAL_LAYOUT_UNSUPPORTED"

        with pytest.raises(DesktopPostgresError) as rec_exc:
            recover_local_desktop_switch(
                link_root, operation_id="op-junc-1", confirm_operation_id="op-junc-1"
            )
        assert rec_exc.value.code == "LOCAL_LAYOUT_UNSUPPORTED"

        with pytest.raises(DesktopPostgresError) as rb_exc:
            execute_local_desktop_rollback(
                link_root,
                recovery_root=outside_base,
                operation_id="rb-junc-1",
                confirm_operation_id="rb-junc-1",
                confirm_switch_operation_id="op-junc-1",
            )
        assert rb_exc.value.code == "LOCAL_LAYOUT_UNSUPPORTED"

        with pytest.raises(DesktopPostgresError) as app_exc:
            asyncio.run(
                apply_local_desktop_switch(
                    link_root,
                    recovery_root=outside_base,
                    operation_id="op-junc-1",
                    confirm_operation_id="op-junc-1",
                    expected_plan_digest="0" * 64,
                    confirm_no_pending_tasks=True,
                    confirm_no_unsent_drafts=True,
                    login_credentials=[("admin_test", "pw")],
                )
            )
        assert app_exc.value.code == "LOCAL_LAYOUT_UNSUPPORTED"

        assert _dir_snapshot(normal_root) == before_snap
    finally:
        for link_path in reversed(created_links):
            if link_path.exists() or link_path.is_symlink():
                if os.name == "nt":
                    os.rmdir(link_path)
                else:
                    link_path.unlink()
        shutil.rmtree(outside_base, ignore_errors=True)
        assert normal_root.is_dir()


@pytest.mark.asyncio
async def test_b2_5_repair_b_operation_id_kb_binding_and_two_role_auth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Module B: strict op ID on recover, KB digest binding pre-PG & two-role auth coverage."""
    from support_agent.desktop_switch import begin_operation, publish_runtime_pointer

    sim_root = tmp_path / "sim_mod_b"
    model_dir = _build_synth_model_dir(tmp_path / "onnx_b")
    outside_base = _outside_temp_dir("smartpv-b25-modb-")
    try:
        seed = _seed_sim_desktop(sim_root, model_dir=model_dir, knowledge_access_enabled=False)
        pre = preflight_local_desktop_switch(
            sim_root, recovery_root=outside_base, check_onnx_imports=False, probe_docker=False
        )
        assert pre["ok"] is True

        # 1. auth_enabled=True MUST block empty, single-role, or duplicate-role credentials
        #    BEFORE creating any PG instance.
        bad_cred_sets = [
            None,
            [],
            [(seed["admin_username"], seed["admin_password"])],
            [(seed["user_username"], seed["user_password"])],
            [
                (seed["admin_username"], seed["admin_password"]),
                (seed["admin_username"], seed["admin_password"]),
            ],
        ]
        for idx, creds in enumerate(bad_cred_sets):
            with pytest.raises(DesktopPostgresError) as auth_exc:
                await apply_local_desktop_switch(
                    sim_root,
                    recovery_root=outside_base,
                    operation_id=f"op-b-auth-{idx}",
                    confirm_operation_id=f"op-b-auth-{idx}",
                    expected_plan_digest=pre["plan_digest"],
                    confirm_no_pending_tasks=True,
                    confirm_no_unsent_drafts=True,
                    login_credentials=creds,
                    queries=["直流绝缘"],
                    embedding_probe_backend=_make_synth_probe_backend(512),
                    allow_missing_onnx_imports=True,
                )
            assert auth_exc.value.code in {
                "LOCAL_VERIFY_ACCOUNTS_REQUIRED",
                "LOCAL_VERIFY_ROLES_INCOMPLETE",
            }
            assert not (sim_root / ".desktop" / "postgres-instance.json").exists()

        # 2. Mutating KB right after trial restore MUST fail BEFORE creating PG instance.
        import support_agent.desktop_local_switch as dls

        orig_trial = dls.trial_restore_recovery_point

        def _mutate_kb_after_trial(rp_dir: Path) -> dict[str, Any]:
            res = orig_trial(rp_dir)
            (seed["kb_dir"] / "late_added.md").write_text("late drift", encoding="utf-8")
            return res

        with monkeypatch.context() as mp:
            mp.setattr(dls, "trial_restore_recovery_point", _mutate_kb_after_trial)
            with pytest.raises(DesktopPostgresError) as kb_exc:
                await apply_local_desktop_switch(
                    sim_root,
                    recovery_root=outside_base,
                    operation_id="op-b-kb-drift",
                    confirm_operation_id="op-b-kb-drift",
                    expected_plan_digest=pre["plan_digest"],
                    confirm_no_pending_tasks=True,
                    confirm_no_unsent_drafts=True,
                    login_credentials=[
                        (seed["admin_username"], seed["admin_password"]),
                        (seed["user_username"], seed["user_password"]),
                    ],
                    queries=["直流绝缘"],
                    embedding_probe_backend=_make_synth_probe_backend(512),
                    allow_missing_onnx_imports=True,
                )
            assert kb_exc.value.code in {
                "KB_MUTATED_BEFORE_PG_CREATE",
                "KB_MUTATED_DURING_SWITCH",
            }
            assert not (sim_root / ".desktop" / "postgres-instance.json").exists()
        (seed["kb_dir"] / "late_added.md").unlink()

        # 3. Wrong operation ID MUST be rejected on recoverable_publish & must NOT advance state;
        #    correct operation ID afterward succeeds.
        op_root = tmp_path / "sim_mod_b_opid"
        _seed_sim_desktop(op_root, model_dir=model_dir)
        from support_agent.db import Base
        from support_agent.desktop_switch import target_identity_key

        target = {
            "instance_id": "inst-opid-01",
            "volume_name": "smartpv-desktop-pgdata-opid01",
            "database_name": "smartpv_desktop_opid01",
            "embedding_backend": "onnx",
            "embedding_dimension": 512,
            "embedding_signature": "onnx:512",
        }
        op = begin_operation(
            op_root, kind="switch", target_identity=target, operation_id="op-real-01"
        )
        counts = {name: 0 for name in Base.metadata.tables}
        baseline = {
            "table_counts": counts,
            "content_digest": "a" * 64,
            "kb_manifest_sha256": "b" * 64,
        }
        with pytest.raises(RuntimeError, match="SIMULATED_CRASH_AFTER_POINTER_WRITE"):
            publish_runtime_pointer(
                op_root,
                operation_id=op["operation_id"],
                target_identity=target,
                source_sqlite_sha256="c" * 64,
                source_wal_sha256=None,
                snapshot_sha256="d" * 64,
                switch_baseline=baseline,
                kb_runtime_relpath="kb_managed/kb-opid01",
                backup_evidence={
                    "batch_id": "pg-batch-opid-01",
                    "manifest_sha256": "e" * 64,
                    "restore_verified": True,
                    "restored_kb_manifest_sha256": "b" * 64,
                    "restored_content_digest": "a" * 64,
                    "restored_table_count": len(counts),
                    "restored_table_counts": dict(counts),
                },
                verification_evidence={
                    "operation_id": op["operation_id"],
                    "target_key": target_identity_key(target),
                    "source_sqlite_sha256": "c" * 64,
                    "reconciliation_ok": True,
                    "rag_permissions_ok": True,
                    "backup_restore_verified": True,
                    "app_readback_ok": True,
                    "revoked_login_sessions": 0,
                    "probe_session_rows": 0,
                },
                requires_source_target_recheck=False,
                _crash_after_stage="pointer",
            )
        assert inspect_desktop_switch_state(op_root).action == "recoverable_publish"
        with pytest.raises(DesktopPostgresError) as wrong_exc:
            recover_local_desktop_switch(
                op_root,
                operation_id="incorrect-op",
                confirm_operation_id="incorrect-op",
            )
        assert wrong_exc.value.code == "RECOVER_OPERATION_MISMATCH"
        assert inspect_desktop_switch_state(op_root).action == "recoverable_publish"

        fixed_rec = recover_local_desktop_switch(
            op_root,
            operation_id="op-real-01",
            confirm_operation_id="op-real-01",
        )
        assert fixed_rec["status"] == "finalized"
        assert inspect_desktop_switch_state(op_root).action == "start_postgres"
    finally:
        if (sim_root / ".desktop" / "postgres-instance.json").is_file():
            destroy_managed_instance(sim_root)
        shutil.rmtree(outside_base, ignore_errors=True)


@pytest.mark.asyncio
async def test_b2_5_repair_a_rollback_intent_crash_rejects_pg_and_kb_drift_then_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Module A (real PG16): intent crash + same-count PG/KB drift MUST block recover."""
    sim_root = tmp_path / "sim_mod_a_pg16"
    model_dir = _build_synth_model_dir(tmp_path / "onnx_a")
    outside_base = _outside_temp_dir("smartpv-b25-moda-")
    cleanup_ok = False
    try:
        seed = _seed_sim_desktop(sim_root, model_dir=model_dir, knowledge_access_enabled=False)
        pre = preflight_local_desktop_switch(
            sim_root, recovery_root=outside_base, check_onnx_imports=False, probe_docker=True
        )
        assert pre["ok"] is True
        switch_op_id = "op-b25-moda-sw-01"
        res = await apply_local_desktop_switch(
            sim_root,
            recovery_root=outside_base,
            operation_id=switch_op_id,
            confirm_operation_id=switch_op_id,
            expected_plan_digest=pre["plan_digest"],
            confirm_no_pending_tasks=True,
            confirm_no_unsent_drafts=True,
            login_credentials=[
                (seed["admin_username"], seed["admin_password"]),
                (seed["user_username"], seed["user_password"]),
            ],
            queries=["直流绝缘"],
            embedding_probe_backend=_make_synth_probe_backend(512),
            allow_missing_onnx_imports=True,
        )
        assert res["ok"] is True
        endpoint = res["endpoint"]

        # Trigger rollback intent crash.
        rb_op_id = "rb-b25-moda-01"
        with pytest.raises(RuntimeError, match="SIMULATED_CRASH_AFTER_ROLLBACK_INTENT"):
            execute_local_desktop_rollback(
                sim_root,
                recovery_root=outside_base,
                operation_id=rb_op_id,
                confirm_operation_id=rb_op_id,
                confirm_switch_operation_id=switch_op_id,
                _crash_after_rollback_stage="intent",
            )
        assert inspect_desktop_switch_state(sim_root).action == "recoverable_rollback"

        # 1. Same-count UPDATE on messages.content MUST make recover reject!
        eng = create_async_engine(endpoint.render_url(), poolclass=pool.NullPool)
        orig_content = f"直流绝缘故障怎么排查-{seed['tag']}"
        try:
            async with eng.begin() as conn:
                await conn.execute(
                    sa.text("UPDATE messages SET content = :c WHERE id = :id"),
                    {"c": "中断期间同数更新内容", "id": seed["msg_a_id"]},
                )
            with pytest.raises(DesktopPostgresError) as pg_exc:
                recover_local_desktop_switch(
                    sim_root, operation_id=rb_op_id, confirm_operation_id=rb_op_id
                )
            assert pg_exc.value.code == "CONTENT_MUTATED_DETECTED"
            assert inspect_desktop_switch_state(sim_root).action == "recoverable_rollback"
            blk_st, _bh, blk_popens = _run_headless_start_desktop_mock_popen(sim_root, monkeypatch)
            assert blk_st["stage"] == "failed"
            assert blk_popens == []
        finally:
            async with eng.begin() as conn:
                await conn.execute(
                    sa.text("UPDATE messages SET content = :c WHERE id = :id"),
                    {"c": orig_content, "id": seed["msg_a_id"]},
                )
            await eng.dispose()

        # 2. Mutating running managed KB MUST make recover reject!
        managed_kb_rel = read_runtime_pointer(sim_root)["kb_evidence"]["kb_runtime_relpath"]
        drift_file = sim_root / managed_kb_rel / "drift_after_intent.md"
        drift_file.write_text("kb drift", encoding="utf-8")
        try:
            with pytest.raises(DesktopPostgresError) as kb_exc:
                recover_local_desktop_switch(
                    sim_root, operation_id=rb_op_id, confirm_operation_id=rb_op_id
                )
            assert kb_exc.value.code == "KB_MUTATED_DETECTED"
            assert inspect_desktop_switch_state(sim_root).action == "recoverable_rollback"
        finally:
            drift_file.unlink()

        # 3. Clean state -> recover succeeds & repeating recover is idempotent.
        rec1 = recover_local_desktop_switch(
            sim_root, operation_id=rb_op_id, confirm_operation_id=rb_op_id
        )
        assert rec1["status"] == "finalized"
        assert inspect_desktop_switch_state(sim_root).action == "start_rolled_back_legacy"
        rec2 = recover_local_desktop_switch(
            sim_root, operation_id=rb_op_id, confirm_operation_id=rb_op_id
        )
        assert rec2["status"] == "already_finalized"
    finally:
        if (sim_root / ".desktop" / "postgres-instance.json").is_file():
            cleanup = destroy_managed_instance(sim_root)
            cleanup_ok = bool(cleanup.get("ok"))
        else:
            cleanup_ok = True
        shutil.rmtree(outside_base, ignore_errors=True)
        assert cleanup_ok is True


@pytest.mark.asyncio
async def test_b2_5_repair_a_rollback_clear_sessions_crash_direct_recover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Module A: real PG16 crash at clear_sessions -> direct recover & idempotent repeat."""
    sim_root = tmp_path / "sim_mod_a_cs"
    model_dir = _build_synth_model_dir(tmp_path / "onnx_a_cs")
    outside_base = _outside_temp_dir("smartpv-b25-modacs-")
    cleanup_ok = False
    try:
        seed = _seed_sim_desktop(sim_root, model_dir=model_dir, knowledge_access_enabled=False)
        pre = preflight_local_desktop_switch(
            sim_root, recovery_root=outside_base, check_onnx_imports=False, probe_docker=True
        )
        assert pre["ok"] is True
        switch_op_id = "op-b25-modacs-sw-01"
        res = await apply_local_desktop_switch(
            sim_root,
            recovery_root=outside_base,
            operation_id=switch_op_id,
            confirm_operation_id=switch_op_id,
            expected_plan_digest=pre["plan_digest"],
            confirm_no_pending_tasks=True,
            confirm_no_unsent_drafts=True,
            login_credentials=[
                (seed["admin_username"], seed["admin_password"]),
                (seed["user_username"], seed["user_password"]),
            ],
            queries=["直流绝缘"],
            embedding_probe_backend=_make_synth_probe_backend(512),
            allow_missing_onnx_imports=True,
        )
        assert res["ok"] is True

        rb_op_id = "rb-b25-modacs-01"
        with pytest.raises(RuntimeError, match="SIMULATED_CRASH_AFTER_ROLLBACK_CLEAR_SESSIONS"):
            execute_local_desktop_rollback(
                sim_root,
                recovery_root=outside_base,
                operation_id=rb_op_id,
                confirm_operation_id=rb_op_id,
                confirm_switch_operation_id=switch_op_id,
                _crash_after_rollback_stage="clear_sessions",
            )
        assert inspect_desktop_switch_state(sim_root).action == "recoverable_rollback"
        blk_st, _bh, blk_popens = _run_headless_start_desktop_mock_popen(sim_root, monkeypatch)
        assert blk_st["stage"] == "failed"
        assert blk_st["error_code"] == "DESKTOP_ROLLBACK_INCOMPLETE"
        assert blk_popens == []

        rec1 = recover_local_desktop_switch(
            sim_root, operation_id=rb_op_id, confirm_operation_id=rb_op_id
        )
        assert rec1["status"] == "finalized"
        assert inspect_desktop_switch_state(sim_root).action == "start_rolled_back_legacy"
        rec2 = recover_local_desktop_switch(
            sim_root, operation_id=rb_op_id, confirm_operation_id=rb_op_id
        )
        assert rec2["status"] == "already_finalized"
    finally:
        if (sim_root / ".desktop" / "postgres-instance.json").is_file():
            cleanup = destroy_managed_instance(sim_root)
            cleanup_ok = bool(cleanup.get("ok"))
        else:
            cleanup_ok = True
        shutil.rmtree(outside_base, ignore_errors=True)
        assert cleanup_ok is True

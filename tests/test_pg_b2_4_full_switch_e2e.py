"""PG04-B2.3+B2.4 R2 blocking 1: real switch_desktop_pg.py CLI end-to-end verification."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tarfile
import time
import urllib.request
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy import pool
from sqlalchemy.ext.asyncio import create_async_engine

from support_agent.desktop_postgres import (
    DesktopPostgresError,
    DesktopPostgresManager,
    destroy_managed_instance,
)
from support_agent.desktop_switch import (
    execute_desktop_sqlite_to_pg_switch,
    load_operation_state,
    read_runtime_pointer,
)
from support_agent.services.auth import hash_password
from support_agent.services.pg_continuous_backup import load_pg_backup_registry

ROOT = Path(__file__).resolve().parents[1]


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _mini_oam_tar(tag: str) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        data = f"<Device id='{tag}'/>".encode()
        info = tarfile.TarInfo("backup/device/south_device.xml")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


_SEED_SQLITE_SCRIPT = r"""
import asyncio, base64, hashlib, json, sqlite3, sys
from datetime import UTC, datetime
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from support_agent.db import Base
from support_agent.models import (
    AuditLog, Conversation, DocumentAccessGrant, DocumentChunk, Feedback,
    LoginSession, Message, MessageImage, OamPackageArtifact, OamSessionContext,
    SourceDocument, UserAccount,
)

cfg = json.loads(sys.argv[1])

async def run():
    eng = create_async_engine(cfg["sqlite_url"])
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(eng, expire_on_commit=False)
    ts = datetime(2026, 12, 22, 3, 4, 5, 123456, tzinfo=UTC)
    img_b = base64.b64decode(cfg["img_b64"])
    oam_b = base64.b64decode(cfg["oam_b64"])
    north_b = base64.b64decode(cfg["north_b64"])
    vec = [0.0] * 512
    vec[0] = 0.8
    vec[511] = 0.1
    tag = cfg["tag"]
    async with factory() as db:
        db.add(UserAccount(
            id=cfg["user_id"], username=cfg["username"],
            password_hash=cfg["pw_hash"], role="user", active=True,
        ))
        db.add(UserAccount(
            id=cfg["other_user_id"], username=cfg["other_username"],
            password_hash=cfg["other_pw_hash"], role="user", active=True,
        ))
        db.add(LoginSession(
            token_hash=cfg["old_token_hash"],
            user_id=cfg["user_id"],
            expires_at=int(ts.timestamp()) + 3600,
        ))
        db.add(Conversation(id=cfg["conv_id"], user_id=cfg["user_id"], created_at=ts))
        db.add(Message(
            id=cfg["msg_b_id"], session_id=cfg["conv_id"], role="assistant",
            content=f"回答-{tag}", citations=[], created_at=ts,
        ))
        db.add(Message(
            id=cfg["msg_a_id"], session_id=cfg["conv_id"], role="user",
            content=f"提问-{tag}", citations=[], created_at=ts,
        ))
        db.add(MessageImage(
            message_id=cfg["msg_a_id"], position=0, content_type="image/png", data=img_b,
        ))
        db.add(SourceDocument(
            id=cfg["doc_id"], filename=cfg["kb_filename"],
            content_type="text/markdown", checksum=hashlib.sha256(b"doc").hexdigest(),
        ))
        db.add(DocumentChunk(
            id=cfg["chunk_id"], document_id=cfg["doc_id"], position=0,
            content="直流绝缘故障处理",
            chunk_metadata={
                "visibility": "private", "enabled": True, "embedding_signature": "onnx:512",
            },
            embedding=vec,
        ))
        db.add(DocumentChunk(
            id=cfg["disabled_chunk_id"], document_id=cfg["doc_id"], position=1,
            content="停用片段",
            chunk_metadata={
                "visibility": "private", "enabled": False, "embedding_signature": "onnx:512",
            },
            embedding=vec,
        ))
        db.add(DocumentAccessGrant(document_id=cfg["doc_id"], user_id=cfg["user_id"]))
        db.add(OamSessionContext(
            session_id=cfg["conv_id"], user_id=cfg["user_id"],
            base_backup_name="base.tar.gz", base_backup_data=oam_b,
            north_name="north.xlsx", north_data=north_b,
        ))
        db.add(OamPackageArtifact(
            session_id=cfg["conv_id"], message_id=cfg["msg_b_id"], user_id=cfg["user_id"],
            filename="pkg.tar.gz", size_bytes=len(oam_b), summary={}, data=oam_b,
        ))
        db.add(Feedback(message_id=cfg["msg_b_id"], rating=1, comment="ok"))
        db.add(AuditLog(actor=cfg["user_id"], action="seed", resource=cfg["conv_id"], detail={}))
        await db.commit()
    await eng.dispose()
    conn = sqlite3.connect(cfg["sqlite_path"])
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.close()

asyncio.run(run())
"""


def _seed_full_18_table_sqlite_and_kb(sqlite_path: Path, kb_dir: Path) -> dict[str, Any]:
    unique_tag = secrets.token_hex(6)
    username = f"migrated_{unique_tag}"
    other_username = f"other_{unique_tag}"
    password = f"Sw_{secrets.token_hex(6)}"
    other_password = f"Ot_{secrets.token_hex(6)}"
    user_id = f"uid-{unique_tag}"
    other_user_id = f"uid-other-{unique_tag}"
    conv_id = f"conv-{unique_tag}"
    msg_a_id = f"msg-a-{unique_tag}"
    msg_b_id = f"msg-b-{unique_tag}"
    doc_id = f"doc-{unique_tag}"
    chunk_id = f"chk-{unique_tag}"
    disabled_chunk_id = f"chk-dis-{unique_tag}"
    old_token_hash = f"tok-{unique_tag}"
    img_bytes = f"PNG-BINARY-{unique_tag}".encode()
    oam_bytes = _mini_oam_tar(unique_tag)
    north_bytes = f"NORTH-XLSX-{unique_tag}".encode()

    kb_dir.mkdir(parents=True, exist_ok=True)
    kb_file = kb_dir / f"manual_{unique_tag}.md"
    kb_file.write_text(
        f"# 合成手册 {unique_tag}\n\n## 绝缘\n\n直流绝缘故障处理。\n", encoding="utf-8"
    )

    sqlite_url = f"sqlite+aiosqlite:///{sqlite_path.as_posix()}"
    env = os.environ.copy()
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
    env["DATABASE_URL"] = sqlite_url
    env["EMBEDDING_BACKEND"] = "onnx"
    env["EMBEDDING_DIMENSION"] = "512"
    env["SUPPORT_AGENT_ALLOW_LEGACY_SQLITE"] = "1"

    payload = {
        "sqlite_url": sqlite_url,
        "sqlite_path": str(sqlite_path),
        "tag": unique_tag,
        "username": username,
        "other_username": other_username,
        "pw_hash": hash_password(password),
        "other_pw_hash": hash_password(other_password),
        "user_id": user_id,
        "other_user_id": other_user_id,
        "conv_id": conv_id,
        "msg_a_id": msg_a_id,
        "msg_b_id": msg_b_id,
        "doc_id": doc_id,
        "chunk_id": chunk_id,
        "disabled_chunk_id": disabled_chunk_id,
        "old_token_hash": old_token_hash,
        "kb_filename": kb_file.name,
        "img_b64": base64.b64encode(img_bytes).decode("ascii"),
        "oam_b64": base64.b64encode(oam_bytes).decode("ascii"),
        "north_b64": base64.b64encode(north_bytes).decode("ascii"),
    }
    seeded = subprocess.run(
        [sys.executable, "-u", "-c", _SEED_SQLITE_SCRIPT, json.dumps(payload)],
        env=env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        text=True,
        timeout=60,
        check=False,
    )
    assert seeded.returncode == 0, seeded.stdout + seeded.stderr
    return {
        "unique_tag": unique_tag,
        "username": username,
        "other_username": other_username,
        "password": password,
        "other_password": other_password,
        "user_id": user_id,
        "other_user_id": other_user_id,
        "conv_id": conv_id,
        "msg_a_id": msg_a_id,
        "msg_b_id": msg_b_id,
        "doc_id": doc_id,
        "chunk_id": chunk_id,
        "disabled_chunk_id": disabled_chunk_id,
        "old_token_hash": old_token_hash,
        "img_sha256": hashlib.sha256(img_bytes).hexdigest(),
        "oam_sha256": hashlib.sha256(oam_bytes).hexdigest(),
    }


def _verify_live_desktop_server(data_root: Path, endpoint: Any, seed: dict[str, Any]) -> bool:
    port = _pick_free_port()
    token = secrets.token_hex(12)
    stop_req = data_root / ".desktop" / "service-stop.request"
    stop_req.unlink(missing_ok=True)
    env = os.environ.copy()
    env.pop("SUPPORT_AGENT_ALLOW_LEGACY_SQLITE", None)
    env["SUPPORT_AGENT_DATA_DIR"] = str(data_root)
    env["SUPPORT_AGENT_DESKTOP_PG"] = "1"
    env["DATABASE_URL"] = endpoint.render_url()
    env["AUTO_CREATE_SCHEMA"] = "false"
    env["EMBEDDING_BACKEND"] = endpoint.embedding_backend
    env["EMBEDDING_DIMENSION"] = str(endpoint.embedding_dimension)
    env["AUTH_ENABLED"] = "true"
    env["KNOWLEDGE_ACCESS_ENABLED"] = "true"
    env["AUTOMATIC_BACKUP_ENABLED"] = "false"
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONPATH"] = os.pathsep.join([str(ROOT / "src"), str(ROOT / ".localdeps")])
    proc = subprocess.Popen(
        [
            sys.executable, "-u", str(ROOT / "scripts" / "desktop_server.py"),
            "--port", str(port), "--token", token, "--parent", str(os.getpid()),
        ],
        cwd=str(data_root),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
        text=True,
    )
    try:
        base_url = f"http://127.0.0.1:{port}"
        for _ in range(60):
            if proc.poll() is not None:
                return False
            try:
                with urllib.request.urlopen(f"{base_url}/ready", timeout=2) as resp:
                    if resp.status == 200:
                        break
            except Exception:
                time.sleep(0.5)
        else:
            return False

        with httpx.Client(base_url=base_url, timeout=10.0) as client:
            if client.post(
                "/auth/login", json={"username": seed["username"], "password": seed["password"]}
            ).status_code != 200:
                return False
            sess = client.get(f"/sessions/{seed['conv_id']}")
            if sess.status_code != 200:
                return False
            if [m["id"] for m in sess.json()["messages"]] != [seed["msg_a_id"], seed["msg_b_id"]]:
                return False
            att = client.get(
                f"/sessions/{seed['conv_id']}/attachments", params={"filename": "base.tar.gz"}
            )
            return att.status_code == 200 and (
                hashlib.sha256(att.content).hexdigest() == seed["oam_sha256"]
            )
    finally:
        stop_req.write_text(token, encoding="ascii")
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.terminate()
            proc.wait(timeout=5)


def test_real_switch_cli_missing_spec_refuses_before_creating_resources(tmp_path: Path) -> None:
    """R2 blocking 1 negative: invoking CLI without --verify-spec fails before creating PG."""
    data_root = tmp_path / "cli_no_spec"
    data_root.mkdir()
    sqlite_path = data_root / "legacy_source.db"
    kb_dir = data_root / "knowledge_base"
    _seed_full_18_table_sqlite_and_kb(sqlite_path, kb_dir)
    cwd_dir = tmp_path / "other_cwd"
    cwd_dir.mkdir()

    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONPATH"] = os.pathsep.join([str(ROOT / "src"), str(ROOT / ".localdeps")])
    proc = subprocess.run(
        [
            sys.executable, str(ROOT / "scripts" / "switch_desktop_pg.py"),
            "--isolated-root", str(data_root),
            "--source-sqlite", str(sqlite_path),
            "--kb-dir", str(kb_dir),
        ],
        cwd=str(cwd_dir),
        env=env,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 1
    assert "SWITCH_PRECHECK_INVALID" in proc.stderr
    assert not (data_root / ".desktop" / "postgres-instance.json").exists()
    assert not (data_root / ".desktop" / "runtime-pointer.json").exists()


@pytest.mark.asyncio
async def test_real_switch_cli_end_to_end_and_restart_readback(tmp_path: Path) -> None:
    """R2 blocking 1 positive: real CLI from temp cwd switches 18-table WAL SQLite -> PG16."""
    data_root = tmp_path / "cli_ok_desktop"
    data_root.mkdir()
    (data_root / ".env").write_text(
        "LLM_ENABLE_THINKING=true\nREMOTE_AGENT_LOOP_ENABLED=true\n"
        "DATABASE_URL=sqlite+aiosqlite:///./bad_override.db\n",
        encoding="utf-8",
    )
    sqlite_path = data_root / "legacy_source.db"
    kb_dir = data_root / "knowledge_base"
    cwd_dir = tmp_path / "temp_cwd"
    cwd_dir.mkdir()
    seed = _seed_full_18_table_sqlite_and_kb(sqlite_path, kb_dir)

    spec_path = tmp_path / "verify_spec.json"
    spec_path.write_text(
        json.dumps(
            {
                "username": seed["username"],
                "password_env": "SYNTH_SW_PW",
                "unauthorized_username": seed["other_username"],
                "unauthorized_password_env": "SYNTH_OT_PW",
                "conv_id": seed["conv_id"],
                "expected_message_ids": [seed["msg_a_id"], seed["msg_b_id"]],
                "expected_attachment_filename": "base.tar.gz",
                "expected_attachment_sha256": seed["oam_sha256"],
                "authorized_user_id": seed["user_id"],
                "unauthorized_user_id": seed["other_user_id"],
                "restricted_doc_id": seed["doc_id"],
                "disabled_chunk_id": seed["disabled_chunk_id"],
                "rag_queries": ["直流绝缘"],
                "probe_vectors_by_query": {
                    "直流绝缘": {"dim": 512, "values": {"0": 0.8, "511": 0.1}}
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    env = os.environ.copy()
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
    env["SYNTH_SW_PW"] = seed["password"]
    env["SYNTH_OT_PW"] = seed["other_password"]

    try:
        proc = subprocess.run(
            [
                sys.executable, str(ROOT / "scripts" / "switch_desktop_pg.py"),
                "--isolated-root", str(data_root),
                "--source-sqlite", str(sqlite_path),
                "--kb-dir", str(kb_dir),
                "--verify-spec", str(spec_path),
            ],
            cwd=str(cwd_dir),
            env=env,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            text=True,
            timeout=240,
            check=False,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert seed["password"] not in proc.stdout + proc.stderr
        assert seed["other_password"] not in proc.stdout + proc.stderr
        out = json.loads(proc.stdout.strip().splitlines()[-1])
        assert out["ok"] is True
        assert out["snapshot_cleanup_status"] == "cleaned"
        assert out["kb_runtime_relpath"].startswith("kb_managed/")
        assert len(out["record_digest"]) == 64

        pointer = read_runtime_pointer(data_root)
        assert pointer is not None and pointer["mode"] == "postgres"
        assert pointer["schema_version"] == 2
        assert pointer["record_digest"] == out["record_digest"]
        assert (data_root / pointer["kb_evidence"]["kb_runtime_relpath"]).is_dir()
        assert pointer["verification_evidence"]["app_readback_ok"] is True
        assert pointer["verification_evidence"]["backup_restore_verified"] is True
        # Snapshot work dirs must have been cleaned.
        assert list((data_root / ".desktop").glob("switch-work-*")) == []

        reg = load_pg_backup_registry(data_root / ".backups")
        assert reg and reg[0]["restore_verified"] is True

        # Restart container and verify port re-resolution + live server readback.
        mgr = DesktopPostgresManager(data_root)
        ep1 = mgr.ensure_ready(embedding_backend="onnx", embedding_dimension=512)
        subprocess.run(["docker", "stop", ep1.container_id], capture_output=True, check=True)
        ep2 = mgr.ensure_ready(embedding_backend="onnx", embedding_dimension=512)
        assert ep2.container_id == ep1.container_id and ep2.volume_name == ep1.volume_name
        assert _verify_live_desktop_server(data_root, ep2, seed) is True

        eng = create_async_engine(ep2.render_url(), poolclass=pool.NullPool)
        try:
            async with eng.connect() as conn:
                old_tok_cnt = await conn.execute(
                    sa.text("SELECT COUNT(*) FROM login_sessions WHERE token_hash = :tok"),
                    {"tok": seed["old_token_hash"]},
                )
                assert old_tok_cnt.scalar_one() == 0
        finally:
            await eng.dispose()
    finally:
        if (data_root / ".desktop" / "postgres-instance.json").is_file():
            cleanup = destroy_managed_instance(data_root)
            assert cleanup["ok"] is True, cleanup
        shutil.rmtree(data_root, ignore_errors=True)


def _write_verify_spec(
    spec_path: Path,
    seed: dict[str, Any],
    *,
    rag_queries: list[str] | None = None,
    probe_vectors: dict[str, Any] | None = None,
) -> None:
    queries = rag_queries if rag_queries is not None else ["直流绝缘"]
    vectors = probe_vectors if probe_vectors is not None else {
        "直流绝缘": {"dim": 512, "values": {"0": 0.8, "511": 0.1}}
    }
    spec_path.write_text(
        json.dumps(
            {
                "username": seed["username"],
                "password_env": "SYNTH_SW_PW",
                "unauthorized_username": seed["other_username"],
                "unauthorized_password_env": "SYNTH_OT_PW",
                "conv_id": seed["conv_id"],
                "expected_message_ids": [seed["msg_a_id"], seed["msg_b_id"]],
                "expected_attachment_filename": "base.tar.gz",
                "expected_attachment_sha256": seed["oam_sha256"],
                "authorized_user_id": seed["user_id"],
                "unauthorized_user_id": seed["other_user_id"],
                "restricted_doc_id": seed["doc_id"],
                "disabled_chunk_id": seed["disabled_chunk_id"],
                "rag_queries": queries,
                "probe_vectors_by_query": vectors,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def _cli_env(extra: dict[str, str]) -> dict[str, str]:
    env = os.environ.copy()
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
    env.update(extra)
    return env


def test_real_switch_cli_wrong_credentials_refuses_and_quarantines(tmp_path: Path) -> None:
    """R2 blocking 1 negative: wrong login password blocks pointer publish & quarantines."""
    data_root = tmp_path / "cli_bad_pw"
    data_root.mkdir()
    sqlite_path = data_root / "legacy_source.db"
    kb_dir = data_root / "knowledge_base"
    seed = _seed_full_18_table_sqlite_and_kb(sqlite_path, kb_dir)
    spec_path = tmp_path / "bad_pw_spec.json"
    _write_verify_spec(spec_path, seed)
    wrong_pw = f"Wrong_{secrets.token_hex(6)}"
    try:
        proc = subprocess.run(
            [
                sys.executable, str(ROOT / "scripts" / "switch_desktop_pg.py"),
                "--isolated-root", str(data_root),
                "--source-sqlite", str(sqlite_path),
                "--kb-dir", str(kb_dir),
                "--verify-spec", str(spec_path),
            ],
            cwd=str(tmp_path),
            env=_cli_env({"SYNTH_SW_PW": wrong_pw, "SYNTH_OT_PW": seed["other_password"]}),
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            text=True,
            timeout=240,
            check=False,
        )
        assert proc.returncode == 1
        assert "SWITCH_APP_READBACK_FAILED" in proc.stderr
        assert wrong_pw not in proc.stdout + proc.stderr
        assert not (data_root / ".desktop" / "runtime-pointer.json").exists()
        assert load_operation_state(data_root)["quarantined_targets"]
    finally:
        if (data_root / ".desktop" / "postgres-instance.json").is_file():
            cleanup = destroy_managed_instance(data_root)
            assert cleanup["ok"] is True, cleanup
        shutil.rmtree(data_root, ignore_errors=True)


def test_real_switch_cli_empty_recall_refuses_and_quarantines(tmp_path: Path) -> None:
    """R2 blocking 1 negative: empty recall query blocks pointer publish & quarantines."""
    data_root = tmp_path / "cli_empty_recall"
    data_root.mkdir()
    sqlite_path = data_root / "legacy_source.db"
    kb_dir = data_root / "knowledge_base"
    seed = _seed_full_18_table_sqlite_and_kb(sqlite_path, kb_dir)
    spec_path = tmp_path / "empty_recall_spec.json"
    _write_verify_spec(
        spec_path,
        seed,
        rag_queries=["完全不匹配的合成关键词xyz999"],
        probe_vectors={"完全不匹配的合成关键词xyz999": {"dim": 512, "values": {}}},
    )
    try:
        proc = subprocess.run(
            [
                sys.executable, str(ROOT / "scripts" / "switch_desktop_pg.py"),
                "--isolated-root", str(data_root),
                "--source-sqlite", str(sqlite_path),
                "--kb-dir", str(kb_dir),
                "--verify-spec", str(spec_path),
            ],
            cwd=str(tmp_path),
            env=_cli_env({"SYNTH_SW_PW": seed["password"], "SYNTH_OT_PW": seed["other_password"]}),
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            text=True,
            timeout=240,
            check=False,
        )
        assert proc.returncode == 1
        assert "SWITCH_EMPTY_RECALL" in proc.stderr
        assert seed["password"] not in proc.stdout + proc.stderr
        assert not (data_root / ".desktop" / "runtime-pointer.json").exists()
        assert load_operation_state(data_root)["quarantined_targets"]
    finally:
        if (data_root / ".desktop" / "postgres-instance.json").is_file():
            cleanup = destroy_managed_instance(data_root)
            assert cleanup["ok"] is True, cleanup
        shutil.rmtree(data_root, ignore_errors=True)


@pytest.mark.asyncio
async def test_switch_source_mutation_during_window_refuses_and_quarantines(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2 blocking 1 negative: mutating source SQLite/WAL mid-switch refuses publish."""
    import sqlite3

    data_root = tmp_path / "cli_src_mutated"
    data_root.mkdir()
    sqlite_path = data_root / "legacy_source.db"
    kb_dir = data_root / "knowledge_base"
    seed = _seed_full_18_table_sqlite_and_kb(sqlite_path, kb_dir)
    monkeypatch.setenv("SYNTH_SW_PW", seed["password"])
    monkeypatch.setenv("SYNTH_OT_PW", seed["other_password"])
    spec = {
        "username": seed["username"],
        "password_env": "SYNTH_SW_PW",
        "unauthorized_username": seed["other_username"],
        "unauthorized_password_env": "SYNTH_OT_PW",
        "conv_id": seed["conv_id"],
        "expected_message_ids": [seed["msg_a_id"], seed["msg_b_id"]],
        "authorized_user_id": seed["user_id"],
        "unauthorized_user_id": seed["other_user_id"],
        "restricted_doc_id": seed["doc_id"],
        "disabled_chunk_id": seed["disabled_chunk_id"],
        "rag_queries": ["直流绝缘"],
        "probe_vectors_by_query": {
            "直流绝缘": {"dim": 512, "values": {"0": 0.8, "511": 0.1}}
        },
    }

    write_blocked = {"locked": False}

    def _mutate_source_and_pass(_ep: Any, _recon: dict[str, Any]) -> bool:
        conn = sqlite3.connect(str(sqlite_path), timeout=0)
        try:
            conn.execute(
                "INSERT INTO audit_logs (id, actor, action, resource, detail, created_at) "
                "VALUES ('mut-1', 'u', 'late_write', 'r', '{}', '2026-12-25 00:00:00')"
            )
            conn.commit()
        except sqlite3.OperationalError:
            write_blocked["locked"] = True
        finally:
            conn.close()
        return True

    try:
        try:
            res = await execute_desktop_sqlite_to_pg_switch(
                data_root,
                source_sqlite_path=sqlite_path,
                kb_dir=kb_dir,
                verify_spec=spec,
                app_readback_verifier=_mutate_source_and_pass,
            )
        except DesktopPostgresError as exc:
            assert exc.code == "SOURCE_MUTATED_DURING_SWITCH"
            assert not (data_root / ".desktop" / "runtime-pointer.json").exists()
            assert load_operation_state(data_root)["quarantined_targets"]
            assert list((data_root / ".desktop").glob("switch-work-*")) == []
        else:
            # Repair2 holds BEGIN IMMEDIATE through publish: concurrent write MUST be locked out!
            assert write_blocked["locked"] is True
            assert res["ok"] is True
            chk = sqlite3.connect(str(sqlite_path))
            try:
                cnt = chk.execute("SELECT COUNT(*) FROM audit_logs WHERE id = 'mut-1'").fetchone()
                assert cnt[0] == 0
            finally:
                chk.close()
    finally:
        if (data_root / ".desktop" / "postgres-instance.json").is_file():
            cleanup = destroy_managed_instance(data_root)
            assert cleanup["ok"] is True, cleanup
        shutil.rmtree(data_root, ignore_errors=True)

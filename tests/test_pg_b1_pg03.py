"""Ephemeral real PostgreSQL backup & isolated restore drill tests for Tier 2 B1-PG03."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import subprocess
import sys
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

ROOT = Path(__file__).resolve().parents[1]


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env: dict[str, str] = {}
    for key in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATH", "PATHEXT", "TEMP", "TMP"):
        if key in os.environ:
            env[key] = os.environ[key]
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["DISABLE_SQLALCHEMY_CEXT"] = "1"
    env["PYTHONPATH"] = os.pathsep.join(
        [
            str(ROOT / "src"),
            str(ROOT / ".localdeps"),
            str(ROOT / ".localdeps" / "win32"),
            str(ROOT / ".localdeps" / "win32" / "lib"),
            str(ROOT / ".testdeps"),
        ]
    )
    if extra:
        env.update(extra)
    return env


def _parse_json_stdout(proc: subprocess.CompletedProcess[str], step_label: str) -> dict:
    __tracebackhide__ = True
    raw = (proc.stdout or "").strip()
    parsed: object = None
    ok = False
    try:
        parsed = json.loads(raw)
        ok = True
    except Exception:
        ok = False
    if not ok:
        pytest.fail(f"SUBPROCESS_JSON_INVALID: {step_label} 输出不是合法 JSON")
    if not isinstance(parsed, dict):
        pytest.fail(f"SUBPROCESS_JSON_INVALID: {step_label} JSON 顶层结构非对象")
    return parsed


def _assert_no_secret_leak(
    proc: subprocess.CompletedProcess[str], *secrets_to_hide: str
) -> None:
    __tracebackhide__ = True
    stdout_text = proc.stdout or ""
    stderr_text = proc.stderr or ""
    for idx, secret in enumerate(secrets_to_hide):
        if not secret:
            continue
        if secret in stdout_text:
            pytest.fail(f"SECRET_LEAK_DETECTED: stdout 泄露第 {idx + 1} 项受保护凭据/敏感标记")
        if secret in stderr_text:
            pytest.fail(f"SECRET_LEAK_DETECTED: stderr 泄露第 {idx + 1} 项受保护凭据/敏感标记")


def _assert_exit_zero(proc: subprocess.CompletedProcess[str], step_label: str) -> None:
    __tracebackhide__ = True
    if proc.returncode != 0:
        pytest.fail(f"SUBPROCESS_EXIT_NONZERO: {step_label} 失败（exit_code={proc.returncode}）")


def _assert_exit_nonzero(proc: subprocess.CompletedProcess[str], step_label: str) -> None:
    __tracebackhide__ = True
    if proc.returncode == 0:
        pytest.fail(f"SUBPROCESS_EXIT_ZERO: {step_label} 预期拒绝但返回 0")


def test_b1_pg03_a_rejects_source_unmanaged_and_nonempty_targets(tmp_path):
    from support_agent.pg_restore_drill import (
        PgDrillSession,
        RestoreSafetyError,
        validate_restore_target,
    )

    with PgDrillSession(work_dir=tmp_path) as session:
        # 1. Source, restore target, and fault target must be three distinct databases.
        assert len({session.source_db, session.restore_db, session.fault_db}) == 3
        assert session.container_name.startswith("smartpv-b1pg03-")

        # 2. Reject restoring into the source database BEFORE any write.
        with pytest.raises(RestoreSafetyError) as exc_src:
            validate_restore_target(session, session.source_db)
        assert exc_src.value.error_category == "RESTORE_TARGET_IS_SOURCE"

        # 3. Reject restoring into any external/unmanaged DB name or external URL.
        for foreign_target in (
            "support_agent",
            "production_db",
            f"unmanaged_{secrets.token_hex(4)}",
            "postgresql+asyncpg://user:pass@127.0.0.1:5432/other_db",
        ):
            with pytest.raises(RestoreSafetyError) as exc_ext:
                validate_restore_target(session, foreign_target)
            assert exc_ext.value.error_category == "RESTORE_TARGET_UNMANAGED"

        # 4. Seed a marker table into fault_db (making it non-empty), verify pre-restore guard
        #    rejects it and leaves the existing table untouched.
        fault_url = session.db_url(session.fault_db)

        async def _seed_and_check_marker() -> int:
            eng = create_async_engine(fault_url)
            try:
                async with eng.begin() as conn:
                    await conn.execute(
                        sa.text("CREATE TABLE existing_guard_probe (id INT PRIMARY KEY)")
                    )
                    await conn.execute(
                        sa.text("INSERT INTO existing_guard_probe (id) VALUES (42)")
                    )
                with pytest.raises(RestoreSafetyError) as exc_ne:
                    validate_restore_target(session, session.fault_db)
                assert exc_ne.value.error_category == "RESTORE_TARGET_NOT_EMPTY"
                async with eng.connect() as conn:
                    return int(
                        (
                            await conn.execute(sa.text("SELECT id FROM existing_guard_probe"))
                        ).scalar_one()
                    )
            finally:
                await eng.dispose()

        assert asyncio.run(_seed_and_check_marker()) == 42


def test_b1_pg03_bc_dump_restore_integrity_and_tamper_detection(tmp_path):
    from support_agent.pg_restore_drill import (
        PgDrillSession,
        dump_pg_archive,
        initialize_source_database,
        restore_pg_archive,
        seed_synthetic_dataset,
        snapshot_dataset,
        verify_restored_database,
    )

    with PgDrillSession(work_dir=tmp_path) as session:
        iso_cwd = tmp_path / "isolated_bc"
        iso_cwd.mkdir()

        init_res = initialize_source_database(session, iso_cwd)
        assert init_res["ok"] is True

        seed_info = seed_synthetic_dataset(session)
        assert seed_info["user_count"] == 2
        assert seed_info["message_count"] >= 2
        assert seed_info["vector_dim"] == 384

        expected_snapshot = snapshot_dataset(session, session.source_db)
        archive = dump_pg_archive(session)
        assert archive.path.is_file()
        assert archive.size_bytes > 0
        assert len(archive.sha256) == 64
        assert "--no-owner" in archive.limitations
        assert "--no-privileges" in archive.limitations

        restore_res = restore_pg_archive(session, archive, session.restore_db)
        assert restore_res["ok"] is True

        ver_ok = verify_restored_database(session, expected_snapshot, session.restore_db, iso_cwd)
        assert ver_ok["ok"] is True
        assert ver_ok["schema_ok"] is True
        assert ver_ok["revision"] == "0001_initial_schema"
        assert ver_ok["table_count"] == 18
        assert ver_ok["attachment_sha256_verified"] is True
        assert ver_ok["vector_dim"] == 384
        assert ver_ok["utc_microseconds_verified"] is True
        assert ver_ok["app_layer_readback_ok"] is True

        # Tamper counterexample 1: flip 1 byte in message_images.data (same row count!)
        async def _tamper_one_byte_and_restore() -> bytes:
            eng = create_async_engine(session.db_url(session.restore_db))
            try:
                async with eng.begin() as conn:
                    orig = (
                        await conn.execute(
                            sa.text("SELECT data FROM message_images ORDER BY id LIMIT 1")
                        )
                    ).scalar_one()
                    mutated = bytes([orig[0] ^ 0xFF]) + orig[1:]
                    await conn.execute(
                        sa.text(
                            "UPDATE message_images SET data = :d "
                            "WHERE id = (SELECT id FROM message_images ORDER BY id LIMIT 1)"
                        ),
                        {"d": mutated},
                    )
                    return bytes(orig)
            finally:
                await eng.dispose()

        orig_img_bytes = asyncio.run(_tamper_one_byte_and_restore())
        ver_byte_tamper = verify_restored_database(
            session, expected_snapshot, session.restore_db, iso_cwd
        )
        assert ver_byte_tamper["ok"] is False
        assert "ATTACHMENT_HASH_MISMATCH" in ver_byte_tamper["error_categories"]

        # Restore bytes, then tamper counterexample 2: mutate conversation user_id (same row count!)
        async def _restore_byte_and_tamper_owner() -> None:
            eng = create_async_engine(session.db_url(session.restore_db))
            try:
                async with eng.begin() as conn:
                    await conn.execute(
                        sa.text(
                            "UPDATE message_images SET data = :d "
                            "WHERE id = (SELECT id FROM message_images ORDER BY id LIMIT 1)"
                        ),
                        {"d": orig_img_bytes},
                    )
                    await conn.execute(
                        sa.text(
                            "UPDATE conversations SET user_id = 'user-tampered-owner' "
                            "WHERE id = (SELECT id FROM conversations ORDER BY id LIMIT 1)"
                        )
                    )
            finally:
                await eng.dispose()

        asyncio.run(_restore_byte_and_tamper_owner())
        ver_owner_tamper = verify_restored_database(
            session, expected_snapshot, session.restore_db, iso_cwd
        )
        assert ver_owner_tamper["ok"] is False
        assert "OWNERSHIP_MISMATCH" in ver_owner_tamper["error_categories"]


def test_b1_pg03_d_fault_injection_and_rollback_semantics(tmp_path):
    from support_agent.pg_restore_drill import (
        DrillStageError,
        PgDrillSession,
        RestoreSafetyError,
        dump_pg_archive,
        initialize_source_database,
        restore_pg_archive,
        run_clean_repo_script,
        run_mid_restore_rollback_drill,
        seed_synthetic_dataset,
        snapshot_dataset,
    )

    with PgDrillSession(work_dir=tmp_path) as session:
        iso_cwd = tmp_path / "isolated_faults"
        iso_cwd.mkdir()

        init_res = initialize_source_database(session, iso_cwd)
        assert init_res["ok"] is True
        seed_synthetic_dataset(session)
        expected_snapshot = snapshot_dataset(session, session.source_db)
        archive = dump_pg_archive(session)

        # 1. Pre-restore rejection: SHA-256 mismatch (never invokes pg_restore).
        bad_sha_path = session.drill_dir / "bad_sha.dump"
        raw_bytes = archive.path.read_bytes()
        bad_sha_path.write_bytes(bytes([raw_bytes[0] ^ 0xFF]) + raw_bytes[1:])
        with pytest.raises(RestoreSafetyError) as exc_sha:
            restore_pg_archive(
                session,
                archive,
                session.fault_db,
                verify_sha256=True,
                archive_path_override=bad_sha_path,
            )
        assert exc_sha.value.error_category == "ARCHIVE_SHA256_MISMATCH"
        assert session.count_public_objects(session.fault_db) == 0
        assert snapshot_dataset(session, session.source_db) == expected_snapshot

        # 2. Truncated archive (512 bytes) bypassing pre-check -> pg_restore fails cleanly.
        trunc_path = session.drill_dir / "truncated.dump"
        trunc_path.write_bytes(raw_bytes[:512])
        with pytest.raises(DrillStageError) as exc_trunc:
            restore_pg_archive(
                session,
                archive,
                session.fault_db,
                verify_sha256=False,
                archive_path_override=trunc_path,
            )
        assert exc_trunc.value.error_category == "ARCHIVE_CORRUPT_OR_TRUNCATED"
        assert session.count_public_objects(session.fault_db) == 0
        chk_trunc = run_clean_repo_script(
            iso_cwd,
            "scripts/check_schema.py",
            ["--database-url", session.db_url(session.fault_db), "--json"],
            {"EMBEDDING_BACKEND": "hash", "EMBEDDING_DIMENSION": "384"},
        )
        _assert_no_secret_leak(chk_trunc, session.password, session.db_url(session.fault_db))
        assert chk_trunc.returncode == 1
        assert _parse_json_stdout(chk_trunc, "fault_trunc_check")["ok"] is False
        assert snapshot_dataset(session, session.source_db) == expected_snapshot

        # 3. Valid full archive failing MID-RESTORE inside --single-transaction -> full rollback
        #    back to 0 public tables, then target DB discarded via DROP DATABASE.
        mid_res = run_mid_restore_rollback_drill(session, archive, iso_cwd)
        assert mid_res["passed"] is True
        assert mid_res["phase"] == "transaction_rollback_and_discard"
        assert mid_res["error_category"] == "RESTORE_TRANSACTION_ROLLED_BACK"
        assert mid_res["public_tables_after_rollback"] == 0
        assert mid_res["check_schema_ok_after_rollback"] is False
        assert mid_res["failed_db_discarded"] is True
        assert snapshot_dataset(session, session.source_db) == expected_snapshot


def test_b1_pg03_cli_single_command_drill_and_redaction(tmp_path):
    cli_cwd = tmp_path / "cli_isolated_cwd"
    cli_cwd.mkdir()

    proc = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/pg_restore_drill.py"),
            "--json",
        ],
        cwd=str(cli_cwd),
        env=_clean_env(),
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        text=True,
        check=False,
    )
    _assert_no_secret_leak(
        proc,
        "postgresql+asyncpg://",
        "postgresql://",
        "Dp_",
        "逆变器直流侧绝缘告警",
        "pg03_alice",
    )
    _assert_exit_zero(proc, "pg03_cli_single_command_drill")
    report = _parse_json_stdout(proc, "pg03_cli_single_command_drill")
    assert report["ok"] is True
    assert report["archive"]["size_bytes"] > 0
    assert len(report["archive"]["sha256"]) == 64
    assert "--no-owner" in report["archive"]["limitations"]
    assert report["verification"]["ok"] is True
    assert report["verification"]["app_layer_readback_ok"] is True
    assert report["verification"]["vector_dim"] == 384
    assert report["fault_drills"]["sha256_mismatch"]["passed"] is True
    assert report["fault_drills"]["truncated_archive"]["passed"] is True
    assert report["fault_drills"]["mid_restore_rollback"]["passed"] is True
    assert report["fault_drills"]["nonempty_target_rejected"]["passed"] is True
    assert report["cleanup"]["ok"] is True
    assert report["cleanup"]["container_status"] == "cleaned"
    assert report["cleanup"]["container_label_verified"] is True
    assert report["cleanup"]["volume_status"] in ("cleaned", "not_created")
    assert report["cleanup"]["volume_inventory_state"] in ("verified_list", "verified_empty")
    assert report["cleanup"]["temp_dir_status"] == "cleaned"
    assert report["cleanup"]["container_removed"] is True
    assert report["cleanup"]["temp_dir_removed"] is True
    assert report["cleanup"]["remaining_session_containers"] == []

    left = subprocess.run(
        [
            "docker",
            "ps",
            "-a",
            "--filter",
            "name=smartpv-b1pg03-",
            "--format",
            "{{.Names}}",
        ],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        text=True,
        check=False,
    )
    assert (left.stdout or "").strip() == ""


def test_b1_pg03_r1_a_rejects_non_public_schema_table_and_function(tmp_path):
    from support_agent.pg_restore_drill import (
        PgDrillSession,
        RestoreSafetyError,
        dump_pg_archive,
        initialize_source_database,
        restore_pg_archive,
        seed_synthetic_dataset,
    )

    with PgDrillSession(work_dir=tmp_path) as session:
        iso_cwd = tmp_path / "isolated_r1_a"
        iso_cwd.mkdir()

        assert initialize_source_database(session, iso_cwd)["ok"] is True
        seed_synthetic_dataset(session)
        archive = dump_pg_archive(session)

        pg_restore_calls = 0
        orig_exec = session.exec_pg_tool

        def _counting_exec(cmd_args, **kwargs):
            nonlocal pg_restore_calls
            if cmd_args and cmd_args[0] == "pg_restore":
                pg_restore_calls += 1
            return orig_exec(cmd_args, **kwargs)

        session.exec_pg_tool = _counting_exec

        # Case 1: non-public schema table (other.probe) with synthetic row.
        res1 = session.exec_pg_tool(
            [
                "psql",
                "-U",
                session.user,
                "-d",
                session.fault_db,
                "-v",
                "ON_ERROR_STOP=1",
                "-c",
                "CREATE SCHEMA other; CREATE TABLE other.probe (id INT PRIMARY KEY); "
                "INSERT INTO other.probe VALUES (99);",
            ]
        )
        assert res1.returncode == 0
        with pytest.raises(RestoreSafetyError) as exc1:
            restore_pg_archive(session, archive, session.fault_db)
        assert exc1.value.error_category == "RESTORE_TARGET_NOT_EMPTY"
        assert pg_restore_calls == 0
        assert session._scalar_sql(session.fault_db, "SELECT id FROM other.probe;") == "99"
        assert (
            session._scalar_sql(
                session.fault_db,
                "SELECT count(*) FROM information_schema.tables "
                "WHERE table_schema = 'public';",
            )
            == "0"
        )

        # Case 2: non-public schema containing ONLY a function (no tables).
        fn_db = f"smartpv_fn_{secrets.token_hex(4)}"
        session.register_target_database(fn_db)
        session.create_empty_database(fn_db)
        res2 = session.exec_pg_tool(
            [
                "psql",
                "-U",
                session.user,
                "-d",
                fn_db,
                "-v",
                "ON_ERROR_STOP=1",
                "-c",
                "CREATE SCHEMA fn_only; CREATE FUNCTION fn_only.ping() RETURNS INT "
                "LANGUAGE sql AS $$ SELECT 1; $$;",
            ]
        )
        assert res2.returncode == 0
        with pytest.raises(RestoreSafetyError) as exc2:
            restore_pg_archive(session, archive, fn_db)
        assert exc2.value.error_category == "RESTORE_TARGET_NOT_EMPTY"
        assert pg_restore_calls == 0
        assert (
            session._scalar_sql(
                fn_db,
                "SELECT count(*) FROM pg_proc p "
                "JOIN pg_namespace n ON n.oid = p.pronamespace "
                "WHERE n.nspname = 'fn_only' AND p.proname = 'ping';",
            )
            == "1"
        )

        # Case 3: normal restore_db manually having _drill_fault MUST also be rejected.
        res3 = session.exec_pg_tool(
            [
                "psql",
                "-U",
                session.user,
                "-d",
                session.restore_db,
                "-v",
                "ON_ERROR_STOP=1",
                "-c",
                "CREATE SCHEMA _drill_fault;",
            ]
        )
        assert res3.returncode == 0
        with pytest.raises(RestoreSafetyError) as exc3:
            restore_pg_archive(session, archive, session.restore_db)
        assert exc3.value.error_category == "RESTORE_TARGET_NOT_EMPTY"
        assert pg_restore_calls == 0


def test_b1_pg03_r1_b_resource_ownership_and_cleanup_reliability(tmp_path, monkeypatch):
    from support_agent import pg_restore_drill as drill_mod

    # B1: docker run fails -> MUST NOT call docker rm -f, container_status == "not_created".
    rm_calls: list[list[str]] = []

    def _mock_run_start_fail(cmd, **kwargs):
        if cmd[:2] == ["docker", "rm"]:
            rm_calls.append(list(cmd))
        if cmd[:2] == ["docker", "run"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="conflict")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(drill_mod.subprocess, "run", _mock_run_start_fail)
    rep_b1 = drill_mod.run_full_drill(include_fault_drills=False, work_dir=tmp_path / "b1")
    assert rm_calls == []
    assert rep_b1["ok"] is False
    assert rep_b1["error_category"] == "CONTAINER_START_FAILED"
    assert rep_b1["cleanup"]["container_status"] == "not_created"
    assert rep_b1["cleanup"]["temp_dir_status"] == "cleaned"

    # B2: docker ps fails during cleanup -> container_status == "unverified", ok == False.
    fake_cid = "a" * 64
    fake_vol = "anon_vol_probe_b2"

    def _mock_ps_fail(cmd, **kwargs):
        if cmd[:2] == ["docker", "run"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=fake_cid + "\n", stderr="")
        if cmd[:2] == ["docker", "port"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="127.0.0.1:54321\n", stderr="")
        if cmd[:2] == ["docker", "exec"] and "pg_isready" in cmd:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="not ready")
        if cmd[:2] == ["docker", "inspect"]:
            fmt = cmd[-1] if cmd else ""
            if ".Config.Labels" in fmt:
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout=fake_vol + "\n", stderr="")
        if cmd[:2] == ["docker", "rm"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=fake_cid + "\n", stderr="")
        if cmd[:2] == ["docker", "ps"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="daemon error")
        if cmd[:2] == ["docker", "volume"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(drill_mod.subprocess, "run", _mock_ps_fail)
    monkeypatch.setattr(drill_mod.time, "sleep", lambda _s: None)
    rep_b2 = drill_mod.run_full_drill(include_fault_drills=False, work_dir=tmp_path / "b2")
    assert rep_b2["ok"] is False
    assert rep_b2["error_category"] == "CONTAINER_NOT_READY"
    assert rep_b2["cleanup"]["container_status"] == "unverified"
    assert rep_b2["cleanup"]["container_removed"] is False
    assert rep_b2["cleanup"]["ok"] is False

    # B3: All business stages succeed, but cleanup reports residual volume -> ok MUST be False
    #     and CLI must exit non-zero; also test business failure is NOT masked by cleanup error.
    class _FakeSession:
        def __init__(self, *, work_dir=None):
            self.image = drill_mod.DEFAULT_PG_IMAGE
            self.password = "Pw_mock"
            self.source_db = "src"
            self.restore_db = "rst"
            self.fault_db = "flt"
            self.pg_version = "16.15"
            self.pg_dump_version = "16.15"
            self.pg_restore_version = "16.15"
            self.vector_version = "0.8.6"
            self.image_digest = "sha256:mock"
            self.drill_dir = (work_dir or tmp_path) / "fake_dir"
            self.drill_dir.mkdir(parents=True, exist_ok=True)
            self._fail_stage = False

        def db_url(self, db_name: str) -> str:
            return f"postgresql+asyncpg://u:{self.password}@127.0.0.1:5432/{db_name}"

        def cleanup(self):
            return {
                "ok": False,
                "container_status": "cleaned",
                "container_removed": True,
                "volume_status": "residual",
                "temp_dir_status": "cleaned",
                "temp_dir_removed": True,
                "remaining_session_containers": [],
                "remaining_volumes": ["anon_leftover"],
            }

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            self.cleanup()

    monkeypatch.setattr(drill_mod, "PgDrillSession", _FakeSession)
    monkeypatch.setattr(
        drill_mod, "initialize_source_database", lambda s, d: {"ok": True, "elapsed_ms": 1}
    )
    monkeypatch.setattr(drill_mod, "seed_synthetic_dataset", lambda s: {"elapsed_ms": 1})
    monkeypatch.setattr(drill_mod, "snapshot_dataset", lambda s, db: {})
    monkeypatch.setattr(
        drill_mod,
        "dump_pg_archive",
        lambda s: drill_mod.ArchiveMetadata(
            path=s.drill_dir / "a.dump",
            size_bytes=10,
            sha256="a" * 64,
            pg_version="16.15",
            pg_dump_version="16.15",
            pg_restore_version="16.15",
            vector_version="0.8.6",
            image_digest="sha256:mock",
            limitations="--no-owner --no-privileges",
            elapsed_ms=1,
        ),
    )
    monkeypatch.setattr(
        drill_mod, "restore_pg_archive", lambda s, a, db: {"ok": True, "elapsed_ms": 1}
    )
    monkeypatch.setattr(
        drill_mod,
        "verify_restored_database",
        lambda s, snap, db, d: {"ok": True, "elapsed_ms": 1},
    )
    rep_b3a = drill_mod.run_full_drill(include_fault_drills=False, work_dir=tmp_path / "b3a")
    assert rep_b3a["ok"] is False
    assert rep_b3a["error_category"] == "CLEANUP_FAILED"
    assert rep_b3a["cleanup"]["volume_status"] == "residual"

    def _boom_dump(s):
        raise drill_mod.DrillStageError("dump", "PG_DUMP_FAILED", "导出失败")

    monkeypatch.setattr(drill_mod, "dump_pg_archive", _boom_dump)
    rep_b3b = drill_mod.run_full_drill(include_fault_drills=False, work_dir=tmp_path / "b3b")
    assert rep_b3b["ok"] is False
    assert rep_b3b["error_category"] == "PG_DUMP_FAILED"
    assert rep_b3b["cleanup"]["volume_status"] == "residual"

    # B4 & B5: Restore real PgDrillSession, then test FileNotFoundError and idempotent cleanup.
    monkeypatch.undo()

    def _mock_docker_missing(cmd, **kwargs):
        raise FileNotFoundError("docker not found")

    monkeypatch.setattr(drill_mod.subprocess, "run", _mock_docker_missing)
    rep_b4 = drill_mod.run_full_drill(include_fault_drills=False, work_dir=tmp_path / "b4")
    assert rep_b4["ok"] is False
    assert rep_b4["error_category"] == "DOCKER_UNAVAILABLE"
    assert rep_b4["cleanup"]["container_status"] == "not_created"
    assert rep_b4["cleanup"]["temp_dir_status"] == "cleaned"

    # B5: Idempotent cleanup on a session with confirmed owned container & cleaned state.
    rm_idempotent_calls: list[list[str]] = []

    def _mock_idempotent(cmd, **kwargs):
        if cmd[:2] == ["docker", "rm"]:
            rm_idempotent_calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, stdout=fake_cid + "\n", stderr="")
        if cmd[:2] == ["docker", "ps"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:2] == ["docker", "volume"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(drill_mod.subprocess, "run", _mock_idempotent)
    sess_b5 = drill_mod.PgDrillSession(work_dir=tmp_path / "b5")
    sess_b5.container_id = fake_cid
    sess_b5.container_owned = True
    sess_b5.created_volume_names = [fake_vol]
    c1 = sess_b5.cleanup()
    c2 = sess_b5.cleanup()
    assert c1["ok"] is True
    assert c1 == c2
    assert len(rm_idempotent_calls) == 1
    assert fake_cid in rm_idempotent_calls[0]
    assert "-v" in rm_idempotent_calls[0]


def test_b1_pg03_r1_c_document_tamper_and_orm_multi_message_count(tmp_path):
    from support_agent.pg_restore_drill import (
        PgDrillSession,
        dump_pg_archive,
        initialize_source_database,
        restore_pg_archive,
        seed_synthetic_dataset,
        snapshot_dataset,
        verify_restored_database,
    )

    with PgDrillSession(work_dir=tmp_path) as session:
        iso_cwd = tmp_path / "isolated_r1_c"
        iso_cwd.mkdir()

        assert initialize_source_database(session, iso_cwd)["ok"] is True
        seed_info = seed_synthetic_dataset(session)
        assert seed_info["conversation_count"] == 2
        assert seed_info["message_count"] == 3

        expected_snapshot = snapshot_dataset(session, session.source_db)
        archive = dump_pg_archive(session)
        assert restore_pg_archive(session, archive, session.restore_db)["ok"] is True

        ver_ok = verify_restored_database(session, expected_snapshot, session.restore_db, iso_cwd)
        assert ver_ok["ok"] is True
        assert ver_ok["orm_conversations"] == 2
        assert ver_ok["orm_messages"] == 3

        async def _run_sql_updates(sql: str, params: dict | None = None) -> None:
            eng = create_async_engine(session.db_url(session.restore_db))
            try:
                async with eng.begin() as conn:
                    await conn.execute(sa.text(sql), params or {})
            finally:
                await eng.dispose()

        async def _fetch_orig_doc_and_img() -> tuple[str, str, bytes]:
            eng = create_async_engine(session.db_url(session.restore_db))
            try:
                async with eng.connect() as conn:
                    row = (
                        await conn.execute(
                            sa.text(
                                "SELECT filename, checksum FROM source_documents "
                                "WHERE id = 'pg03-doc-1'"
                            )
                        )
                    ).one()
                    img = (
                        await conn.execute(
                            sa.text("SELECT data FROM message_images ORDER BY id LIMIT 1")
                        )
                    ).scalar_one()
                    return str(row[0]), str(row[1]), bytes(img)
            finally:
                await eng.dispose()

        orig_fname, orig_chk, orig_img = asyncio.run(_fetch_orig_doc_and_img())

        # C1: Tamper ONLY source_documents.filename (row count unchanged).
        asyncio.run(
            _run_sql_updates(
                "UPDATE source_documents SET filename = 'edited_probe.txt' "
                "WHERE id = 'pg03-doc-1'"
            )
        )
        ver_c1 = verify_restored_database(session, expected_snapshot, session.restore_db, iso_cwd)
        assert ver_c1["ok"] is False
        assert "DOCUMENT_FILENAME_MISMATCH" in ver_c1["error_categories"]
        assert "edited_probe.txt" not in json.dumps(ver_c1, ensure_ascii=False)

        # C2: Restore filename, tamper ONLY source_documents.checksum (row count unchanged).
        asyncio.run(
            _run_sql_updates(
                "UPDATE source_documents SET filename = :fn, checksum = md5(id) "
                "WHERE id = 'pg03-doc-1'",
                {"fn": orig_fname},
            )
        )
        ver_c2 = verify_restored_database(session, expected_snapshot, session.restore_db, iso_cwd)
        assert ver_c2["ok"] is False
        assert "DOCUMENT_CHECKSUM_MISMATCH" in ver_c2["error_categories"]

        # C3: Simultaneously tamper source_documents.checksum AND 1 byte of message_images.data
        #     -> BOTH independent categories must be reported without masking each other.
        mutated_img = bytes([orig_img[0] ^ 0xFF]) + orig_img[1:]
        asyncio.run(
            _run_sql_updates(
                "UPDATE message_images SET data = :d "
                "WHERE id = (SELECT id FROM message_images ORDER BY id LIMIT 1)",
                {"d": mutated_img},
            )
        )
        ver_c3 = verify_restored_database(session, expected_snapshot, session.restore_db, iso_cwd)
        assert ver_c3["ok"] is False
        assert "DOCUMENT_CHECKSUM_MISMATCH" in ver_c3["error_categories"]
        assert "ATTACHMENT_HASH_MISMATCH" in ver_c3["error_categories"]

        # C4: Restore doc & image, tamper document timestamp -> TIMESTAMP_MISMATCH.
        asyncio.run(
            _run_sql_updates(
                "UPDATE source_documents SET checksum = :c, "
                "created_at = created_at + interval '1 second' WHERE id = 'pg03-doc-1'",
                {"c": orig_chk},
            )
        )
        asyncio.run(
            _run_sql_updates(
                "UPDATE message_images SET data = :d "
                "WHERE id = (SELECT id FROM message_images ORDER BY id LIMIT 1)",
                {"d": orig_img},
            )
        )
        ver_c4 = verify_restored_database(session, expected_snapshot, session.restore_db, iso_cwd)
        assert ver_c4["ok"] is False
        assert "TIMESTAMP_MISMATCH" in ver_c4["error_categories"]


def test_b1_pg03_r1_d_cli_isolated_from_invalid_dotenv_and_env(tmp_path):
    script_path = str(ROOT / "scripts/pg_restore_drill.py")
    invalid_url = "not-a-valid-db-url://bad"

    # 1. Clean dir --help
    clean_dir = tmp_path / "clean_dir"
    clean_dir.mkdir()
    help_clean = subprocess.run(
        [sys.executable, script_path, "--help"],
        cwd=str(clean_dir),
        env=_clean_env(),
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        text=True,
        check=False,
    )
    assert help_clean.returncode == 0
    assert "--normal-only" in help_clean.stdout

    # 2. Invalid .env in cwd --help
    dotenv_dir = tmp_path / "invalid_dotenv_dir"
    dotenv_dir.mkdir()
    dotenv_path = dotenv_dir / ".env"
    dotenv_content = f"DATABASE_URL={invalid_url}\nEMBEDDING_BACKEND=openai\n"
    dotenv_path.write_text(dotenv_content, encoding="utf-8")

    help_dotenv = subprocess.run(
        [sys.executable, script_path, "--help"],
        cwd=str(dotenv_dir),
        env=_clean_env(),
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        text=True,
        check=False,
    )
    assert help_dotenv.returncode == 0, help_dotenv.stderr
    assert "--normal-only" in help_dotenv.stdout
    assert invalid_url not in help_dotenv.stdout + help_dotenv.stderr

    # 3. Inherited invalid DATABASE_URL env var --help
    env_with_bad_url = _clean_env({"DATABASE_URL": invalid_url})
    help_env = subprocess.run(
        [sys.executable, script_path, "--help"],
        cwd=str(clean_dir),
        env=env_with_bad_url,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        text=True,
        check=False,
    )
    assert help_env.returncode == 0, help_env.stderr
    assert "--normal-only" in help_env.stdout
    assert invalid_url not in help_env.stdout + help_env.stderr

    # 4. Full --normal-only --json drill under BOTH invalid .env and inherited DATABASE_URL
    drill_proc = subprocess.run(
        [sys.executable, script_path, "--normal-only", "--json"],
        cwd=str(dotenv_dir),
        env=env_with_bad_url,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        text=True,
        check=False,
    )
    _assert_no_secret_leak(
        drill_proc,
        invalid_url,
        "postgresql+asyncpg://",
        "postgresql://",
        "Dp_",
        "pg03_alice",
    )
    _assert_exit_zero(drill_proc, "pg03_r1_d_isolated_cli")
    report = _parse_json_stdout(drill_proc, "pg03_r1_d_isolated_cli")
    assert report["ok"] is True
    assert report["cleanup"]["ok"] is True
    assert report["cleanup"]["container_status"] == "cleaned"
    assert dotenv_path.read_text(encoding="utf-8") == dotenv_content


def test_b1_pg03_r2_a_rejects_custom_enum_and_domain_types(tmp_path):
    from support_agent.pg_restore_drill import (
        PgDrillSession,
        RestoreSafetyError,
        dump_pg_archive,
        initialize_source_database,
        restore_pg_archive,
        run_mid_restore_rollback_drill,
        seed_synthetic_dataset,
        snapshot_dataset,
        verify_restored_database,
    )

    with PgDrillSession(work_dir=tmp_path) as session:
        iso_cwd = tmp_path / "isolated_r2_a"
        iso_cwd.mkdir()

        assert initialize_source_database(session, iso_cwd)["ok"] is True
        seed_synthetic_dataset(session)
        expected_snapshot = snapshot_dataset(session, session.source_db)
        archive = dump_pg_archive(session)

        pg_restore_calls = 0
        orig_exec = session.exec_pg_tool

        def _counting_exec(cmd_args, **kwargs):
            nonlocal pg_restore_calls
            if cmd_args and cmd_args[0] == "pg_restore":
                pg_restore_calls += 1
            return orig_exec(cmd_args, **kwargs)

        session.exec_pg_tool = _counting_exec

        # A1: standalone ENUM in public schema on fault_db MUST be rejected before pg_restore.
        res1 = session.exec_pg_tool(
            [
                "psql",
                "-U",
                session.user,
                "-d",
                session.fault_db,
                "-v",
                "ON_ERROR_STOP=1",
                "-c",
                "CREATE TYPE public.drill_state AS ENUM ('new', 'done');",
            ]
        )
        assert res1.returncode == 0
        with pytest.raises(RestoreSafetyError) as exc1:
            restore_pg_archive(session, archive, session.fault_db)
        assert exc1.value.error_category == "RESTORE_TARGET_NOT_EMPTY"
        assert pg_restore_calls == 0
        assert (
            session._scalar_sql(
                session.fault_db,
                "SELECT count(*) FROM pg_type t "
                "JOIN pg_namespace n ON n.oid = t.typnamespace "
                "WHERE n.nspname = 'public' AND t.typname = 'drill_state';",
            )
            == "1"
        )
        assert (
            session._scalar_sql(
                session.fault_db,
                "SELECT count(*) FROM information_schema.tables "
                "WHERE table_schema = 'public';",
            )
            == "0"
        )

        # A2: standalone DOMAIN in public schema on a managed target DB MUST also be rejected.
        dom_db = f"smartpv_dom_{secrets.token_hex(4)}"
        session.register_target_database(dom_db)
        session.create_empty_database(dom_db)
        res2 = session.exec_pg_tool(
            [
                "psql",
                "-U",
                session.user,
                "-d",
                dom_db,
                "-v",
                "ON_ERROR_STOP=1",
                "-c",
                "CREATE DOMAIN public.drill_port AS INT CHECK (VALUE > 0);",
            ]
        )
        assert res2.returncode == 0
        with pytest.raises(RestoreSafetyError) as exc2:
            restore_pg_archive(session, archive, dom_db)
        assert exc2.value.error_category == "RESTORE_TARGET_NOT_EMPTY"
        assert pg_restore_calls == 0
        assert (
            session._scalar_sql(
                dom_db,
                "SELECT count(*) FROM pg_type t "
                "JOIN pg_namespace n ON n.oid = t.typnamespace "
                "WHERE n.nspname = 'public' AND t.typname = 'drill_port';",
            )
            == "1"
        )
        assert (
            session._scalar_sql(
                dom_db,
                "SELECT count(*) FROM information_schema.tables "
                "WHERE table_schema = 'public';",
            )
            == "0"
        )

        # A3: clean template0 restore_db succeeds & passes verification, and _drill_fault
        #     mid-restore rollback drill stays functional.
        assert session.inspect_database_user_objects(session.restore_db)["total"] == 0
        assert restore_pg_archive(session, archive, session.restore_db)["ok"] is True
        assert pg_restore_calls == 1
        assert (
            verify_restored_database(session, expected_snapshot, session.restore_db, iso_cwd)["ok"]
            is True
        )

        mid_res = run_mid_restore_rollback_drill(session, archive, iso_cwd)
        assert mid_res["passed"] is True
        assert mid_res["error_category"] == "RESTORE_TRANSACTION_ROLLED_BACK"
        assert mid_res["public_tables_after_rollback"] == 0
        assert mid_res["failed_db_discarded"] is True


def test_b1_pg03_r2_b_volume_inspect_failure_and_label_verification(tmp_path, monkeypatch):
    from support_agent import pg_restore_drill as drill_mod

    fake_cid = "b" * 64

    def _run_scenario(name: str, *, mounts_handler, label_handler, dump_boom: bool = False):
        rm_calls: list[list[str]] = []
        state: dict[str, str] = {"run_id": ""}

        def _fake_subprocess(cmd, **kwargs):
            if cmd[:2] == ["docker", "run"]:
                for idx, arg in enumerate(cmd):
                    if arg == "--label" and idx + 1 < len(cmd):
                        val = cmd[idx + 1]
                        if val.startswith("smartpv.drill_run_id="):
                            state["run_id"] = val.split("=", 1)[1]
                return subprocess.CompletedProcess(cmd, 0, stdout=fake_cid + "\n", stderr="")
            if cmd[:2] == ["docker", "inspect"]:
                fmt = cmd[-1] if cmd else ""
                if ".Config.Labels" in fmt:
                    return label_handler(cmd, state["run_id"])
                if ".Mounts" in fmt:
                    return mounts_handler(cmd)
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if cmd[:3] == ["docker", "image", "inspect"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="repo@sha256:mock\n", stderr="")
            if cmd[:2] == ["docker", "port"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="127.0.0.1:54321\n", stderr="")
            if cmd[:2] == ["docker", "exec"]:
                if "SHOW server_version;" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, stdout="16.15\n", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="0.8.6\n", stderr="")
            if cmd[:2] == ["docker", "rm"]:
                rm_calls.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 0, stdout=fake_cid + "\n", stderr="")
            if cmd[:2] == ["docker", "ps"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            if cmd[:2] == ["docker", "volume"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with monkeypatch.context() as mp:
            mp.setattr(drill_mod.subprocess, "run", _fake_subprocess)
            mp.setattr(drill_mod.asyncio, "run", lambda coro: coro.close())
            mp.setattr(
                drill_mod.PgDrillSession,
                "_collect_database_user_objects",
                lambda self, db: {},
            )
            mp.setattr(
                drill_mod, "initialize_source_database", lambda s, d: {"ok": True, "elapsed_ms": 1}
            )
            mp.setattr(drill_mod, "seed_synthetic_dataset", lambda s: {"elapsed_ms": 1})
            mp.setattr(drill_mod, "snapshot_dataset", lambda s, db: {})
            if dump_boom:
                def _boom_dump(s):
                    raise drill_mod.DrillStageError("dump", "PG_DUMP_FAILED", "导出失败")

                mp.setattr(drill_mod, "dump_pg_archive", _boom_dump)
            else:
                mp.setattr(
                    drill_mod,
                    "dump_pg_archive",
                    lambda s: drill_mod.ArchiveMetadata(
                        path=s.drill_dir / "a.dump",
                        size_bytes=10,
                        sha256="a" * 64,
                        pg_version="16.15",
                        pg_dump_version="16.15",
                        pg_restore_version="16.15",
                        vector_version="0.8.6",
                        image_digest="sha256:mock",
                        limitations="--no-owner --no-privileges",
                        elapsed_ms=1,
                    ),
                )
            mp.setattr(
                drill_mod, "restore_pg_archive", lambda s, a, db: {"ok": True, "elapsed_ms": 1}
            )
            mp.setattr(
                drill_mod,
                "verify_restored_database",
                lambda s, snap, db, d: {"ok": True, "elapsed_ms": 1},
            )
            report = drill_mod.run_full_drill(
                include_fault_drills=False,
                work_dir=tmp_path / name,
            )
        return report, rm_calls

    def _ok_label(cmd, rid):
        return subprocess.CompletedProcess(cmd, 0, stdout=rid + "\n", stderr="")

    def _fail_mounts(cmd):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="inspect err")

    # B-1: .Mounts inspect continuously fails -> volume_status=unverified, cleanup.ok=False
    rep_b1, rm_b1 = _run_scenario("r2_b1", mounts_handler=_fail_mounts, label_handler=_ok_label)
    assert len(rm_b1) == 1
    assert fake_cid in rm_b1[0]
    assert rep_b1["cleanup"]["volume_inventory_state"] == "query_failed"
    assert rep_b1["cleanup"]["volume_status"] == "unverified"
    assert rep_b1["cleanup"]["container_label_verified"] is True
    assert rep_b1["cleanup"]["ok"] is False
    assert rep_b1["ok"] is False
    assert rep_b1["error_category"] == "CLEANUP_UNVERIFIED"

    # B-2: First .Mounts inspect fails, retry before docker rm succeeds with 1 volume -> cleaned
    mounts_calls_b2 = 0

    def _mounts_retry_ok(cmd):
        nonlocal mounts_calls_b2
        mounts_calls_b2 += 1
        if mounts_calls_b2 == 1:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="transient inspect err")
        return subprocess.CompletedProcess(cmd, 0, stdout="anon_vol_retry\n", stderr="")

    rep_b2, rm_b2 = _run_scenario(
        "r2_b2",
        mounts_handler=_mounts_retry_ok,
        label_handler=_ok_label,
    )
    assert len(rm_b2) == 1
    assert mounts_calls_b2 == 2
    assert rep_b2["cleanup"]["volume_inventory_state"] == "verified_list"
    assert rep_b2["cleanup"]["volume_status"] == "cleaned"
    assert rep_b2["cleanup"]["ok"] is True
    assert rep_b2["ok"] is True

    # B-3: Confirmed empty mounts (.Mounts inspect succeeds empty) -> verified_empty & ok=True
    rep_b3, rm_b3 = _run_scenario(
        "r2_b3",
        mounts_handler=lambda cmd: subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""),
        label_handler=_ok_label,
    )
    assert len(rm_b3) == 1
    assert rep_b3["cleanup"]["volume_inventory_state"] == "verified_empty"
    assert rep_b3["cleanup"]["volume_status"] == "not_created"
    assert rep_b3["cleanup"]["ok"] is True
    assert rep_b3["ok"] is True

    # B-4: Business failure + .Mounts inspect failure -> MUST preserve original PG_DUMP_FAILED
    rep_b4, _rm_b4 = _run_scenario(
        "r2_b4",
        mounts_handler=_fail_mounts,
        label_handler=_ok_label,
        dump_boom=True,
    )
    assert rep_b4["ok"] is False
    assert rep_b4["error_category"] == "PG_DUMP_FAILED"
    assert rep_b4["cleanup"]["volume_status"] == "unverified"
    assert rep_b4["cleanup"]["ok"] is False

    # B-5: Mismatched container run_id label -> refuse docker rm, unverified, ok=False
    rep_b5, rm_b5 = _run_scenario(
        "r2_b5",
        mounts_handler=lambda cmd: subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""),
        label_handler=lambda cmd, _rid: subprocess.CompletedProcess(
            cmd, 0, stdout="other_run_id\n", stderr=""
        ),
    )
    assert rm_b5 == []
    assert rep_b5["cleanup"]["container_label_verified"] is False
    assert rep_b5["cleanup"]["container_status"] == "unverified"
    assert rep_b5["cleanup"]["ok"] is False
    assert rep_b5["ok"] is False

"""Ephemeral real PostgreSQL + pgvector integration tests for Tier 2 B1-PG02."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

ROOT = Path(__file__).resolve().parents[1]
PG_IMAGE = "pgvector/pgvector:pg16"


def _clean_env(extra: dict[str, str]) -> dict[str, str]:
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
    env.update(extra)
    return env


def _run_clean_python(
    cwd: Path,
    args: list[str],
    extra_env: dict[str, str],
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, *args],
        cwd=str(cwd),
        env=_clean_env(extra_env),
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        text=True,
        check=False,
    )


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


def _assert_exit_code(
    proc: subprocess.CompletedProcess[str], expected_code: int, step_label: str
) -> None:
    __tracebackhide__ = True
    if proc.returncode != expected_code:
        pytest.fail(
            f"SUBPROCESS_EXIT_MISMATCH: {step_label} "
            f"期望退出码={expected_code}，实际={proc.returncode}"
        )


def _parse_json_stdout(
    proc: subprocess.CompletedProcess[str], step_label: str, *, last_line: bool = False
) -> dict:
    __tracebackhide__ = True
    raw = (proc.stdout or "").strip()
    if last_line:
        lines = raw.splitlines()
        raw = lines[-1] if lines else ""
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


def _assert_output_contains(
    proc: subprocess.CompletedProcess[str],
    expected_tokens: tuple[str, ...] | list[str],
    step_label: str,
    *,
    stream: str = "combined",
) -> None:
    __tracebackhide__ = True
    if stream == "stdout":
        text = proc.stdout or ""
    elif stream == "stderr":
        text = proc.stderr or ""
    else:
        text = (proc.stdout or "") + "\n" + (proc.stderr or "")
    missing = [token for token in expected_tokens if token not in text]
    if missing:
        pytest.fail(
            f"SUBPROCESS_OUTPUT_MISSING: {step_label} "
            f"缺少预期诊断片段 {', '.join(repr(m) for m in missing)}"
        )


@contextmanager
def _ephemeral_pg_container():
    suffix = secrets.token_hex(6)
    name = f"smartpv-b1pg02-{suffix}"
    user = f"mig_{suffix}"
    password = f"Pw_{secrets.token_hex(8)}"
    db_name = f"smartpv_test_{suffix}"

    run_res = subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "--name",
            name,
            "-e",
            f"POSTGRES_USER={user}",
            "-e",
            f"POSTGRES_PASSWORD={password}",
            "-e",
            f"POSTGRES_DB={db_name}",
            "-p",
            "127.0.0.1:0:5432",
            PG_IMAGE,
        ],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        text=True,
        check=False,
    )
    if run_res.returncode != 0:
        pytest.fail("CONTAINER_START_FAILED: 无法启动隔离 PostgreSQL 测试容器")

    try:
        port_res = subprocess.run(
            ["docker", "port", name, "5432/tcp"],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            text=True,
            check=True,
        )
        host_port = int(port_res.stdout.strip().splitlines()[0].rsplit(":", 1)[1])

        ready = False
        for _ in range(45):
            chk = subprocess.run(
                ["docker", "exec", name, "pg_isready", "-U", user, "-d", db_name],
                capture_output=True,
                text=True,
                check=False,
            )
            if chk.returncode == 0:
                ready = True
                break
            time.sleep(1)
        if not ready:
            pytest.fail(f"临时 PostgreSQL 容器 {name} 在 45 秒内未就绪")

        url = f"postgresql+asyncpg://{user}:{password}@127.0.0.1:{host_port}/{db_name}"

        async def _probe_tcp() -> None:
            for _ in range(15):
                eng = create_async_engine(url)
                try:
                    async with eng.connect() as conn:
                        await conn.execute(sa.text("SELECT 1"))
                        return
                except Exception:
                    await asyncio.sleep(0.5)
                finally:
                    await eng.dispose()
            pytest.fail(f"宿主机无法通过回环端口连接容器 {name}")

        asyncio.run(_probe_tcp())
        yield {
            "container": name,
            "user": user,
            "password": password,
            "db_name": db_name,
            "port": host_port,
            "url": url,
        }
    finally:
        subprocess.run(
            ["docker", "rm", "-f", name],
            capture_output=True,
            text=True,
            check=False,
        )


async def _exec_sql(pg_url: str, *statements: str) -> None:
    eng = create_async_engine(pg_url)
    try:
        async with eng.begin() as conn:
            for stmt in statements:
                await conn.execute(sa.text(stmt))
    finally:
        await eng.dispose()


def test_b1_pg02_extra_unique_index_rejected_and_clean_db_allows_two_conversations(tmp_path):
    iso_cwd = tmp_path / "isolated_extra_unique_idx"
    iso_cwd.mkdir()

    with _ephemeral_pg_container() as pg:
        pg_url = pg["url"]
        pw = pg["password"]
        base_env = {
            "DATABASE_URL": pg_url,
            "EMBEDDING_BACKEND": "hash",
            "EMBEDDING_DIMENSION": "384",
        }

        mig = _run_clean_python(iso_cwd, [str(ROOT / "scripts/migrate.py")], base_env)
        _assert_no_secret_leak(mig, pg_url, pw)
        _assert_exit_zero(mig, "extra_unique_idx_migrate")

        chk_clean = _run_clean_python(
            iso_cwd, [str(ROOT / "scripts/check_schema.py"), "--json"], base_env
        )
        _assert_no_secret_leak(chk_clean, pg_url, pw)
        _assert_exit_zero(chk_clean, "extra_unique_idx_clean_check")
        clean_json = _parse_json_stdout(chk_clean, "extra_unique_idx_clean_check")
        assert clean_json["ok"] is True
        assert clean_json["diffs"] == []

        # Clean DB must allow the same user to create two conversations, then keep synthetic data
        # and inject unexpected UNIQUE INDEX on conversations(user_id).
        async def _seed_and_drift() -> int:
            eng = create_async_engine(pg_url)
            try:
                async with eng.begin() as conn:
                    await conn.execute(
                        sa.text(
                            "INSERT INTO conversations (id, user_id, created_at) "
                            "VALUES ('c-pg02-1', 'pg02-same-user', NOW()), "
                            "('c-pg02-2', 'pg02-same-user', NOW())"
                        )
                    )
                    cnt = (
                        await conn.execute(
                            sa.text(
                                "SELECT count(*) FROM conversations "
                                "WHERE user_id = 'pg02-same-user'"
                            )
                        )
                    ).scalar_one()
                    assert cnt == 2
                    await conn.execute(
                        sa.text("DELETE FROM conversations WHERE id = 'c-pg02-2'")
                    )
                    await conn.execute(
                        sa.text(
                            "INSERT INTO messages "
                            "(id, session_id, role, content, citations, created_at) "
                            "VALUES ('m-pg02-1', 'c-pg02-1', 'user', "
                            "'合成唯一索引测试消息', '[]'::json, NOW())"
                        )
                    )
                    await conn.execute(
                        sa.text("CREATE UNIQUE INDEX unexpected ON conversations(user_id)")
                    )
                    return cnt
            finally:
                await eng.dispose()

        assert asyncio.run(_seed_and_drift()) == 2

        chk_drift = _run_clean_python(
            iso_cwd, [str(ROOT / "scripts/check_schema.py"), "--json"], base_env
        )
        _assert_no_secret_leak(chk_drift, pg_url, pw)
        _assert_exit_code(chk_drift, 1, "extra_unique_idx_drift_check")
        drift_json = _parse_json_stdout(chk_drift, "extra_unique_idx_drift_check")
        assert drift_json["ok"] is False
        assert any(
            "conversations" in d and "unexpected" in d for d in drift_json["diffs"]
        )


def test_b1_pg02_extra_unique_constraint_no_duplicate_index_error(tmp_path):
    iso_cwd = tmp_path / "isolated_extra_uq_constraint"
    iso_cwd.mkdir()

    with _ephemeral_pg_container() as pg:
        pg_url = pg["url"]
        pw = pg["password"]
        base_env = {
            "DATABASE_URL": pg_url,
            "EMBEDDING_BACKEND": "hash",
            "EMBEDDING_DIMENSION": "384",
        }

        mig = _run_clean_python(iso_cwd, [str(ROOT / "scripts/migrate.py")], base_env)
        _assert_no_secret_leak(mig, pg_url, pw)
        _assert_exit_zero(mig, "extra_uq_constraint_migrate")

        asyncio.run(
            _exec_sql(
                pg_url,
                "INSERT INTO conversations (id, user_id, created_at) "
                "VALUES ('c-uq-1', 'pg02-uq-user', NOW())",
                "ALTER TABLE conversations "
                "ADD CONSTRAINT uq_conversations_user_id UNIQUE (user_id)",
            )
        )

        chk_uq = _run_clean_python(
            iso_cwd, [str(ROOT / "scripts/check_schema.py"), "--json"], base_env
        )
        _assert_no_secret_leak(chk_uq, pg_url, pw)
        _assert_exit_code(chk_uq, 1, "extra_uq_constraint_check")
        uq_json = _parse_json_stdout(chk_uq, "extra_uq_constraint_check")
        assert uq_json["ok"] is False
        assert len(uq_json["diffs"]) == 1
        assert "conversations" in uq_json["diffs"][0]
        assert "uq_conversations_user_id" in uq_json["diffs"][0]
        assert "多余唯一约束" in uq_json["diffs"][0]
        assert all("多余索引" not in d and "多余唯一索引" not in d for d in uq_json["diffs"])

        # Drop conversations constraint, then verify adding a duplicate UNIQUE constraint on
        # reviewed_cases(service_case_id) (which already expects one UniqueConstraint) is caught
        # without duplicating the PG backing index error.
        asyncio.run(
            _exec_sql(
                pg_url,
                "ALTER TABLE conversations DROP CONSTRAINT uq_conversations_user_id",
                "ALTER TABLE reviewed_cases "
                "ADD CONSTRAINT uq_reviewed_cases_extra UNIQUE (service_case_id)",
            )
        )

        chk_dup = _run_clean_python(
            iso_cwd, [str(ROOT / "scripts/check_schema.py"), "--json"], base_env
        )
        _assert_no_secret_leak(chk_dup, pg_url, pw)
        _assert_exit_code(chk_dup, 1, "extra_uq_reviewed_cases_check")
        dup_json = _parse_json_stdout(chk_dup, "extra_uq_reviewed_cases_check")
        assert dup_json["ok"] is False
        assert len(dup_json["diffs"]) == 1
        assert "reviewed_cases" in dup_json["diffs"][0]
        assert "uq_reviewed_cases_extra" in dup_json["diffs"][0]
        assert "多余唯一约束" in dup_json["diffs"][0]
        assert all("多余索引" not in d and "多余唯一索引" not in d for d in dup_json["diffs"])


def test_b1_pg02_server_default_drift_distinguished_from_python_default(tmp_path):
    iso_cwd = tmp_path / "isolated_server_default"
    iso_cwd.mkdir()

    with _ephemeral_pg_container() as pg:
        pg_url = pg["url"]
        pw = pg["password"]
        base_env = {
            "DATABASE_URL": pg_url,
            "EMBEDDING_BACKEND": "hash",
            "EMBEDDING_DIMENSION": "384",
        }

        mig = _run_clean_python(iso_cwd, [str(ROOT / "scripts/migrate.py")], base_env)
        _assert_no_secret_leak(mig, pg_url, pw)
        _assert_exit_zero(mig, "server_default_migrate")

        # Clean DB has Python defaults (e.g. user_accounts.role='user', active=True)
        # and NO server defaults: check_schema must pass cleanly.
        chk_clean = _run_clean_python(
            iso_cwd, [str(ROOT / "scripts/check_schema.py"), "--json"], base_env
        )
        _assert_no_secret_leak(chk_clean, pg_url, pw)
        _assert_exit_zero(chk_clean, "server_default_clean_check")
        clean_sd_json = _parse_json_stdout(chk_clean, "server_default_clean_check")
        assert clean_sd_json["diffs"] == []

        # Case 1: Server DEFAULT on column without Python default.
        asyncio.run(
            _exec_sql(
                pg_url,
                "ALTER TABLE conversations ALTER COLUMN user_id SET DEFAULT 'anonymous'",
            )
        )
        chk_sd1 = _run_clean_python(
            iso_cwd, [str(ROOT / "scripts/check_schema.py"), "--json"], base_env
        )
        _assert_no_secret_leak(chk_sd1, pg_url, pw)
        _assert_exit_code(chk_sd1, 1, "server_default_case1_check")
        sd1_json = _parse_json_stdout(chk_sd1, "server_default_case1_check")
        assert sd1_json["ok"] is False
        assert any("conversations.user_id" in d and "默认值" in d for d in sd1_json["diffs"])

        # Case 2: Clear first drift, then add Server DEFAULT matching the Python default ('user')
        # on user_accounts.role -> must still be rejected as server_default drift.
        asyncio.run(
            _exec_sql(
                pg_url,
                "ALTER TABLE conversations ALTER COLUMN user_id DROP DEFAULT",
                "ALTER TABLE user_accounts ALTER COLUMN role SET DEFAULT 'user'",
            )
        )
        chk_sd2 = _run_clean_python(
            iso_cwd, [str(ROOT / "scripts/check_schema.py"), "--json"], base_env
        )
        _assert_no_secret_leak(chk_sd2, pg_url, pw)
        _assert_exit_code(chk_sd2, 1, "server_default_case2_check")
        sd2_json = _parse_json_stdout(chk_sd2, "server_default_case2_check")
        assert sd2_json["ok"] is False
        assert any("user_accounts.role" in d and "默认值" in d for d in sd2_json["diffs"])


def test_b1_pg02_head_and_legacy_unversioned_pg_block_upgrade_and_stamp(tmp_path):
    iso_cwd = tmp_path / "isolated_head_and_legacy"
    iso_cwd.mkdir()

    # Instance A: At head (0001_initial_schema) with drift ->
    # migrate.py must reject without altering DB.
    with _ephemeral_pg_container() as pg_head:
        head_url = pg_head["url"]
        head_pw = pg_head["password"]
        head_env = {
            "DATABASE_URL": head_url,
            "EMBEDDING_BACKEND": "hash",
            "EMBEDDING_DIMENSION": "384",
        }
        mig_head = _run_clean_python(iso_cwd, [str(ROOT / "scripts/migrate.py")], head_env)
        _assert_no_secret_leak(mig_head, head_url, head_pw)
        _assert_exit_zero(mig_head, "head_and_legacy_initial_migrate")

        asyncio.run(
            _exec_sql(
                head_url,
                "INSERT INTO conversations (id, user_id, created_at) "
                "VALUES ('c-head-1', 'head-user', NOW())",
                "INSERT INTO messages (id, session_id, role, content, citations, created_at) "
                "VALUES ('m-head-1', 'c-head-1', 'user', 'head保留消息', '[]'::json, NOW())",
                "CREATE UNIQUE INDEX unexpected ON conversations(user_id)",
                "ALTER TABLE conversations ALTER COLUMN user_id SET DEFAULT 'head_drift'",
            )
        )

        re_mig = _run_clean_python(iso_cwd, [str(ROOT / "scripts/migrate.py")], head_env)
        _assert_no_secret_leak(re_mig, head_url, head_pw)
        _assert_exit_nonzero(re_mig, "head_drift_remigrate")
        _assert_output_contains(re_mig, ("结构漂移", "unexpected"), "head_drift_remigrate")

        async def _verify_head_intact() -> tuple[str, int, str, int]:
            eng = create_async_engine(head_url)
            try:
                async with eng.connect() as conn:
                    rev = (
                        await conn.execute(sa.text("SELECT version_num FROM alembic_version"))
                    ).scalar_one()
                    row = (
                        await conn.execute(
                            sa.text("SELECT count(*), min(content) FROM messages")
                        )
                    ).one()
                    idx_cnt = (
                        await conn.execute(
                            sa.text(
                                "SELECT count(*) FROM pg_indexes "
                                "WHERE schemaname = 'public' AND indexname = 'unexpected'"
                            )
                        )
                    ).scalar_one()
                    return rev, int(row[0]), str(row[1]), int(idx_cnt)
            finally:
                await eng.dispose()

        assert asyncio.run(_verify_head_intact()) == (
            "0001_initial_schema",
            1,
            "head保留消息",
            1,
        )

    # Instance B: Unversioned legacy PG DB (tables created via Base.metadata.create_all without
    # alembic_version) with drift -> check_schema fails and both migrate.py and
    # --stamp-legacy-if-match must refuse without creating alembic_version or touching data.
    with _ephemeral_pg_container() as pg_legacy:
        leg_url = pg_legacy["url"]
        leg_pw = pg_legacy["password"]
        leg_env = {
            "DATABASE_URL": leg_url,
            "EMBEDDING_BACKEND": "hash",
            "EMBEDDING_DIMENSION": "384",
        }

        async def _create_legacy_drifted() -> None:
            import support_agent.models  # noqa: F401
            from support_agent.db import Base

            eng = create_async_engine(leg_url)
            try:
                async with eng.begin() as conn:
                    await conn.execute(sa.text("CREATE EXTENSION IF NOT EXISTS vector"))
                    await conn.run_sync(Base.metadata.create_all)
                    await conn.execute(
                        sa.text(
                            "INSERT INTO conversations (id, user_id, created_at) "
                            "VALUES ('c-leg-1', 'legacy-user', NOW())"
                        )
                    )
                    await conn.execute(
                        sa.text(
                            "INSERT INTO messages "
                            "(id, session_id, role, content, citations, created_at) "
                            "VALUES ('m-leg-1', 'c-leg-1', 'user', "
                            "'旧库保留消息', '[]'::json, NOW())"
                        )
                    )
                    await conn.execute(
                        sa.text(
                            "ALTER TABLE conversations "
                            "ADD CONSTRAINT uq_legacy_user UNIQUE (user_id)"
                        )
                    )
                    await conn.execute(
                        sa.text(
                            "ALTER TABLE conversations "
                            "ALTER COLUMN user_id SET DEFAULT 'legacy'"
                        )
                    )
            finally:
                await eng.dispose()

        asyncio.run(_create_legacy_drifted())

        chk_leg = _run_clean_python(
            iso_cwd, [str(ROOT / "scripts/check_schema.py"), "--json"], leg_env
        )
        _assert_no_secret_leak(chk_leg, leg_url, leg_pw)
        _assert_exit_code(chk_leg, 1, "legacy_drifted_check")
        leg_json = _parse_json_stdout(chk_leg, "legacy_drifted_check")
        assert leg_json["ok"] is False
        assert leg_json["legacy_unversioned"] is True
        assert leg_json["current_revision"] is None
        assert any("uq_legacy_user" in d for d in leg_json["diffs"])
        assert any("conversations.user_id" in d and "默认值" in d for d in leg_json["diffs"])

        for extra_args in ([], ["--stamp-legacy-if-match"]):
            mig_leg = _run_clean_python(
                iso_cwd, [str(ROOT / "scripts/migrate.py"), *extra_args], leg_env
            )
            _assert_no_secret_leak(mig_leg, leg_url, leg_pw)
            _assert_exit_nonzero(mig_leg, "legacy_drifted_migrate_or_stamp")
            _assert_output_contains(
                mig_leg, ("禁止直接 stamp",), "legacy_drifted_migrate_or_stamp"
            )

        async def _verify_legacy_intact() -> tuple[int, int, str, int]:
            eng = create_async_engine(leg_url)
            try:
                async with eng.connect() as conn:
                    alembic_tbl = (
                        await conn.execute(
                            sa.text(
                                "SELECT count(*) FROM pg_tables "
                                "WHERE tablename = 'alembic_version'"
                            )
                        )
                    ).scalar_one()
                    row = (
                        await conn.execute(
                            sa.text("SELECT count(*), min(content) FROM messages")
                        )
                    ).one()
                    uq_cnt = (
                        await conn.execute(
                            sa.text(
                                "SELECT count(*) FROM pg_constraint "
                                "WHERE conname = 'uq_legacy_user'"
                            )
                        )
                    ).scalar_one()
                    return int(alembic_tbl), int(row[0]), str(row[1]), int(uq_cnt)
            finally:
                await eng.dispose()

        assert asyncio.run(_verify_legacy_intact()) == (0, 1, "旧库保留消息", 1)


def _boot_script(user_id: str, msg_text: str) -> str:
    return (
        "import asyncio, json\n"
        "import sqlalchemy as sa\n"
        "from support_agent.main import app\n"
        "from support_agent.db import SessionFactory\n"
        "from support_agent.models import Conversation, Message\n"
        "async def run():\n"
        "    async with app.router.lifespan_context(app):\n"
        "        async with SessionFactory() as db:\n"
        f"            conv = Conversation(user_id={user_id!r})\n"
        "            db.add(conv)\n"
        "            await db.flush()\n"
        f"            msg = Message(session_id=conv.id, role='user', content={msg_text!r})\n"
        "            db.add(msg)\n"
        "            await db.commit()\n"
        "            print(json.dumps({'session_id': conv.id, 'message_id': msg.id}))\n"
        "asyncio.run(run())\n"
    )


def test_b1_pg02_pilot_and_production_boot_control_and_drift_rejection(tmp_path):
    iso_cwd = tmp_path / "isolated_boot_control"
    iso_cwd.mkdir()
    secret_key = "boot-secret-" + secrets.token_hex(24)

    with _ephemeral_pg_container() as pg:
        pg_url = pg["url"]
        pw = pg["password"]
        base_env = {
            "DATABASE_URL": pg_url,
            "EMBEDDING_BACKEND": "hash",
            "EMBEDDING_DIMENSION": "384",
        }
        mig = _run_clean_python(iso_cwd, [str(ROOT / "scripts/migrate.py")], base_env)
        _assert_no_secret_leak(mig, pg_url, pw, secret_key)
        _assert_exit_zero(mig, "boot_control_migrate")

        def _app_env(app_env: str) -> dict[str, str]:
            return {
                **base_env,
                "APP_ENV": app_env,
                "AUTH_ENABLED": "true",
                "SMARTPV_CREDENTIAL_PROFILE": app_env,
                "PRIVACY_ROUTING_ENABLED": "true",
                "CONFIRMATION_SECRET": secret_key,
                "BACKUP_DIR": str(tmp_path / "bak"),
                "LOG_DIR": str(tmp_path / "logs"),
                "KNOWLEDGE_BASE_DIR": str(tmp_path / "kb"),
                "AUTOMATIC_BACKUP_ENABLED": "false",
            }

        # Positive control: identical pilot and production configs both boot cleanly.
        for app_env in ("pilot", "production"):
            ok_boot = _run_clean_python(
                iso_cwd,
                ["-c", _boot_script(f"pg02-{app_env}-user", f"{app_env}-合成消息")],
                _app_env(app_env),
            )
            _assert_no_secret_leak(ok_boot, pg_url, pw, secret_key)
            _assert_exit_zero(ok_boot, f"boot_control_clean_{app_env}")

        # Inject schema drift on conversations.
        asyncio.run(
            _exec_sql(
                pg_url,
                "CREATE UNIQUE INDEX unexpected ON conversations(user_id)",
                "ALTER TABLE conversations ALTER COLUMN user_id SET DEFAULT 'drift_val'",
            )
        )

        # Identical pilot and production configs must now refuse startup with specific reason.
        for app_env in ("pilot", "production"):
            bad_boot = _run_clean_python(
                iso_cwd,
                ["-c", _boot_script(f"pg02-{app_env}-blocked", "不应写入")],
                _app_env(app_env),
            )
            _assert_no_secret_leak(bad_boot, pg_url, pw, secret_key)
            _assert_exit_nonzero(bad_boot, f"boot_control_drift_{app_env}")
            _assert_output_contains(
                bad_boot,
                (
                    "数据库版本或结构检查未通过",
                    "结构差异",
                    "unexpected",
                    "多余唯一索引",
                    "conversations.user_id",
                ),
                f"boot_control_drift_{app_env}",
            )

        async def _verify_post_refusal() -> tuple[str, int, int]:
            eng = create_async_engine(pg_url)
            try:
                async with eng.connect() as conn:
                    rev = (
                        await conn.execute(sa.text("SELECT version_num FROM alembic_version"))
                    ).scalar_one()
                    msg_cnt = (
                        await conn.execute(sa.text("SELECT count(*) FROM messages"))
                    ).scalar_one()
                    idx_cnt = (
                        await conn.execute(
                            sa.text(
                                "SELECT count(*) FROM pg_indexes "
                                "WHERE schemaname = 'public' AND indexname = 'unexpected'"
                            )
                        )
                    ).scalar_one()
                    return rev, int(msg_cnt), int(idx_cnt)
            finally:
                await eng.dispose()

        assert asyncio.run(_verify_post_refusal()) == ("0001_initial_schema", 2, 1)


@pytest.mark.parametrize("index_name", ["unexpected", "sqlite_autoindex_probe"])
def test_b1_pg02_r1_extra_unique_index_name_contrast(tmp_path, index_name):
    iso_cwd = tmp_path / f"isolated_r1_{index_name}"
    iso_cwd.mkdir()

    with _ephemeral_pg_container() as pg:
        pg_url = pg["url"]
        pw = pg["password"]
        base_env = {
            "DATABASE_URL": pg_url,
            "EMBEDDING_BACKEND": "hash",
            "EMBEDDING_DIMENSION": "384",
        }

        mig = _run_clean_python(iso_cwd, [str(ROOT / "scripts/migrate.py")], base_env)
        _assert_no_secret_leak(mig, pg_url, pw)
        _assert_exit_zero(mig, "extra_unique_idx_migrate")

        chk_clean = _run_clean_python(
            iso_cwd, [str(ROOT / "scripts/check_schema.py"), "--json"], base_env
        )
        _assert_no_secret_leak(chk_clean, pg_url, pw)
        _assert_exit_zero(chk_clean, "extra_unique_idx_clean_check")
        clean_json = _parse_json_stdout(chk_clean, "extra_unique_idx_clean_check")
        assert clean_json["ok"] is True
        assert clean_json["diffs"] == []

        async def _seed_and_create_unique_index() -> None:
            eng = create_async_engine(pg_url)
            try:
                async with eng.begin() as conn:
                    await conn.execute(
                        sa.text(
                            "INSERT INTO conversations (id, user_id, created_at) "
                            "VALUES ('c-r1-1', 'r1-same-user', NOW()), "
                            "('c-r1-2', 'r1-same-user', NOW())"
                        )
                    )
                    cnt = (
                        await conn.execute(
                            sa.text(
                                "SELECT count(*) FROM conversations "
                                "WHERE user_id = 'r1-same-user'"
                            )
                        )
                    ).scalar_one()
                    assert cnt == 2
                    await conn.execute(
                        sa.text("DELETE FROM conversations WHERE id = 'c-r1-2'")
                    )
                    await conn.execute(
                        sa.text(
                            "INSERT INTO messages "
                            "(id, session_id, role, content, citations, created_at) "
                            "VALUES ('m-r1-1', 'c-r1-1', 'user', "
                            "'R1对照测试消息', '[]'::json, NOW())"
                        )
                    )
                    await conn.execute(
                        sa.text(
                            f"CREATE UNIQUE INDEX {index_name} "
                            "ON conversations(user_id)"
                        )
                    )

                async with eng.begin() as conn:
                    with pytest.raises(sa.exc.IntegrityError):
                        await conn.execute(
                            sa.text(
                                "INSERT INTO conversations (id, user_id, created_at) "
                                "VALUES ('c-r1-dup', 'r1-same-user', NOW())"
                            )
                        )
            finally:
                await eng.dispose()

        asyncio.run(_seed_and_create_unique_index())

        chk_drift = _run_clean_python(
            iso_cwd, [str(ROOT / "scripts/check_schema.py"), "--json"], base_env
        )
        _assert_no_secret_leak(chk_drift, pg_url, pw)
        _assert_exit_code(chk_drift, 1, "extra_unique_idx_drift_check")
        drift_json = _parse_json_stdout(chk_drift, "extra_unique_idx_drift_check")
        assert drift_json["ok"] is False
        assert len(drift_json["diffs"]) == 1
        diff_msg = drift_json["diffs"][0]
        assert "conversations" in diff_msg
        assert "多余唯一索引" in diff_msg
        assert index_name in diff_msg


def test_b1_pg02_r1_sqlite_style_pg_index_blocks_migrate_stamp_and_boot(tmp_path):
    iso_cwd = tmp_path / "isolated_r1_blocks"
    iso_cwd.mkdir()
    secret_key = "r1-boot-secret-" + secrets.token_hex(24)

    # Instance A: At head (0001_initial_schema) + identical pilot/production boot contrast.
    with _ephemeral_pg_container() as pg_head:
        head_url = pg_head["url"]
        head_pw = pg_head["password"]
        head_env = {
            "DATABASE_URL": head_url,
            "EMBEDDING_BACKEND": "hash",
            "EMBEDDING_DIMENSION": "384",
        }
        mig_head = _run_clean_python(iso_cwd, [str(ROOT / "scripts/migrate.py")], head_env)
        _assert_no_secret_leak(mig_head, head_url, head_pw, secret_key)
        _assert_exit_zero(mig_head, "r1_blocks_initial_migrate")

        def _app_env(app_env: str) -> dict[str, str]:
            return {
                **head_env,
                "APP_ENV": app_env,
                "AUTH_ENABLED": "true",
                "SMARTPV_CREDENTIAL_PROFILE": app_env,
                "PRIVACY_ROUTING_ENABLED": "true",
                "CONFIRMATION_SECRET": secret_key,
                "BACKUP_DIR": str(tmp_path / "bak"),
                "LOG_DIR": str(tmp_path / "logs"),
                "KNOWLEDGE_BASE_DIR": str(tmp_path / "kb"),
                "AUTOMATIC_BACKUP_ENABLED": "false",
            }

        for app_env in ("pilot", "production"):
            ok_boot = _run_clean_python(
                iso_cwd,
                ["-c", _boot_script(f"r1-{app_env}-user", f"{app_env}-R1正常消息")],
                _app_env(app_env),
            )
            _assert_no_secret_leak(ok_boot, head_url, head_pw, secret_key)
            _assert_exit_zero(ok_boot, f"r1_blocks_clean_{app_env}_boot")

        asyncio.run(
            _exec_sql(
                head_url,
                "CREATE UNIQUE INDEX sqlite_autoindex_probe ON conversations(user_id)",
            )
        )

        async def _snapshot_head() -> tuple[str, int, int, list[str], str]:
            eng = create_async_engine(head_url)
            try:
                async with eng.connect() as conn:
                    rev = (
                        await conn.execute(sa.text("SELECT version_num FROM alembic_version"))
                    ).scalar_one()
                    conv_cnt = (
                        await conn.execute(sa.text("SELECT count(*) FROM conversations"))
                    ).scalar_one()
                    msg_cnt = (
                        await conn.execute(sa.text("SELECT count(*) FROM messages"))
                    ).scalar_one()
                    msgs = (
                        await conn.execute(
                            sa.text("SELECT content FROM messages ORDER BY id")
                        )
                    ).scalars().all()
                    idx_def = (
                        await conn.execute(
                            sa.text(
                                "SELECT indexdef FROM pg_indexes "
                                "WHERE schemaname = 'public' "
                                "AND indexname = 'sqlite_autoindex_probe'"
                            )
                        )
                    ).scalar_one()
                    return str(rev), int(conv_cnt), int(msg_cnt), list(msgs), str(idx_def)
            finally:
                await eng.dispose()

        before_head = asyncio.run(_snapshot_head())

        mig_blocked = _run_clean_python(
            iso_cwd, [str(ROOT / "scripts/migrate.py")], head_env
        )
        _assert_no_secret_leak(mig_blocked, head_url, head_pw, secret_key)
        _assert_exit_nonzero(mig_blocked, "r1_blocks_head_remigrate")
        _assert_output_contains(
            mig_blocked, ("结构漂移", "sqlite_autoindex_probe"), "r1_blocks_head_remigrate"
        )

        for app_env in ("pilot", "production"):
            bad_boot = _run_clean_python(
                iso_cwd,
                ["-c", _boot_script(f"r1-{app_env}-blocked", "不应写入R1")],
                _app_env(app_env),
            )
            _assert_no_secret_leak(bad_boot, head_url, head_pw, secret_key)
            _assert_exit_nonzero(bad_boot, f"r1_blocks_drift_{app_env}_boot")
            _assert_output_contains(
                bad_boot,
                ("数据库版本或结构检查未通过", "多余唯一索引", "sqlite_autoindex_probe"),
                f"r1_blocks_drift_{app_env}_boot",
            )

        assert asyncio.run(_snapshot_head()) == before_head

    # Instance B: Unversioned legacy PG DB with sqlite_autoindex_probe must reject
    # check_schema, migrate.py, and --stamp-legacy-if-match while keeping DB intact.
    with _ephemeral_pg_container() as pg_legacy:
        leg_url = pg_legacy["url"]
        leg_pw = pg_legacy["password"]
        leg_env = {
            "DATABASE_URL": leg_url,
            "EMBEDDING_BACKEND": "hash",
            "EMBEDDING_DIMENSION": "384",
        }

        async def _create_legacy_with_sqlite_named_pg_idx() -> tuple[int, int, int, str, str]:
            import support_agent.models  # noqa: F401
            from support_agent.db import Base

            eng = create_async_engine(leg_url)
            try:
                async with eng.begin() as conn:
                    await conn.execute(sa.text("CREATE EXTENSION IF NOT EXISTS vector"))
                    await conn.run_sync(Base.metadata.create_all)
                    await conn.execute(
                        sa.text(
                            "INSERT INTO conversations (id, user_id, created_at) "
                            "VALUES ('c-r1-leg-1', 'r1-leg-user', NOW())"
                        )
                    )
                    await conn.execute(
                        sa.text(
                            "INSERT INTO messages "
                            "(id, session_id, role, content, citations, created_at) "
                            "VALUES ('m-r1-leg-1', 'c-r1-leg-1', 'user', "
                            "'R1旧库保留消息', '[]'::json, NOW())"
                        )
                    )
                    await conn.execute(
                        sa.text(
                            "CREATE UNIQUE INDEX sqlite_autoindex_probe "
                            "ON conversations(user_id)"
                        )
                    )
                    idx_def = (
                        await conn.execute(
                            sa.text(
                                "SELECT indexdef FROM pg_indexes "
                                "WHERE schemaname = 'public' "
                                "AND indexname = 'sqlite_autoindex_probe'"
                            )
                        )
                    ).scalar_one()
                    return 0, 1, 1, "R1旧库保留消息", str(idx_def)
            finally:
                await eng.dispose()

        before_legacy = asyncio.run(_create_legacy_with_sqlite_named_pg_idx())

        chk_leg = _run_clean_python(
            iso_cwd, [str(ROOT / "scripts/check_schema.py"), "--json"], leg_env
        )
        _assert_no_secret_leak(chk_leg, leg_url, leg_pw)
        _assert_exit_code(chk_leg, 1, "r1_blocks_legacy_check")
        leg_json = _parse_json_stdout(chk_leg, "r1_blocks_legacy_check")
        assert leg_json["ok"] is False
        assert leg_json["legacy_unversioned"] is True
        assert leg_json["current_revision"] is None
        assert len(leg_json["diffs"]) == 1
        assert "多余唯一索引" in leg_json["diffs"][0]
        assert "sqlite_autoindex_probe" in leg_json["diffs"][0]

        for extra_args in ([], ["--stamp-legacy-if-match"]):
            mig_leg = _run_clean_python(
                iso_cwd, [str(ROOT / "scripts/migrate.py"), *extra_args], leg_env
            )
            _assert_no_secret_leak(mig_leg, leg_url, leg_pw)
            _assert_exit_nonzero(mig_leg, "r1_blocks_legacy_migrate_or_stamp")
            _assert_output_contains(
                mig_leg,
                ("禁止直接 stamp", "sqlite_autoindex_probe"),
                "r1_blocks_legacy_migrate_or_stamp",
            )

        async def _snapshot_legacy() -> tuple[int, int, int, str, str]:
            eng = create_async_engine(leg_url)
            try:
                async with eng.connect() as conn:
                    alembic_tbl = (
                        await conn.execute(
                            sa.text(
                                "SELECT count(*) FROM pg_tables "
                                "WHERE tablename = 'alembic_version'"
                            )
                        )
                    ).scalar_one()
                    conv_cnt = (
                        await conn.execute(sa.text("SELECT count(*) FROM conversations"))
                    ).scalar_one()
                    msg_cnt = (
                        await conn.execute(sa.text("SELECT count(*) FROM messages"))
                    ).scalar_one()
                    msg_content = (
                        await conn.execute(sa.text("SELECT min(content) FROM messages"))
                    ).scalar_one()
                    idx_def = (
                        await conn.execute(
                            sa.text(
                                "SELECT indexdef FROM pg_indexes "
                                "WHERE schemaname = 'public' "
                                "AND indexname = 'sqlite_autoindex_probe'"
                            )
                        )
                    ).scalar_one()
                    return (
                        int(alembic_tbl),
                        int(conv_cnt),
                        int(msg_cnt),
                        str(msg_content),
                        str(idx_def),
                    )
            finally:
                await eng.dispose()

        assert asyncio.run(_snapshot_legacy()) == before_legacy


def test_b1_pg02_finish_a_server_default_output_redacted(tmp_path):
    iso_cwd = tmp_path / "isolated_finish_a"
    iso_cwd.mkdir()
    secret_key = "finish-a-secret-" + secrets.token_hex(24)
    marker = f"SYNTH_DEF_MARKER_{secrets.token_hex(6)}"
    fake_dsn_default = f"postgresql://fakeuser:{marker}@127.0.0.1:5432/fakedb"

    with _ephemeral_pg_container() as pg:
        pg_url = pg["url"]
        pw = pg["password"]
        base_env = {
            "DATABASE_URL": pg_url,
            "EMBEDDING_BACKEND": "hash",
            "EMBEDDING_DIMENSION": "384",
        }

        mig = _run_clean_python(iso_cwd, [str(ROOT / "scripts/migrate.py")], base_env)
        _assert_no_secret_leak(mig, pg_url, pw, secret_key)
        _assert_exit_zero(mig, "finish_a_initial_migrate")

        chk_clean = _run_clean_python(
            iso_cwd, [str(ROOT / "scripts/check_schema.py"), "--json"], base_env
        )
        _assert_no_secret_leak(chk_clean, pg_url, pw, secret_key)
        _assert_exit_zero(chk_clean, "finish_a_clean_check")
        clean_a_json = _parse_json_stdout(chk_clean, "finish_a_clean_check")
        assert clean_a_json["diffs"] == []

        asyncio.run(
            _exec_sql(
                pg_url,
                f"ALTER TABLE conversations ALTER COLUMN user_id SET DEFAULT '{fake_dsn_default}'",
            )
        )

        # 1. check_schema.py text mode
        chk_txt = _run_clean_python(iso_cwd, [str(ROOT / "scripts/check_schema.py")], base_env)
        _assert_no_secret_leak(
            chk_txt, pg_url, pw, secret_key, marker, fake_dsn_default, "fakeuser:"
        )
        _assert_exit_code(chk_txt, 1, "finish_a_check_text")
        _assert_output_contains(
            chk_txt,
            ("conversations.user_id", "多余服务端默认值"),
            "finish_a_check_text",
            stream="stdout",
        )

        # 2. check_schema.py --json
        chk_js = _run_clean_python(
            iso_cwd, [str(ROOT / "scripts/check_schema.py"), "--json"], base_env
        )
        _assert_no_secret_leak(
            chk_js, pg_url, pw, secret_key, marker, fake_dsn_default, "fakeuser:"
        )
        _assert_exit_code(chk_js, 1, "finish_a_check_json")
        js_data = _parse_json_stdout(chk_js, "finish_a_check_json")
        assert any(
            "conversations.user_id" in d and "多余服务端默认值" in d
            for d in js_data["diffs"]
        )

        # 3. migrate.py at head
        mig_blk = _run_clean_python(iso_cwd, [str(ROOT / "scripts/migrate.py")], base_env)
        _assert_no_secret_leak(
            mig_blk, pg_url, pw, secret_key, marker, fake_dsn_default, "fakeuser:"
        )
        _assert_exit_nonzero(mig_blk, "finish_a_head_migrate_blocked")
        _assert_output_contains(
            mig_blk,
            ("conversations.user_id", "多余服务端默认值"),
            "finish_a_head_migrate_blocked",
        )

        # 4 & 5. pilot and production startup failures
        for app_env in ("pilot", "production"):
            run_env = {
                **base_env,
                "APP_ENV": app_env,
                "AUTH_ENABLED": "true",
                "SMARTPV_CREDENTIAL_PROFILE": app_env,
                "PRIVACY_ROUTING_ENABLED": "true",
                "CONFIRMATION_SECRET": secret_key,
                "BACKUP_DIR": str(tmp_path / "bak"),
                "LOG_DIR": str(tmp_path / "logs"),
                "KNOWLEDGE_BASE_DIR": str(tmp_path / "kb"),
                "AUTOMATIC_BACKUP_ENABLED": "false",
            }
            bad_boot = _run_clean_python(
                iso_cwd,
                ["-c", _boot_script(f"finish-a-{app_env}", "不应写入")],
                run_env,
            )
            _assert_no_secret_leak(
                bad_boot, pg_url, pw, secret_key, marker, fake_dsn_default, "fakeuser:"
            )
            _assert_exit_nonzero(bad_boot, f"finish_a_{app_env}_boot_blocked")
            _assert_output_contains(
                bad_boot,
                ("conversations.user_id", "多余服务端默认值"),
                f"finish_a_{app_env}_boot_blocked",
            )


def test_b1_pg02_finish_b_pytest_failure_output_redacted(tmp_path):
    iso_cwd = tmp_path / "isolated_finish_b"
    iso_cwd.mkdir()
    marker_out = f"SYNTH_PYTEST_OUT_{secrets.token_hex(6)}"
    marker_err = f"SYNTH_PYTEST_ERR_{secrets.token_hex(6)}"
    marker_exit = f"SYNTH_PYTEST_EXIT_{secrets.token_hex(6)}"

    markers_file = tmp_path / "markers.json"
    markers_file.write_text(
        json.dumps({"out": marker_out, "err": marker_err, "exit": marker_exit}),
        encoding="utf-8",
    )

    inner_test = tmp_path / "inner_leak_probe_test.py"
    inner_test.write_text(
        "import importlib.util\n"
        "import json\n"
        "import subprocess\n"
        "from pathlib import Path\n\n"
        f"ROOT = Path({str(ROOT)!r})\n"
        f"MARKERS = json.loads(Path({str(markers_file)!r}).read_text(encoding='utf-8'))\n\n"
        "def _load(rel: str, name: str):\n"
        "    spec = importlib.util.spec_from_file_location(name, ROOT / rel)\n"
        "    mod = importlib.util.module_from_spec(spec)\n"
        "    spec.loader.exec_module(mod)\n"
        "    return mod\n\n"
        "pg01 = _load('tests/test_pg_b1_pg01.py', 'pg01_mod')\n"
        "pg02 = _load('tests/test_pg_b1_pg02.py', 'pg02_mod')\n\n"
        "def test_pg01_stdout_leak():\n"
        "    proc = subprocess.CompletedProcess(\n"
        "        args=['probe'], returncode=0, stdout=f\"leak={MARKERS['out']}\", stderr=''\n"
        "    )\n"
        "    pg01._assert_no_secret_leak(proc, MARKERS['out'])\n\n"
        "def test_pg01_stderr_leak():\n"
        "    proc = subprocess.CompletedProcess(\n"
        "        args=['probe'], returncode=0, stdout='', stderr=f\"leak={MARKERS['err']}\"\n"
        "    )\n"
        "    pg01._assert_no_secret_leak(proc, MARKERS['err'])\n\n"
        "def test_pg02_stdout_leak():\n"
        "    proc = subprocess.CompletedProcess(\n"
        "        args=['probe'], returncode=0, stdout=f\"leak={MARKERS['out']}\", stderr=''\n"
        "    )\n"
        "    pg02._assert_no_secret_leak(proc, MARKERS['out'])\n\n"
        "def test_pg02_stderr_leak():\n"
        "    proc = subprocess.CompletedProcess(\n"
        "        args=['probe'], returncode=0, stdout='', stderr=f\"leak={MARKERS['err']}\"\n"
        "    )\n"
        "    pg02._assert_no_secret_leak(proc, MARKERS['err'])\n\n"
        "def test_pg01_exit_helper_redacts_output():\n"
        "    proc = subprocess.CompletedProcess(\n"
        "        args=['probe'], returncode=2,\n"
        "        stdout=f\"s={MARKERS['exit']}\", stderr=f\"e={MARKERS['exit']}\"\n"
        "    )\n"
        "    pg01._assert_exit_zero(proc, 'probe_step')\n\n"
        "def test_pg02_exit_helper_redacts_output():\n"
        "    proc = subprocess.CompletedProcess(\n"
        "        args=['probe'], returncode=2,\n"
        "        stdout=f\"s={MARKERS['exit']}\", stderr=f\"e={MARKERS['exit']}\"\n"
        "    )\n"
        "    pg02._assert_exit_zero(proc, 'probe_step')\n\n"
        "def test_pg02_output_missing_redacts_output():\n"
        "    proc = subprocess.CompletedProcess(\n"
        "        args=['probe'], returncode=1,\n"
        "        stdout=f\"raw={MARKERS['out']}\", stderr=f\"err={MARKERS['err']}\"\n"
        "    )\n"
        "    pg02._assert_output_contains(proc, ('预期诊断标签',), 'probe_output')\n",
        encoding="utf-8",
    )

    res = _run_clean_python(
        iso_cwd,
        ["-m", "pytest", "-q", str(inner_test)],
        {},
    )
    if res.returncode != 1:
        pytest.fail(f"OUTER_EXIT_MISMATCH: expected=1 actual={res.returncode}")

    stdout_text = res.stdout or ""
    stderr_text = res.stderr or ""
    for m in (marker_out, marker_err, marker_exit):
        if m in stdout_text or m in stderr_text:
            pytest.fail("OUTER_REPORT_CONTAINS_RAW_MARKER")

    combined = stdout_text + "\n" + stderr_text
    if "SECRET_LEAK_DETECTED" not in combined:
        pytest.fail("OUTER_REPORT_MISSING_SECRET_CATEGORY")
    if "SUBPROCESS_EXIT_NONZERO" not in combined:
        pytest.fail("OUTER_REPORT_MISSING_EXIT_CATEGORY")
    if "SUBPROCESS_OUTPUT_MISSING" not in combined:
        pytest.fail("OUTER_REPORT_MISSING_OUTPUT_CATEGORY")


def test_b1_pg02_finish_c_partial_unique_index_detected_and_blocked(tmp_path):
    iso_cwd = tmp_path / "isolated_finish_c"
    iso_cwd.mkdir()
    secret_key = "finish-c-secret-" + secrets.token_hex(24)
    pred_marker = f"SYNTH_PRED_{secrets.token_hex(6)}"

    # Instance A: Full-table vs partial unique index constraint behavior,
    # check_schema / migrate / pilot / production rejection, and predicate redaction.
    with _ephemeral_pg_container() as pg_head:
        pg_url = pg_head["url"]
        pw = pg_head["password"]
        base_env = {
            "DATABASE_URL": pg_url,
            "EMBEDDING_BACKEND": "hash",
            "EMBEDDING_DIMENSION": "384",
        }
        mig = _run_clean_python(iso_cwd, [str(ROOT / "scripts/migrate.py")], base_env)
        _assert_no_secret_leak(mig, pg_url, pw, secret_key)
        _assert_exit_zero(mig, "finish_c_initial_migrate")

        chk_clean = _run_clean_python(
            iso_cwd, [str(ROOT / "scripts/check_schema.py"), "--json"], base_env
        )
        _assert_no_secret_leak(chk_clean, pg_url, pw, secret_key)
        _assert_exit_zero(chk_clean, "finish_c_clean_check")
        clean_c_json = _parse_json_stdout(chk_clean, "finish_c_clean_check")
        assert clean_c_json["diffs"] == []

        def _app_env(app_env: str) -> dict[str, str]:
            return {
                **base_env,
                "APP_ENV": app_env,
                "AUTH_ENABLED": "true",
                "SMARTPV_CREDENTIAL_PROFILE": app_env,
                "PRIVACY_ROUTING_ENABLED": "true",
                "CONFIRMATION_SECRET": secret_key,
                "BACKUP_DIR": str(tmp_path / "bak"),
                "LOG_DIR": str(tmp_path / "logs"),
                "KNOWLEDGE_BASE_DIR": str(tmp_path / "kb"),
                "AUTOMATIC_BACKUP_ENABLED": "false",
            }

        for app_env in ("pilot", "production"):
            ok_boot = _run_clean_python(
                iso_cwd,
                ["-c", _boot_script(f"finish-c-{app_env}", f"{app_env}-正常消息")],
                _app_env(app_env),
            )
            _assert_no_secret_leak(ok_boot, pg_url, pw, secret_key)
            _assert_exit_zero(ok_boot, f"finish_c_clean_{app_env}_boot")

        async def _verify_full_index_then_weaken_to_partial() -> None:
            eng = create_async_engine(pg_url)
            try:
                # 1. Under clean full-table unique index, duplicate inactive username fails.
                async with eng.begin() as conn:
                    await conn.execute(
                        sa.text(
                            "INSERT INTO user_accounts "
                            "(id, username, password_hash, role, active, created_at) "
                            "VALUES ('u-inact-1', 'dup_inactive_user', 'h', 'user', false, NOW())"
                        )
                    )
                async with eng.begin() as conn:
                    with pytest.raises(sa.exc.IntegrityError):
                        await conn.execute(
                            sa.text(
                                "INSERT INTO user_accounts "
                                "(id, username, password_hash, role, active, created_at) "
                                "VALUES ('u-inact-2', 'dup_inactive_user', 'h', "
                                "'user', false, NOW())"
                            )
                        )

                # 2. Replace with same-name, same-column, same-uniqueness WHERE active index.
                async with eng.begin() as conn:
                    await conn.execute(sa.text("DROP INDEX ix_user_accounts_username"))
                    await conn.execute(
                        sa.text(
                            "CREATE UNIQUE INDEX ix_user_accounts_username "
                            "ON user_accounts(username) WHERE active"
                        )
                    )
                    await conn.execute(
                        sa.text(
                            "INSERT INTO user_accounts "
                            "(id, username, password_hash, role, active, created_at) "
                            "VALUES ('u-inact-2', 'dup_inactive_user', 'h', 'user', false, NOW())"
                        )
                    )
                    cnt = (
                        await conn.execute(
                            sa.text(
                                "SELECT count(*) FROM user_accounts "
                                "WHERE username = 'dup_inactive_user'"
                            )
                        )
                    ).scalar_one()
                    assert int(cnt) == 2
            finally:
                await eng.dispose()

        asyncio.run(_verify_full_index_then_weaken_to_partial())

        async def _snapshot_head_user_accounts() -> tuple[str, int, list[str], str]:
            eng = create_async_engine(pg_url)
            try:
                async with eng.connect() as conn:
                    rev = (
                        await conn.execute(sa.text("SELECT version_num FROM alembic_version"))
                    ).scalar_one()
                    cnt = (
                        await conn.execute(sa.text("SELECT count(*) FROM user_accounts"))
                    ).scalar_one()
                    ids = (
                        await conn.execute(
                            sa.text("SELECT id FROM user_accounts ORDER BY id")
                        )
                    ).scalars().all()
                    idx_def = (
                        await conn.execute(
                            sa.text(
                                "SELECT indexdef FROM pg_indexes "
                                "WHERE schemaname = 'public' "
                                "AND indexname = 'ix_user_accounts_username'"
                            )
                        )
                    ).scalar_one()
                    return str(rev), int(cnt), list(ids), str(idx_def)
            finally:
                await eng.dispose()

        before_head = asyncio.run(_snapshot_head_user_accounts())

        chk_partial = _run_clean_python(
            iso_cwd, [str(ROOT / "scripts/check_schema.py"), "--json"], base_env
        )
        _assert_no_secret_leak(chk_partial, pg_url, pw, secret_key)
        _assert_exit_code(chk_partial, 1, "finish_c_partial_check_json")
        partial_json = _parse_json_stdout(chk_partial, "finish_c_partial_check_json")
        assert partial_json["ok"] is False
        assert any(
            "user_accounts" in d
            and "ix_user_accounts_username" in d
            and "部分索引" in d
            for d in partial_json["diffs"]
        )

        mig_blk = _run_clean_python(iso_cwd, [str(ROOT / "scripts/migrate.py")], base_env)
        _assert_no_secret_leak(mig_blk, pg_url, pw, secret_key)
        _assert_exit_nonzero(mig_blk, "finish_c_head_migrate_blocked")
        _assert_output_contains(
            mig_blk, ("ix_user_accounts_username",), "finish_c_head_migrate_blocked"
        )

        for app_env in ("pilot", "production"):
            bad_boot = _run_clean_python(
                iso_cwd,
                ["-c", _boot_script(f"finish-c-{app_env}-blk", "不应写入")],
                _app_env(app_env),
            )
            _assert_no_secret_leak(bad_boot, pg_url, pw, secret_key)
            _assert_exit_nonzero(bad_boot, f"finish_c_{app_env}_boot_blocked")
            _assert_output_contains(
                bad_boot,
                ("ix_user_accounts_username", "部分索引"),
                f"finish_c_{app_env}_boot_blocked",
            )

        assert asyncio.run(_snapshot_head_user_accounts()) == before_head

        # Verify WHERE predicate constants are NOT echoed in error output.
        asyncio.run(
            _exec_sql(
                pg_url,
                "DROP INDEX ix_user_accounts_username",
                "CREATE UNIQUE INDEX ix_user_accounts_username "
                f"ON user_accounts(username) WHERE active AND username <> '{pred_marker}'",
            )
        )
        chk_pred = _run_clean_python(
            iso_cwd, [str(ROOT / "scripts/check_schema.py"), "--json"], base_env
        )
        _assert_no_secret_leak(chk_pred, pg_url, pw, secret_key, pred_marker)
        _assert_exit_code(chk_pred, 1, "finish_c_pred_redaction_check")
        mig_pred = _run_clean_python(iso_cwd, [str(ROOT / "scripts/migrate.py")], base_env)
        _assert_no_secret_leak(mig_pred, pg_url, pw, secret_key, pred_marker)
        _assert_exit_nonzero(mig_pred, "finish_c_pred_redaction_migrate")

    # Instance B: Unversioned legacy PG DB with partial ix_user_accounts_username must refuse
    # check_schema, migrate.py, and --stamp-legacy-if-match while keeping data & schema intact.
    with _ephemeral_pg_container() as pg_legacy:
        leg_url = pg_legacy["url"]
        leg_pw = pg_legacy["password"]
        leg_env = {
            "DATABASE_URL": leg_url,
            "EMBEDDING_BACKEND": "hash",
            "EMBEDDING_DIMENSION": "384",
        }

        async def _create_legacy_partial() -> tuple[int, int, str, str]:
            import support_agent.models  # noqa: F401
            from support_agent.db import Base

            eng = create_async_engine(leg_url)
            try:
                async with eng.begin() as conn:
                    await conn.execute(sa.text("CREATE EXTENSION IF NOT EXISTS vector"))
                    await conn.run_sync(Base.metadata.create_all)
                    await conn.execute(
                        sa.text(
                            "INSERT INTO user_accounts "
                            "(id, username, password_hash, role, active, created_at) "
                            "VALUES ('u-leg-1', 'legacy_partial_user', 'h', 'user', false, NOW())"
                        )
                    )
                    await conn.execute(sa.text("DROP INDEX ix_user_accounts_username"))
                    await conn.execute(
                        sa.text(
                            "CREATE UNIQUE INDEX ix_user_accounts_username "
                            "ON user_accounts(username) WHERE active"
                        )
                    )
                    idx_def = (
                        await conn.execute(
                            sa.text(
                                "SELECT indexdef FROM pg_indexes "
                                "WHERE schemaname = 'public' "
                                "AND indexname = 'ix_user_accounts_username'"
                            )
                        )
                    ).scalar_one()
                    return 0, 1, "legacy_partial_user", str(idx_def)
            finally:
                await eng.dispose()

        before_legacy = asyncio.run(_create_legacy_partial())

        chk_leg = _run_clean_python(
            iso_cwd, [str(ROOT / "scripts/check_schema.py"), "--json"], leg_env
        )
        _assert_no_secret_leak(chk_leg, leg_url, leg_pw)
        _assert_exit_code(chk_leg, 1, "finish_c_legacy_check")
        leg_json = _parse_json_stdout(chk_leg, "finish_c_legacy_check")
        assert leg_json["ok"] is False
        assert leg_json["legacy_unversioned"] is True
        assert leg_json["current_revision"] is None
        assert any(
            "ix_user_accounts_username" in d and "部分索引" in d
            for d in leg_json["diffs"]
        )

        for extra_args in ([], ["--stamp-legacy-if-match"]):
            mig_leg = _run_clean_python(
                iso_cwd, [str(ROOT / "scripts/migrate.py"), *extra_args], leg_env
            )
            _assert_no_secret_leak(mig_leg, leg_url, leg_pw)
            _assert_exit_nonzero(mig_leg, "finish_c_legacy_migrate_or_stamp")
            _assert_output_contains(
                mig_leg,
                ("禁止直接 stamp", "ix_user_accounts_username"),
                "finish_c_legacy_migrate_or_stamp",
            )

        async def _snapshot_legacy_partial() -> tuple[int, int, str, str]:
            eng = create_async_engine(leg_url)
            try:
                async with eng.connect() as conn:
                    alembic_tbl = (
                        await conn.execute(
                            sa.text(
                                "SELECT count(*) FROM pg_tables "
                                "WHERE tablename = 'alembic_version'"
                            )
                        )
                    ).scalar_one()
                    cnt = (
                        await conn.execute(sa.text("SELECT count(*) FROM user_accounts"))
                    ).scalar_one()
                    uname = (
                        await conn.execute(sa.text("SELECT min(username) FROM user_accounts"))
                    ).scalar_one()
                    idx_def = (
                        await conn.execute(
                            sa.text(
                                "SELECT indexdef FROM pg_indexes "
                                "WHERE schemaname = 'public' "
                                "AND indexname = 'ix_user_accounts_username'"
                            )
                        )
                    ).scalar_one()
                    return int(alembic_tbl), int(cnt), str(uname), str(idx_def)
            finally:
                await eng.dispose()

        assert asyncio.run(_snapshot_legacy_partial()) == before_legacy


def test_b1_pg02_finish_b_real_callsites_redacted_on_failure(tmp_path):
    iso_cwd = tmp_path / "isolated_finish_b_callsites"
    iso_cwd.mkdir()

    cfg_path = tmp_path / "fault_cfg.json"
    plugin_path = tmp_path / "fault_plugin.py"
    plugin_path.write_text(
        "import contextlib\n"
        "import json\n"
        "import subprocess\n"
        "from pathlib import Path\n\n"
        f"CFG_PATH = Path({str(cfg_path)!r})\n\n"
        "def pytest_runtest_setup(item):\n"
        "    cfg = json.loads(CFG_PATH.read_text(encoding='utf-8'))\n"
        "    mod = item.module\n"
        "    calls = {'n': 0}\n\n"
        "    @contextlib.contextmanager\n"
        "    def _fake_pg():\n"
        "        pw = cfg['marker']\n"
        "        yield {\n"
        "            'container': 'mock-pg',\n"
        "            'user': 'mock_u',\n"
        "            'password': pw,\n"
        "            'db_name': 'mock_db',\n"
        "            'port': 5432,\n"
        "            'url': f'postgresql+asyncpg://mock_u:{pw}@127.0.0.1:5432/mock_db',\n"
        "        }\n\n"
        "    def _fake_run(cwd, args, extra_env):\n"
        "        calls['n'] += 1\n"
        "        idx = calls['n']\n"
        "        mode = cfg['mode']\n"
        "        m = cfg['marker']\n"
        "        raw = cfg['raw_payload']\n"
        "        if mode == 'pg01_pre_boot_0_stderr_leak':\n"
        "            return subprocess.CompletedProcess(\n"
        "                args=['probe'], returncode=0, stdout='', stderr=f'leak={m}'\n"
        "            )\n"
        "        if mode == 'pg02_finish_a_mig_1_stderr_leak':\n"
        "            return subprocess.CompletedProcess(\n"
        "                args=['probe'], returncode=1, stdout='', stderr=f'leak={m}'\n"
        "            )\n"
        "        if mode == 'pg02_finish_a_mig_1_stdout_leak':\n"
        "            return subprocess.CompletedProcess(\n"
        "                args=['probe'], returncode=1, stdout=f'leak={m}', stderr=''\n"
        "            )\n"
        "        if mode == 'pg02_finish_a_nonleak_exit_1':\n"
        "            return subprocess.CompletedProcess(\n"
        "                args=['probe'], returncode=1,\n"
        "                stdout=f'RAW_OUT_{raw}', stderr=f'RAW_ERR_{raw}'\n"
        "            )\n"
        "        if mode == 'pg02_finish_a_nonleak_bad_json':\n"
        "            if idx == 1:\n"
        "                return subprocess.CompletedProcess(\n"
        "                    args=['probe'], returncode=0,\n"
        "                    stdout='{\"action\":\"upgraded\"}', stderr=''\n"
        "                )\n"
        "            return subprocess.CompletedProcess(\n"
        "                args=['probe'], returncode=0,\n"
        "                stdout=f'NOT_JSON_{raw}', stderr=''\n"
        "            )\n"
        "        if mode == 'pg01_chk_before_strict_rc_2_nonleak':\n"
        "            if idx == 1:\n"
        "                return subprocess.CompletedProcess(\n"
        "                    args=['probe'], returncode=1, stdout='', stderr='expected_reject'\n"
        "                )\n"
        "            return subprocess.CompletedProcess(\n"
        "                args=['probe'], returncode=2,\n"
        "                stdout=f'STRICT_RAW_{raw}', stderr=''\n"
        "            )\n"
        "        raise AssertionError('unexpected mode')\n\n"
        "    mod._ephemeral_pg_container = _fake_pg\n"
        "    mod._run_clean_python = _fake_run\n",
        encoding="utf-8",
    )

    pg01_node = (
        f"{ROOT / 'tests/test_pg_b1_pg01.py'}"
        "::test_b1_pg01_empty_pg_migrate_and_pilot_boot_and_idempotency"
    )
    pg02_node = (
        f"{ROOT / 'tests/test_pg_b1_pg02.py'}"
        "::test_b1_pg02_finish_a_server_default_output_redacted"
    )

    scenarios = [
        ("pg01_pre_boot_0_stderr_leak", pg01_node, "SECRET_LEAK_DETECTED", True),
        ("pg02_finish_a_mig_1_stderr_leak", pg02_node, "SECRET_LEAK_DETECTED", True),
        ("pg02_finish_a_mig_1_stdout_leak", pg02_node, "SECRET_LEAK_DETECTED", True),
        ("pg02_finish_a_nonleak_exit_1", pg02_node, "SUBPROCESS_EXIT_NONZERO", False),
        ("pg02_finish_a_nonleak_bad_json", pg02_node, "SUBPROCESS_JSON_INVALID", False),
        ("pg01_chk_before_strict_rc_2_nonleak", pg01_node, "SUBPROCESS_EXIT_MISMATCH", False),
    ]

    plugin_pp = os.pathsep.join(
        [
            str(tmp_path),
            str(ROOT / "src"),
            str(ROOT / ".localdeps"),
            str(ROOT / ".localdeps" / "win32"),
            str(ROOT / ".localdeps" / "win32" / "lib"),
            str(ROOT / ".testdeps"),
        ]
    )

    for mode, node_id, expected_cat, check_marker in scenarios:
        marker = f"SYNTH_CALLSITE_{secrets.token_hex(6)}"
        raw_payload = f"RAW_PAYLOAD_{secrets.token_hex(6)}"
        cfg_path.write_text(
            json.dumps({"mode": mode, "marker": marker, "raw_payload": raw_payload}),
            encoding="utf-8",
        )
        res = _run_clean_python(
            iso_cwd,
            ["-m", "pytest", "-q", "--noconftest", "-p", "fault_plugin", node_id],
            {"PYTHONPATH": plugin_pp},
        )
        if res.returncode != 1:
            pytest.fail(f"CALLSITE_OUTER_EXIT_MISMATCH: {mode} rc={res.returncode}")

        out_text = res.stdout or ""
        err_text = res.stderr or ""
        if check_marker and (marker in out_text or marker in err_text):
            pytest.fail(f"CALLSITE_LEAKED_MARKER: {mode}")
        if raw_payload in out_text or raw_payload in err_text:
            pytest.fail(f"CALLSITE_LEAKED_RAW_PAYLOAD: {mode}")

        combined = out_text + "\n" + err_text
        if expected_cat not in combined:
            pytest.fail(f"CALLSITE_MISSING_CATEGORY: {mode} expected={expected_cat}")

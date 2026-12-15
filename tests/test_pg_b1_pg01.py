"""Ephemeral real PostgreSQL + pgvector integration tests for Tier 2 B1-PG01."""

from __future__ import annotations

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
) -> subprocess.CompletedProcess:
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


def _assert_no_secret_leak(proc: subprocess.CompletedProcess, *secrets_to_hide: str) -> None:
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    for secret in secrets_to_hide:
        assert secret not in combined, f"命令输出泄露敏感凭据/连接串片段: {secret!r}"


@contextmanager
def _ephemeral_pg_container():
    suffix = secrets.token_hex(6)
    name = f"smartpv-b1pg01-{suffix}"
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
        pytest.fail(f"无法启动隔离 PostgreSQL 测试容器: {run_res.stderr or run_res.stdout}")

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
        # Wait briefly until host-forwarded TCP accepts asyncpg connections reliably.
        import asyncio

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


def _boot_script() -> str:
    return (
        "import asyncio, json\n"
        "import sqlalchemy as sa\n"
        "from support_agent.main import app\n"
        "from support_agent.db import SessionFactory\n"
        "from support_agent.models import Conversation, Message\n"
        "async def run():\n"
        "    async with app.router.lifespan_context(app):\n"
        "        async with SessionFactory() as db:\n"
        "            db_name = (\n"
        "                await db.execute(sa.text('SELECT current_database()'))\n"
        "            ).scalar_one()\n"
        "            conv = Conversation(user_id='pg01-synthetic-user')\n"
        "            db.add(conv)\n"
        "            await db.flush()\n"
        "            msg = Message(session_id=conv.id, role='user', content='合成PG测试消息')\n"
        "            db.add(msg)\n"
        "            await db.commit()\n"
        "            print(json.dumps({"
        "'db': db_name, 'session_id': conv.id, 'message_id': msg.id"
        "}))\n"
        "asyncio.run(run())\n"
    )


def test_b1_pg01_empty_pg_migrate_and_pilot_boot_and_idempotency(tmp_path):
    iso_cwd = tmp_path / "isolated_cwd"
    iso_cwd.mkdir()
    secret_key = "pilot-secret-" + secrets.token_hex(24)

    with _ephemeral_pg_container() as pg:
        pg_url = pg["url"]
        pw = pg["password"]
        base_env = {
            "DATABASE_URL": pg_url,
            "EMBEDDING_BACKEND": "hash",
            "EMBEDDING_DIMENSION": "384",
        }
        pilot_env = {
            **base_env,
            "APP_ENV": "pilot",
            "AUTH_ENABLED": "true",
            "PRIVACY_ROUTING_ENABLED": "true",
            "CONFIRMATION_SECRET": secret_key,
            "BACKUP_DIR": str(tmp_path / "bak"),
            "LOG_DIR": str(tmp_path / "logs"),
            "KNOWLEDGE_BASE_DIR": str(tmp_path / "kb"),
            "AUTOMATIC_BACKUP_ENABLED": "false",
        }

        # 1. Unmigrated pilot startup MUST fail with zero business tables created.
        pre_boot = _run_clean_python(iso_cwd, ["-c", _boot_script()], pilot_env)
        assert pre_boot.returncode != 0
        _assert_no_secret_leak(pre_boot, pg_url, pw)

        chk_before = _run_clean_python(
            iso_cwd, [str(ROOT / "scripts/check_schema.py"), "--json"], base_env
        )
        assert chk_before.returncode == 1
        _assert_no_secret_leak(chk_before, pg_url, pw)
        assert json.loads(chk_before.stdout)["table_count"] == 0

        # 2. Run standalone migrate.py (using clean DATABASE_URL, no .env).
        mig1 = _run_clean_python(iso_cwd, [str(ROOT / "scripts/migrate.py")], base_env)
        assert mig1.returncode == 0, mig1.stdout + mig1.stderr
        _assert_no_secret_leak(mig1, pg_url, pw)
        mig1_json = json.loads(mig1.stdout)
        assert mig1_json["action"] == "upgraded"
        assert mig1_json["schema"]["ok"] is True

        # 3. Verify read-only check_schema.py passes on PG.
        chk_after = _run_clean_python(
            iso_cwd, [str(ROOT / "scripts/check_schema.py"), "--json"], base_env
        )
        assert chk_after.returncode == 0, chk_after.stdout + chk_after.stderr
        _assert_no_secret_leak(chk_after, pg_url, pw)
        chk_json = json.loads(chk_after.stdout)
        assert chk_json["ok"] is True
        assert chk_json["dialect"] == "postgresql"
        assert chk_json["table_count"] == 18
        assert chk_json["current_revision"] == "0001_initial_schema"
        assert chk_json["diffs"] == []

        # 4. Direct PG inspection: version, vector extension, VECTOR(384), CASCADE FKs, indexes.
        import asyncio

        async def _inspect_pg_catalog() -> dict:
            eng = create_async_engine(pg_url)
            try:
                async with eng.connect() as conn:
                    pg_ver = (await conn.execute(sa.text("SELECT version()"))).scalar_one()
                    vec_ver = (
                        await conn.execute(
                            sa.text("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
                        )
                    ).scalar_one()
                    emb_type = (
                        await conn.execute(
                            sa.text(
                                "SELECT format_type(a.atttypid, a.atttypmod) "
                                "FROM pg_attribute a "
                                "JOIN pg_class c ON a.attrelid = c.oid "
                                "JOIN pg_namespace n ON c.relnamespace = n.oid "
                                "WHERE n.nspname = 'public' "
                                "AND c.relname = 'document_chunks' "
                                "AND a.attname = 'embedding'"
                            )
                        )
                    ).scalar_one()
                    cascade_count = (
                        await conn.execute(
                            sa.text(
                                "SELECT count(*) FROM pg_constraint c "
                                "JOIN pg_class t ON c.conrelid = t.oid "
                                "WHERE t.relname = 'document_access_grants' "
                                "AND c.contype = 'f' AND c.confdeltype = 'c'"
                            )
                        )
                    ).scalar_one()
                    uq_reviewed = (
                        await conn.execute(
                            sa.text(
                                "SELECT count(*) FROM pg_constraint c "
                                "JOIN pg_class t ON c.conrelid = t.oid "
                                "WHERE t.relname = 'reviewed_cases' AND c.contype = 'u'"
                            )
                        )
                    ).scalar_one()
                    tz_type = (
                        await conn.execute(
                            sa.text(
                                "SELECT data_type FROM information_schema.columns "
                                "WHERE table_schema = 'public' "
                                "AND table_name = 'messages' AND column_name = 'created_at'"
                            )
                        )
                    ).scalar_one()
                    idx_names = set(
                        (
                            await conn.execute(
                                sa.text(
                                    "SELECT indexname FROM pg_indexes WHERE schemaname = 'public'"
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                    fk_count = (
                        await conn.execute(
                            sa.text(
                                "SELECT count(*) FROM pg_constraint c "
                                "JOIN pg_namespace n ON c.connamespace = n.oid "
                                "WHERE n.nspname = 'public' AND c.contype = 'f'"
                            )
                        )
                    ).scalar_one()
                    server_defaults = (
                        await conn.execute(
                            sa.text(
                                "SELECT table_name, column_name, column_default "
                                "FROM information_schema.columns "
                                "WHERE table_schema = 'public' AND column_default IS NOT NULL"
                            )
                        )
                    ).all()
                    return {
                        "pg_ver": pg_ver,
                        "vec_ver": vec_ver,
                        "emb_type": emb_type,
                        "cascade_count": cascade_count,
                        "uq_reviewed": uq_reviewed,
                        "tz_type": tz_type,
                        "idx_names": idx_names,
                        "fk_count": fk_count,
                        "server_defaults": [tuple(row) for row in server_defaults],
                    }
            finally:
                await eng.dispose()

        cat = asyncio.run(_inspect_pg_catalog())
        assert "PostgreSQL 16" in cat["pg_ver"]
        assert cat["vec_ver"]
        assert cat["emb_type"] == "vector(384)"
        assert cat["cascade_count"] == 2
        assert cat["uq_reviewed"] == 1
        assert cat["fk_count"] == 15
        assert cat["server_defaults"] == []
        expected_indexes = {
            "ix_conversations_user_id",
            "ix_user_accounts_username",
            "ix_source_documents_checksum",
            "ix_login_sessions_user_id",
            "ix_messages_session_id",
            "ix_document_access_grants_user_id",
            "ix_message_images_message_id",
            "ix_document_chunks_document_id",
            "ix_tickets_session_id",
            "ix_feedback_message_id",
            "ix_audit_logs_action",
            "ix_consumed_confirmation_tokens_ticket_id",
            "ix_service_cases_user_id",
            "ix_reviewed_cases_status",
            "ix_oam_package_artifacts_message_id",
            "ix_oam_package_artifacts_session_id",
            "ix_oam_package_artifacts_user_id",
            "ix_oam_session_contexts_user_id",
        }
        assert expected_indexes <= cat["idx_names"]
        assert "timestamp with time zone" in cat["tz_type"].lower()

        # 5. Pilot boot & synthetic session write/read in isolated child process.
        ok_boot = _run_clean_python(iso_cwd, ["-c", _boot_script()], pilot_env)
        assert ok_boot.returncode == 0, ok_boot.stdout + ok_boot.stderr
        _assert_no_secret_leak(ok_boot, pg_url, pw)
        created = json.loads(ok_boot.stdout.strip().splitlines()[-1])
        assert created["db"] == pg["db_name"]

        async def _verify_rows() -> tuple[int, int, str]:
            eng = create_async_engine(pg_url)
            try:
                async with eng.connect() as conn:
                    c_cnt = (
                        await conn.execute(sa.text("SELECT count(*) FROM conversations"))
                    ).scalar_one()
                    m_cnt = (
                        await conn.execute(sa.text("SELECT count(*) FROM messages"))
                    ).scalar_one()
                    m_txt = (
                        await conn.execute(
                            sa.text("SELECT content FROM messages WHERE id = :id"),
                            {"id": created["message_id"]},
                        )
                    ).scalar_one()
                    return c_cnt, m_cnt, m_txt
            finally:
                await eng.dispose()

        c_cnt, m_cnt, m_txt = asyncio.run(_verify_rows())
        assert (c_cnt, m_cnt, m_txt) == (1, 1, "合成PG测试消息")

        # 6. Idempotent repeat migration MUST keep version and synthetic rows unchanged.
        mig2 = _run_clean_python(iso_cwd, [str(ROOT / "scripts/migrate.py")], base_env)
        assert mig2.returncode == 0, mig2.stdout + mig2.stderr
        _assert_no_secret_leak(mig2, pg_url, pw)
        assert json.loads(mig2.stdout)["action"] == "already_at_head"
        assert asyncio.run(_verify_rows()) == (1, 1, "合成PG测试消息")


def test_b1_pg01_wrong_revision_blocks_pilot_and_production_without_mutation(tmp_path):
    iso_cwd = tmp_path / "isolated_wrong_rev"
    iso_cwd.mkdir()
    secret_key = "prod-secret-" + secrets.token_hex(24)

    with _ephemeral_pg_container() as pg:
        pg_url = pg["url"]
        pw = pg["password"]
        base_env = {
            "DATABASE_URL": pg_url,
            "EMBEDDING_BACKEND": "hash",
            "EMBEDDING_DIMENSION": "384",
        }
        mig_ok = _run_clean_python(
            iso_cwd, [str(ROOT / "scripts/migrate.py")], base_env
        )
        assert mig_ok.returncode == 0

        import asyncio

        async def _tamper_rev() -> None:
            eng = create_async_engine(pg_url)
            try:
                async with eng.begin() as conn:
                    await conn.execute(
                        sa.text("UPDATE alembic_version SET version_num = '9999_invalid_rev'")
                    )
            finally:
                await eng.dispose()

        async def _read_rev_and_count() -> tuple[str, int]:
            eng = create_async_engine(pg_url)
            try:
                async with eng.connect() as conn:
                    rev = (
                        await conn.execute(sa.text("SELECT version_num FROM alembic_version"))
                    ).scalar_one()
                    cnt = (
                        await conn.execute(sa.text("SELECT count(*) FROM conversations"))
                    ).scalar_one()
                    return rev, cnt
            finally:
                await eng.dispose()

        asyncio.run(_tamper_rev())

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
            boot = _run_clean_python(iso_cwd, ["-c", _boot_script()], run_env)
            assert boot.returncode != 0
            _assert_no_secret_leak(boot, pg_url, pw)

        assert asyncio.run(_read_rev_and_count()) == ("9999_invalid_rev", 0)


def test_b1_pg01_least_privilege_runtime_role_boundary(tmp_path):
    iso_cwd = tmp_path / "isolated_least_priv"
    iso_cwd.mkdir()
    secret_key = "pilot-secret-" + secrets.token_hex(24)

    with _ephemeral_pg_container() as pg:
        mig_url = pg["url"]
        mig_env = {
            "DATABASE_URL": mig_url,
            "EMBEDDING_BACKEND": "hash",
            "EMBEDDING_DIMENSION": "384",
        }
        mig = _run_clean_python(iso_cwd, [str(ROOT / "scripts/migrate.py")], mig_env)
        assert mig.returncode == 0, mig.stdout + mig.stderr

        runtime_user = f"rt_{secrets.token_hex(4)}"
        runtime_pw = f"Rt_{secrets.token_hex(8)}"

        import asyncio

        async def _create_runtime_role() -> None:
            eng = create_async_engine(mig_url)
            try:
                async with eng.begin() as conn:
                    await conn.execute(
                        sa.text(
                            f"CREATE ROLE {runtime_user} WITH LOGIN PASSWORD '{runtime_pw}' "
                            "NOSUPERUSER NOCREATEDB NOCREATEROLE"
                        )
                    )
                    await conn.execute(sa.text("REVOKE ALL ON SCHEMA public FROM PUBLIC"))
                    await conn.execute(
                        sa.text(f"GRANT USAGE ON SCHEMA public TO {runtime_user}")
                    )
                    await conn.execute(
                        sa.text(
                            f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public "
                            f"TO {runtime_user}"
                        )
                    )
                    await conn.execute(
                        sa.text(
                            f"REVOKE INSERT, UPDATE, DELETE ON TABLE alembic_version "
                            f"FROM {runtime_user}"
                        )
                    )
            finally:
                await eng.dispose()

        asyncio.run(_create_runtime_role())

        rt_url = (
            f"postgresql+asyncpg://{runtime_user}:{runtime_pw}@127.0.0.1:{pg['port']}/{pg['db_name']}"
        )
        rt_env = {
            "DATABASE_URL": rt_url,
            "EMBEDDING_BACKEND": "hash",
            "EMBEDDING_DIMENSION": "384",
            "APP_ENV": "pilot",
            "AUTH_ENABLED": "true",
            "PRIVACY_ROUTING_ENABLED": "true",
            "CONFIRMATION_SECRET": secret_key,
            "BACKUP_DIR": str(tmp_path / "bak"),
            "LOG_DIR": str(tmp_path / "logs"),
            "KNOWLEDGE_BASE_DIR": str(tmp_path / "kb"),
            "AUTOMATIC_BACKUP_ENABLED": "false",
        }
        rt_boot = _run_clean_python(iso_cwd, ["-c", _boot_script()], rt_env)
        assert rt_boot.returncode == 0, rt_boot.stdout + rt_boot.stderr
        _assert_no_secret_leak(rt_boot, rt_url, runtime_pw)

        async def _verify_runtime_cannot_ddl() -> None:
            eng = create_async_engine(rt_url)
            try:
                async with eng.begin() as conn:
                    with pytest.raises(sa.exc.DBAPIError):
                        await conn.execute(sa.text("CREATE TABLE forbidden_tbl (id INT)"))
            finally:
                await eng.dispose()

        asyncio.run(_verify_runtime_cannot_ddl())

"""PG04-B2.3 behavior 1: unified PostgreSQL runtime entrypoints and no implicit DDL."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy import pool
from sqlalchemy.ext.asyncio import create_async_engine

from support_agent.config import Settings
from support_agent.db import (
    DatabaseStartupError,
    validate_runtime_database_url,
    verify_runtime_database_ready,
)
from support_agent.models import Conversation, Message

ROOT = Path(__file__).resolve().parents[1]


def _base_child_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        k: os.environ[k]
        for k in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATH", "PATHEXT", "TEMP", "TMP")
        if k in os.environ
    }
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


def _run_child(
    code: str, cwd: Path, extra_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-u", "-c", code],
        cwd=str(cwd),
        env=_base_child_env(extra_env),
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        text=True,
        timeout=60,
        check=False,
    )


def test_offline_cli_works_without_database_url(tmp_path: Path) -> None:
    """version, --help, and doctor must remain usable offline when DATABASE_URL is absent."""
    env = _base_child_env({"EMBEDDING_BACKEND": "hash"})
    for args, expected in (
        (["version"], "SmartPV Support Agent"),
        (["--help"], "usage"),
    ):
        proc = subprocess.run(
            [sys.executable, "-m", "support_agent", *args],
            cwd=str(tmp_path),
            env=env,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert expected.lower() in proc.stdout.lower()

    # Importing db.py must not crash even with an invalid DATABASE_URL.
    imp = _run_child(
        "from support_agent import db\nassert db.Base is not None\nprint('IMPORT_OK')\n",
        tmp_path,
        {"DATABASE_URL": "not-a-valid-url://SYN_SECRET_USER:SYN_SECRET_PASS@bad/db"},
    )
    assert imp.returncode == 0, imp.stdout + imp.stderr
    assert "IMPORT_OK" in imp.stdout
    assert "SYN_SECRET_PASS" not in imp.stdout + imp.stderr


def test_validate_runtime_database_url_rejects_bad_configs_and_redacts() -> None:
    """Missing URL, SQLite misconfig, unknown backend, bad driver, and auto_create are rejected."""
    secret = "SYN_SECRET_TOKEN_XYZ"
    with pytest.raises(DatabaseStartupError) as missing:
        validate_runtime_database_url(Settings(_env_file=None))
    assert missing.value.code == "DATABASE_URL_MISSING"

    with pytest.raises(DatabaseStartupError) as sqlite_err:
        validate_runtime_database_url(
            Settings(_env_file=None, database_url="sqlite+aiosqlite:///./foo.db")
        )
    assert sqlite_err.value.code == "SQLITE_NOT_ALLOWED"

    with pytest.raises(DatabaseStartupError) as bad_url:
        validate_runtime_database_url(
            Settings(_env_file=None, database_url=f"bad url://u:{secret}@host/db")
        )
    assert bad_url.value.code == "DATABASE_URL_INVALID"
    assert secret not in str(bad_url.value)

    with pytest.raises(DatabaseStartupError) as bad_drv:
        validate_runtime_database_url(
            Settings(_env_file=None, database_url=f"postgresql+psycopg://u:{secret}@127.0.0.1:5432/db")
        )
    assert bad_drv.value.code == "DATABASE_DRIVER_UNSUPPORTED"
    assert secret not in str(bad_drv.value)

    with pytest.raises(DatabaseStartupError) as auto_err:
        validate_runtime_database_url(
            Settings(
                _env_file=None,
                database_url=f"postgresql+asyncpg://u:{secret}@127.0.0.1:5432/db",
                auto_create_schema=True,
            )
        )
    assert auto_err.value.code == "AUTO_CREATE_SCHEMA_FORBIDDEN"
    assert secret not in str(auto_err.value)


def test_serve_cli_rejects_missing_and_sqlite_without_leaking(tmp_path: Path) -> None:
    """smartpv-agent serve must refuse missing DATABASE_URL and unauthorized SQLite."""
    for extra in (
        {"EMBEDDING_BACKEND": "hash"},
        {"DATABASE_URL": "sqlite+aiosqlite:///./unauthorized.db", "EMBEDDING_BACKEND": "hash"},
    ):
        proc = subprocess.run(
            [sys.executable, "-m", "support_agent", "serve", "--port", "18999"],
            cwd=str(tmp_path),
            env=_base_child_env(extra),
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode != 0
        assert "error:" in proc.stdout.lower()


def _create_empty_vector_db(pg_test_cluster) -> str:
    import secrets

    db_name = f"b23_empty_{secrets.token_hex(4)}"
    res = pg_test_cluster._exec_psql("postgres", f'CREATE DATABASE "{db_name}" TEMPLATE template0;')
    assert res.returncode == 0, res.stderr
    ext = pg_test_cluster._exec_psql(db_name, "CREATE EXTENSION IF NOT EXISTS vector;")
    assert ext.returncode == 0, ext.stderr
    pg_test_cluster.managed_databases.add(db_name)
    return db_name


@pytest.mark.parametrize(
    ("app_env", "auto_create"),
    [("docker", ""), ("development", ""), ("docker", "true"), ("development", "true")],
)
def test_pg_unmigrated_empty_db_refused_in_lifespan_zero_tables(
    pg_test_cluster,
    tmp_path: Path,
    app_env: str,
    auto_create: str,
) -> None:
    """Empty PG16 DB with only vector extension must refuse ASGI startup and keep 0 tables."""
    empty_db = _create_empty_vector_db(pg_test_cluster)
    try:
        url = pg_test_cluster.db_url(empty_db)
        env = {
            "APP_ENV": app_env,
            "DATABASE_URL": url,
            "EMBEDDING_BACKEND": "hash",
            "EMBEDDING_DIMENSION": "384",
            "BACKUP_DIR": str(tmp_path / "backups"),
            "LOG_DIR": str(tmp_path / "logs"),
            "KNOWLEDGE_BASE_DIR": str(tmp_path / "kb"),
        }
        if auto_create:
            env["AUTO_CREATE_SCHEMA"] = auto_create
        proc = _run_child(
            "import asyncio\n"
            "from support_agent.main import app\n"
            "async def _run():\n"
            "    async with app.router.lifespan_context(app):\n"
            "        print('LIFESPAN_READY')\n"
            "asyncio.run(_run())\n",
            tmp_path,
            env,
        )
        assert proc.returncode != 0
        assert "LIFESPAN_READY" not in proc.stdout
        assert pg_test_cluster.password not in proc.stdout + proc.stderr

        async def _count_tables() -> list[str]:
            eng = create_async_engine(url, poolclass=pool.NullPool)
            try:
                async with eng.connect() as conn:
                    return list(
                        (
                            await conn.execute(
                                sa.text(
                                    "SELECT tablename FROM pg_tables "
                                    "WHERE schemaname='public' ORDER BY tablename"
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
            finally:
                await eng.dispose()

        tables = asyncio.run(_count_tables())
        assert tables == [], f"Implicit DDL detected: {tables}"
    finally:
        pg_test_cluster.drop_test_database(empty_db)


def test_pg_drift_wrong_dim_and_unreachable_rejected(
    pg_test_cluster,
    pg_test_db_url,
    tmp_path: Path,
) -> None:
    """Extra table drift, dimension mismatch (512 on 384 DB), and unreachable PG fail safely."""
    url = pg_test_db_url.render_url()

    # 1. Dimension mismatch: DB migrated as vector(384), runtime configured as 512.
    dim_proc = _run_child(
        "import asyncio\n"
        "from support_agent.main import app\n"
        "async def _run():\n"
        "    async with app.router.lifespan_context(app):\n"
        "        print('LIFESPAN_READY')\n"
        "asyncio.run(_run())\n",
        tmp_path,
        {
            "APP_ENV": "docker",
            "DATABASE_URL": url,
            "EMBEDDING_BACKEND": "onnx",
            "EMBEDDING_DIMENSION": "512",
            "LOG_DIR": str(tmp_path / "logs"),
            "BACKUP_DIR": str(tmp_path / "backups"),
        },
    )
    assert dim_proc.returncode != 0
    assert "LIFESPAN_READY" not in dim_proc.stdout
    combined_dim = dim_proc.stdout + dim_proc.stderr
    assert (
        "VECTOR_DIMENSION_MISMATCH" in combined_dim
        or (
            "SCHEMA_INCOMPATIBLE" in combined_dim
            and "VECTOR(512)" in combined_dim
            and "VECTOR(384)" in combined_dim
        )
    )
    assert pg_test_cluster.password not in combined_dim

    # 2. Extra table drift.
    async def _add_drift_table() -> None:
        eng = create_async_engine(url, poolclass=pool.NullPool)
        try:
            async with eng.begin() as conn:
                await conn.execute(sa.text("CREATE TABLE unexpected_drift_tbl (id INT)"))
        finally:
            await eng.dispose()

    asyncio.run(_add_drift_table())
    drift_proc = _run_child(
        "import asyncio\n"
        "from support_agent.main import app\n"
        "async def _run():\n"
        "    async with app.router.lifespan_context(app):\n"
        "        print('LIFESPAN_READY')\n"
        "asyncio.run(_run())\n",
        tmp_path,
        {
            "APP_ENV": "docker",
            "DATABASE_URL": url,
            "EMBEDDING_BACKEND": "hash",
            "EMBEDDING_DIMENSION": "384",
            "LOG_DIR": str(tmp_path / "logs"),
            "BACKUP_DIR": str(tmp_path / "backups"),
        },
    )
    assert drift_proc.returncode != 0
    assert "unexpected_drift_tbl" in drift_proc.stdout + drift_proc.stderr
    assert "LIFESPAN_READY" not in drift_proc.stdout

    # 3. Unreachable PostgreSQL address must fail with redacted category.
    secret_pw = "UNREACHABLE_SYN_PW_999"
    unreach_settings = Settings(
        _env_file=None,
        database_url=f"postgresql+asyncpg://u:{secret_pw}@127.0.0.1:1/d",
        embedding_backend="hash",
        embedding_dimension=384,
    )
    with pytest.raises(DatabaseStartupError) as unreach_exc:
        asyncio.run(verify_runtime_database_ready(unreach_settings))
    assert unreach_exc.value.code == "DATABASE_CONNECT_FAILED"
    assert secret_pw not in str(unreach_exc.value)


def test_write_scripts_refuse_unmigrated_pg_and_keep_zero_tables(
    pg_test_cluster,
    tmp_path: Path,
) -> None:
    """create_admin, ingest_document, and ingest_smartpv must never implicitly create tables."""
    empty_db = _create_empty_vector_db(pg_test_cluster)
    try:
        url = pg_test_cluster.db_url(empty_db)
        env = _base_child_env(
            {
                "DATABASE_URL": url,
                "EMBEDDING_BACKEND": "hash",
                "EMBEDDING_DIMENSION": "384",
                "SUPPORT_AGENT_DATA_DIR": str(tmp_path),
            }
        )
        sample_md = tmp_path / "sample.md"
        sample_md.write_text("# 标题\n\n## 第一节\n\n合成内容。\n", encoding="utf-8")
        kb_dir = tmp_path / "kb_src"
        kb_dir.mkdir()

        commands = [
            [sys.executable, str(ROOT / "scripts" / "create_admin.py"), "--generate"],
            [
                sys.executable,
                str(ROOT / "scripts" / "ingest_document.py"),
                "--file",
                str(sample_md),
            ],
            [
                sys.executable,
                str(ROOT / "scripts" / "ingest_smartpv.py"),
                "--source",
                str(kb_dir),
                "--reset",
            ],
        ]
        for cmd in commands:
            proc = subprocess.run(
                cmd,
                cwd=str(tmp_path),
                env=env,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                text=True,
                timeout=30,
                check=False,
            )
            assert proc.returncode != 0, f"Script unexpectedly succeeded: {cmd}"
            assert pg_test_cluster.password not in proc.stdout + proc.stderr

        async def _tables() -> list[str]:
            eng = create_async_engine(url, poolclass=pool.NullPool)
            try:
                async with eng.connect() as conn:
                    return list(
                        (
                            await conn.execute(
                                sa.text(
                                    "SELECT tablename FROM pg_tables "
                                    "WHERE schemaname='public' ORDER BY tablename"
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
            finally:
                await eng.dispose()

        assert asyncio.run(_tables()) == []
    finally:
        pg_test_cluster.drop_test_database(empty_db)


async def test_get_session_orders_same_timestamp_messages_by_id_even_on_reverse_insert(
    client,
    db_session,
) -> None:
    """Same created_at messages inserted in reverse id order sort by (created_at, id)."""
    conv = Conversation(user_id="demo-user")
    db_session.add(conv)
    await db_session.flush()

    same_ts = datetime(2026, 12, 22, 1, 2, 3, 456789, tzinfo=UTC)
    ids_reverse = ["msg-0003", "msg-0001", "msg-0002"]
    for mid in ids_reverse:
        db_session.add(
            Message(
                id=mid,
                session_id=conv.id,
                role="user",
                content=f"内容-{mid}",
                citations=[],
                created_at=same_ts,
            )
        )
    await db_session.commit()

    resp = await client.get(f"/sessions/{conv.id}")
    assert resp.status_code == 200
    returned_ids = [item["id"] for item in resp.json()["messages"]]
    assert returned_ids == ["msg-0001", "msg-0002", "msg-0003"]

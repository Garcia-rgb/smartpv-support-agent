"""Alembic 异步迁移环境，兼容 SQLite (aiosqlite) 与 PostgreSQL (asyncpg)。"""

from __future__ import annotations

import asyncio
import os
import sys
from logging.config import fileConfig
from pathlib import Path

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

ROOT = Path(__file__).resolve().parents[1]
for extra in (ROOT / "src", ROOT / ".localdeps"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from support_agent.config import get_settings  # noqa: E402
from support_agent.db import Base  # noqa: E402
from support_agent.desktop_runtime import prefer_python_sqlalchemy  # noqa: E402

prefer_python_sqlalchemy()
from support_agent import models  # noqa: E402, F401

config = context.config
if config.config_file_name is not None and not config.attributes.get("skip_logging_config"):
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _resolve_database_url() -> str:
    x_args = context.get_x_argument(as_dictionary=True)
    if x_args.get("url"):
        return str(x_args["url"])
    configured = (config.get_main_option("sqlalchemy.url") or "").strip()
    if configured:
        return configured
    if os.environ.get("DATABASE_URL"):
        return os.environ["DATABASE_URL"]
    return get_settings().database_url


def run_migrations_offline() -> None:
    """以离线模式生成 SQL 文本而不连接实际数据库。"""
    url = _resolve_database_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=url.startswith("sqlite"),
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    is_sqlite = connection.dialect.name == "sqlite"
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        render_as_batch=is_sqlite,
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def _run_async_migrations(url: str) -> None:
    connectable = create_async_engine(url, poolclass=pool.NullPool)
    try:
        async with connectable.connect() as connection:
            async with connection.begin():
                await connection.run_sync(do_run_migrations)
    finally:
        await connectable.dispose()


def run_migrations_online() -> None:
    """支持外部传入同步 Connection（在 run_sync 内）或独立异步连接执行迁移。"""
    provided = config.attributes.get("connection")
    if provided is not None:
        do_run_migrations(provided)
        return
    url = _resolve_database_url()
    asyncio.run(_run_async_migrations(url))


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()

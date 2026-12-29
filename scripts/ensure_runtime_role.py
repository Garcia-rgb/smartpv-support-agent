"""Idempotently provision the non-DDL runtime PostgreSQL role on an existing volume."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy import pool
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

ROOT = Path(__file__).resolve().parents[1]
for extra in (ROOT / "src", ROOT / ".localdeps"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _quote_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


async def ensure_runtime_role(
    admin_database_url: str,
    *,
    runtime_user: str,
    runtime_password: str,
) -> dict[str, object]:
    """Create or update a DML-only runtime role without touching user data or schema."""
    parsed = make_url(admin_database_url)
    if (parsed.get_backend_name() or "").lower() != "postgresql":
        raise ValueError("仅支持 PostgreSQL 管理连接初始化运行角色")
    if not runtime_user.strip() or not runtime_password:
        raise ValueError("运行角色用户名和密码不能为空")

    target_db = (parsed.database or "").strip()
    migration_user = (parsed.username or "").strip()
    if not target_db or not migration_user:
        raise ValueError("管理连接缺少目标数据库或迁移角色名")

    role_ident = _quote_ident(runtime_user)
    role_pw = _quote_literal(runtime_password)
    db_ident = _quote_ident(target_db)
    mig_ident = _quote_ident(migration_user)

    engine = create_async_engine(admin_database_url, poolclass=pool.NullPool)
    created = False
    try:
        async with engine.begin() as conn:
            exists = bool(
                (
                    await conn.execute(
                        sa.text("SELECT 1 FROM pg_roles WHERE rolname = :name"),
                        {"name": runtime_user},
                    )
                ).scalar_one_or_none()
            )
            if not exists:
                await conn.execute(
                    sa.text(
                        f"CREATE ROLE {role_ident} LOGIN PASSWORD {role_pw} "
                        "NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT"
                    )
                )
                created = True
            else:
                await conn.execute(
                    sa.text(
                        f"ALTER ROLE {role_ident} LOGIN PASSWORD {role_pw} "
                        "NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT"
                    )
                )
            await conn.execute(sa.text("REVOKE CREATE ON SCHEMA public FROM PUBLIC"))
            await conn.execute(sa.text(f"GRANT CONNECT ON DATABASE {db_ident} TO {role_ident}"))
            await conn.execute(sa.text(f"GRANT USAGE ON SCHEMA public TO {role_ident}"))
            await conn.execute(sa.text(f"REVOKE CREATE ON SCHEMA public FROM {role_ident}"))
            await conn.execute(
                sa.text(
                    f"GRANT SELECT, INSERT, UPDATE, DELETE "
                    f"ON ALL TABLES IN SCHEMA public TO {role_ident}"
                )
            )
            await conn.execute(
                sa.text(
                    f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {role_ident}"
                )
            )
            await conn.execute(
                sa.text(
                    f"ALTER DEFAULT PRIVILEGES FOR ROLE {mig_ident} IN SCHEMA public "
                    f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {role_ident}"
                )
            )
            await conn.execute(
                sa.text(
                    f"ALTER DEFAULT PRIVILEGES FOR ROLE {mig_ident} IN SCHEMA public "
                    f"GRANT USAGE, SELECT ON SEQUENCES TO {role_ident}"
                )
            )
    finally:
        await engine.dispose()
    return {"ok": True, "runtime_user": runtime_user, "created": created, "database": target_db}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="为存量 PostgreSQL 卷幂等补建非 DDL 运行角色")
    parser.add_argument("--database-url", default=os.environ.get("DATABASE_URL"))
    parser.add_argument(
        "--runtime-user",
        default=os.environ.get("POSTGRES_RUNTIME_USER", "agent_runtime"),
    )
    parser.add_argument(
        "--runtime-password-env",
        default="POSTGRES_RUNTIME_PASSWORD",
        help="读取运行角色口令的环境变量名（禁止把口令放进命令行参数）",
    )
    args = parser.parse_args(argv)
    if not args.database_url:
        raise SystemExit("缺少 --database-url 或 DATABASE_URL")
    runtime_password = os.environ.get(args.runtime_password_env) or ""
    if not runtime_password:
        raise SystemExit(f"缺少环境变量 {args.runtime_password_env}")
    result = asyncio.run(
        ensure_runtime_role(
            args.database_url,
            runtime_user=args.runtime_user,
            runtime_password=runtime_password,
        )
    )
    print(f"OK runtime_user={result['runtime_user']} created={result['created']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

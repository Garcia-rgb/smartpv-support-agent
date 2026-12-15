"""Standalone Alembic database migration entrypoint (decoupled from app startup)."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (ROOT / "src", ROOT / ".localdeps"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from support_agent.desktop_runtime import prefer_python_sqlalchemy  # noqa: E402

prefer_python_sqlalchemy()

from support_agent.migrations_support import (  # noqa: E402
    downgrade_database,
    render_offline_sql,
    sqlite_path_from_url,
    upgrade_database,
)

DEFAULT_REAL_DB = (ROOT / "support_agent.db").resolve()


def _configure_stdio_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _resolve_url(explicit_url: str | None) -> str:
    url = (explicit_url or os.environ.get("DATABASE_URL") or "").strip()
    if not url:
        raise ValueError("必须通过 --database-url 或 DATABASE_URL 显式指定目标数据库")
    db_path = sqlite_path_from_url(url)
    if db_path is not None and db_path == DEFAULT_REAL_DB:
        raise ValueError(f"安全限制：禁止直接迁移默认本地数据库 {DEFAULT_REAL_DB}")
    return url


def main(argv: list[str] | None = None) -> int:
    _configure_stdio_utf8()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database-url", help="目标数据库连接 URL（如 sqlite+aiosqlite:///...）")
    parser.add_argument("--target", default="head", help="目标迁移版本（默认 head）")
    parser.add_argument(
        "--stamp-legacy-if-match",
        action="store_true",
        help="仅当未纳入 Alembic 的旧库结构与 0001_initial_schema 完全一致时执行受控 stamp 纳管",
    )
    parser.add_argument("--backup-dir", type=Path, help="SQLite 迁移前备份目录")
    parser.add_argument("--sql", action="store_true", help="离线导出迁移 SQL，不连接实际数据库")
    parser.add_argument("--downgrade", help="回滚到指定版本（如 base）")
    args = parser.parse_args(argv)

    url = _resolve_url(args.database_url)
    if args.sql:
        print(render_offline_sql(url, target=args.target))
        return 0
    if args.downgrade:
        result = asyncio.run(
            downgrade_database(url, target=args.downgrade, backup_dir=args.backup_dir)
        )
    else:
        result = asyncio.run(
            upgrade_database(
                url,
                target=args.target,
                stamp_legacy_if_match=args.stamp_legacy_if_match,
                backup_dir=args.backup_dir,
            )
        )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

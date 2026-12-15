"""Read-only database schema consistency and Alembic version check."""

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

from support_agent.config import get_settings  # noqa: E402
from support_agent.migrations_support import inspect_schema  # noqa: E402


def _configure_stdio_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def main(argv: list[str] | None = None) -> int:
    _configure_stdio_utf8()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database-url", help="目标数据库连接 URL")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出结构核对明细")
    args = parser.parse_args(argv)

    url = (args.database_url or os.environ.get("DATABASE_URL") or "").strip()
    if not url:
        url = get_settings().database_url
    result = asyncio.run(inspect_schema(url))
    if args.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    else:
        status = "OK" if result.ok else "MISMATCH"
        print(
            f"[{status}] dialect={result.dialect} tables={result.table_count} "
            f"rev={result.current_revision} head={result.head_revision}"
        )
        for item in result.missing_tables:
            print(f"MISSING TABLE: {item}")
        for item in result.extra_tables:
            print(f"EXTRA TABLE: {item}")
        for item in result.diffs:
            print(f"DIFF: {item}")
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

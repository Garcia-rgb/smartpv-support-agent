"""Single-command isolated PostgreSQL backup and restore verification drill."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_SEARCH_PATHS = [
    ROOT / "src",
    ROOT / ".localdeps",
    ROOT / ".localdeps" / "win32",
    ROOT / ".localdeps" / "win32" / "lib",
    ROOT / ".testdeps",
]


def _bootstrap_runtime_paths() -> None:
    for extra in reversed(_SEARCH_PATHS):
        extra_str = str(extra)
        while extra_str in sys.path:
            sys.path.remove(extra_str)
        sys.path.insert(0, extra_str)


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
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出脱敏演练报告")
    parser.add_argument(
        "--normal-only",
        action="store_true",
        help="仅运行正常备份恢复与业务回读，不执行故障注入演练",
    )
    parser.add_argument("--output", type=Path, help="将脱敏 JSON 报告写入指定本地路径")
    args = parser.parse_args(argv)

    _bootstrap_runtime_paths()
    from support_agent.desktop_runtime import prefer_python_sqlalchemy

    prefer_python_sqlalchemy()
    from support_agent.pg_restore_drill import run_full_drill

    report = run_full_drill(include_fault_drills=not args.normal_only)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(report, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        status = "PASS" if report.get("ok") else "FAIL"
        archive = report.get("archive") or {}
        ver = report.get("verification") or {}
        cleanup = report.get("cleanup") or {}
        print(
            f"[{status}] pg={archive.get('pg_version', '-')} "
            f"size={archive.get('size_bytes', 0)} "
            f"sha256={(archive.get('sha256') or '-')[:12]} "
            f"tables={ver.get('table_count', 0)} "
            f"app_readback={ver.get('app_layer_readback_ok', False)} "
            f"container_removed={cleanup.get('container_removed', False)} "
            f"elapsed_ms={report.get('total_elapsed_ms', 0)}"
        )
        if not report.get("ok"):
            print(
                f"ERROR: category={report.get('error_category')} "
                f"detail={report.get('error_message')}"
            )
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())

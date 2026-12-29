"""Isolated desktop SQLite-to-PostgreSQL switch CLI entrypoint (refuses repo root)."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for extra in (ROOT / "src", ROOT / ".localdeps"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from support_agent.desktop_postgres import DesktopPostgresError  # noqa: E402
from support_agent.desktop_switch import execute_desktop_sqlite_to_pg_switch  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="执行隔离桌面 SQLite 到 PG16 的完整校验切换")
    parser.add_argument("--isolated-root", required=True, type=Path, help="隔离桌面数据根目录")
    parser.add_argument("--source-sqlite", required=True, type=Path, help="源 SQLite 路径")
    parser.add_argument("--kb-dir", required=True, type=Path, help="独立知识库目录")
    parser.add_argument(
        "--verify-spec",
        type=Path,
        default=None,
        help="切换验收规格 JSON 路径（仅含环境变量名，禁止明文口令）",
    )
    parser.add_argument("--embedding-backend", default="onnx")
    parser.add_argument("--embedding-dimension", type=int, default=512)
    parser.add_argument("--embedding-signature", default="onnx:512")
    args = parser.parse_args(argv)

    raw_isolated_root = args.isolated_root.expanduser()
    if raw_isolated_root.resolve() == ROOT.resolve():
        raise SystemExit("SAFETY_BLOCKED: 拒绝在默认仓库根目录执行隔离切换脚本。")

    verify_spec = None
    if args.verify_spec is not None:
        spec_path = args.verify_spec.expanduser().resolve()
        if not spec_path.is_file():
            print(
                f"error: SWITCH_PRECHECK_INVALID | 验证规格文件不存在：{spec_path}",
                file=sys.stderr,
            )
            return 2
        try:
            verify_spec = json.loads(spec_path.read_text(encoding="utf-8"))
        except ValueError:
            print("error: SWITCH_PRECHECK_INVALID | 验证规格 JSON 格式无效。", file=sys.stderr)
            return 2

    try:
        result = asyncio.run(
            execute_desktop_sqlite_to_pg_switch(
                raw_isolated_root,
                source_sqlite_path=args.source_sqlite.expanduser(),
                kb_dir=args.kb_dir.expanduser(),
                verify_spec=verify_spec,
                embedding_backend=args.embedding_backend,
                embedding_dimension=args.embedding_dimension,
                expected_signature=args.embedding_signature,
            )
        )
    except DesktopPostgresError as exc:
        print(f"error: {exc.code} | {exc.user_message}", file=sys.stderr)
        return 1

    print(
        json.dumps(
            {
                "ok": result["ok"],
                "instance_id": result["endpoint"].instance_id,
                "volume_name": result["endpoint"].volume_name,
                "backup_batch_id": result["backup_batch"]["batch_id"],
                "kb_runtime_relpath": result["pointer"]["kb_evidence"]["kb_runtime_relpath"],
                "record_digest": result["pointer"]["record_digest"],
                "snapshot_cleanup_status": result["snapshot_cleanup_status"],
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

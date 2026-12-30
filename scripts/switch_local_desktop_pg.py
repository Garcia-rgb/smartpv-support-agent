"""Controlled local desktop SQLite-to-PostgreSQL switch CLI (PG04-B2.5).

Actions:
- preflight (default): strictly read-only inspection, zero side effects.
- apply: explicit switch requiring operation ID confirmation, plan digest, and stopped writes.
- recover: idempotent recovery from persistent journal records only.
- rollback-check: strictly read-only rollback safety evaluation.
- rollback: controlled rollback preserving PG container/volume/history and archiving PG first.

Security invariants:
- No test doubles, no generic force/skip switches, no plaintext password CLI arguments.
- Interactive hidden getpass prompt keeps credentials strictly in memory.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_RAW_FILE = Path(__file__)
RAW_ROOT = (_RAW_FILE if _RAW_FILE.is_absolute() else (Path.cwd() / _RAW_FILE)).parents[1]
# Match start_desktop.py even when .localdeps contains an older application package.
sys.path[:0] = [str(ROOT / "src"), str(ROOT / ".localdeps")]

from support_agent.desktop_local_switch import (  # noqa: E402
    apply_local_desktop_switch,
    check_local_desktop_rollback,
    execute_local_desktop_rollback,
    preflight_local_desktop_switch,
    recover_local_desktop_switch,
)
from support_agent.desktop_postgres import DesktopPostgresError  # noqa: E402
from support_agent.desktop_runtime import (  # noqa: E402
    load_effective_desktop_settings,
    redact_desktop_text,
    resolve_raw_desktop_data_root,
    validate_and_resolve_local_data_root,
)


def _is_interactive_console() -> bool:
    """Detect a real interactive console (Windows reports NUL as isatty() == True)."""
    if sys.stdin is None or not sys.stdin.isatty():
        return False
    if sys.platform == "win32":
        import ctypes
        import msvcrt

        try:
            handle = msvcrt.get_osfhandle(sys.stdin.fileno())
            mode = ctypes.c_uint32()
            return bool(ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(mode)))
        except (OSError, ValueError):
            return False
    return True


def _prompt_memory_credentials(usernames: list[str]) -> list[tuple[str, str]]:
    if not usernames:
        return []
    if not _is_interactive_console():
        raise DesktopPostgresError(
            "LOCAL_CREDENTIALS_REQUIRED",
            "需要本机交互终端隐藏输入账号口令（禁止通过命令行参数或环境变量传入）。",
        )
    creds: list[tuple[str, str]] = []
    for username in usernames:
        name = username.strip()
        if not name:
            continue
        pw = getpass.getpass(f"请输入账号 {name} 的口令（隐藏回显，仅留内存）: ")
        if not pw:
            raise DesktopPostgresError(
                "LOCAL_CREDENTIALS_REQUIRED",
                f"账号 {name} 的口令不能为空。",
            )
        creds.append((name, pw))
    return creds


def _emit(payload: dict) -> None:
    print(redact_desktop_text(json.dumps(payload, ensure_ascii=False, indent=2)))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="SmartPV 原桌面本机受控 PostgreSQL 切换、恢复与回退入口（默认只读预检）"
    )
    parser.add_argument(
        "action",
        nargs="?",
        default="preflight",
        choices=("preflight", "apply", "recover", "rollback-check", "rollback"),
        help="执行动作，默认 preflight（严格只读）",
    )
    parser.add_argument(
        "--recovery-root",
        type=Path,
        default=None,
        help="仓库与数据目录之外的持久恢复点根目录",
    )
    parser.add_argument("--operation-id", default=None, help="本次写操作唯一编号")
    parser.add_argument("--confirm-operation-id", default=None, help="二次确认操作编号")
    parser.add_argument("--confirm-plan-digest", default=None, help="确认预检输出的 plan_digest")
    parser.add_argument(
        "--confirm-switch-operation-id",
        default=None,
        help="回退时确认原切换 operation_id",
    )
    parser.add_argument(
        "--confirm-no-pending-tasks",
        action="store_true",
        help="明确确认无未完成后台任务",
    )
    parser.add_argument(
        "--confirm-no-unsent-drafts",
        action="store_true",
        help="明确确认无未发送草稿",
    )
    parser.add_argument(
        "--verify-user",
        action="append",
        default=[],
        help="需交互式隐藏输入口令并执行回读验证的现有账号名（可多次指定）",
    )
    parser.add_argument(
        "--query",
        action="append",
        default=[],
        help="用于源/目标检索一致性核对的代表性中文查询（可多次指定）",
    )
    args = parser.parse_args(argv)

    data_root = resolve_raw_desktop_data_root(RAW_ROOT)
    try:
        if args.action == "preflight":
            result = preflight_local_desktop_switch(
                data_root,
                recovery_root=args.recovery_root,
            )
            _emit(result)
            return 0 if result["ok"] else 1

        if args.action == "rollback-check":
            result = check_local_desktop_rollback(data_root)
            _emit(result)
            return 1 if result.get("reason_code") == "LOCAL_LAYOUT_UNSUPPORTED" else 0

        if args.action == "recover":
            result = recover_local_desktop_switch(
                data_root,
                operation_id=args.operation_id or "",
                confirm_operation_id=args.confirm_operation_id or "",
            )
            _emit(result)
            return 0

        if args.action == "apply":
            if args.recovery_root is None:
                raise DesktopPostgresError(
                    "LOCAL_RECOVERY_ROOT_REQUIRED",
                    "apply 动作必须通过 --recovery-root 指定仓库外的持久恢复点目录。",
                )
            if not args.confirm_plan_digest:
                raise DesktopPostgresError(
                    "LOCAL_PLAN_DIGEST_REQUIRED",
                    "apply 动作必须提供 --confirm-plan-digest 绑定本次 preflight 结果。",
                )
            if not args.operation_id or args.operation_id != args.confirm_operation_id:
                raise DesktopPostgresError(
                    "LOCAL_CONFIRMATION_REQUIRED",
                    "写操作必须提供且两次确认一致的操作编号（--operation-id/--confirm-operation-id）。",
                )
            resolved_root = validate_and_resolve_local_data_root(data_root)
            eff_settings = load_effective_desktop_settings(resolved_root)
            verify_users = [u.strip() for u in (args.verify_user or []) if u.strip()]
            if bool(eff_settings.auth_enabled) and not verify_users:
                raise DesktopPostgresError(
                    "LOCAL_VERIFY_ACCOUNTS_REQUIRED",
                    "开启身份认证时必须通过 --verify-user 指定启用管理员与普通账号。",
                )
            creds = _prompt_memory_credentials(verify_users)
            result = asyncio.run(
                apply_local_desktop_switch(
                    data_root,
                    recovery_root=args.recovery_root,
                    operation_id=args.operation_id or "",
                    confirm_operation_id=args.confirm_operation_id or "",
                    expected_plan_digest=args.confirm_plan_digest,
                    confirm_no_pending_tasks=bool(args.confirm_no_pending_tasks),
                    confirm_no_unsent_drafts=bool(args.confirm_no_unsent_drafts),
                    login_credentials=creds,
                    queries=list(args.query or []) or None,
                )
            )
            _emit(
                {
                    "ok": result["ok"],
                    "status": result.get("status", "switched"),
                    "operation_id": (
                        result.get("operation_id")
                        or (result.get("pointer") or {}).get("operation_id")
                    ),
                    "instance_id": (
                        result["endpoint"].instance_id if "endpoint" in result else None
                    ),
                    "backup_batch_id": (
                        result["backup_batch"]["batch_id"] if "backup_batch" in result else None
                    ),
                    "recovery_point_dir": (
                        (result.get("recovery_point") or {}).get("recovery_point_dir")
                    ),
                    "snapshot_cleanup_status": result.get("snapshot_cleanup_status"),
                }
            )
            return 0

        if args.action == "rollback":
            if args.recovery_root is None:
                raise DesktopPostgresError(
                    "LOCAL_RECOVERY_ROOT_REQUIRED",
                    "rollback 动作必须通过 --recovery-root 指定仓库外的归档根目录。",
                )
            if not args.confirm_switch_operation_id:
                raise DesktopPostgresError(
                    "LOCAL_CONFIRMATION_REQUIRED",
                    "rollback 动作必须提供 --confirm-switch-operation-id。",
                )
            result = execute_local_desktop_rollback(
                data_root,
                recovery_root=args.recovery_root,
                operation_id=args.operation_id or "",
                confirm_operation_id=args.confirm_operation_id or "",
                confirm_switch_operation_id=args.confirm_switch_operation_id,
            )
            _emit(
                {
                    "ok": result["ok"],
                    "status": result["status"],
                    "rollback_operation_id": result["rollback_operation_id"],
                    "pg_volume_preserved": result.get("pg_volume_preserved", True),
                    "archived_pg_recovery_point": result.get("archived_pg_recovery_point"),
                }
            )
            return 0

        raise DesktopPostgresError("LOCAL_ACTION_UNKNOWN", f"不支持的动作：{args.action}")
    except DesktopPostgresError as exc:
        print(
            redact_desktop_text(f"error: {exc.code} | {exc.user_message}"),
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

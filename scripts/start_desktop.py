"""Run the local assistant in a persistent Windows WebView2 desktop window."""

from __future__ import annotations

import html
import json
import os
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.request import ProxyHandler, build_opener

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / ".localdeps")]

from support_agent.desktop_runtime import resolve_desktop_data_root  # noqa: E402

DATA_ROOT = resolve_desktop_data_root(ROOT)

LOADING_HTML = """<!doctype html><meta charset="utf-8"><title>正在启动</title>
<body style="background:#eef3f8;color:#18334a;font:18px Microsoft YaHei;padding:15vh 12vw">
<h1>SmartPV 光伏助手</h1><p>正在加载本机服务，请稍候…</p>
<p>首次启动需要准备运行环境，无需重复双击。窗口加载完成后会自动进入登录页面。</p>
<p id="elapsed">已等待 0 秒</p><script>const began=Date.now();setInterval(()=>
document.getElementById('elapsed').textContent='已等待 '+
Math.floor((Date.now()-began)/1000)+' 秒',1000);</script></body>"""


def request_activation(data_root=DATA_ROOT):
    folder = data_root / ".desktop"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "activate.request").write_text(secrets.token_hex(16), encoding="ascii")


def activate_window(window):
    window.restore()
    window.show()


def ready_version(url: str, instance: str | None = None) -> str | None:
    try:
        opener = build_opener(ProxyHandler({}))
        with opener.open(url + "/ready", timeout=1) as response:
            payload = json.load(response)
        return payload.get("version") if payload.get("status") == "ready" and (
            instance is None or payload.get("instance") == instance
        ) else None
    except (OSError, ValueError):
        return None


def main(pg_manager=None) -> int:
    began = time.monotonic()
    DATA_ROOT.mkdir(parents=True, exist_ok=True)
    os.chdir(DATA_ROOT)
    if sys.platform == "win32":
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("SmartPVSupport.Desktop")
    import webview

    from support_agent import __version__
    profile = DATA_ROOT / ".desktop" / "profile"
    profile.mkdir(parents=True, exist_ok=True)
    webview.settings["ALLOW_DOWNLOADS"] = True
    window = webview.create_window(
        f"SmartPV 光伏助手 · v{__version__}", html=LOADING_HTML,
        width=1320, height=900, min_size=(900, 650), background_color="#ffffff",
    )
    def loaded(*_args):
        try:
            state = window.evaluate_js(
                "document.getElementById('opsScreen') && "
                "({title:document.title,adminPosition:getComputedStyle("
                "document.getElementById('opsScreen')).position,"
                "usersPosition:getComputedStyle(document.getElementById('usersScreen')).position})"
            )
            if not state or not url:
                return
            (profile.parent / "window-ready.json").write_text(
                json.dumps({"version": __version__, "url": url, "page": state,
                            "pid": os.getpid()},
                           ensure_ascii=False), encoding="utf-8",
            )
            stage("ready")
        except Exception:
            # Readiness telemetry must never prevent the desktop window opening.
            pass

    window.events.loaded += loaded
    stopping = threading.Event()
    server_lock = threading.Lock()
    server = None
    url = None
    port = None
    pg_endpoint = None
    runtime_pointer = None
    managed_kb_dir: Path | None = None
    rolled_back_sqlite: Path | None = None
    rolled_back_kb_dir: Path | None = None
    startup_mode = "never_switched"
    pointer_error = None
    launch_token = secrets.token_hex(16)
    env_requests_pg = (pg_manager is not None) or (
        os.environ.get("SUPPORT_AGENT_DESKTOP_PG") == "1"
    )
    try:
        from support_agent.desktop_switch import evaluate_desktop_startup_state

        startup_mode, runtime_pointer = evaluate_desktop_startup_state(
            DATA_ROOT,
            env_requests_pg=env_requests_pg,
        )
        if startup_mode == "postgres" and runtime_pointer is not None:
            from support_agent.desktop_switch import resolve_managed_kb_dir

            managed_kb_dir = resolve_managed_kb_dir(DATA_ROOT, runtime_pointer)
        elif startup_mode == "rolled_back_legacy" and runtime_pointer is not None:
            from support_agent.desktop_switch import resolve_rolled_back_legacy_paths

            rolled_back_sqlite, rolled_back_kb_dir = resolve_rolled_back_legacy_paths(
                DATA_ROOT, runtime_pointer
            )
    except Exception as exc:
        from support_agent.desktop_postgres import DesktopPostgresError

        if isinstance(exc, DesktopPostgresError):
            pointer_error = exc
        else:
            pointer_error = DesktopPostgresError(
                "DESKTOP_POINTER_CORRUPTED",
                "桌面运行指针检查失败，已拒绝启动且不会回落到旧 SQLite。",
            )
    use_managed_pg = (startup_mode == "postgres") or (
        env_requests_pg and startup_mode != "rolled_back_legacy"
    )
    (DATA_ROOT / ".logs").mkdir(parents=True, exist_ok=True)
    service_log = (DATA_ROOT / ".logs/desktop-service.log").open("a", encoding="utf-8")

    # Ignore requests left by previous runs. Never wait on a window that has
    # not been shown yet: pywebview's API wrappers otherwise block for 20s.
    try:
        initial_activation = (profile.parent / "activate.request").read_text("ascii")
    except FileNotFoundError:
        initial_activation = None

    def stage(value, *, error_code: str | None = None, message: str | None = None):
        if not service_log.closed:
            print(f"Desktop startup: {value} ({time.monotonic() - began:.1f}s)", flush=True)
        payload = {
            "version": __version__,
            "pid": os.getpid(),
            "stage": value,
            "elapsed_seconds": round(time.monotonic() - began, 2),
        }
        if error_code:
            payload["error_code"] = error_code
        if message:
            payload["message"] = message
        (profile.parent / "startup.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )

    def launch_service(endpoint=None):
        interpreter = Path(sys.executable)
        if interpreter.name.lower() == "pythonw.exe":
            interpreter = interpreter.with_name("python.exe")
        env = os.environ.copy()
        env["SUPPORT_AGENT_DATA_DIR"] = str(DATA_ROOT)
        env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + str(ROOT / ".localdeps")
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONNOUSERSITE"] = "1"
        env.pop("PYTHONHOME", None)
        if endpoint is not None:
            env.pop("SUPPORT_AGENT_ALLOW_LEGACY_SQLITE", None)
            env["SUPPORT_AGENT_DESKTOP_PG"] = "1"
            env["DATABASE_URL"] = endpoint.render_url()
            env["AUTO_CREATE_SCHEMA"] = "false"
            env["EMBEDDING_BACKEND"] = endpoint.embedding_backend
            env["EMBEDDING_DIMENSION"] = str(endpoint.embedding_dimension)
            if managed_kb_dir is not None:
                env["KNOWLEDGE_BASE_DIR"] = str(managed_kb_dir)
                env["SUPPORT_AGENT_MANAGED_KB_DIR"] = str(managed_kb_dir)
        elif startup_mode == "rolled_back_legacy" and pointer_error is None:
            if rolled_back_sqlite is None or rolled_back_kb_dir is None:
                raise RuntimeError(
                    "DESKTOP_ROLLBACK_PATH_INVALID: 缺少已绑定的回退 SQLite 或知识库。"
                )
            env.pop("SUPPORT_AGENT_DESKTOP_PG", None)
            env.pop("SUPPORT_AGENT_MANAGED_KB_DIR", None)
            env["SUPPORT_AGENT_ALLOW_LEGACY_SQLITE"] = "1"
            env["DATABASE_URL"] = f"sqlite+aiosqlite:///{rolled_back_sqlite.as_posix()}"
            env["KNOWLEDGE_BASE_DIR"] = str(rolled_back_kb_dir)
        else:
            if startup_mode != "never_switched" or pointer_error is not None:
                raise RuntimeError(
                    "DESKTOP_LEGACY_FALLBACK_BLOCKED: 非未切换状态严禁启用旧 SQLite 兼容回落。"
                )
            env["SUPPORT_AGENT_ALLOW_LEGACY_SQLITE"] = "1"
        return subprocess.Popen([
            str(interpreter), "-u", str(ROOT / "scripts/desktop_server.py"),
            "--port", str(port), "--token", launch_token, "--parent", str(os.getpid()),
        ], cwd=DATA_ROOT, env=env, stdout=service_log, stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)

    def launch_service_if_running(endpoint=None):
        nonlocal server
        with server_lock:
            if stopping.is_set() or service_log.closed:
                return None
            proc = launch_service(endpoint)
            server = proc
            return proc

    def stop_active_service() -> None:
        with server_lock:
            proc = server
        if proc is None:
            return
        (profile.parent / "service-stop.request").write_text(launch_token, encoding="ascii")
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.terminate()
            proc.wait(timeout=5)

    def _active_pg_manager():
        if pg_manager is not None:
            return pg_manager
        from support_agent.desktop_postgres import DesktopPostgresManager

        return DesktopPostgresManager(DATA_ROOT)

    def _resolve_pg_endpoint():
        mgr = _active_pg_manager()
        raw_dim = os.environ.get("EMBEDDING_DIMENSION")
        dim = int(raw_dim) if (raw_dim and raw_dim.isdigit()) else None
        backend_req = os.environ.get("EMBEDDING_BACKEND")
        if runtime_pointer is not None:
            target = runtime_pointer["target_identity"]
            backend_req = str(target["embedding_backend"])
            dim = int(target["embedding_dimension"])
        endpoint = mgr.ensure_ready(
            embedding_backend=backend_req,
            embedding_dimension=dim,
            cancel_event=stopping,
        )
        from support_agent.desktop_switch import evaluate_desktop_startup_state

        evaluate_desktop_startup_state(
            DATA_ROOT,
            resolved_endpoint=endpoint,
            env_requests_pg=True,
        )
        return endpoint

    def initialize():
        nonlocal server, url, port, pg_endpoint
        try:
            # pythonw can inherit a hidden startup flag from a batch launcher.
            # Restore/show explicitly so the first launch is visible as well.
            stage("loading_service")
            from start_client import HOST, pick_port, reachable

            if pointer_error is not None:
                raise pointer_error
            if stopping.is_set():
                return
            if use_managed_pg:
                stage("preparing_database")
                pg_endpoint = _resolve_pg_endpoint()
                if stopping.is_set():
                    return
            port = pick_port()
            if reachable(HOST, port):
                raise RuntimeError("本机服务端口均被占用，请关闭旧启动窗口后重试。")
            target = f"http://{HOST}:{port}"
            if pointer_error is not None:
                raise pointer_error
            if stopping.is_set():
                return
            current_server = launch_service_if_running(pg_endpoint)
            if current_server is None or stopping.is_set():
                return
            stage("waiting_service")
            deadline = time.monotonic() + 180
            while not stopping.is_set():
                if current_server.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError("本机服务启动失败，请查看 .logs/desktop-service.log。")
                try:
                    state = json.loads((profile.parent / "service-ready.json").read_text("utf-8"))
                    owned = state["token"] == launch_token and state["pid"] == current_server.pid
                    if owned and ready_version(target, state["instance"]) == __version__:
                        break
                except (OSError, ValueError, KeyError):
                    pass
                stopping.wait(.25)
            if not stopping.is_set():
                url = target
                stage("loading_page")
                window.load_url(target + "/?v=" + __version__)
        except Exception as exc:
            import traceback

            from support_agent.desktop_postgres import DesktopPostgresError

            if isinstance(exc, DesktopPostgresError):
                if not service_log.closed:
                    print(f"Desktop database error [{exc.code}]: {exc.user_message}", flush=True)
                stage("failed", error_code=exc.code, message=exc.user_message)
                if not stopping.is_set():
                    window.load_html(
                        '<meta charset="utf-8"><h2>数据库未就绪</h2>'
                        f'<p>{html.escape(exc.user_message)}</p>'
                        f'<p>错误分类：<code>{html.escape(exc.code)}</code></p>'
                        "<p>请确认 Docker Desktop 运行正常后关闭窗口并重新打开重试。</p>"
                    )
                return

            if not service_log.closed:
                from support_agent.desktop_runtime import redact_desktop_text

                print(redact_desktop_text(traceback.format_exc()), flush=True)
            stage("failed")
            with server_lock:
                has_server = server is not None
            if has_server:
                (profile.parent / "service-stop.request").write_text(launch_token, encoding="ascii")
            if not stopping.is_set():
                window.load_html('<meta charset="utf-8"><h2>启动失败</h2><p>请查看日志：</p><pre>'
                                 + html.escape(str(DATA_ROOT / ".logs/desktop-service.log"))
                                 + "</pre><p>请关闭窗口后重新打开。</p>")

    def shown(*_args):
        activate_window(window)

    window.events.shown += shown

    def _show_restart_exhausted(error_code: str, message: str) -> None:
        nonlocal url
        url = None
        stage("failed", error_code=error_code, message=message)
        if not stopping.is_set():
            window.load_html(
                '<meta charset="utf-8"><h2>本机服务启动失败</h2>'
                f"<p>{html.escape(message)}</p>"
                f"<p>错误分类：<code>{html.escape(error_code)}</code></p>"
                "<p>请关闭窗口后重新打开重试。</p>"
            )

    def watch_service():
        nonlocal pg_endpoint
        restarts = 0
        activation = initial_activation
        while not stopping.wait(.4):
            try:
                requested = (profile.parent / "activate.request").read_text("ascii")
                if requested != activation and window.events.shown.is_set():
                    activate_window(window)
                    activation = requested
                    (profile.parent / "activation.json").write_text(json.dumps({
                        "pid": os.getpid(), "request": requested,
                    }), encoding="utf-8")
            except FileNotFoundError:
                pass
            except Exception as exc:
                if not service_log.closed:
                    print("Desktop activation failed:", exc, flush=True)
            with server_lock:
                active_server = server
            if url and active_server and active_server.poll() is not None:
                if restarts >= 3:
                    _show_restart_exhausted(
                        "DESKTOP_SERVICE_RESTART_EXHAUSTED",
                        "本机服务连续重启失败，请关闭窗口后重新打开。",
                    )
                    return
                restarts += 1
                if not service_log.closed:
                    print("Local service exited; restarting", restarts, flush=True)
                if use_managed_pg:
                    try:
                        refreshed = _resolve_pg_endpoint()
                    except Exception as exc:
                        from support_agent.desktop_postgres import DesktopPostgresError

                        if stopping.is_set() or (
                            isinstance(exc, DesktopPostgresError)
                            and exc.code == "DESKTOP_PG_CANCELLED"
                        ):
                            return
                        if not service_log.closed:
                            print(
                                "Failed to refresh desktop database endpoint:",
                                type(exc).__name__,
                                flush=True,
                            )
                        continue
                    if stopping.is_set():
                        return
                    pg_endpoint = refreshed
                if stopping.is_set():
                    return
                if launch_service_if_running(pg_endpoint) is None:
                    return

    watcher_thread = threading.Thread(target=watch_service, daemon=True)
    watcher_thread.start()
    try:
        # Authentication and authorization remain in the local API. No Python
        # bridge is exposed to page JavaScript.
        webview.start(initialize, gui="edgechromium", private_mode=False, storage_path=str(profile),
                      icon=str(ROOT / "static/app-icon.ico"))
    finally:
        stopping.set()
        watcher_thread.join(timeout=5)
        stop_active_service()
        service_log.close()
    return 0


if __name__ == "__main__":
    import traceback

    try:
        # Batch launchers may leave non-null but closed console handles behind.
        # Always own the log stream instead of inheriting those handles.
        log_dir = DATA_ROOT / ".logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        stream = (log_dir / "desktop.log").open("a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = stream
        from contextlib import ExitStack

        from support_agent.services.file_lock import file_lock

        with ExitStack() as stack:
            try:
                stack.enter_context(file_lock(DATA_ROOT / ".desktop" / "instance.lock"))
            except OSError as exc:
                if getattr(exc, "errno", None) in {13, 11}:
                    request_activation()
                    raise SystemExit(0) from exc
                raise
            raise SystemExit(main())
    except Exception:
        log = DATA_ROOT / ".logs" / "desktop.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as stream:
            stream.write(traceback.format_exc())
        if sys.platform == "win32":
            import ctypes

            ctypes.windll.user32.MessageBoxW(
                0, f"客户端启动失败。请查看日志：{log}", "SmartPV 光伏助手", 0x10,
            )
        raise

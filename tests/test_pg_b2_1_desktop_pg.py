"""B1-PG04-B2.1: 桌面 PostgreSQL 自动启动、ONNX 512 维迁移与跨重启持久化验收测试。"""

from __future__ import annotations

import json
import runpy
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy import pool
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

ROOT = Path(__file__).resolve().parents[1]
START_DESKTOP_SCRIPT = ROOT / "scripts/start_desktop.py"


class _FakeWebviewEvent:
    def __init__(self) -> None:
        self.callbacks: list = []
        self._set = True

    def __iadd__(self, callback):
        self.callbacks.append(callback)
        return self

    def is_set(self) -> bool:
        return self._set


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _run_headless_start_desktop(
    data_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    extra_env: dict[str, str] | None = None,
    after_ready_callback=None,
) -> dict:
    """以无界面 webview 替身调用真实 scripts/start_desktop.py main() 与真实 desktop_server.py。"""
    if extra_env:
        for k, v in extra_env.items():
            monkeypatch.setenv(k, v)
    monkeypatch.setenv("SUPPORT_AGENT_DATA_DIR", str(data_root))

    module = runpy.run_path(str(START_DESKTOP_SCRIPT))
    scope = module["main"].__globals__
    window = SimpleNamespace(
        events=SimpleNamespace(loaded=_FakeWebviewEvent(), shown=_FakeWebviewEvent()),
        load_url=Mock(),
        load_html=Mock(),
        restore=Mock(),
        show=Mock(),
    )
    create = Mock(return_value=window)
    observed: dict = {"window": window, "after_ready": None}

    def fake_start(initialize, **_kwargs):
        for cb in window.events.shown.callbacks:
            cb()
        initialize()
        if after_ready_callback is not None and window.load_url.called:
            loaded_url = window.load_url.call_args.args[0]
            base_url = loaded_url.split("/?")[0]
            observed["after_ready"] = after_ready_callback(base_url)

    monkeypatch.setitem(scope, "DATA_ROOT", data_root)
    monkeypatch.setitem(
        sys.modules,
        "webview",
        SimpleNamespace(settings={}, create_window=create, start=fake_start),
    )
    monkeypatch.setitem(
        sys.modules,
        "start_client",
        SimpleNamespace(
            HOST="127.0.0.1",
            pick_port=_free_loopback_port,
            reachable=lambda *_a: False,
        ),
    )
    monkeypatch.chdir(data_root)
    rc = module["main"]()
    observed["returncode"] = rc
    return observed


@pytest.mark.asyncio
async def test_b2_1_red_first_stopped_instance_auto_restarts_via_start_desktop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """首个红灯：已登记临时桌面 PG 实例停机后，经真实 start_desktop 自动拉起并读回原会话。"""
    from support_agent.desktop_postgres import (
        DesktopPostgresManager,
        destroy_managed_instance,
    )
    from support_agent.models import Conversation, Message, SourceDocument, UserAccount, new_id
    from support_agent.services.auth import hash_password
    from support_agent.services.runtime_identity import runtime_identity

    data_root = tmp_path / "desktop_data"
    data_root.mkdir(parents=True)
    manager = DesktopPostgresManager(data_root)
    try:
        endpoint = manager.initialize_instance(
            embedding_backend="onnx",
            embedding_dimension=512,
        )
        old_port = endpoint.port
        assert old_port > 0

        # 写入测试账号、中文会话、消息与 512 维合成向量
        expected_vec = [round(((idx % 17) + 1) / 32.0, 5) for idx in range(512)]
        eng = create_async_engine(endpoint.render_url(), poolclass=pool.NullPool)
        factory = async_sessionmaker(eng, expire_on_commit=False)
        try:
            async with factory() as session:
                user = UserAccount(
                    username="desktop-b21-user",
                    role="user",
                    password_hash=hash_password("SyntheticDesktopPw123!"),
                )
                session.add(user)
                await session.flush()
                conv = Conversation(user_id=user.id)
                session.add(conv)
                await session.flush()
                session_id = conv.id
                session.add(
                    Message(
                        session_id=session_id,
                        role="user",
                        content="桌面重启前合成中文提问：检查组串逆变器通信告警",
                    )
                )
                doc = SourceDocument(
                    filename="desktop_onnx_512.txt",
                    content_type="text/plain",
                    checksum="b" * 64,
                )
                session.add(doc)
                await session.flush()
                await session.execute(
                    sa.text(
                        "INSERT INTO document_chunks "
                        "(id, document_id, position, content, metadata, embedding) "
                        "VALUES (:id, :doc_id, :pos, :content, CAST(:meta AS json), "
                        "CAST(:emb AS vector))"
                    ),
                    {
                        "id": new_id(),
                        "doc_id": doc.id,
                        "pos": 0,
                        "content": "512 维语义向量测试片段",
                        "meta": json.dumps({"corpus_id": "desktop-test"}),
                        "emb": json.dumps(expected_vec),
                    },
                )
                await session.commit()
        finally:
            await eng.dispose()

        # 停掉专属容器使旧端口失效
        stop_proc = subprocess.run(
            ["docker", "stop", endpoint.container_id],
            capture_output=True,
            text=True,
            check=False,
        )
        assert stop_proc.returncode == 0, stop_proc.stderr

        # 通过真实 start_desktop.py + 真实 desktop_server.py 子进程启动
        def _probe_http(base_url: str) -> dict:
            with httpx.Client(base_url=base_url, timeout=10.0) as client:
                ready_resp = client.get("/ready")
                assert ready_resp.status_code == 200
                login_resp = client.post(
                    "/auth/login",
                    json={"username": "desktop-b21-user", "password": "SyntheticDesktopPw123!"},
                )
                assert login_resp.status_code == 200
                sess_resp = client.get(f"/sessions/{session_id}")
                assert sess_resp.status_code == 200
                return {
                    "ready": ready_resp.json(),
                    "session": sess_resp.json(),
                }

        run_info = _run_headless_start_desktop(
            data_root,
            monkeypatch,
            extra_env={
                "SUPPORT_AGENT_DESKTOP_PG": "1",
                "EMBEDDING_BACKEND": "onnx",
                "EMBEDDING_DIMENSION": "512",
            },
            after_ready_callback=_probe_http,
        )
        assert run_info["returncode"] == 0
        assert run_info["after_ready"] is not None
        ready_payload = run_info["after_ready"]["ready"]
        assert ready_payload["status"] == "ready"
        assert run_info["after_ready"]["session"]["id"] == session_id
        assert (
            "桌面重启前合成中文提问"
            in run_info["after_ready"]["session"]["messages"][0]["content"]
        )

        # 验证无 SQLite 文件产生，且清单/就绪/日志中无明文口令与连接串
        assert list(data_root.rglob("*.db")) == []
        for check_path in (
            list((data_root / ".desktop").glob("*.json"))
            + list((data_root / ".logs").glob("*.log"))
        ):
            if check_path.name == "postgres-credentials.json":
                continue
            text_val = check_path.read_text(encoding="utf-8", errors="replace")
            leaked = endpoint._password in text_val or "postgresql+asyncpg://" in text_val
            assert not leaked, f"凭据泄露在文件 {check_path.name}"

        # 验证 /ready 身份与新端口重新生成一致且无明文凭据写进就绪/启动文件
        new_endpoint = manager.ensure_ready(embedding_backend="onnx", embedding_dimension=512)
        expected_identity = runtime_identity(
            SimpleNamespace(database_url=new_endpoint.render_url())
        )
        assert ready_payload["instance"] == expected_identity

        # 用新连接回读 512 维向量的全部分量
        eng2 = create_async_engine(new_endpoint.render_url(), poolclass=pool.NullPool)
        try:
            async with eng2.connect() as conn:
                row = (
                    await conn.execute(
                        sa.text("SELECT embedding::text FROM document_chunks LIMIT 1")
                    )
                ).scalar_one()
                parsed_vec = json.loads(row)
                assert len(parsed_vec) == 512
                for idx, (got, exp) in enumerate(zip(parsed_vec, expected_vec, strict=True)):
                    assert got == pytest.approx(exp, abs=1e-5), f"component {idx} mismatch"
        finally:
            await eng2.dispose()
    finally:
        cleanup_report = destroy_managed_instance(data_root)
        assert cleanup_report["ok"] is True


def test_b2_1_matrix2_engine_auto_starts_without_shell_path_and_double_click_activates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """矩阵行 2：引擎未启动时自动拉起本地 Docker Desktop，不依赖交互 PATH，连续双击只激活原窗口。"""
    import shutil
    import subprocess as sp

    from support_agent import desktop_postgres as dp
    from support_agent.services.file_lock import file_lock

    fake_docker = tmp_path / "Docker" / "Docker" / "resources" / "bin" / "docker.exe"
    fake_docker.parent.mkdir(parents=True)
    fake_docker.write_text("stub", encoding="ascii")

    monkeypatch.setenv("PATH", str(tmp_path / "empty-path"))
    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    assert dp.resolve_docker_executable() == str(fake_docker)

    info_calls = 0
    started_desktop_calls = 0

    def fake_runner(cmd: list[str], **_kwargs) -> sp.CompletedProcess[str]:
        nonlocal info_calls, started_desktop_calls
        if cmd[1:3] == ["context", "show"]:
            return sp.CompletedProcess(cmd, 0, stdout="desktop-linux\n", stderr="")
        if cmd[1:3] == ["info", "--format"]:
            info_calls += 1
            if info_calls <= 2:
                return sp.CompletedProcess(cmd, 1, stdout="", stderr="daemon not running")
            return sp.CompletedProcess(cmd, 0, stdout="29.7.2\n", stderr="")
        if cmd[1:4] == ["desktop", "start", "--detach"]:
            started_desktop_calls += 1
            return sp.CompletedProcess(cmd, 0, stdout="started\n", stderr="")
        raise AssertionError(f"unexpected command: {cmd}")

    mgr = dp.DesktopPostgresManager(tmp_path, runner=fake_runner)
    resolved = mgr.ensure_docker_engine_ready(timeout_seconds=10.0, poll_interval=0.01)
    assert resolved == str(fake_docker)
    assert started_desktop_calls == 1
    assert info_calls == 3

    # 连续双击：主进程持有 instance.lock 时，第二个入口仅写 activate.request 并退出 0
    data_root = tmp_path / "double_click_root"
    (data_root / ".desktop").mkdir(parents=True)
    module = runpy.run_path(str(START_DESKTOP_SCRIPT))
    with file_lock(data_root / ".desktop" / "instance.lock"):
        with pytest.raises(OSError):
            with file_lock(data_root / ".desktop" / "instance.lock"):
                pass
        module["request_activation"](data_root)
        first_token = (data_root / ".desktop" / "activate.request").read_text(encoding="ascii")
        assert len(first_token) == 32
        module["request_activation"](data_root)
        second_token = (data_root / ".desktop" / "activate.request").read_text(encoding="ascii")
        assert second_token != first_token


def test_b2_1_matrix3_and_4_no_cli_secrets_no_ddl_on_boot_and_port_change_rebind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """矩阵行 3 & 4：首次初始化无明文命令行/无 --rm，正常启动不跑 DDL，端口变化时重新注入新端口。"""
    import subprocess as sp

    from support_agent import desktop_postgres as dp

    data_root = tmp_path / "rebind_data"
    data_root.mkdir(parents=True)
    (data_root / ".desktop").mkdir(parents=True)

    commands: list[tuple[list[str], dict[str, str] | None]] = []
    current_port = 54391

    def fake_runner(cmd: list[str], *, env=None, **_kwargs) -> sp.CompletedProcess[str]:
        commands.append((list(cmd), dict(env) if env else None))
        joined = " ".join(cmd)
        if cmd[1:3] == ["context", "show"]:
            return sp.CompletedProcess(cmd, 0, stdout="desktop-linux\n", stderr="")
        if cmd[1:3] == ["info", "--format"]:
            return sp.CompletedProcess(cmd, 0, stdout="29.7.2\n", stderr="")
        if cmd[1:3] == ["volume", "ls"]:
            return sp.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[1:3] == ["ps", "-a"]:
            return sp.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[1:3] == ["volume", "create"]:
            return sp.CompletedProcess(cmd, 0, stdout=cmd[-1] + "\n", stderr="")
        if cmd[1:2] == ["run"]:
            assert "--rm" not in cmd
            return sp.CompletedProcess(cmd, 0, stdout="ctr-b21-mock-id\n", stderr="")
        if cmd[1:3] == ["volume", "inspect"]:
            manifest_data = json.loads(
                (data_root / ".desktop" / dp.MANIFEST_FILENAME).read_text(encoding="utf-8")
            )
            inst = manifest_data["instance_id"]
            return sp.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({dp.LABEL_MANAGED: "true", dp.LABEL_INSTANCE_ID: inst}),
                stderr="",
            )
        if cmd[1:2] == ["inspect"]:
            manifest = json.loads((data_root / ".desktop" / dp.MANIFEST_FILENAME).read_text())
            payload = [
                {
                    "Id": "ctr-b21-mock-id",
                    "State": {"Running": True},
                    "Config": {
                        "Labels": {
                            dp.LABEL_MANAGED: "true",
                            dp.LABEL_INSTANCE_ID: manifest["instance_id"],
                            dp.LABEL_VOLUME_NAME: manifest["volume_name"],
                            dp.LABEL_DATABASE_NAME: manifest["database_name"],
                        }
                    },
                    "Mounts": [
                        {
                            "Type": "volume",
                            "Name": manifest["volume_name"],
                            "Destination": "/var/lib/postgresql/data",
                        }
                    ],
                }
            ]
            return sp.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
        if cmd[1:2] == ["exec"] and "pg_isready" in joined:
            return sp.CompletedProcess(cmd, 0, stdout="accepting connections\n", stderr="")
        if cmd[1:2] == ["port"]:
            return sp.CompletedProcess(cmd, 0, stdout=f"127.0.0.1:{current_port}\n", stderr="")
        if "migrate.py" in joined:
            assert "--database-url" not in cmd
            return sp.CompletedProcess(cmd, 0, stdout='{"action": "upgraded"}', stderr="")
        if "check_schema.py" in joined:
            assert "--database-url" not in cmd
            return sp.CompletedProcess(
                cmd,
                0,
                stdout='{"ok": true, "current_revision": "0001_initial_schema"}',
                stderr="",
            )
        if cmd[1:2] == ["exec"] and "format_type" in joined:
            return sp.CompletedProcess(cmd, 0, stdout="vector(512)\n", stderr="")
        raise AssertionError(f"unexpected command: {cmd}")

    # 跳过真实 asyncpg TCP 探测以便纯替身验证端口重绑
    async def _noop_probe(self, *args, **kwargs):
        pass

    mgr = dp.DesktopPostgresManager(data_root, runner=fake_runner)

    # 仅测试命令行和端口传播：用真实 _wait_container_sql_ready 改写 TCP 探活为检查端口返回
    orig_wait = mgr._wait_container_sql_ready

    def fake_wait(
        docker_exe,
        *,
        container_ref,
        username,
        password,
        database_name,
        cancel_event=None,
        timeout_seconds=45.0,
    ):
        res = fake_runner([docker_exe, "port", container_ref, "5432/tcp"])
        return dp._parse_loopback_port(res.stdout)

    assert orig_wait is not None
    monkeypatch.setattr(mgr, "_wait_container_sql_ready", fake_wait)

    ep1 = mgr.initialize_instance(embedding_backend="onnx", embedding_dimension=512)
    assert ep1.port == 54391
    assert any("migrate.py" in " ".join(cmd) for cmd, _ in commands)
    # 确认命令行中绝不包含密码与 URL
    for cmd, _ in commands:
        joined = " ".join(cmd)
        assert ep1._password not in joined
        assert "postgresql+asyncpg://" not in joined

    # 模拟第二次重启端口发生变化 54391 -> 54392，确认不再执行 migrate.py
    commands.clear()
    current_port = 54392
    launched_envs: list[dict[str, str]] = []

    def fake_popen(args, **kwargs):
        launched_envs.append(dict(kwargs.get("env") or {}))
        tok = args[args.index("--token") + 1]
        (data_root / ".desktop" / "service-ready.json").write_text(
            json.dumps({"token": tok, "pid": 999, "instance": "inst-2"}),
            encoding="utf-8",
        )
        return SimpleNamespace(pid=999, poll=lambda: None, wait=Mock(), terminate=Mock())

    module = runpy.run_path(str(START_DESKTOP_SCRIPT))
    scope = module["main"].__globals__
    window = SimpleNamespace(
        events=SimpleNamespace(loaded=_FakeWebviewEvent(), shown=_FakeWebviewEvent()),
        load_url=Mock(),
        load_html=Mock(),
        restore=Mock(),
        show=Mock(),
    )
    monkeypatch.setitem(scope, "DATA_ROOT", data_root)
    monkeypatch.setitem(scope, "ready_version", lambda *_a: __import__("support_agent").__version__)
    monkeypatch.setattr(scope["subprocess"], "Popen", fake_popen)
    monkeypatch.setitem(
        sys.modules,
        "webview",
        SimpleNamespace(
            settings={},
            create_window=Mock(return_value=window),
            start=lambda init, **_kw: init(),
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "start_client",
        SimpleNamespace(
            HOST="127.0.0.1",
            pick_port=_free_loopback_port,
            reachable=lambda *_a: False,
        ),
    )
    monkeypatch.chdir(data_root)
    assert module["main"](pg_manager=mgr) == 0

    assert not any("migrate.py" in " ".join(cmd) for cmd, _ in commands)
    assert any("check_schema.py" in " ".join(cmd) for cmd, _ in commands)
    assert len(launched_envs) == 1
    assert f":{54392}/" in launched_envs[0]["DATABASE_URL"]
    assert f":{54391}/" not in launched_envs[0]["DATABASE_URL"]
    assert launched_envs[0]["AUTO_CREATE_SCHEMA"] == "false"
    assert launched_envs[0]["EMBEDDING_DIMENSION"] == "512"
    # 退出后不删持久卷与清单
    assert (data_root / ".desktop" / dp.MANIFEST_FILENAME).is_file()
    assert not any(cmd[1:3] == ["volume", "rm"] for cmd, _ in commands)


def test_b2_1_matrix5_ownership_remote_migration_and_dimension_rejections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """矩阵行 5：卷缺失、标签不符、非本机、未迁移与维度错必须拒绝且不删陌生资源或建 SQLite。"""
    import subprocess as sp

    from support_agent import desktop_postgres as dp

    # 1. 未初始化清单缺失
    uninit_root = tmp_path / "uninit"
    uninit_root.mkdir()
    with pytest.raises(dp.DesktopPostgresError) as e_uninit:
        dp.DesktopPostgresManager(uninit_root).ensure_ready()
    assert e_uninit.value.code == "DESKTOP_PG_INSTANCE_NOT_INITIALIZED"

    # 2. 初始化未完成（initialized=False）与未初始化明确区分
    incomplete_root = tmp_path / "incomplete"
    (incomplete_root / ".desktop").mkdir(parents=True)
    (incomplete_root / ".desktop" / dp.MANIFEST_FILENAME).write_text(
        json.dumps({"instance_id": "abc", "initialized": False}),
        encoding="utf-8",
    )
    with pytest.raises(dp.DesktopPostgresError) as e_inc:
        dp.DesktopPostgresManager(incomplete_root).ensure_ready()
    assert e_inc.value.code == "DESKTOP_PG_MIGRATION_INCOMPLETE"

    # 准备一份已初始化清单用于后续拒绝场景
    data_root = tmp_path / "bad_cases"
    (data_root / ".desktop").mkdir(parents=True)
    manifest = {
        "schema_version": 1,
        "instance_id": "inst-safe-01",
        "container_name": "smartpv-desktop-pg-inst-safe-01",
        "container_id": "ctr-safe-01",
        "volume_name": "smartpv-desktop-pgdata-inst-safe-01",
        "database_name": "smartpv_desktop_inst_safe_01",
        "username": "smartpv_inst_safe_01",
        "image": dp.DEFAULT_PG_IMAGE,
        "embedding_backend": "onnx",
        "embedding_dimension": 512,
        "initialized": True,
    }
    (data_root / ".desktop" / dp.MANIFEST_FILENAME).write_text(
        json.dumps(manifest), encoding="utf-8"
    )
    (data_root / ".desktop" / dp.CREDENTIALS_FILENAME).write_text(
        json.dumps({"instance_id": "inst-safe-01", "password": "Pw_Safe_Test_Only_1234"}),
        encoding="utf-8",
    )

    # 3. 维度配置冲突
    with pytest.raises(dp.DesktopPostgresError) as e_dim:
        dp.DesktopPostgresManager(data_root).ensure_ready(embedding_dimension=384)
    assert e_dim.value.code == "DESKTOP_PG_VECTOR_DIMENSION_MISMATCH"

    # 4. 非本机 DOCKER_HOST 拒绝
    monkeypatch.setenv("DOCKER_HOST", "tcp://10.0.0.99:2375")
    with pytest.raises(dp.DesktopPostgresError) as e_remote:
        dp.DesktopPostgresManager(data_root).ensure_ready()
    assert e_remote.value.code == "DESKTOP_PG_REMOTE_DOCKER_REJECTED"
    monkeypatch.delenv("DOCKER_HOST", raising=False)

    # 5-9. 用可控 runner 依次验证卷/容器缺失、标签与挂载不符、非回环及未迁移
    def _run_scenario(mode: str, expected_code: str) -> None:
        called_cmds: list[list[str]] = []

        def fake_runner(cmd: list[str], **_kw) -> sp.CompletedProcess[str]:
            called_cmds.append(list(cmd))
            joined = " ".join(cmd)
            if cmd[1:3] == ["context", "show"]:
                return sp.CompletedProcess(cmd, 0, stdout="desktop-linux\n", stderr="")
            if cmd[1:3] == ["info", "--format"]:
                return sp.CompletedProcess(cmd, 0, stdout="29.7.2\n", stderr="")
            if cmd[1:3] == ["volume", "inspect"]:
                if mode == "vol_missing":
                    return sp.CompletedProcess(cmd, 1, stdout="", stderr="no such volume")
                if mode == "vol_label":
                    bad_lbl = {dp.LABEL_MANAGED: "true", dp.LABEL_INSTANCE_ID: "foreign"}
                    return sp.CompletedProcess(cmd, 0, stdout=json.dumps(bad_lbl), stderr="")
                ok_lbl = {dp.LABEL_MANAGED: "true", dp.LABEL_INSTANCE_ID: "inst-safe-01"}
                return sp.CompletedProcess(cmd, 0, stdout=json.dumps(ok_lbl), stderr="")
            if cmd[1:2] == ["inspect"]:
                if mode == "ctr_missing":
                    return sp.CompletedProcess(cmd, 1, stdout="", stderr="no such container")
                lbl_inst = "foreign" if mode == "ctr_label" else "inst-safe-01"
                mount_name = "wrong-vol" if mode == "mount_mismatch" else manifest["volume_name"]
                payload = [
                    {
                        "Id": "ctr-safe-01",
                        "State": {"Running": True},
                        "Config": {
                            "Labels": {
                                dp.LABEL_MANAGED: "true",
                                dp.LABEL_INSTANCE_ID: lbl_inst,
                                dp.LABEL_VOLUME_NAME: manifest["volume_name"],
                                dp.LABEL_DATABASE_NAME: manifest["database_name"],
                            }
                        },
                        "Mounts": [
                            {
                                "Type": "volume",
                                "Name": mount_name,
                                "Destination": "/var/lib/postgresql/data",
                            }
                        ],
                    }
                ]
                return sp.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
            if cmd[1:2] == ["exec"] and "pg_isready" in joined:
                return sp.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")
            if cmd[1:2] == ["port"]:
                if mode == "non_loopback":
                    return sp.CompletedProcess(cmd, 0, stdout="0.0.0.0:5432\n", stderr="")
                return sp.CompletedProcess(cmd, 0, stdout="127.0.0.1:54399\n", stderr="")
            if "check_schema.py" in joined:
                bad_schema = {
                    "ok": False,
                    "current_revision": None,
                    "legacy_unversioned": False,
                }
                return sp.CompletedProcess(cmd, 1, stdout=json.dumps(bad_schema), stderr="")
            raise AssertionError(f"unexpected cmd: {cmd}")

        mgr = dp.DesktopPostgresManager(data_root, runner=fake_runner)
        if mode == "schema_unmigrated":
            monkeypatch.setattr(mgr, "_wait_container_sql_ready", lambda *_a, **_kw: 54399)
        with pytest.raises(dp.DesktopPostgresError) as exc:
            mgr.ensure_ready()
        assert exc.value.code == expected_code
        # 绝不删除任何陌生容器或卷
        assert not any(cmd[1:2] == ["rm"] or cmd[1:3] == ["volume", "rm"] for cmd in called_cmds)

    _run_scenario("vol_missing", "DESKTOP_PG_VOLUME_MISSING")
    _run_scenario("vol_label", "DESKTOP_PG_VOLUME_OWNERSHIP_MISMATCH")
    _run_scenario("ctr_missing", "DESKTOP_PG_CONTAINER_MISSING")
    _run_scenario("ctr_label", "DESKTOP_PG_CONTAINER_OWNERSHIP_MISMATCH")
    _run_scenario("mount_mismatch", "DESKTOP_PG_VOLUME_MOUNT_MISMATCH")
    _run_scenario("non_loopback", "DESKTOP_PG_NON_LOOPBACK_ENDPOINT")
    _run_scenario("schema_unmigrated", "DESKTOP_PG_MIGRATION_INCOMPLETE")

    # 所有拒绝场景均不得创建任何 .db SQLite 文件
    assert list(tmp_path.rglob("*.db")) == []


def test_b2_1_matrix6_timeout_cancel_restart_and_cleanup_unverified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """矩阵行 6：启动超时、取消不拉起 API、服务重启重解端口及清理查询失败保留故障。"""
    import subprocess as sp
    import threading

    from support_agent import desktop_postgres as dp

    # 1. 引擎启动超时：start_desktop 界面呈中文提示与重试，startup.json 脱敏且 Popen 零调用
    data_root = tmp_path / "timeout_root"
    (data_root / ".desktop").mkdir(parents=True)
    (data_root / ".desktop" / dp.MANIFEST_FILENAME).write_text(
        json.dumps(
            {
                "instance_id": "inst-to",
                "container_name": "smartpv-desktop-pg-to",
                "volume_name": "smartpv-desktop-pgdata-to",
                "database_name": "smartpv_desktop_to",
                "username": "smartpv_to",
                "embedding_backend": "onnx",
                "embedding_dimension": 512,
                "initialized": True,
            }
        ),
        encoding="utf-8",
    )
    (data_root / ".desktop" / dp.CREDENTIALS_FILENAME).write_text(
        json.dumps({"instance_id": "inst-to", "password": "Timeout_Secret_Only_1234"}),
        encoding="utf-8",
    )
    now = [0.0]

    def fake_clock() -> float:
        now[0] += 50.0
        return now[0]

    def timeout_runner(cmd: list[str], **_kw) -> sp.CompletedProcess[str]:
        if cmd[1:3] == ["context", "show"]:
            return sp.CompletedProcess(cmd, 0, stdout="desktop-linux\n", stderr="")
        if cmd[1:3] == ["info", "--format"]:
            return sp.CompletedProcess(cmd, 1, stdout="", stderr="not ready")
        raise AssertionError(f"unexpected cmd: {cmd}")

    timeout_mgr = dp.DesktopPostgresManager(
        data_root, runner=timeout_runner, desktop_starter=lambda _exe: None, clock=fake_clock
    )
    popen_mock = Mock()
    module = runpy.run_path(str(START_DESKTOP_SCRIPT))
    scope = module["main"].__globals__
    window = SimpleNamespace(
        events=SimpleNamespace(loaded=_FakeWebviewEvent(), shown=_FakeWebviewEvent()),
        load_url=Mock(),
        load_html=Mock(),
        restore=Mock(),
        show=Mock(),
    )
    monkeypatch.setitem(scope, "DATA_ROOT", data_root)
    monkeypatch.setattr(scope["subprocess"], "Popen", popen_mock)
    monkeypatch.setitem(
        sys.modules,
        "webview",
        SimpleNamespace(
            settings={},
            create_window=Mock(return_value=window),
            start=lambda init, **_kw: init(),
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "start_client",
        SimpleNamespace(
            HOST="127.0.0.1",
            pick_port=_free_loopback_port,
            reachable=lambda *_a: False,
        ),
    )
    monkeypatch.chdir(data_root)
    assert module["main"](pg_manager=timeout_mgr) == 0
    assert not popen_mock.called
    assert window.load_html.called
    html_out = window.load_html.call_args.args[0]
    assert "数据库未就绪" in html_out
    assert "DESKTOP_PG_DOCKER_TIMEOUT" in html_out
    assert "Timeout_Secret_Only_1234" not in html_out
    startup_info = json.loads((data_root / ".desktop" / "startup.json").read_text(encoding="utf-8"))
    assert startup_info["stage"] == "failed"
    assert startup_info["error_code"] == "DESKTOP_PG_DOCKER_TIMEOUT"

    # 显式测引擎超时分类本身
    with pytest.raises(dp.DesktopPostgresError) as e_timeout:
        timeout_mgr.ensure_docker_engine_ready(timeout_seconds=10.0, poll_interval=0.01)
    assert e_timeout.value.code == "DESKTOP_PG_DOCKER_TIMEOUT"

    # 2. 取消等待时立即中止，绝不启动后台 API
    cancel_ev = threading.Event()
    cancel_ev.set()
    with pytest.raises(dp.DesktopPostgresError) as e_cancel:
        timeout_mgr.ensure_docker_engine_ready(cancel_event=cancel_ev, timeout_seconds=10.0)
    assert e_cancel.value.code == "DESKTOP_PG_CANCELLED"

    # 3. 清理查询失败时返回 ok=False 与 unverified，绝不批量清理
    clean_root = tmp_path / "cleanup_fail"
    (clean_root / ".desktop").mkdir(parents=True)
    (clean_root / ".desktop" / dp.MANIFEST_FILENAME).write_text(
        json.dumps(
            {
                "instance_id": "inst-clean-01",
                "container_id": "ctr-clean-01",
                "container_name": "smartpv-desktop-pg-inst-clean-01",
                "volume_name": "smartpv-desktop-pgdata-inst-clean-01",
            }
        ),
        encoding="utf-8",
    )

    def failing_cleanup_runner(cmd: list[str], **_kw) -> sp.CompletedProcess[str]:
        if cmd[1:3] == ["context", "show"]:
            return sp.CompletedProcess(cmd, 0, stdout="desktop-linux\n", stderr="")
        if cmd[1:2] == ["inspect"]:
            return sp.CompletedProcess(cmd, 0, stdout="inst-clean-01\n", stderr="")
        if cmd[1:2] == ["rm"]:
            return sp.CompletedProcess(cmd, 0, stdout="ctr-clean-01\n", stderr="")
        if cmd[1:3] == ["ps", "-a"]:
            return sp.CompletedProcess(cmd, 1, stdout="", stderr="ps error")
        if cmd[1:3] == ["volume", "inspect"]:
            return sp.CompletedProcess(cmd, 0, stdout="inst-clean-01\n", stderr="")
        if cmd[1:3] == ["volume", "rm"]:
            return sp.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[1:3] == ["volume", "ls"]:
            return sp.CompletedProcess(cmd, 1, stdout="", stderr="vol ls error")
        raise AssertionError(f"unexpected cmd: {cmd}")

    rep = dp.destroy_managed_instance(clean_root, runner=failing_cleanup_runner)
    assert rep["ok"] is False
    assert rep["container_status"] == "unverified"
    assert rep["volume_status"] == "unverified"
    assert "CONTAINER_CLEANUP_QUERY_FAILED" in rep["errors"]
    assert "VOLUME_CLEANUP_QUERY_FAILED" in rep["errors"]


def test_b2_1_matrix6_watch_service_rebinds_port_on_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """矩阵行 6：后台 API 意外退出由 watch_service 重启前，重新解析受管 PG 新端口。"""
    import threading

    from support_agent import desktop_postgres as dp

    data_root = tmp_path / "watch_restart"
    (data_root / ".desktop").mkdir(parents=True)
    ports = iter([54411, 54412])
    ensure_calls = 0
    restarted_ev = threading.Event()

    class _FakeMgr:
        def ensure_ready(self, **_kw):
            nonlocal ensure_calls
            ensure_calls += 1
            return dp.DesktopPostgresEndpoint(
                instance_id="inst-watch",
                container_id="ctr-watch",
                container_name="smartpv-desktop-pg-watch",
                volume_name="smartpv-desktop-pgdata-watch",
                database_name="smartpv_desktop_watch",
                username="smartpv_watch",
                password="Watch_Secret_Only_999",
                port=next(ports),
                embedding_backend="onnx",
                embedding_dimension=512,
            )

    launched_envs: list[dict[str, str]] = []
    crashed_first = [False]

    def fake_popen(args, **kwargs):
        idx = len(launched_envs)
        launched_envs.append(dict(kwargs.get("env") or {}))
        tok = args[args.index("--token") + 1]
        (data_root / ".desktop" / "service-ready.json").write_text(
            json.dumps({"token": tok, "pid": 700 + idx + 1, "instance": "inst-watch"}),
            encoding="utf-8",
        )
        if idx >= 1:
            restarted_ev.set()
        return SimpleNamespace(
            pid=700 + idx + 1,
            poll=(lambda: 1 if (idx == 0 and crashed_first[0]) else None),
            wait=Mock(),
            terminate=Mock(),
        )

    module = runpy.run_path(str(START_DESKTOP_SCRIPT))
    scope = module["main"].__globals__
    window = SimpleNamespace(
        events=SimpleNamespace(loaded=_FakeWebviewEvent(), shown=_FakeWebviewEvent()),
        load_url=Mock(),
        load_html=Mock(),
        restore=Mock(),
        show=Mock(),
    )

    def fake_start(initialize, **_kw):
        initialize()
        assert window.load_url.called
        crashed_first[0] = True
        assert restarted_ev.wait(timeout=5.0)

    monkeypatch.setitem(scope, "DATA_ROOT", data_root)
    monkeypatch.setitem(scope, "ready_version", lambda *_a: __import__("support_agent").__version__)
    monkeypatch.setattr(scope["subprocess"], "Popen", fake_popen)
    monkeypatch.setitem(
        sys.modules,
        "webview",
        SimpleNamespace(settings={}, create_window=Mock(return_value=window), start=fake_start),
    )
    monkeypatch.setitem(
        sys.modules,
        "start_client",
        SimpleNamespace(
            HOST="127.0.0.1",
            pick_port=_free_loopback_port,
            reachable=lambda *_a: False,
        ),
    )
    monkeypatch.chdir(data_root)
    assert module["main"](pg_manager=_FakeMgr()) == 0
    assert ensure_calls >= 2
    assert len(launched_envs) >= 2
    assert ":54411/" in launched_envs[0]["DATABASE_URL"]
    assert ":54412/" in launched_envs[1]["DATABASE_URL"]


def test_b2_1_r1_a_per_user_docker_desktop_path_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1-A：清空 PATH 时能从 %LOCALAPPDATA%\\Programs\\DockerDesktop\\ 发现 CLI 与桌面端。"""
    import shutil

    from support_agent import desktop_postgres as dp

    local_app = tmp_path / "local_app"
    docker_cli = local_app / "Programs" / "DockerDesktop" / "resources" / "bin" / "docker.exe"
    desktop_gui = local_app / "Programs" / "DockerDesktop" / "Docker Desktop.exe"
    docker_cli.parent.mkdir(parents=True)
    docker_cli.write_text("stub", encoding="ascii")
    desktop_gui.write_text("stub", encoding="ascii")

    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))
    monkeypatch.setenv("LocalAppData", str(local_app))
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "empty-pf"))
    monkeypatch.setenv("ProgramFiles(x86)", str(tmp_path / "empty-pf86"))
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    # 若存在真实本机固定 C:\Program Files 路径时不干扰，这里仅对实际存在性检查；
    # 通过 monkeypatch Path.is_file 屏蔽硬编码 C:\Program Files 路径以纯测每用户目录。
    orig_is_file = Path.is_file

    def scoped_is_file(self: Path) -> bool:
        if str(self).startswith(r"C:\Program Files"):
            return False
        return orig_is_file(self)

    monkeypatch.setattr(Path, "is_file", scoped_is_file)

    resolved_cli = dp.resolve_docker_executable()
    assert resolved_cli == str(docker_cli)
    resolved_gui = dp.resolve_docker_desktop_executable(resolved_cli)
    assert resolved_gui == desktop_gui

    docker_cli.unlink()
    desktop_gui.unlink()
    with pytest.raises(dp.DesktopPostgresError) as exc:
        dp.resolve_docker_executable()
    assert exc.value.code == "DESKTOP_PG_DOCKER_NOT_FOUND"
    assert "Docker" in exc.value.user_message


def test_b2_1_r1_b_precheck_failures_and_cancel_block_creation_without_manifest(
    tmp_path: Path,
) -> None:
    """R1-B：上下文/卷/容器预检查询失败、同名冲突或取消时阻断创建且不生成占位清单。"""
    import subprocess as sp
    import threading

    from support_agent import desktop_postgres as dp

    for mode, expected_code in (
        ("context_fail", "DESKTOP_PG_CONTEXT_QUERY_FAILED"),
        ("volume_ls_fail", "DESKTOP_PG_PRECHECK_FAILED"),
        ("ps_fail", "DESKTOP_PG_PRECHECK_FAILED"),
        ("volume_conflict", "DESKTOP_PG_RESOURCE_CONFLICT"),
        ("container_conflict", "DESKTOP_PG_RESOURCE_CONFLICT"),
        ("cancel_on_ps", "DESKTOP_PG_CANCELLED"),
    ):
        root_dir = tmp_path / f"precheck_{mode}"
        root_dir.mkdir()
        cancel_ev = threading.Event()
        called_cmds: list[list[str]] = []

        def fake_runner(
            cmd: list[str], *, _mode=mode, _cancel=cancel_ev, _cmds=called_cmds, **_kw
        ) -> sp.CompletedProcess[str]:
            _cmds.append(list(cmd))
            if cmd[1:3] == ["context", "show"]:
                if _mode == "context_fail":
                    return sp.CompletedProcess(cmd, 1, stdout="", stderr="context error")
                return sp.CompletedProcess(cmd, 0, stdout="desktop-linux\n", stderr="")
            if cmd[1:3] == ["info", "--format"]:
                return sp.CompletedProcess(cmd, 0, stdout="29.7.2\n", stderr="")
            if cmd[1:3] == ["volume", "ls"]:
                if _mode == "volume_ls_fail":
                    return sp.CompletedProcess(cmd, 1, stdout="", stderr="vol ls error")
                if _mode == "volume_conflict":
                    return sp.CompletedProcess(cmd, 0, stdout="existing-vol\n", stderr="")
                return sp.CompletedProcess(cmd, 0, stdout="", stderr="")
            if cmd[1:3] == ["ps", "-a"]:
                if _mode == "cancel_on_ps":
                    _cancel.set()
                    return sp.CompletedProcess(cmd, 0, stdout="", stderr="")
                if _mode == "ps_fail":
                    return sp.CompletedProcess(cmd, 1, stdout="", stderr="ps error")
                if _mode == "container_conflict":
                    return sp.CompletedProcess(cmd, 0, stdout="existing-ctr\n", stderr="")
                return sp.CompletedProcess(cmd, 0, stdout="", stderr="")
            raise AssertionError(f"预检失败场景禁止执行后续变更命令: {cmd}")

        mgr = dp.DesktopPostgresManager(root_dir, runner=fake_runner)
        with pytest.raises(dp.DesktopPostgresError) as exc:
            mgr.initialize_instance(cancel_event=cancel_ev)
        assert exc.value.code == expected_code, f"{mode}: got {exc.value.code}"
        assert not any(c[1:3] == ["volume", "create"] or c[1:2] == ["run"] for c in called_cmds)
        assert not (root_dir / ".desktop" / dp.MANIFEST_FILENAME).exists()
        assert not (root_dir / ".desktop" / dp.CREDENTIALS_FILENAME).exists()


def test_b2_1_r1_b_creation_failure_rollback_retry_and_ownership_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1-B：创建失败清理可核实时允许重试，清理未核实保留清单，并阻断标签不符及取消。"""
    import subprocess as sp
    import threading

    from support_agent import desktop_postgres as dp

    # 1. docker run 失败 + 清理核验 ok -> 清理后清除临时清单并允许第二次成功初始化
    retry_root = tmp_path / "retry_after_clean"
    retry_root.mkdir()
    attempt = [0]

    def retry_runner(cmd: list[str], **_kw) -> sp.CompletedProcess[str]:
        joined = " ".join(cmd)
        if cmd[1:3] == ["context", "show"]:
            return sp.CompletedProcess(cmd, 0, stdout="desktop-linux\n", stderr="")
        if cmd[1:3] == ["info", "--format"]:
            return sp.CompletedProcess(cmd, 0, stdout="29.7.2\n", stderr="")
        if cmd[1:3] == ["volume", "ls"]:
            return sp.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[1:3] == ["ps", "-a"]:
            return sp.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[1:3] == ["volume", "create"]:
            return sp.CompletedProcess(cmd, 0, stdout=cmd[-1] + "\n", stderr="")
        if cmd[1:3] == ["volume", "inspect"]:
            m = json.loads((retry_root / ".desktop" / dp.MANIFEST_FILENAME).read_text("utf-8"))
            if "--format" in cmd and "Labels" in joined and "index" in joined:
                return sp.CompletedProcess(cmd, 0, stdout=m["instance_id"] + "\n", stderr="")
            lbl = {dp.LABEL_MANAGED: "true", dp.LABEL_INSTANCE_ID: m["instance_id"]}
            return sp.CompletedProcess(cmd, 0, stdout=json.dumps(lbl), stderr="")
        if cmd[1:3] == ["volume", "rm"]:
            return sp.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[1:2] == ["run"]:
            attempt[0] += 1
            if attempt[0] == 1:
                return sp.CompletedProcess(cmd, 1, stdout="", stderr="mock run failed")
            return sp.CompletedProcess(cmd, 0, stdout="ctr-retry-ok\n", stderr="")
        if cmd[1:2] == ["inspect"]:
            m = json.loads((retry_root / ".desktop" / dp.MANIFEST_FILENAME).read_text("utf-8"))
            if "--format" in cmd and "index" in joined:
                return sp.CompletedProcess(cmd, 1, stdout="", stderr="not created")
            payload = [
                {
                    "Id": "ctr-retry-ok",
                    "State": {"Running": True},
                    "Config": {
                        "Labels": {
                            dp.LABEL_MANAGED: "true",
                            dp.LABEL_INSTANCE_ID: m["instance_id"],
                            dp.LABEL_VOLUME_NAME: m["volume_name"],
                            dp.LABEL_DATABASE_NAME: m["database_name"],
                        }
                    },
                    "Mounts": [
                        {
                            "Type": "volume",
                            "Name": m["volume_name"],
                            "Destination": "/var/lib/postgresql/data",
                        }
                    ],
                }
            ]
            return sp.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
        if cmd[1:2] == ["port"]:
            return sp.CompletedProcess(cmd, 0, stdout="127.0.0.1:54401\n", stderr="")
        if "migrate.py" in joined:
            return sp.CompletedProcess(cmd, 0, stdout='{"action":"upgraded"}', stderr="")
        if "check_schema.py" in joined:
            return sp.CompletedProcess(cmd, 0, stdout='{"ok":true}', stderr="")
        if cmd[1:2] == ["exec"] and "format_type" in joined:
            return sp.CompletedProcess(cmd, 0, stdout="vector(512)\n", stderr="")
        raise AssertionError(f"unexpected cmd: {cmd}")

    mgr_retry = dp.DesktopPostgresManager(retry_root, runner=retry_runner)
    monkeypatch.setattr(mgr_retry, "_wait_container_sql_ready", lambda *_a, **_kw: 54401)
    with pytest.raises(dp.DesktopPostgresError) as e_first:
        mgr_retry.initialize_instance()
    assert e_first.value.code == "DESKTOP_PG_CONTAINER_CREATE_FAILED"
    assert not (retry_root / ".desktop" / dp.MANIFEST_FILENAME).exists()

    ep_ok = mgr_retry.initialize_instance()
    assert ep_ok.port == 54401
    assert (retry_root / ".desktop" / dp.MANIFEST_FILENAME).exists()

    # 2. 创建失败且清理不可核实 -> 抛 DesktopCleanupError（保留原故障）且保留清单阻止再次初始化
    unver_root = tmp_path / "unverified_keeps_manifest"
    unver_root.mkdir()
    vol_ls_calls = [0]

    def unverified_runner(cmd: list[str], **_kw) -> sp.CompletedProcess[str]:
        if cmd[1:3] == ["context", "show"]:
            return sp.CompletedProcess(cmd, 0, stdout="desktop-linux\n", stderr="")
        if cmd[1:3] == ["info", "--format"]:
            return sp.CompletedProcess(cmd, 0, stdout="29.7.2\n", stderr="")
        if cmd[1:3] == ["volume", "ls"]:
            vol_ls_calls[0] += 1
            if vol_ls_calls[0] == 1:
                return sp.CompletedProcess(cmd, 0, stdout="", stderr="")
            return sp.CompletedProcess(cmd, 1, stdout="", stderr="volume ls failed during cleanup")
        if cmd[1:3] == ["ps", "-a"]:
            return sp.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[1:3] == ["volume", "create"]:
            return sp.CompletedProcess(cmd, 0, stdout=cmd[-1] + "\n", stderr="")
        if cmd[1:3] == ["volume", "inspect"]:
            m = json.loads((unver_root / ".desktop" / dp.MANIFEST_FILENAME).read_text("utf-8"))
            if "index" in " ".join(cmd):
                return sp.CompletedProcess(cmd, 0, stdout=m["instance_id"] + "\n", stderr="")
            lbl = {dp.LABEL_MANAGED: "true", dp.LABEL_INSTANCE_ID: m["instance_id"]}
            return sp.CompletedProcess(cmd, 0, stdout=json.dumps(lbl), stderr="")
        if cmd[1:3] == ["volume", "rm"]:
            return sp.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[1:2] == ["inspect"]:
            return sp.CompletedProcess(cmd, 1, stdout="", stderr="no container")
        if cmd[1:2] == ["run"]:
            return sp.CompletedProcess(cmd, 1, stdout="", stderr="run failed")
        raise AssertionError(f"unexpected cmd: {cmd}")

    mgr_unver = dp.DesktopPostgresManager(unver_root, runner=unverified_runner)
    with pytest.raises(dp.DesktopCleanupError) as e_clean:
        mgr_unver.initialize_instance()
    assert isinstance(e_clean.value.original_error, dp.DesktopPostgresError)
    assert e_clean.value.original_error.code == "DESKTOP_PG_CONTAINER_CREATE_FAILED"
    assert (unver_root / ".desktop" / dp.MANIFEST_FILENAME).exists()
    with pytest.raises(dp.DesktopPostgresError) as e_reinit:
        mgr_unver.initialize_instance()
    assert e_reinit.value.code == "DESKTOP_PG_ALREADY_INITIALIZED"

    # 3. 卷创建后标签不符拒绝挂载（零次 docker run）
    bad_vol_root = tmp_path / "bad_vol_after_create"
    bad_vol_root.mkdir()
    bad_vol_cmds: list[list[str]] = []

    def bad_vol_runner(cmd: list[str], **_kw) -> sp.CompletedProcess[str]:
        bad_vol_cmds.append(list(cmd))
        if cmd[1:3] == ["context", "show"]:
            return sp.CompletedProcess(cmd, 0, stdout="desktop-linux\n", stderr="")
        if cmd[1:3] == ["info", "--format"]:
            return sp.CompletedProcess(cmd, 0, stdout="29.7.2\n", stderr="")
        if cmd[1:3] in (["volume", "ls"], ["ps", "-a"]):
            return sp.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[1:3] == ["volume", "create"]:
            return sp.CompletedProcess(cmd, 0, stdout=cmd[-1] + "\n", stderr="")
        if cmd[1:3] == ["volume", "inspect"]:
            if "index" in " ".join(cmd):
                return sp.CompletedProcess(cmd, 0, stdout="wrong-owner\n", stderr="")
            bad_lbl = {dp.LABEL_MANAGED: "true", dp.LABEL_INSTANCE_ID: "wrong-owner"}
            return sp.CompletedProcess(cmd, 0, stdout=json.dumps(bad_lbl), stderr="")
        if cmd[1:2] == ["inspect"]:
            return sp.CompletedProcess(cmd, 1, stdout="", stderr="no container")
        raise AssertionError(f"unexpected cmd: {cmd}")

    mgr_bad_vol = dp.DesktopPostgresManager(bad_vol_root, runner=bad_vol_runner)
    with pytest.raises((dp.DesktopPostgresError, dp.DesktopCleanupError)):
        mgr_bad_vol.initialize_instance()
    assert not any(c[1:2] == ["run"] for c in bad_vol_cmds)

    # 4. ensure_ready 对已登记容器执行 docker start 前响应 cancel_event
    cancel_start_root = tmp_path / "cancel_before_start"
    (cancel_start_root / ".desktop").mkdir(parents=True)
    (cancel_start_root / ".desktop" / dp.MANIFEST_FILENAME).write_text(
        json.dumps(
            {
                "schema_version": 1,
                "instance_id": "inst-cs",
                "container_name": "smartpv-desktop-pg-cs",
                "container_id": "ctr-cs",
                "volume_name": "smartpv-desktop-pgdata-cs",
                "database_name": "smartpv_desktop_cs",
                "username": "smartpv_cs",
                "embedding_backend": "onnx",
                "embedding_dimension": 512,
                "initialized": True,
            }
        ),
        encoding="utf-8",
    )
    (cancel_start_root / ".desktop" / dp.CREDENTIALS_FILENAME).write_text(
        json.dumps({"instance_id": "inst-cs", "password": "Cs_Secret_Only_1234"}),
        encoding="utf-8",
    )
    cancel_ev2 = threading.Event()

    def cancel_start_runner(cmd: list[str], **_kw) -> sp.CompletedProcess[str]:
        if cmd[1:3] == ["context", "show"]:
            return sp.CompletedProcess(cmd, 0, stdout="desktop-linux\n", stderr="")
        if cmd[1:3] == ["info", "--format"]:
            return sp.CompletedProcess(cmd, 0, stdout="29.7.2\n", stderr="")
        if cmd[1:3] == ["volume", "inspect"]:
            return sp.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({dp.LABEL_MANAGED: "true", dp.LABEL_INSTANCE_ID: "inst-cs"}),
                stderr="",
            )
        if cmd[1:2] == ["inspect"]:
            cancel_ev2.set()
            payload = [
                {
                    "Id": "ctr-cs",
                    "State": {"Running": False},
                    "Config": {
                        "Labels": {
                            dp.LABEL_MANAGED: "true",
                            dp.LABEL_INSTANCE_ID: "inst-cs",
                            dp.LABEL_VOLUME_NAME: "smartpv-desktop-pgdata-cs",
                            dp.LABEL_DATABASE_NAME: "smartpv_desktop_cs",
                        }
                    },
                    "Mounts": [
                        {
                            "Type": "volume",
                            "Name": "smartpv-desktop-pgdata-cs",
                            "Destination": "/var/lib/postgresql/data",
                        }
                    ],
                }
            ]
            return sp.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
        raise AssertionError(f"取消后禁止执行 docker start: {cmd}")

    mgr_cs = dp.DesktopPostgresManager(cancel_start_root, runner=cancel_start_runner)
    with pytest.raises(dp.DesktopPostgresError) as e_cs:
        mgr_cs.ensure_ready(cancel_event=cancel_ev2)
    assert e_cs.value.code == "DESKTOP_PG_CANCELLED"


def test_b2_1_r1_c_close_during_watch_restart_and_initial_cancel_prevent_popen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1-C：初次等待期间关闭仅 0 次 Popen；关闭期间 watch_service 重连仅 1 次 Popen。"""
    import threading
    import time

    from support_agent import desktop_postgres as dp

    # 场景 1：初次 ensure_ready 阻塞期间关闭窗口 -> Popen 严格 0 次
    root1 = tmp_path / "r1c_initial_cancel"
    (root1 / ".desktop").mkdir(parents=True)
    entering_ensure = threading.Event()
    returned_ensure1 = threading.Event()

    class _CancelOnInitMgr:
        def ensure_ready(self, cancel_event=None, **_kw):
            entering_ensure.set()
            try:
                assert cancel_event is not None and cancel_event.wait(timeout=5.0)
                return dp.DesktopPostgresEndpoint(
                    instance_id="inst-c1",
                    container_id="ctr-c1",
                    container_name="c1",
                    volume_name="v1",
                    database_name="d1",
                    username="u1",
                    password="Pw1",
                    port=54421,
                    embedding_backend="onnx",
                    embedding_dimension=512,
                )
            finally:
                returned_ensure1.set()

    popen1 = Mock()
    mod1 = runpy.run_path(str(START_DESKTOP_SCRIPT))
    scope1 = mod1["main"].__globals__
    win1 = SimpleNamespace(
        events=SimpleNamespace(loaded=_FakeWebviewEvent(), shown=_FakeWebviewEvent()),
        load_url=Mock(),
        load_html=Mock(),
        restore=Mock(),
        show=Mock(),
    )

    def start1(initialize, **_kw):
        t = threading.Thread(target=initialize, daemon=True)
        t.start()
        assert entering_ensure.wait(timeout=5.0)

    monkeypatch.setitem(scope1, "DATA_ROOT", root1)
    monkeypatch.setattr(scope1["subprocess"], "Popen", popen1)
    monkeypatch.setitem(
        sys.modules,
        "webview",
        SimpleNamespace(settings={}, create_window=Mock(return_value=win1), start=start1),
    )
    monkeypatch.setitem(
        sys.modules,
        "start_client",
        SimpleNamespace(
            HOST="127.0.0.1",
            pick_port=_free_loopback_port,
            reachable=lambda *_a: False,
        ),
    )
    monkeypatch.chdir(root1)
    assert mod1["main"](pg_manager=_CancelOnInitMgr()) == 0
    assert returned_ensure1.wait(timeout=5.0)
    time.sleep(0.05)
    assert popen1.call_count == 0

    # 场景 2：Codex 反例 —— 初次加载后退出，第二次 ensure_ready 关窗后返回 -> 严格 1 次 Popen
    root2 = tmp_path / "r1c_watch_close"
    (root2 / ".desktop").mkdir(parents=True)
    second_ensure_entered = threading.Event()
    second_ensure_returned = threading.Event()
    ensure_count = 0

    class _RaceMgr:
        def ensure_ready(self, cancel_event=None, **_kw):
            nonlocal ensure_count
            ensure_count += 1
            if ensure_count >= 2:
                second_ensure_entered.set()
                try:
                    assert cancel_event is not None and cancel_event.wait(timeout=5.0)
                finally:
                    second_ensure_returned.set()
            return dp.DesktopPostgresEndpoint(
                instance_id="inst-c2",
                container_id="ctr-c2",
                container_name="c2",
                volume_name="v2",
                database_name="d2",
                username="u2",
                password="Pw2",
                port=54422 + ensure_count,
                embedding_backend="onnx",
                embedding_dimension=512,
            )

    popen_calls = 0
    crashed = [False]

    def fake_popen2(args, **kwargs):
        nonlocal popen_calls
        popen_calls += 1
        tok = args[args.index("--token") + 1]
        (root2 / ".desktop" / "service-ready.json").write_text(
            json.dumps({"token": tok, "pid": 800 + popen_calls, "instance": "inst-c2"}),
            encoding="utf-8",
        )
        return SimpleNamespace(
            pid=800 + popen_calls,
            poll=(lambda: 1 if crashed[0] else None),
            wait=Mock(),
            terminate=Mock(),
        )

    mod2 = runpy.run_path(str(START_DESKTOP_SCRIPT))
    scope2 = mod2["main"].__globals__
    win2 = SimpleNamespace(
        events=SimpleNamespace(loaded=_FakeWebviewEvent(), shown=_FakeWebviewEvent()),
        load_url=Mock(),
        load_html=Mock(),
        restore=Mock(),
        show=Mock(),
    )

    def start2(initialize, **_kw):
        initialize()
        assert win2.load_url.called
        crashed[0] = True
        assert second_ensure_entered.wait(timeout=5.0)

    def fake_ver(*_a):
        from support_agent import __version__

        return __version__

    monkeypatch.setitem(scope2, "DATA_ROOT", root2)
    monkeypatch.setitem(scope2, "ready_version", fake_ver)
    monkeypatch.setattr(scope2["subprocess"], "Popen", fake_popen2)
    monkeypatch.setitem(
        sys.modules,
        "webview",
        SimpleNamespace(settings={}, create_window=Mock(return_value=win2), start=start2),
    )
    monkeypatch.setitem(
        sys.modules,
        "start_client",
        SimpleNamespace(
            HOST="127.0.0.1",
            pick_port=_free_loopback_port,
            reachable=lambda *_a: False,
        ),
    )
    monkeypatch.chdir(root2)
    assert mod2["main"](pg_manager=_RaceMgr()) == 0
    assert second_ensure_returned.wait(timeout=5.0)
    time.sleep(0.05)
    assert popen_calls == 1


def test_b2_1_r1_c_restart_exhausted_shows_sanitized_failure_ui(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1-C：后台重启次数耗尽后更新脱敏失败状态并展示可见中文重试界面。"""
    import threading

    from support_agent import desktop_postgres as dp

    root3 = tmp_path / "r1c_exhausted"
    (root3 / ".desktop").mkdir(parents=True)
    exhausted_ev = threading.Event()
    popen_calls = 0
    first_crashed = [False]

    class _OkMgr:
        def ensure_ready(self, **_kw):
            return dp.DesktopPostgresEndpoint(
                instance_id="inst-c3",
                container_id="ctr-c3",
                container_name="c3",
                volume_name="v3",
                database_name="d3",
                username="u3",
                password="Secret_Exhausted_Pw_777",
                port=54433,
                embedding_backend="onnx",
                embedding_dimension=512,
            )

    def fake_popen3(args, **kwargs):
        nonlocal popen_calls
        idx = popen_calls
        popen_calls += 1
        tok = args[args.index("--token") + 1]
        (root3 / ".desktop" / "service-ready.json").write_text(
            json.dumps({"token": tok, "pid": 900 + idx, "instance": "inst-c3"}),
            encoding="utf-8",
        )
        return SimpleNamespace(
            pid=900 + idx,
            poll=(lambda: 1 if (idx > 0 or first_crashed[0]) else None),
            wait=Mock(),
            terminate=Mock(),
        )

    mod3 = runpy.run_path(str(START_DESKTOP_SCRIPT))
    scope3 = mod3["main"].__globals__
    win3 = SimpleNamespace(
        events=SimpleNamespace(loaded=_FakeWebviewEvent(), shown=_FakeWebviewEvent()),
        load_url=Mock(),
        load_html=Mock(side_effect=lambda _h: exhausted_ev.set()),
        restore=Mock(),
        show=Mock(),
    )

    def start3(initialize, **_kw):
        initialize()
        assert win3.load_url.called
        first_crashed[0] = True
        assert exhausted_ev.wait(timeout=8.0)

    def fake_ver3(*_a):
        from support_agent import __version__

        return __version__

    monkeypatch.setitem(scope3, "DATA_ROOT", root3)
    monkeypatch.setitem(scope3, "ready_version", fake_ver3)
    monkeypatch.setattr(scope3["subprocess"], "Popen", fake_popen3)
    monkeypatch.setitem(
        sys.modules,
        "webview",
        SimpleNamespace(settings={}, create_window=Mock(return_value=win3), start=start3),
    )
    monkeypatch.setitem(
        sys.modules,
        "start_client",
        SimpleNamespace(
            HOST="127.0.0.1",
            pick_port=_free_loopback_port,
            reachable=lambda *_a: False,
        ),
    )
    monkeypatch.chdir(root3)
    assert mod3["main"](pg_manager=_OkMgr()) == 0
    assert popen_calls == 4  # 1 次初启 + 3 次重启，第 4 次退出后触发耗尽失败
    assert win3.load_html.called
    html_text = win3.load_html.call_args.args[0]
    assert "重启" in html_text or "启动失败" in html_text
    assert "Secret_Exhausted_Pw_777" not in html_text
    startup = json.loads((root3 / ".desktop" / "startup.json").read_text(encoding="utf-8"))
    assert startup["stage"] == "failed"
    assert startup["error_code"] == "DESKTOP_SERVICE_RESTART_EXHAUSTED"


def test_b2_1_r2_custom_context_endpoint_validation_across_entrypoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2-1：自定义上下文端点为空、查询失败或非本机时，初始化/启动/清理均须拒绝且零变更。"""
    import subprocess as sp

    from support_agent import desktop_postgres as dp

    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setattr(dp, "resolve_docker_executable", lambda: "docker")

    # 1. _is_local_docker_host 默认禁止空值与占位值，仅 allow_empty=True 或明确本地端点放行
    assert dp._is_local_docker_host("") is False
    assert dp._is_local_docker_host("   ") is False
    assert dp._is_local_docker_host("<no value>") is False
    assert dp._is_local_docker_host("", allow_empty=True) is True
    assert dp._is_local_docker_host("npipe:////./pipe/dockerDesktopLinuxEngine") is True
    assert dp._is_local_docker_host("unix:///var/run/docker.sock") is True
    assert dp._is_local_docker_host("tcp://127.0.0.1:2375") is True
    assert dp._is_local_docker_host("tcp://10.0.0.99:2375") is False
    assert dp._is_local_docker_host("ssh://remote-host") is False

    # 准备已初始化目录供 ensure_ready 与 destroy_managed_instance 共用测试
    ready_root = tmp_path / "ready_ctx"
    (ready_root / ".desktop").mkdir(parents=True)
    (ready_root / ".desktop" / dp.MANIFEST_FILENAME).write_text(
        json.dumps(
            {
                "schema_version": 1,
                "instance_id": "inst-r2-ctx",
                "container_name": "smartpv-desktop-pg-r2-ctx",
                "container_id": "ctr-r2-ctx",
                "volume_name": "smartpv-desktop-pgdata-r2-ctx",
                "database_name": "smartpv_desktop_r2_ctx",
                "username": "smartpv_r2_ctx",
                "embedding_backend": "onnx",
                "embedding_dimension": 512,
                "initialized": True,
            }
        ),
        encoding="utf-8",
    )
    (ready_root / ".desktop" / dp.CREDENTIALS_FILENAME).write_text(
        json.dumps({"instance_id": "inst-r2-ctx", "password": "R2_Ctx_Secret_Only_1234"}),
        encoding="utf-8",
    )

    mutation_cmds = {
        ("volume", "create"),
        ("volume", "rm"),
        ("run",),
        ("start",),
        ("rm",),
    }

    def _assert_rejected_across_all_entrypoints(
        *,
        ctx_env: str | None,
        show_res: sp.CompletedProcess[str] | None,
        inspect_res: sp.CompletedProcess[str],
        expected_code: str,
        case_tag: str,
    ) -> None:
        if ctx_env is not None:
            monkeypatch.setenv("DOCKER_CONTEXT", ctx_env)
        else:
            monkeypatch.delenv("DOCKER_CONTEXT", raising=False)

        init_root = tmp_path / f"init_{case_tag}"
        init_root.mkdir(exist_ok=True)
        called_cmds: list[list[str]] = []

        def fake_runner(cmd: list[str], **_kw) -> sp.CompletedProcess[str]:
            called_cmds.append(list(cmd))
            if cmd[1:3] == ["context", "show"]:
                assert show_res is not None
                return show_res
            if cmd[1:3] == ["context", "inspect"]:
                return inspect_res
            if cmd[1:3] == ["info", "--format"]:
                return sp.CompletedProcess(cmd, 0, stdout="29.7.2\n", stderr="")
            if cmd[1:3] == ["volume", "ls"]:
                return sp.CompletedProcess(cmd, 0, stdout="", stderr="")
            if cmd[1:3] == ["ps", "-a"]:
                return sp.CompletedProcess(cmd, 0, stdout="", stderr="")
            raise AssertionError(f"[{case_tag}] 未确认上下文本地归属前禁止执行变更/后续命令: {cmd}")

        mgr_init = dp.DesktopPostgresManager(init_root, runner=fake_runner)
        with pytest.raises(dp.DesktopPostgresError) as exc_init:
            mgr_init.initialize_instance()
        assert exc_init.value.code == expected_code, f"{case_tag} init: {exc_init.value.code}"

        mgr_ready = dp.DesktopPostgresManager(ready_root, runner=fake_runner)
        with pytest.raises(dp.DesktopPostgresError) as exc_ready:
            mgr_ready.ensure_ready()
        assert exc_ready.value.code == expected_code, f"{case_tag} ready: {exc_ready.value.code}"

        with pytest.raises(dp.DesktopPostgresError) as exc_destroy:
            dp.destroy_managed_instance(ready_root, runner=fake_runner)
        assert exc_destroy.value.code == expected_code, (
            f"{case_tag} destroy: {exc_destroy.value.code}"
        )

        for cmd in called_cmds:
            assert tuple(cmd[1:3]) not in mutation_cmds
            assert tuple(cmd[1:2]) not in mutation_cmds
        assert not (init_root / ".desktop" / dp.MANIFEST_FILENAME).exists()

    # 显式 DOCKER_CONTEXT=custom-empty，inspect 返回空串 / 空白 / <no value> / 失败
    for idx, empty_out in enumerate(["", "   \n", "<no value>\n"]):
        _assert_rejected_across_all_entrypoints(
            ctx_env="custom-empty",
            show_res=None,
            inspect_res=sp.CompletedProcess(["docker"], 0, stdout=empty_out, stderr=""),
            expected_code="DESKTOP_PG_CONTEXT_QUERY_FAILED",
            case_tag=f"explicit_empty_{idx}",
        )
    _assert_rejected_across_all_entrypoints(
        ctx_env="custom-fail",
        show_res=None,
        inspect_res=sp.CompletedProcess(["docker"], 1, stdout="", stderr="no such context"),
        expected_code="DESKTOP_PG_CONTEXT_QUERY_FAILED",
        case_tag="explicit_inspect_fail",
    )

    # 活动 context show 为自定义名称，inspect 返回空输出或失败
    _assert_rejected_across_all_entrypoints(
        ctx_env=None,
        show_res=sp.CompletedProcess(["docker"], 0, stdout="custom-active\n", stderr=""),
        inspect_res=sp.CompletedProcess(["docker"], 0, stdout="", stderr=""),
        expected_code="DESKTOP_PG_CONTEXT_QUERY_FAILED",
        case_tag="active_empty",
    )
    _assert_rejected_across_all_entrypoints(
        ctx_env=None,
        show_res=sp.CompletedProcess(["docker"], 0, stdout="custom-active\n", stderr=""),
        inspect_res=sp.CompletedProcess(["docker"], 1, stdout="", stderr="inspect error"),
        expected_code="DESKTOP_PG_CONTEXT_QUERY_FAILED",
        case_tag="active_inspect_fail",
    )

    # 显式与活动自定义上下文返回非本机地址
    _assert_rejected_across_all_entrypoints(
        ctx_env="custom-remote",
        show_res=None,
        inspect_res=sp.CompletedProcess(["docker"], 0, stdout="tcp://10.0.0.99:2375\n", stderr=""),
        expected_code="DESKTOP_PG_REMOTE_DOCKER_REJECTED",
        case_tag="explicit_remote",
    )
    _assert_rejected_across_all_entrypoints(
        ctx_env=None,
        show_res=sp.CompletedProcess(["docker"], 0, stdout="custom-ssh\n", stderr=""),
        inspect_res=sp.CompletedProcess(["docker"], 0, stdout="ssh://remote-box\n", stderr=""),
        expected_code="DESKTOP_PG_REMOTE_DOCKER_REJECTED",
        case_tag="active_remote",
    )

    # 正向对照：显式与活动自定义上下文确认指向本地端点后允许通过
    def _local_runner_explicit(cmd: list[str], **_kw) -> sp.CompletedProcess[str]:
        if cmd[1:3] == ["context", "inspect"]:
            return sp.CompletedProcess(
                cmd, 0, stdout="npipe:////./pipe/dockerDesktopLinuxEngine\n", stderr=""
            )
        if cmd[1:3] == ["info", "--format"]:
            return sp.CompletedProcess(cmd, 0, stdout="29.7.2\n", stderr="")
        raise AssertionError(f"unexpected cmd: {cmd}")

    monkeypatch.setenv("DOCKER_CONTEXT", "custom-local")
    mgr_ok1 = dp.DesktopPostgresManager(tmp_path / "ok_explicit", runner=_local_runner_explicit)
    assert mgr_ok1.ensure_docker_engine_ready() == "docker"

    def _local_runner_active(cmd: list[str], **_kw) -> sp.CompletedProcess[str]:
        if cmd[1:3] == ["context", "show"]:
            return sp.CompletedProcess(cmd, 0, stdout="custom-local\n", stderr="")
        if cmd[1:3] == ["context", "inspect"]:
            return sp.CompletedProcess(cmd, 0, stdout="tcp://127.0.0.1:2375\n", stderr="")
        if cmd[1:3] == ["info", "--format"]:
            return sp.CompletedProcess(cmd, 0, stdout="29.7.2\n", stderr="")
        raise AssertionError(f"unexpected cmd: {cmd}")

    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    mgr_ok2 = dp.DesktopPostgresManager(tmp_path / "ok_active", runner=_local_runner_active)
    assert mgr_ok2.ensure_docker_engine_ready() == "docker"


def test_b2_1_r2_local_registry_write_failure_rollback_and_lifecycle_stages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2-2：五阶段初始化生命周期，本地登记失败精准回滚且可重试，迁移阶段禁止盲删。"""
    import subprocess as sp

    from support_agent import desktop_postgres as dp

    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setattr(dp, "resolve_docker_executable", lambda: "docker")

    def _make_runner(
        data_root: Path,
        called_cmds: list[list[str]],
        *,
        migrate_rc: int = 0,
    ):
        def fake_runner(cmd: list[str], **_kw) -> sp.CompletedProcess[str]:
            called_cmds.append(list(cmd))
            joined = " ".join(cmd)
            if cmd[1:3] == ["context", "show"]:
                return sp.CompletedProcess(cmd, 0, stdout="desktop-linux\n", stderr="")
            if cmd[1:3] == ["info", "--format"]:
                return sp.CompletedProcess(cmd, 0, stdout="29.7.2\n", stderr="")
            if cmd[1:3] == ["volume", "ls"]:
                return sp.CompletedProcess(cmd, 0, stdout="", stderr="")
            if cmd[1:3] == ["ps", "-a"]:
                return sp.CompletedProcess(cmd, 0, stdout="", stderr="")
            if cmd[1:3] == ["volume", "create"]:
                return sp.CompletedProcess(cmd, 0, stdout=cmd[-1] + "\n", stderr="")
            if cmd[1:3] == ["volume", "inspect"]:
                m = json.loads((data_root / ".desktop" / dp.MANIFEST_FILENAME).read_text("utf-8"))
                lbl = {dp.LABEL_MANAGED: "true", dp.LABEL_INSTANCE_ID: m["instance_id"]}
                return sp.CompletedProcess(cmd, 0, stdout=json.dumps(lbl), stderr="")
            if cmd[1:2] == ["run"]:
                return sp.CompletedProcess(cmd, 0, stdout="ctr-r2-ok\n", stderr="")
            if cmd[1:2] == ["port"]:
                return sp.CompletedProcess(cmd, 0, stdout="127.0.0.1:54488\n", stderr="")
            if "migrate.py" in joined:
                if migrate_rc != 0:
                    return sp.CompletedProcess(cmd, migrate_rc, stdout="", stderr="migrate boom")
                return sp.CompletedProcess(cmd, 0, stdout='{"action":"upgraded"}', stderr="")
            if "check_schema.py" in joined:
                return sp.CompletedProcess(
                    cmd, 0, stdout='{"ok":true,"current_revision":"0001_initial_schema"}', stderr=""
                )
            if cmd[1:2] == ["exec"] and "format_type" in joined:
                return sp.CompletedProcess(cmd, 0, stdout="vector(512)\n", stderr="")
            raise AssertionError(f"unexpected cmd: {cmd}")

        return fake_runner

    def _no_docker_mutations(cmds: list[list[str]]) -> bool:
        return not any(
            c[1:3] in (["volume", "create"], ["volume", "rm"]) or c[1:2] in (["run"], ["rm"])
            for c in cmds
        )

    # 1. 阶段②清单写入失败 -> 脱敏 DESKTOP_PG_REGISTRY_WRITE_FAILED，无文件与 Docker 变更，可重试
    root1 = tmp_path / "fail_first_write"
    root1.mkdir()
    cmds1: list[list[str]] = []
    mgr1 = dp.DesktopPostgresManager(root1, runner=_make_runner(root1, cmds1))
    monkeypatch.setattr(mgr1, "_wait_container_sql_ready", lambda *_a, **_kw: 54488)
    orig_write1 = mgr1._write_json_atomic
    fail_first = [True]

    def _fail_on_first(path: Path, payload: dict, *, secret: bool = False) -> None:
        if fail_first[0] and path == mgr1.manifest_path:
            raise OSError("disk full raw detail")
        orig_write1(path, payload, secret=secret)

    monkeypatch.setattr(mgr1, "_write_json_atomic", _fail_on_first)
    with pytest.raises(dp.DesktopPostgresError) as e1:
        mgr1.initialize_instance()
    assert e1.value.code == "DESKTOP_PG_REGISTRY_WRITE_FAILED"
    assert "disk full raw detail" not in str(e1.value)
    assert not mgr1.manifest_path.exists()
    assert not mgr1.credentials_path.exists()
    assert _no_docker_mutations(cmds1)

    fail_first[0] = False
    ep1 = mgr1.initialize_instance()
    assert ep1.port == 54488
    assert mgr1.manifest_path.is_file() and mgr1.credentials_path.is_file()

    # 2. 阶段②清单成功、凭据失败 -> 精准撤销清单，无 Docker 调用，重试成功
    root2 = tmp_path / "fail_second_write"
    root2.mkdir()
    cmds2: list[list[str]] = []
    mgr2 = dp.DesktopPostgresManager(root2, runner=_make_runner(root2, cmds2))
    monkeypatch.setattr(mgr2, "_wait_container_sql_ready", lambda *_a, **_kw: 54488)
    orig_write2 = mgr2._write_json_atomic
    fail_second = [True]

    def _fail_on_second(path: Path, payload: dict, *, secret: bool = False) -> None:
        if fail_second[0] and path == mgr2.credentials_path:
            raise PermissionError("secret permission denied")
        orig_write2(path, payload, secret=secret)

    monkeypatch.setattr(mgr2, "_write_json_atomic", _fail_on_second)
    with pytest.raises(dp.DesktopPostgresError) as e2:
        mgr2.initialize_instance()
    assert e2.value.code == "DESKTOP_PG_REGISTRY_WRITE_FAILED"
    assert "secret permission denied" not in str(e2.value)
    assert not mgr2.manifest_path.exists()
    assert not mgr2.credentials_path.exists()
    assert _no_docker_mutations(cmds2)

    fail_second[0] = False
    ep2 = mgr2.initialize_instance()
    assert ep2.port == 54488

    # 3. Codex 原反例：credentials_path.with_suffix(".tmp") 预先存在同名目录时仍能成功写入与初始化
    root3 = tmp_path / "tmp_dir_conflict"
    (root3 / ".desktop" / "postgres-credentials.tmp").mkdir(parents=True)
    cmds3: list[list[str]] = []
    mgr3 = dp.DesktopPostgresManager(root3, runner=_make_runner(root3, cmds3))
    monkeypatch.setattr(mgr3, "_wait_container_sql_ready", lambda *_a, **_kw: 54488)
    ep3 = mgr3.initialize_instance()
    assert ep3.port == 54488
    assert mgr3.manifest_path.is_file() and mgr3.credentials_path.is_file()

    # 4. 阶段②第二份写入失败且回滚删除清单也失败 -> DesktopCleanupError 保留原始分类与恢复提示
    root4 = tmp_path / "rollback_unlink_fail"
    root4.mkdir()
    cmds4: list[list[str]] = []
    mgr4 = dp.DesktopPostgresManager(root4, runner=_make_runner(root4, cmds4))
    orig_write4 = mgr4._write_json_atomic
    orig_unlink = Path.unlink

    def _fail_cred(path: Path, payload: dict, *, secret: bool = False) -> None:
        if path == mgr4.credentials_path:
            raise PermissionError("cred blocked")
        orig_write4(path, payload, secret=secret)

    def _fail_manifest_unlink(self: Path, missing_ok: bool = False) -> None:
        if self == mgr4.manifest_path:
            raise PermissionError("cannot unlink manifest")
        orig_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(mgr4, "_write_json_atomic", _fail_cred)
    monkeypatch.setattr(Path, "unlink", _fail_manifest_unlink)
    with pytest.raises(dp.DesktopCleanupError) as e4:
        mgr4.initialize_instance()
    assert isinstance(e4.value.original_error, dp.DesktopPostgresError)
    assert e4.value.original_error.code == "DESKTOP_PG_REGISTRY_WRITE_FAILED"
    assert e4.value.report["ok"] is False
    assert ".desktop" in str(e4.value)
    assert _no_docker_mutations(cmds4)
    assert mgr4.manifest_path.is_file()

    # 5. 阶段①既有登记不被覆盖或误删
    root5a = tmp_path / "existing_manifest"
    (root5a / ".desktop").mkdir(parents=True)
    orig_manifest_txt = '{"instance_id": "keep-me", "initialized": true}'
    (root5a / ".desktop" / dp.MANIFEST_FILENAME).write_text(orig_manifest_txt, encoding="utf-8")
    cmds5: list[list[str]] = []
    with pytest.raises(dp.DesktopPostgresError) as e5a:
        dp.DesktopPostgresManager(root5a, runner=_make_runner(root5a, cmds5)).initialize_instance()
    assert e5a.value.code == "DESKTOP_PG_ALREADY_INITIALIZED"
    assert (
        root5a / ".desktop" / dp.MANIFEST_FILENAME
    ).read_text(encoding="utf-8") == orig_manifest_txt
    assert cmds5 == []

    root5b = tmp_path / "existing_creds_only"
    (root5b / ".desktop").mkdir(parents=True)
    orig_creds_txt = '{"instance_id": "keep-cred", "password": "pw"}'
    (root5b / ".desktop" / dp.CREDENTIALS_FILENAME).write_text(orig_creds_txt, encoding="utf-8")
    with pytest.raises(dp.DesktopPostgresError) as e5b:
        dp.DesktopPostgresManager(root5b, runner=_make_runner(root5b, cmds5)).initialize_instance()
    assert e5b.value.code == "DESKTOP_PG_ALREADY_INITIALIZED"
    assert (
        root5b / ".desktop" / dp.CREDENTIALS_FILENAME
    ).read_text(encoding="utf-8") == orig_creds_txt
    assert cmds5 == []

    # 6. 阶段④迁移失败禁止盲删 Docker 资源或登记文件
    root6 = tmp_path / "migration_stage_fail"
    root6.mkdir()
    cmds6: list[list[str]] = []
    mgr6 = dp.DesktopPostgresManager(root6, runner=_make_runner(root6, cmds6, migrate_rc=1))
    monkeypatch.setattr(mgr6, "_wait_container_sql_ready", lambda *_a, **_kw: 54488)
    with pytest.raises(dp.DesktopPostgresError) as e6:
        mgr6.initialize_instance()
    assert e6.value.code == "DESKTOP_PG_MIGRATION_INCOMPLETE"
    assert not any(c[1:3] == ["volume", "rm"] or c[1:2] == ["rm"] for c in cmds6)
    assert mgr6.manifest_path.is_file() and mgr6.credentials_path.is_file()
    saved_manifest = json.loads(mgr6.manifest_path.read_text(encoding="utf-8"))
    assert saved_manifest["initialized"] is False
    with pytest.raises(dp.DesktopPostgresError) as e6_reinit:
        mgr6.initialize_instance()
    assert e6_reinit.value.code == "DESKTOP_PG_ALREADY_INITIALIZED"
    with pytest.raises(dp.DesktopPostgresError) as e6_ready:
        mgr6.ensure_ready()
    assert e6_ready.value.code == "DESKTOP_PG_MIGRATION_INCOMPLETE"

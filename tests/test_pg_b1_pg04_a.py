"""B1-PG04-A: PostgreSQL 统一测试环境逐行为验收测试。"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env: dict[str, str] = {}
    for key in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATH", "PATHEXT", "TEMP", "TMP"):
        if key in os.environ:
            env[key] = os.environ[key]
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


def _run_python(
    cwd: Path, args: list[str], extra_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, *args],
        cwd=str(cwd),
        env=_clean_env(extra_env),
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        text=True,
        check=False,
    )


def _assert_no_secret_leak(proc: subprocess.CompletedProcess, *values: str) -> None:
    __tracebackhide__ = True
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    for idx, val in enumerate(values, start=1):
        if val and val in combined:
            pytest.fail(f"敏感或外部配置第 {idx} 项泄露到子进程输出")


def _write_iso_pytest_ini(directory: Path) -> Path:
    ini = directory / "pytest_iso.ini"
    ini.write_text("[pytest]\nasyncio_mode = auto\n", encoding="utf-8")
    return ini


def test_pg04_a_behavior1_subprocess_isolation_collection_and_no_docker_pure_unit(
    tmp_path: Path,
) -> None:
    """反例 1A：外部配置不污染 pytest 收集与纯单测，且两者不触发 Docker。"""
    iso_dir = tmp_path / "external_env_dir"
    iso_dir.mkdir()
    iso_ini = _write_iso_pytest_ini(iso_dir)
    dotenv_url = "not-a-valid-url://bad-dotenv-user:bad-dotenv-pass@127.0.0.1:59999/bad_dotenv"
    env_url = "invalid+scheme://bad-env-user:bad-env-pass@127.0.0.1:59998/bad_env"
    (iso_dir / ".env").write_text(
        f"DATABASE_URL={dotenv_url}\nEMBEDDING_BACKEND=onnx\n",
        encoding="utf-8",
    )

    # 1. pytest --collect-only 在无 Docker PATH 与无效外部配置下应正常完成，不启动 Docker
    collect_proc = _run_python(
        iso_dir,
        [
            "-m",
            "pytest",
            "-c",
            str(iso_ini),
            "--confcutdir",
            str(ROOT / "tests"),
            "--collect-only",
            "-q",
            str(ROOT / "tests" / "test_timestamps.py"),
        ],
        extra_env={
            "DATABASE_URL": env_url,
            "EMBEDDING_BACKEND": "onnx",
            "PATH": str(tmp_path / "empty-bin"),
        },
    )
    _assert_no_secret_leak(collect_proc, dotenv_url, env_url, "bad-dotenv-pass", "bad-env-pass")
    assert collect_proc.returncode == 0, (
        f"collect-only 失败（exit={collect_proc.returncode}）:\n"
        f"{collect_proc.stdout}\n{collect_proc.stderr}"
    )

    # 2. 纯单元测试在缺少 docker 时仍可正常通过，不会提前启动容器
    pure_unit_proc = _run_python(
        iso_dir,
        [
            "-m",
            "pytest",
            "-c",
            str(iso_ini),
            "--confcutdir",
            str(ROOT / "tests"),
            "-q",
            str(ROOT / "tests" / "test_timestamps.py"),
            "-k",
            "test_api_timestamp_has_explicit_utc_zone_without_shifting_instant",
        ],
        extra_env={
            "DATABASE_URL": env_url,
            "EMBEDDING_BACKEND": "onnx",
            "PATH": str(tmp_path / "empty-bin"),
        },
    )
    _assert_no_secret_leak(pure_unit_proc, dotenv_url, env_url, "bad-dotenv-pass", "bad-env-pass")
    assert pure_unit_proc.returncode == 0, (
        f"纯单元测试失败（exit={pure_unit_proc.returncode}）:\n{pure_unit_proc.stdout}\n{pure_unit_proc.stderr}"
    )


def test_pg04_a_behavior1_subprocess_first_request_uses_isolated_pg(tmp_path: Path) -> None:
    """反例 1A：外部配置污染下，应用导入与首次请求仍使用隔离 PostgreSQL 库。"""
    iso_dir = tmp_path / "external_req_dir"
    iso_dir.mkdir()
    iso_ini = _write_iso_pytest_ini(iso_dir)
    dotenv_url = "not-a-valid-url://bad-dotenv-user:bad-dotenv-pass@127.0.0.1:59999/bad_dotenv"
    env_url = "invalid+scheme://bad-env-user:bad-env-pass@127.0.0.1:59998/bad_env"
    (iso_dir / ".env").write_text(
        f"DATABASE_URL={dotenv_url}\nEMBEDDING_BACKEND=onnx\n",
        encoding="utf-8",
    )

    import_proc = _run_python(
        iso_dir,
        [
            "-c",
            (
                "import sys; sys.path.insert(0, r'" + str(ROOT) + "'); "
                "import tests.conftest; "
                "from support_agent.config import get_settings; "
                "from support_agent.main import app; "
                "s = get_settings(); "
                "assert 'bad-dotenv' not in s.database_url and 'bad-env' not in s.database_url; "
                "assert s.embedding_backend == 'hash'; "
                "assert app is not None"
            ),
        ],
        extra_env={
            "DATABASE_URL": env_url,
            "EMBEDDING_BACKEND": "onnx",
        },
    )
    _assert_no_secret_leak(import_proc, dotenv_url, env_url, "bad-dotenv-pass", "bad-env-pass")
    assert import_proc.returncode == 0, (
        f"应用导入阶段配置隔离失败（exit={import_proc.returncode}）:\n"
        f"{import_proc.stdout}\n{import_proc.stderr}"
    )

    proc = _run_python(
        iso_dir,
        [
            "-m",
            "pytest",
            "-c",
            str(iso_ini),
            "--confcutdir",
            str(ROOT / "tests"),
            "-q",
            str(ROOT / "tests" / "test_sessions_api.py"),
            "-k",
            "test_list_sessions_rejects_invalid_pagination",
        ],
        extra_env={
            "DATABASE_URL": env_url,
            "EMBEDDING_BACKEND": "onnx",
        },
    )
    _assert_no_secret_leak(proc, dotenv_url, env_url, "bad-dotenv-pass", "bad-env-pass")
    assert proc.returncode == 0, (
        f"外部配置污染下首次请求失败（exit={proc.returncode}）:\n{proc.stdout}\n{proc.stderr}"
    )


def test_pg04_a_behavior1_missing_docker_fails_explicitly_without_skip_or_sqlite(
    tmp_path: Path,
) -> None:
    """反例 1B：数据库测试缺少 Docker 时必须明确失败，不得静默跳过或回退 SQLite。"""
    iso_dir = tmp_path / "no_docker_dir"
    iso_dir.mkdir()
    iso_ini = _write_iso_pytest_ini(iso_dir)
    proc = _run_python(
        iso_dir,
        [
            "-m",
            "pytest",
            "-c",
            str(iso_ini),
            "--confcutdir",
            str(ROOT / "tests"),
            "-q",
            str(ROOT / "tests" / "test_sessions_api.py"),
            "-k",
            "test_list_sessions_rejects_invalid_pagination",
        ],
        extra_env={
            "PATH": str(tmp_path / "no-docker-bin"),
        },
    )
    assert proc.returncode != 0, (
        "缺少 Docker 时数据库测试不得静默通过（回退到 SQLite），实际返回码 0"
    )
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    assert "skipped" not in combined.lower()
    assert "DOCKER_UNAVAILABLE" in combined or "docker" in combined.lower()


async def test_pg04_a_behavior2_session_uses_real_migrated_pg16_and_pgvector(
    db_session, pg_test_db_url
) -> None:
    """行为 2：共享 db_session 使用 PG16 + pgvector，且由真实 Alembic 迁移而非 create_all 建表。"""
    import sqlalchemy as sa

    from support_agent.migrations_support import get_head_revision, inspect_schema

    assert db_session.bind.dialect.name == "postgresql"
    version_str = (await db_session.execute(sa.text("SHOW server_version"))).scalar_one()
    assert version_str.startswith("16.")

    vector_ext = (
        await db_session.execute(
            sa.text("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
        )
    ).scalar_one_or_none()
    assert vector_ext is not None

    emb_type = (
        await db_session.execute(
            sa.text(
                "SELECT format_type(a.atttypid, a.atttypmod) "
                "FROM pg_attribute a "
                "JOIN pg_class c ON a.attrelid = c.oid "
                "JOIN pg_namespace n ON c.relnamespace = n.oid "
                "WHERE n.nspname = 'public' AND c.relname = 'document_chunks' "
                "AND a.attname = 'embedding'"
            )
        )
    ).scalar_one()
    assert emb_type == "vector(384)"

    alembic_ver = (
        await db_session.execute(sa.text("SELECT version_num FROM alembic_version"))
    ).scalar_one()
    head = get_head_revision()
    assert alembic_ver == head

    schema_res = await inspect_schema(pg_test_db_url.render_url())
    assert schema_res.ok is True
    assert schema_res.missing_tables == []
    assert schema_res.extra_tables == []
    assert schema_res.diffs == []


def test_pg04_a_behavior2_rejects_unmanaged_or_external_database_operations() -> None:
    """行为 2 反例：测试辅助拒绝向外部 URL 或非受管库执行建库、迁移、删库。"""
    from tests.pg_test_support import (
        PgTestCluster,
        PgTestSafetyError,
        assert_managed_test_db_url,
    )

    cluster = PgTestCluster()
    with pytest.raises(PgTestSafetyError):
        assert_managed_test_db_url(
            "postgresql+asyncpg://prod:secret@10.0.0.1:5432/prod_db", cluster
        )
    with pytest.raises(PgTestSafetyError):
        cluster.drop_test_database("prod_db")
    with pytest.raises(PgTestSafetyError):
        cluster.drop_test_database("postgresql+asyncpg://user:pass@127.0.0.1:5432/other")


async def test_pg04_a_behavior3_http_write_chinese_and_independent_session_readback(
    client, db_session, pg_test_db_url
) -> None:
    """行为 3：HTTP 写入中文会话与消息，配置/依赖/请求同库，独立会话可读回持久化数据。"""
    import sqlalchemy as sa
    from sqlalchemy import pool
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from support_agent.config import get_settings
    from support_agent.db import get_db
    from support_agent.main import app
    from support_agent.models import Conversation, Message

    override_settings = app.dependency_overrides[get_settings]()
    assert pg_test_db_url.matches_settings(override_settings)
    assert pg_test_db_url.matches_session(db_session)

    db_from_session = (await db_session.execute(sa.text("SELECT current_database()"))).scalar_one()
    override_gen = app.dependency_overrides[get_db]()
    override_sess = await anext(override_gen)
    try:
        db_from_dep = (
            await override_sess.execute(sa.text("SELECT current_database()"))
        ).scalar_one()
    finally:
        await override_gen.aclose()
    assert db_from_dep == db_from_session

    chinese_text = "逆变器直流侧告警测试：组串电压异常波动，需要核查直流汇流箱接线"
    resp = await client.post(
        "/chat",
        json={"message": chinese_text, "user_id": "pg04-isolation-user-a"},
    )
    assert resp.status_code == 200
    session_id = resp.json()["session_id"]
    assert session_id

    # 清空当前 ORM 一级缓存，并用全新独立引擎与会话从真实 PostgreSQL 回读
    db_session.expunge_all()
    independent_engine = create_async_engine(pg_test_db_url.render_url(), poolclass=pool.NullPool)
    independent_factory = async_sessionmaker(independent_engine, expire_on_commit=False)
    try:
        async with independent_factory() as reader:
            reader_db = (await reader.execute(sa.text("SELECT current_database()"))).scalar_one()
            assert reader_db == db_from_session
            conv = await reader.get(Conversation, session_id)
            assert conv is not None
            assert conv.user_id == "pg04-isolation-user-a"
            msgs = (
                await reader.scalars(
                    sa.select(Message)
                    .where(Message.session_id == session_id)
                    .order_by(Message.created_at)
                )
            ).all()
            assert len(msgs) >= 2
            assert msgs[0].role == "user"
            assert msgs[0].content == chinese_text
    finally:
        await independent_engine.dispose()


async def test_pg04_a_behavior3_per_test_database_isolation_part1(client, db_session) -> None:
    """行为 3：用例 1 提交唯一中文标识后，其他独立库用例不得看到该数据。"""
    import sqlalchemy as sa

    marker = "PG04_CASE_ISOLATION_MARKER_ALPHA_中文"
    resp = await client.post("/chat", json={"message": marker, "user_id": "iso-u1"})
    assert resp.status_code == 200
    cnt = (
        await db_session.execute(
            sa.text("SELECT count(*) FROM messages WHERE content = :m"),
            {"m": marker},
        )
    ).scalar_one()
    assert cnt == 1


async def test_pg04_a_behavior3_per_test_database_isolation_part2(client, db_session) -> None:
    """行为 3：用例 2 独立库看不到用例 1 提交的数据，单跑与换序一致。"""
    import sqlalchemy as sa

    marker = "PG04_CASE_ISOLATION_MARKER_ALPHA_中文"
    cnt_prev = (
        await db_session.execute(
            sa.text("SELECT count(*) FROM messages WHERE content = :m"),
            {"m": marker},
        )
    ).scalar_one()
    assert cnt_prev == 0

    own_marker = "PG04_CASE_ISOLATION_MARKER_BETA_中文"
    resp = await client.post("/chat", json={"message": own_marker, "user_id": "iso-u2"})
    assert resp.status_code == 200
    cnt_own = (
        await db_session.execute(
            sa.text("SELECT count(*) FROM messages WHERE content = :m"),
            {"m": own_marker},
        )
    ).scalar_one()
    assert cnt_own == 1


def test_pg04_a_behavior3_isolation_order_independent_and_single_run(tmp_path: Path) -> None:
    """行为 3：单独运行或交换用例顺序执行结果完全一致。"""
    iso_dir = tmp_path / "order_dir"
    iso_dir.mkdir()
    iso_ini = _write_iso_pytest_ini(iso_dir)

    single_proc = _run_python(
        iso_dir,
        [
            "-m",
            "pytest",
            "-c",
            str(iso_ini),
            "--confcutdir",
            str(ROOT / "tests"),
            "-q",
            str(ROOT / "tests" / "test_pg_b1_pg04_a.py"),
            "-k",
            "test_pg04_a_behavior3_per_test_database_isolation_part2",
        ],
    )
    assert single_proc.returncode == 0, f"{single_proc.stdout}\n{single_proc.stderr}"

    # 用自定义子脚本将 part2 与 part1 对调顺序执行，仍均通过
    reversed_test = tmp_path / "test_reversed_order.py"
    reversed_test.write_text(
        "import sqlalchemy as sa\n"
        "async def test_second_first(client, db_session):\n"
        "    r = await client.post('/chat', json={'message': 'REV_B', 'user_id': 'u2'})\n"
        "    assert r.status_code == 200\n"
        "    q1 = sa.text(\"SELECT count(*) FROM messages WHERE content='REV_A'\")\n"
        "    c = (await db_session.execute(q1)).scalar_one()\n"
        "    assert c == 0\n"
        "async def test_first_second(client, db_session):\n"
        "    r = await client.post('/chat', json={'message': 'REV_A', 'user_id': 'u1'})\n"
        "    assert r.status_code == 200\n"
        "    q2 = sa.text(\"SELECT count(*) FROM messages WHERE content='REV_B'\")\n"
        "    c = (await db_session.execute(q2)).scalar_one()\n"
        "    assert c == 0\n",
        encoding="utf-8",
    )
    # 使用 -c 指向 repo 的 pytest.ini 配置但覆盖 testpaths 仅收集该文件
    rev_ini = tmp_path / "rev_pytest.ini"
    rev_ini.write_text(
        f"[pytest]\nasyncio_mode = auto\npythonpath = {ROOT}\n",
        encoding="utf-8",
    )
    rev_env = {"PYTHONPATH": str(ROOT) + os.pathsep + _clean_env()["PYTHONPATH"]}
    rev_proc = _run_python(
        iso_dir,
        [
            "-m",
            "pytest",
            "-c",
            str(rev_ini),
            "-p",
            "tests.conftest",
            "-q",
            str(reversed_test),
        ],
        extra_env=rev_env,
    )
    assert rev_proc.returncode == 0, f"{rev_proc.stdout}\n{rev_proc.stderr}"


def test_pg04_a_behavior3_exception_cleanup_overrides_db_container_and_volumes() -> None:
    """行为 3：异常退出时恢复 overrides、释放连接、清理自建库与容器并按挂载清单核实匿名卷。"""
    import subprocess as sp

    from support_agent.main import app
    from tests.pg_test_support import PgTestCluster

    sentinel_key = object()
    app.dependency_overrides[sentinel_key] = lambda: "sentinel"
    cluster = PgTestCluster()
    created_db: str | None = None
    try:
        with pytest.raises(RuntimeError, match="模拟测试异常中断"), cluster:
            created_db = cluster.create_test_database()
            assert created_db in cluster.managed_databases
            raise RuntimeError("模拟测试异常中断")
    finally:
        app.dependency_overrides.pop(sentinel_key, None)

    report = cluster._cleanup_report
    assert report is not None
    assert report["ok"] is True
    assert report["container_label_verified"] is True
    assert report["container_status"] == "cleaned"
    assert report["volume_status"] in ("cleaned", "not_created")
    assert report["remaining_containers"] == []
    assert report["remaining_volumes"] == []

    # 独立核实容器与清单中的匿名卷在宿主机上已真实消失
    ps_check = sp.run(
        ["docker", "ps", "-a", "--filter", f"id={cluster.container_id}", "--format", "{{.ID}}"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert ps_check.stdout.strip() == ""
    for vol in report["created_volume_names"]:
        vol_check = sp.run(
            ["docker", "volume", "ls", "--filter", f"name=^{vol}$", "--format", "{{.Name}}"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert vol_check.stdout.strip() == ""


def test_pg04_a_behavior3_cleanup_query_failure_reports_unverified_and_preserves_original_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """行为 3 反例：模拟清理查询失败须报告未验证、使清理失败且保留原故障，不按公共名称批量清理。"""
    from tests import pg_test_support
    from tests.pg_test_support import PgCleanupVerificationError, PgTestCluster

    cluster = PgTestCluster()
    cluster.container_id = "fake-owned-container-id-0001"
    cluster.container_owned = True
    cluster.container_label_verified = True
    cluster.created_volume_names = ["fake-anon-vol-0001"]
    cluster.volume_inventory_state = "verified_list"

    called_cmds: list[list[str]] = []

    def fake_run_docker(cmd: list[str], *, env=None, timeout=60.0):
        called_cmds.append(list(cmd))
        if cmd[:2] == ["docker", "rm"]:
            return (
                subprocess.CompletedProcess(cmd, 0, stdout=cluster.container_id, stderr=""),
                None,
            )
        if cmd[:3] == ["docker", "ps", "-a"]:
            # 模拟查询容器残留失败
            return (
                subprocess.CompletedProcess(cmd, 1, stdout="", stderr="mock ps failure"),
                None,
            )
        if cmd[:3] == ["docker", "volume", "ls"]:
            # 模拟查询卷残留失败
            return (
                subprocess.CompletedProcess(cmd, 1, stdout="", stderr="mock volume ls failure"),
                None,
            )
        raise AssertionError(f"意外的 docker 命令（疑似批量清理）: {cmd}")

    monkeypatch.setattr(pg_test_support, "_run_docker_safe", fake_run_docker)
    monkeypatch.setattr(cluster, "start", lambda: cluster)

    with pytest.raises(PgCleanupVerificationError) as exc_info:
        with cluster:
            raise ValueError("ORIGINAL_BUSINESS_FAILURE")

    err = exc_info.value
    assert err.report["ok"] is False
    assert err.report["container_status"] == "unverified"
    assert err.report["volume_status"] == "unverified"
    assert isinstance(err.__cause__, ValueError)
    assert "ORIGINAL_BUSINESS_FAILURE" in str(err.__cause__)
    assert isinstance(err.original_error, ValueError)
    # 确认所有 docker 调用仅针对本实例精确 ID 或精确卷名，未按公共前缀批量清理
    for cmd in called_cmds:
        joined = " ".join(cmd)
        assert "smartpv-pgtest-" not in joined
        if cmd[:2] == ["docker", "rm"]:
            assert cmd[-1] == "fake-owned-container-id-0001"


def test_pg04_a_behavior3_fixture_exception_restores_overrides_and_drops_db(
    tmp_path: Path,
) -> None:
    """行为 3：共享夹具异常退出时恢复 overrides 并删除该用例的独立库。"""
    probe_dir = tmp_path / "exc_probe"
    probe_dir.mkdir()
    probe_ini = probe_dir / "pytest.ini"
    probe_ini.write_text(f"[pytest]\nasyncio_mode = auto\npythonpath = {ROOT}\n", encoding="utf-8")
    probe_test = probe_dir / "test_exc_cleanup.py"
    probe_test.write_text(
        "import sqlalchemy as sa\n"
        "from support_agent.main import app\n"
        "\n"
        "_recorded_db = []\n"
        "\n"
        "async def test_raises_midway(client, db_session):\n"
        "    q = sa.text('SELECT current_database()')\n"
        "    db_name = (await db_session.execute(q)).scalar_one()\n"
        "    _recorded_db.append(db_name)\n"
        "    app.dependency_overrides['probe_key'] = lambda: 'dirty'\n"
        "    raise RuntimeError('MIDWAY_TEST_CRASH')\n"
        "\n"
        "def test_after_crash_overrides_clean(pg_test_cluster):\n"
        "    assert 'probe_key' not in app.dependency_overrides\n"
        "    assert app.dependency_overrides == {}\n"
        "    assert len(pg_test_cluster.managed_databases) == 0\n"
        "    assert len(_recorded_db) == 1\n"
        "    dropped = pg_test_cluster._exec_psql(\n"
        "        pg_test_cluster.admin_db,\n"
        "        f\"SELECT count(*) FROM pg_database WHERE datname = '{_recorded_db[0]}';\",\n"
        "    ).stdout.strip()\n"
        "    assert dropped == '0'\n",
        encoding="utf-8",
    )
    proc = _run_python(
        probe_dir,
        [
            "-m",
            "pytest",
            "-c",
            str(probe_ini),
            "-p",
            "tests.conftest",
            "-s",
            "-q",
            str(probe_test),
        ],
        extra_env={"PYTHONPATH": str(ROOT) + os.pathsep + _clean_env()["PYTHONPATH"]},
    )
    # 预期第 1 个用例故意崩溃失败、第 2 个用例通过 -> exit code 1 且输出含 1 failed, 1 passed
    assert proc.returncode == 1
    out = proc.stdout + "\n" + proc.stderr
    assert "MIDWAY_TEST_CRASH" in out
    assert "1 failed, 1 passed" in out


def test_pg04_a_r1_1_failure_report_redacts_password_on_assert_false(tmp_path: Path) -> None:
    """R1-1 红绿：模拟集群下 pg_test_db_url 用例失败时，不得在失败报告泄露口令或明文连接串。"""
    probe_dir = tmp_path / "r1_1_assert_false"
    probe_dir.mkdir()
    probe_ini = probe_dir / "pytest.ini"
    probe_ini.write_text(f"[pytest]\nasyncio_mode = auto\npythonpath = {ROOT}\n", encoding="utf-8")
    synthetic_pw = "R1_SYNTHETIC_SECRET_PW_987654"
    probe_test = probe_dir / "test_redact_assert.py"
    probe_test.write_text(
        "import pytest\n"
        "from tests.pg_test_support import PgTestCluster\n"
        "\n"
        "@pytest.fixture(scope='session')\n"
        "def pg_test_cluster():\n"
        "    cluster = PgTestCluster()\n"
        "    cluster.started = True\n"
        f"    cluster.password = {synthetic_pw!r}\n"
        "    cluster.host_port = 54329\n"
        "    cluster._exec_psql = lambda db_name, sql: None\n"
        "    return cluster\n"
        "\n"
        "def test_only_pg_test_db_url_fails(pg_test_db_url):\n"
        "    assert False, 'R1_DELIBERATE_ASSERT_FALSE'\n",
        encoding="utf-8",
    )
    proc = _run_python(
        probe_dir,
        ["-m", "pytest", "-c", str(probe_ini), "-p", "tests.conftest", "-q", str(probe_test)],
        extra_env={"PYTHONPATH": str(ROOT) + os.pathsep + _clean_env()["PYTHONPATH"]},
    )
    assert proc.returncode == 1
    out = (proc.stdout or "") + "\n" + (proc.stderr or "")
    has_marker = "R1_DELIBERATE_ASSERT_FALSE" in out
    leaked_pw = synthetic_pw in out
    leaked_dsn = "postgresql+asyncpg://" in out
    assert has_marker
    assert not leaked_pw
    assert not leaked_dsn


def test_pg04_a_r1_1_failure_report_redacts_password_on_config_mismatch(tmp_path: Path) -> None:
    """R1-1 红绿：配置与数据库句柄不匹配导致断言失败时，不得泄露任一方连接串及口令。"""
    probe_dir = tmp_path / "r1_1_mismatch"
    probe_dir.mkdir()
    probe_ini = probe_dir / "pytest.ini"
    probe_ini.write_text(f"[pytest]\nasyncio_mode = auto\npythonpath = {ROOT}\n", encoding="utf-8")
    synthetic_pw = "R1_SYNTHETIC_SECRET_PW_987654"
    other_pw = "R1_OTHER_SECRET_PW_111222"
    probe_test = probe_dir / "test_redact_mismatch.py"
    probe_test.write_text(
        "import pytest\n"
        "from support_agent.config import Settings\n"
        "from tests.pg_test_support import PgTestCluster\n"
        "\n"
        "@pytest.fixture(scope='session')\n"
        "def pg_test_cluster():\n"
        "    cluster = PgTestCluster()\n"
        "    cluster.started = True\n"
        f"    cluster.password = {synthetic_pw!r}\n"
        "    cluster.host_port = 54329\n"
        "    cluster._exec_psql = lambda db_name, sql: None\n"
        "    return cluster\n"
        "\n"
        "def _mismatched_settings():\n"
        f"    return Settings(database_url='postgresql+asyncpg://u:{other_pw}@127.0.0.1:54329/other')\n"
        "\n"
        "def test_config_mismatch_fails_safely(pg_test_db_url):\n"
        "    other = _mismatched_settings()\n"
        "    matcher = getattr(pg_test_db_url, 'matches_settings', None)\n"
        "    if matcher is not None:\n"
        "        assert matcher(other), 'R1_CONFIG_TARGET_MISMATCH'\n"
        "    else:\n"
        "        assert pg_test_db_url == other.database_url, 'R1_CONFIG_TARGET_MISMATCH'\n",
        encoding="utf-8",
    )
    proc = _run_python(
        probe_dir,
        ["-m", "pytest", "-c", str(probe_ini), "-p", "tests.conftest", "-q", str(probe_test)],
        extra_env={"PYTHONPATH": str(ROOT) + os.pathsep + _clean_env()["PYTHONPATH"]},
    )
    assert proc.returncode == 1
    out = (proc.stdout or "") + "\n" + (proc.stderr or "")
    has_marker = "R1_CONFIG_TARGET_MISMATCH" in out
    leaked_pw = synthetic_pw in out or other_pw in out
    leaked_dsn = "postgresql+asyncpg://" in out
    assert has_marker
    assert not leaked_pw
    assert not leaked_dsn


def test_pg04_a_r1_2_start_failure_surfaces_cleanup_unverified_and_original_cause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R1-2：容器启动失败且卷清单无法核实，必须抛出 CLEANUP_UNVERIFIED 并保留原启动故障原因链。"""
    from tests import pg_test_support
    from tests.pg_test_support import (
        PgCleanupVerificationError,
        PgTestCluster,
        PgTestEnvironmentError,
    )

    cluster = PgTestCluster()

    def fake_docker(cmd: list[str], *, env=None, timeout=60.0):
        if cmd[:2] == ["docker", "run"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="mock-cid-r12\n", stderr=""), None
        if cmd[:2] == ["docker", "inspect"] and "Labels" in " ".join(cmd):
            return (
                subprocess.CompletedProcess(cmd, 0, stdout=f"{cluster.run_id}\n", stderr=""),
                None,
            )
        if cmd[:2] == ["docker", "inspect"] and ".Mounts" in " ".join(cmd):
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="inspect failed"), None
        if cmd[:2] == ["docker", "port"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="port failed"), None
        if cmd[:2] == ["docker", "rm"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="mock-cid-r12\n", stderr=""), None
        if cmd[:3] == ["docker", "ps", "-a"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""), None
        raise AssertionError(f"意外 docker 调用: {cmd}")

    monkeypatch.setattr(pg_test_support, "_run_docker_safe", fake_docker)
    with pytest.raises(PgCleanupVerificationError) as exc_info:
        cluster.start()

    err = exc_info.value
    assert "CLEANUP_UNVERIFIED" in str(err)
    assert "CONTAINER_PORT_FAILED" in str(err)
    assert cluster.password not in str(err)
    assert err.report["ok"] is False
    assert "VOLUME_INVENTORY_UNVERIFIED" in err.report["errors"]
    assert isinstance(err.original_error, PgTestEnvironmentError)
    assert err.original_error.code == "CONTAINER_PORT_FAILED"
    assert isinstance(err.__cause__, PgTestEnvironmentError)


def test_pg04_a_r1_2_start_failure_surfaces_cleanup_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R1-2：启动失败且清理异常时，须抛出 CLEANUP_UNVERIFIED 并保留双异常。"""
    from tests import pg_test_support
    from tests.pg_test_support import (
        PgCleanupVerificationError,
        PgTestCluster,
        PgTestEnvironmentError,
    )

    cluster = PgTestCluster()

    def fake_docker(cmd: list[str], *, env=None, timeout=60.0):
        if cmd[:2] == ["docker", "run"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="mock-cid-r12b\n", stderr=""), None
        if cmd[:2] == ["docker", "inspect"] and "Labels" in " ".join(cmd):
            return (
                subprocess.CompletedProcess(cmd, 0, stdout=f"{cluster.run_id}\n", stderr=""),
                None,
            )
        if cmd[:2] == ["docker", "inspect"] and ".Mounts" in " ".join(cmd):
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""), None
        if cmd[:2] == ["docker", "port"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="port failed"), None
        raise AssertionError(f"意外 docker 调用: {cmd}")

    monkeypatch.setattr(pg_test_support, "_run_docker_safe", fake_docker)
    monkeypatch.setattr(
        cluster, "cleanup", lambda: (_ for _ in ()).throw(RuntimeError("MOCK_CLEANUP_CRASH"))
    )

    with pytest.raises(PgCleanupVerificationError) as exc_info:
        cluster.start()

    err = exc_info.value
    assert "CLEANUP_UNVERIFIED" in str(err)
    assert "CONTAINER_PORT_FAILED" in str(err)
    assert err.report["ok"] is False
    assert isinstance(err.original_error, PgTestEnvironmentError)
    assert err.original_error.code == "CONTAINER_PORT_FAILED"
    assert isinstance(err.__cause__, PgTestEnvironmentError)
    assert isinstance(getattr(err, "cleanup_error", None), RuntimeError)


def test_pg04_a_r1_2_start_failure_with_clean_cleanup_preserves_start_error_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R1-2：容器启动失败但清理核验通过时，仅向上传播脱敏的启动错误。"""
    from tests import pg_test_support
    from tests.pg_test_support import PgTestCluster, PgTestEnvironmentError

    cluster = PgTestCluster()

    def fake_docker(cmd: list[str], *, env=None, timeout=60.0):
        if cmd[:2] == ["docker", "run"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="mock-cid-r12c\n", stderr=""), None
        if cmd[:2] == ["docker", "inspect"] and "Labels" in " ".join(cmd):
            return (
                subprocess.CompletedProcess(cmd, 0, stdout=f"{cluster.run_id}\n", stderr=""),
                None,
            )
        if cmd[:2] == ["docker", "inspect"] and ".Mounts" in " ".join(cmd):
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""), None
        if cmd[:2] == ["docker", "port"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="port failed"), None
        if cmd[:2] == ["docker", "rm"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="mock-cid-r12c\n", stderr=""), None
        if cmd[:3] == ["docker", "ps", "-a"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""), None
        raise AssertionError(f"意外 docker 调用: {cmd}")

    monkeypatch.setattr(pg_test_support, "_run_docker_safe", fake_docker)
    with pytest.raises(PgTestEnvironmentError) as exc_info:
        cluster.start()
    assert exc_info.value.code == "CONTAINER_PORT_FAILED"
    assert cluster._cleanup_report is not None
    assert cluster._cleanup_report["ok"] is True


def test_pg04_a_r1_2_repeated_cleanup_does_not_delete_twice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R1-2：重复调用 cleanup 不得重复执行 docker rm，两次返回相同清理报告。"""
    from tests import pg_test_support
    from tests.pg_test_support import PgTestCluster

    cluster = PgTestCluster()
    cluster.container_id = "mock-cid-repeat"
    cluster.container_owned = True
    cluster.container_label_verified = True
    cluster.volume_inventory_state = "verified_empty"

    rm_calls = 0

    def fake_docker(cmd: list[str], *, env=None, timeout=60.0):
        nonlocal rm_calls
        if cmd[:2] == ["docker", "rm"]:
            rm_calls += 1
            return subprocess.CompletedProcess(cmd, 0, stdout="mock-cid-repeat\n", stderr=""), None
        if cmd[:3] == ["docker", "ps", "-a"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""), None
        raise AssertionError(f"意外 docker 调用: {cmd}")

    monkeypatch.setattr(pg_test_support, "_run_docker_safe", fake_docker)
    first = cluster.cleanup()
    second = cluster.cleanup()
    assert first == second
    assert first["ok"] is True
    assert rm_calls == 1


def test_pg04_a_r1_3_collection_and_unit_isolate_all_settings_env_and_dotenv(
    tmp_path: Path,
) -> None:
    """R1-3：收集及纯单测隔离 Settings 全部字段，保留非配置变量及用例显式覆盖。"""
    iso_dir = tmp_path / "r1_3_env_dir"
    iso_dir.mkdir()
    iso_ini = _write_iso_pytest_ini(iso_dir)
    (iso_dir / ".env").write_text(
        "DATABASE_URL=not-a-url://dotenv-bad\n"
        "RATE_LIMIT_REQUESTS=dotenv-invalid\n"
        "AUTH_ENABLED=dotenv-not-bool\n"
        "PRIVACY_ROUTING_ENABLED=dotenv-not-bool\n",
        encoding="utf-8",
    )

    polluted_env = {
        "DATABASE_URL": "invalid+scheme://env-bad",
        "RATE_LIMIT_REQUESTS": "codex-invalid",
        "AUTH_ENABLED": "codex-not-bool",
        "PRIVACY_ROUTING_ENABLED": "codex-not-bool",
        "DOCKER_HOST": "tcp://127.0.0.1:2375",
        "PATH": str(tmp_path / "empty-bin"),
    }

    collect_proc = _run_python(
        iso_dir,
        [
            "-m",
            "pytest",
            "-c",
            str(iso_ini),
            "--confcutdir",
            str(ROOT / "tests"),
            "--collect-only",
            "-q",
            str(ROOT / "tests" / "test_pg_b1_pg04_a.py"),
        ],
        extra_env=polluted_env,
    )
    assert collect_proc.returncode == 0, (
        f"外部 Settings 字段污染导致 collect-only 失败（exit={collect_proc.returncode}）:\n"
        f"{collect_proc.stdout}\n{collect_proc.stderr}"
    )

    override_probe = tmp_path / "r1_3_probe"
    override_probe.mkdir()
    probe_ini = override_probe / "pytest.ini"
    probe_ini.write_text(f"[pytest]\nasyncio_mode = auto\npythonpath = {ROOT}\n", encoding="utf-8")
    probe_test = override_probe / "test_env_override_scope.py"
    probe_test.write_text(
        "import os\n"
        "from support_agent.config import Settings\n"
        "\n"
        "def test_settings_defaults_and_non_settings_preserved(monkeypatch):\n"
        "    assert os.environ.get('DOCKER_HOST') == 'tcp://127.0.0.1:2375'\n"
        "    clean = Settings()\n"
        "    assert clean.rate_limit_requests == 30\n"
        "    assert clean.auth_enabled is True\n"
        "    monkeypatch.setenv('RATE_LIMIT_REQUESTS', '7')\n"
        "    assert Settings().rate_limit_requests == 7\n",
        encoding="utf-8",
    )
    unit_proc = _run_python(
        iso_dir,
        [
            "-m",
            "pytest",
            "-c",
            str(probe_ini),
            "-p",
            "tests.conftest",
            "-q",
            str(probe_test),
        ],
        extra_env={
            **polluted_env,
            "PYTHONPATH": str(ROOT) + os.pathsep + _clean_env()["PYTHONPATH"],
        },
    )
    assert unit_proc.returncode == 0, f"{unit_proc.stdout}\n{unit_proc.stderr}"


def test_pg04_a_r1_3_first_db_request_with_polluted_rate_limit_and_bool_env(
    tmp_path: Path,
) -> None:
    """R1-3：外部设置非法 RATE_LIMIT_REQUESTS 与布尔字段及 .env 时，首次数据库请求仍指向自建库。"""
    iso_dir = tmp_path / "r1_3_db_dir"
    iso_dir.mkdir()
    iso_ini = _write_iso_pytest_ini(iso_dir)
    (iso_dir / ".env").write_text(
        "DATABASE_URL=not-a-url://dotenv-bad\n"
        "RATE_LIMIT_REQUESTS=dotenv-invalid\n"
        "PRIVACY_ROUTING_ENABLED=dotenv-not-bool\n",
        encoding="utf-8",
    )
    proc = _run_python(
        iso_dir,
        [
            "-m",
            "pytest",
            "-c",
            str(iso_ini),
            "--confcutdir",
            str(ROOT / "tests"),
            "-q",
            str(ROOT / "tests" / "test_sessions_api.py"),
            "-k",
            "test_list_sessions_rejects_invalid_pagination",
        ],
        extra_env={
            "DATABASE_URL": "invalid+scheme://env-bad",
            "RATE_LIMIT_REQUESTS": "codex-invalid",
            "AUTH_ENABLED": "codex-not-bool",
            "PRIVACY_ROUTING_ENABLED": "codex-not-bool",
        },
    )
    assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"

"""CLI 的对外契约。

这里锁的是会被外部依赖的两件事：``doctor`` 的**退出码语义**（部署脚本与 CI 按它判定），
以及各子命令的参数默认值。用例都不连真实语料库，所以跑得很快。
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest
import sqlalchemy.ext.asyncio as sa_asyncio

from support_agent import __version__
from support_agent.cli import (
    EXIT_ISSUES,
    EXIT_OK,
    FAIL,
    OK,
    WARN,
    _render,
    build_parser,
    main,
)
from support_agent.config import get_settings


def test_render_all_ok_returns_zero(capsys: pytest.CaptureFixture[str]) -> None:
    assert _render([("configuration", OK, "app_env=development")]) == EXIT_OK
    assert "all checks passed" in capsys.readouterr().out


def test_render_warning_does_not_fail() -> None:
    """未配远程模型是受支持的默认模式（退回本地规则模型），不能因此让 CI 变红。"""
    assert _render([("model", WARN, "not configured")]) == EXIT_OK


def test_render_strict_promotes_warnings() -> None:
    assert _render([("model", WARN, "not configured")], strict=True) == EXIT_ISSUES


def test_render_failure_fails_even_without_strict() -> None:
    assert _render([("embedding", FAIL, "onnxruntime missing")]) == EXIT_ISSUES


def test_render_counts_failures_and_warnings_separately(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = _render([("model", WARN, "not configured"), ("embedding", FAIL, "boom")])
    assert code == EXIT_ISSUES
    assert "1 failure(s), 1 warning(s)" in capsys.readouterr().out


def test_doctor_returns_zero_on_a_fresh_checkout(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """空库 + 没配模型的仓库（新克隆、CI）应该退出 0，只有 FAIL 才算失败。"""
    db_file = tmp_path / "fresh.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_file}")
    monkeypatch.setenv("EMBEDDING_BACKEND", "hash")
    get_settings.cache_clear()
    assert main(["doctor"]) == EXIT_OK
    out = capsys.readouterr().out
    assert "backend=sqlite" in out
    leaked_path = str(db_file) in out or "sqlite+aiosqlite://" in out
    assert not leaked_path


def test_version_subcommand_prints_the_package_version(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["version"]) == EXIT_OK
    assert __version__ in capsys.readouterr().out


def test_no_subcommand_prints_help_without_failing(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main([]) == EXIT_OK
    assert "usage" in capsys.readouterr().out.lower()


def test_serve_defaults_to_loopback() -> None:
    args = build_parser().parse_args(["serve"])
    assert (args.host, args.port, args.reload) == ("127.0.0.1", 8000, False)


def test_doctor_strict_flag_is_parsed() -> None:
    assert build_parser().parse_args(["doctor", "--strict"]).strict is True
    assert build_parser().parse_args(["doctor"]).strict is False


def test_version_flag_exits_without_running_a_subcommand() -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["--version"])
    assert excinfo.value.code == 0


def test_python_dash_m_entry_point_works() -> None:
    """`python -m support_agent version` 是 Makefile 与文档里用的入口，单独守一条。

    ``__main__.py`` 只有几行，但它一旦坏掉，README 与 Makefile 里所有 `python -m` 命令都会失效。
    """
    result = subprocess.run(
        [sys.executable, "-m", "support_agent", "version"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert __version__ in result.stdout


def _assert_redacted_output(
    out: str, err: str, *sensitive_markers: str
) -> None:
    __tracebackhide__ = True
    combined = out + "\n" + err
    for idx, marker in enumerate(sensitive_markers, start=1):
        if marker and marker in combined:
            pytest.fail(f"SECRET_LEAK_DETECTED: 第 {idx} 项敏感或内部标记泄露到 CLI 输出")


class _StubConnection:
    def __init__(self, counts: tuple[int, int] = (0, 0), query_exc: Exception | None = None):
        self._counts = list(counts)
        self._query_exc = query_exc

    async def __aenter__(self) -> _StubConnection:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False

    async def scalar(self, _stmt) -> int:
        if self._query_exc is not None:
            raise self._query_exc
        return self._counts.pop(0)


class _StubEngine:
    def __init__(
        self,
        *,
        counts: tuple[int, int] = (3, 12),
        connect_exc: Exception | None = None,
        query_exc: Exception | None = None,
        dispose_exc: Exception | None = None,
    ) -> None:
        self._counts = counts
        self._connect_exc = connect_exc
        self._query_exc = query_exc
        self._dispose_exc = dispose_exc
        self.dispose_calls = 0

    def connect(self):
        stub = self

        class _ConnectCtx:
            async def __aenter__(self) -> _StubConnection:
                if stub._connect_exc is not None:
                    raise stub._connect_exc
                return _StubConnection(stub._counts, stub._query_exc)

            async def __aexit__(self, exc_type, exc, tb) -> bool:
                return False

        return _ConnectCtx()

    async def dispose(self) -> None:
        self.dispose_calls += 1
        if self._dispose_exc is not None:
            raise self._dispose_exc


def test_doctor_redacts_postgresql_url_and_preserves_counts_and_strict(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """PG04-B1：连接成功时输出 backend/status/统计并脱敏凭据，保留 doctor 与 --strict 语义。"""
    markers = (
        "postgresql+asyncpg://",
        "SYN_USER_01",
        "SYN_PASS_01",
        "SYN_DB_01",
        "SYN_QPARAM_01",
    )
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql+asyncpg://SYN_USER_01:SYN_PASS_01@127.0.0.1:54329/SYN_DB_01?sslpassword=SYN_QPARAM_01",
    )
    monkeypatch.setenv("EMBEDDING_BACKEND", "hash")
    get_settings.cache_clear()

    engines: list[_StubEngine] = []

    def fake_create_engine(_url: str) -> _StubEngine:
        eng = _StubEngine(counts=(3, 12))
        engines.append(eng)
        return eng

    monkeypatch.setattr(sa_asyncio, "create_async_engine", fake_create_engine)
    assert main(["doctor"]) == EXIT_OK
    cap_normal = capsys.readouterr()
    assert "backend=postgresql" in cap_normal.out
    assert "status=connected" in cap_normal.out
    assert "3 documents / 12 chunks" in cap_normal.out
    assert len(engines) == 1 and engines[0].dispose_calls == 1
    _assert_redacted_output(cap_normal.out, cap_normal.err, *markers)

    assert main(["doctor", "--strict"]) == EXIT_ISSUES
    cap_strict = capsys.readouterr()
    assert "backend=postgresql" in cap_strict.out
    assert "3 documents / 12 chunks" in cap_strict.out
    assert len(engines) == 2 and engines[1].dispose_calls == 1
    _assert_redacted_output(cap_strict.out, cap_strict.err, *markers)


def test_doctor_redacts_invalid_database_url_without_crashing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """PG04-B1：地址解析失败时给出安全错误分类与建议，不暴露原始地址或异常。"""
    markers = ("SYN_USER_02", "SYN_PASS_02", "SYN_Q_02", "not a valid url://")
    monkeypatch.setenv(
        "DATABASE_URL",
        "not a valid url://SYN_USER_02:SYN_PASS_02@127.0.0.1:5432/db?token=SYN_Q_02",
    )
    monkeypatch.setenv("EMBEDDING_BACKEND", "hash")
    get_settings.cache_clear()

    assert main(["doctor"]) == EXIT_OK
    cap = capsys.readouterr()
    assert "backend=unknown" in cap.out
    assert "DATABASE_URL_INVALID" in cap.out
    assert "action=" in cap.out
    _assert_redacted_output(cap.out, cap.err, *markers)

    assert main(["doctor", "--strict"]) == EXIT_ISSUES
    cap_strict = capsys.readouterr()
    assert "DATABASE_URL_INVALID" in cap_strict.out
    _assert_redacted_output(cap_strict.out, cap_strict.err, *markers)


def test_doctor_redacts_engine_creation_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """PG04-B1：引擎创建失败（未知驱动或初始化抛错）必须受控处理并脱敏。"""
    markers = (
        "postgresql+nosuch_SYN_DRV://",
        "nosuch_SYN_DRV",
        "SYN_USER_03",
        "SYN_PASS_03",
        "SYN_DB_03",
        "SYN_Q_03",
    )
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql+nosuch_SYN_DRV://SYN_USER_03:SYN_PASS_03@127.0.0.1:5432/SYN_DB_03?k=SYN_Q_03",
    )
    monkeypatch.setenv("EMBEDDING_BACKEND", "hash")
    get_settings.cache_clear()

    assert main(["doctor"]) == EXIT_OK
    cap = capsys.readouterr()
    assert "backend=postgresql" in cap.out
    assert "DATABASE_ENGINE_INIT_FAILED" in cap.out
    assert "action=" in cap.out
    _assert_redacted_output(cap.out, cap.err, *markers)


def test_doctor_redacts_connect_query_and_dispose_failures(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """PG04-B1：连接失败、查询失败、查询后释放失败、失败后释放失败均受控、释放引擎且不泄露。"""
    markers = (
        "postgresql+asyncpg://",
        "SYN_USER_04",
        "SYN_PASS_04",
        "SYN_DB_04",
        "SYN_RAW_SQL_SELECT_SECRET",
        "SYN_INTERNAL_EXC_TEXT",
    )
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql+asyncpg://SYN_USER_04:SYN_PASS_04@127.0.0.1:5432/SYN_DB_04",
    )
    monkeypatch.setenv("EMBEDDING_BACKEND", "hash")
    get_settings.cache_clear()

    # 1. 连接失败（仍须调用 dispose）
    conn_eng = _StubEngine(
        connect_exc=RuntimeError("SYN_INTERNAL_EXC_TEXT postgresql+asyncpg://SYN_USER_04:SYN_PASS_04@h/SYN_DB_04")
    )
    monkeypatch.setattr(sa_asyncio, "create_async_engine", lambda _u: conn_eng)
    assert main(["doctor"]) == EXIT_OK
    cap = capsys.readouterr()
    assert "backend=postgresql" in cap.out
    assert "DATABASE_CONNECT_FAILED" in cap.out
    assert conn_eng.dispose_calls == 1
    _assert_redacted_output(cap.out, cap.err, *markers)

    # 2. 查询失败（不泄露 SQL 与密码，仍须调用 dispose）
    qry_eng = _StubEngine(
        query_exc=RuntimeError("SYN_RAW_SQL_SELECT_SECRET SYN_PASS_04 SYN_INTERNAL_EXC_TEXT")
    )
    monkeypatch.setattr(sa_asyncio, "create_async_engine", lambda _u: qry_eng)
    assert main(["doctor"]) == EXIT_OK
    cap = capsys.readouterr()
    assert "backend=postgresql" in cap.out
    assert "DATABASE_QUERY_FAILED" in cap.out
    assert qry_eng.dispose_calls == 1
    _assert_redacted_output(cap.out, cap.err, *markers)

    # 3. 查询成功但释放失败
    disp_eng = _StubEngine(
        counts=(2, 5),
        dispose_exc=RuntimeError("SYN_INTERNAL_EXC_TEXT SYN_PASS_04"),
    )
    monkeypatch.setattr(sa_asyncio, "create_async_engine", lambda _u: disp_eng)
    assert main(["doctor"]) == EXIT_OK
    cap = capsys.readouterr()
    assert "backend=postgresql" in cap.out
    assert "DATABASE_DISPOSE_FAILED" in cap.out
    assert disp_eng.dispose_calls == 1
    _assert_redacted_output(cap.out, cap.err, *markers)
    assert main(["doctor", "--strict"]) == EXIT_ISSUES
    cap_strict = capsys.readouterr()
    assert "DATABASE_DISPOSE_FAILED" in cap_strict.out
    _assert_redacted_output(cap_strict.out, cap_strict.err, *markers)

    # 4. 查询失败且释放失败（主故障与清理失败同时脱敏上报）
    both_eng = _StubEngine(
        query_exc=RuntimeError("SYN_RAW_SQL_SELECT_SECRET"),
        dispose_exc=RuntimeError("SYN_PASS_04 SYN_INTERNAL_EXC_TEXT"),
    )
    monkeypatch.setattr(sa_asyncio, "create_async_engine", lambda _u: both_eng)
    assert main(["doctor"]) == EXIT_OK
    cap = capsys.readouterr()
    assert "DATABASE_QUERY_FAILED" in cap.out
    assert "DATABASE_DISPOSE_FAILED" in cap.out
    assert both_eng.dispose_calls == 1
    _assert_redacted_output(cap.out, cap.err, *markers)


def _cli_subprocess_env(database_url: str) -> dict[str, str]:
    root = Path(__file__).resolve().parents[1]
    env = {
        k: os.environ[k]
        for k in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATH", "PATHEXT", "TEMP", "TMP")
        if k in os.environ
    }
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["DISABLE_SQLALCHEMY_CEXT"] = "1"
    env["PYTHONPATH"] = os.pathsep.join(
        [
            str(root / "src"),
            str(root / ".localdeps"),
            str(root / ".localdeps" / "win32"),
            str(root / ".localdeps" / "win32" / "lib"),
        ]
    )
    env["DATABASE_URL"] = database_url
    env["EMBEDDING_BACKEND"] = "hash"
    return env


def _run_cold_doctor(cwd: Path, database_url: str, *extra_args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "support_agent", "doctor", *extra_args],
        cwd=str(cwd),
        env=_cli_subprocess_env(database_url),
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        text=True,
        check=False,
    )


def test_doctor_subprocess_unreachable_pg_url_is_redacted(tmp_path: Path) -> None:
    """PG04-B1：真实子进程 CLI 在不可达含凭据 PostgreSQL 地址下保持退出码与脱敏输出。"""
    url = "postgresql+asyncpg://SYN_U:SYN_P@127.0.0.1:1/SYN_D?tok=SYN_T"
    normal = _run_cold_doctor(tmp_path, url)
    assert normal.returncode == EXIT_OK
    assert "backend=postgresql" in normal.stdout
    assert "DATABASE_CONNECT_FAILED" in normal.stdout
    _assert_redacted_output(
        normal.stdout,
        normal.stderr,
        "postgresql+asyncpg://",
        "SYN_U",
        "SYN_P",
        "SYN_D",
        "SYN_T",
    )

    strict = _run_cold_doctor(tmp_path, url, "--strict")
    assert strict.returncode == EXIT_ISSUES
    assert "DATABASE_CONNECT_FAILED" in strict.stdout
    _assert_redacted_output(
        strict.stdout,
        strict.stderr,
        "postgresql+asyncpg://",
        "SYN_U",
        "SYN_P",
        "SYN_D",
        "SYN_T",
    )


@pytest.mark.parametrize(
    ("url", "expected_backend", "expected_category", "markers"),
    [
        (
            "postgresql+asyncpg://SYN_U1:SYN_P1@127.0.0.1:SYN_PORT1/SYN_D1?tok=SYN_T1",
            "backend=unknown",
            "DATABASE_URL_INVALID",
            ("SYN_U1", "SYN_P1", "SYN_PORT1", "SYN_D1", "SYN_T1", "postgresql+asyncpg://"),
        ),
        (
            "not a valid url://SYN_U2:SYN_P2@host/SYN_D2?tok=SYN_T2",
            "backend=unknown",
            "DATABASE_URL_INVALID",
            ("SYN_U2", "SYN_P2", "SYN_D2", "SYN_T2", "not a valid url://"),
        ),
        (
            "postgresql+nosuch_SYN_DRV://SYN_U3:SYN_P3@127.0.0.1:5432/SYN_D3?tok=SYN_T3",
            "backend=postgresql",
            "DATABASE_ENGINE_INIT_FAILED",
            ("nosuch_SYN_DRV", "SYN_U3", "SYN_P3", "SYN_D3", "SYN_T3", "postgresql+nosuch"),
        ),
        (
            "sqlite+aiosqlite:///:memory:",
            "backend=sqlite",
            "DATABASE_QUERY_FAILED",
            ("sqlite+aiosqlite://", ":memory:"),
        ),
    ],
)
def test_doctor_cold_subprocess_invalid_configs_matrix(
    tmp_path: Path,
    url: str,
    expected_backend: str,
    expected_category: str,
    markers: tuple[str, ...],
) -> None:
    """PG04-B1-R1：全新冷启动 CLI 面对异常配置仍完整输出数据库、缓存与汇总行且零泄露。"""
    for args, expected_rc, summary_hint in (
        ((), EXIT_OK, "no failures"),
        (("--strict",), EXIT_ISSUES, "promoted to failures by --strict"),
    ):
        proc = _run_cold_doctor(tmp_path, url, *args)
        assert proc.returncode == expected_rc, f"cold doctor exit mismatch: {proc.returncode}"
        assert "[WARN] database" in proc.stdout
        assert expected_backend in proc.stdout
        assert expected_category in proc.stdout
        assert "action=" in proc.stdout
        assert "[OK  ] cache" in proc.stdout
        assert '"backend": "memory"' in proc.stdout
        assert "[OK  ] rate limit" in proc.stdout
        assert summary_hint in proc.stdout
        assert "Traceback" not in proc.stdout and "Traceback" not in proc.stderr
        _assert_redacted_output(proc.stdout, proc.stderr, *markers)


def test_doctor_cold_subprocess_sqlite_seeded_counts_and_redacted(tmp_path: Path) -> None:
    """PG04-B1-R1：全新冷启动 CLI 在已建表造数 SQLite 库上正确统计并隐藏文件名标记。"""
    import sqlite3

    db_file = tmp_path / "SYN_SQLITE_FILE_MARKER.db"
    with sqlite3.connect(db_file) as conn:
        conn.execute("CREATE TABLE source_documents (id TEXT PRIMARY KEY)")
        conn.execute("CREATE TABLE document_chunks (id TEXT PRIMARY KEY)")
        conn.executemany("INSERT INTO source_documents (id) VALUES (?)", [("d1",), ("d2",)])
        conn.executemany(
            "INSERT INTO document_chunks (id) VALUES (?)", [("c1",), ("c2",), ("c3",)]
        )
        conn.commit()

    url = f"sqlite+aiosqlite:///{db_file}"
    for args, expected_rc in ((), EXIT_OK), (("--strict",), EXIT_ISSUES):
        proc = _run_cold_doctor(tmp_path, url, *args)
        assert proc.returncode == expected_rc
        assert "[OK  ] database" in proc.stdout
        assert "backend=sqlite" in proc.stdout
        assert "status=connected" in proc.stdout
        assert "2 documents / 3 chunks" in proc.stdout
        assert "[OK  ] cache" in proc.stdout
        assert "[OK  ] rate limit" in proc.stdout
        assert "result:" in proc.stdout
        assert "Traceback" not in proc.stdout and "Traceback" not in proc.stderr
        _assert_redacted_output(
            proc.stdout, proc.stderr, "SYN_SQLITE_FILE_MARKER", "sqlite+aiosqlite://"
        )


def test_cache_probe_does_not_import_db_module(tmp_path: Path) -> None:
    """PG04-B1-R1：验证导入 cache 并执行常规存储探测不会加载 support_agent.db。"""
    script = (
        "import asyncio, sys\n"
        "from support_agent.config import get_settings\n"
        "from support_agent.services.cache import close_store, get_store\n"
        "async def run():\n"
        "    store = get_store(get_settings())\n"
        "    await store.get('__doctor_probe__')\n"
        "    await close_store()\n"
        "asyncio.run(run())\n"
        "assert 'support_agent.db' not in sys.modules\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(tmp_path),
        env=_cli_subprocess_env("postgresql+asyncpg://u:p@127.0.0.1:SYN_PORT/d"),
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        text=True,
        check=False,
    )
    assert proc.returncode == 0


def test_doctor_cache_read_failure_reports_fail_and_closes_store(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """PG04-B1-R1：缓存探测故障必须真实报 FAIL、退出 1 并关闭存储，不得跳过或伪造成功。"""
    import support_agent.services.cache as cache_mod

    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    monkeypatch.setenv("EMBEDDING_BACKEND", "hash")
    get_settings.cache_clear()
    monkeypatch.setattr(sa_asyncio, "create_async_engine", lambda _u: _StubEngine(counts=(0, 0)))

    close_calls = 0

    class _FailingStore:
        async def get(self, _key: str) -> str | None:
            raise RuntimeError("mock cache backend unavailable")

    async def fake_close_store() -> None:
        nonlocal close_calls
        close_calls += 1

    monkeypatch.setattr(cache_mod, "get_store", lambda _s=None: _FailingStore())
    monkeypatch.setattr(cache_mod, "close_store", fake_close_store)

    rc = main(["doctor"])
    cap = capsys.readouterr()
    assert rc == EXIT_ISSUES
    assert "[FAIL] cache" in cap.out
    assert "RuntimeError: mock cache backend unavailable" in cap.out
    assert "result: 1 failure(s)" in cap.out
    assert close_calls == 1


def test_doctor_real_pg_temporary_database_readback(
    pg_test_db_url,
    pg_test_cluster,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """PG04-B1：使用 PG04-A 临时 PostgreSQL 数据库完成真实回读并验证零凭据泄露。"""
    from sqlalchemy import pool

    from support_agent.models import DocumentChunk, SourceDocument

    async def _seed_synthetic_corpus() -> None:
        eng = sa_asyncio.create_async_engine(pg_test_db_url.render_url(), poolclass=pool.NullPool)
        factory = sa_asyncio.async_sessionmaker(eng, expire_on_commit=False)
        try:
            async with factory() as session:
                doc = SourceDocument(
                    filename="pg04_b1_probe.txt",
                    content_type="text/plain",
                    checksum="a" * 64,
                )
                session.add(doc)
                await session.flush()
                vec = [0.0] * 384
                vec[0] = 1.0
                for idx in range(2):
                    session.add(
                        DocumentChunk(
                            document_id=doc.id,
                            position=idx,
                            content=f"合成测试片段 {idx}",
                            chunk_metadata={},
                            embedding=vec,
                        )
                    )
                await session.commit()
        finally:
            await eng.dispose()

    asyncio.run(_seed_synthetic_corpus())
    monkeypatch.setenv("DATABASE_URL", pg_test_db_url.render_url())
    monkeypatch.setenv("EMBEDDING_BACKEND", "hash")
    get_settings.cache_clear()

    assert main(["doctor"]) == EXIT_OK
    cap = capsys.readouterr()
    assert "backend=postgresql" in cap.out
    assert "status=connected" in cap.out
    assert "1 documents / 2 chunks" in cap.out
    _assert_redacted_output(
        cap.out,
        cap.err,
        "postgresql+asyncpg://",
        pg_test_cluster.user,
        pg_test_cluster.password,
        pg_test_db_url.db_name,
    )

    assert main(["doctor", "--strict"]) == EXIT_ISSUES
    cap_strict = capsys.readouterr()
    assert "1 documents / 2 chunks" in cap_strict.out
    _assert_redacted_output(
        cap_strict.out,
        cap_strict.err,
        "postgresql+asyncpg://",
        pg_test_cluster.user,
        pg_test_cluster.password,
        pg_test_db_url.db_name,
    )

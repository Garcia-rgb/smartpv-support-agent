import os
import sys
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from support_agent.config import Settings, get_settings  # noqa: E402


def _collect_settings_env_names() -> frozenset[str]:
    """Derive all Settings (and TuningParameters) environment variable names dynamically."""
    names = {"SMARTPV_SECRETS_DIR", "SMARTPV_CREDENTIAL_PROFILE"}
    for field_name, field_info in Settings.model_fields.items():
        names.add(field_name.upper())
        if field_info.alias:
            names.add(str(field_info.alias).upper())
    return frozenset(names)


# 必须在导入 support_agent.db / models / main 之前切断外部 .env 与全部 Settings 相关环境变量，
# 否则 db.py 顶层 create_async_engine(...) 或 Settings 字段校验会受本机配置污染。
_ISOLATED_ENV_NAMES = _collect_settings_env_names()
Settings.model_config["env_file"] = None
for _env_key in list(os.environ):
    if _env_key.upper() in _ISOLATED_ENV_NAMES:
        os.environ.pop(_env_key, None)
get_settings.cache_clear()

import httpx  # noqa: E402
import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402
from sqlalchemy import pool  # noqa: E402
from sqlalchemy.ext.asyncio import (  # noqa: E402
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from support_agent.db import get_db  # noqa: E402
from support_agent.main import app  # noqa: E402
from support_agent.services.cache import reset_store  # noqa: E402
from tests.pg_test_support import (  # noqa: E402
    PgCleanupVerificationError,
    PgTestCluster,
    PgTestDatabase,
)


@pytest.fixture(autouse=True)
def hermetic_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """让测试不读开发者本机的 .env 或外部环境变量。"""
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    for key in list(os.environ):
        if key.upper() in _ISOLATED_ENV_NAMES:
            monkeypatch.delenv(key, raising=False)
    get_settings.cache_clear()
    reset_store()
    yield
    reset_store()
    get_settings.cache_clear()


@pytest.fixture(scope="session")
def pg_test_cluster() -> Iterator[PgTestCluster]:
    """每 pytest 进程启动一次隔离 PostgreSQL 16 + pgvector 容器并迁移好模板库。"""
    cluster = PgTestCluster()
    cluster.start()
    try:
        yield cluster
    finally:
        report = cluster.cleanup()
        if not report["ok"]:
            raise PgCleanupVerificationError(report)


@pytest.fixture
def pg_test_db_url(pg_test_cluster: PgTestCluster) -> Iterator[PgTestDatabase]:
    """从已迁移模板库克隆独立测试数据库，返回默认脱敏句柄并在结束后强制删库。"""
    db_name = pg_test_cluster.create_test_database()
    handle = PgTestDatabase(pg_test_cluster, db_name)
    handle.render_url()
    try:
        yield handle
    finally:
        pg_test_cluster.drop_test_database(db_name)


@pytest_asyncio.fixture
async def db_session(pg_test_db_url: PgTestDatabase) -> AsyncIterator[AsyncSession]:
    engine = create_async_engine(pg_test_db_url.render_url(), poolclass=pool.NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:
            yield session
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def client(
    db_session: AsyncSession, pg_test_db_url: PgTestDatabase, tmp_path
) -> AsyncIterator[httpx.AsyncClient]:
    settings = Settings(
        database_url=pg_test_db_url.render_url(),
        confirmation_secret="test-secret",
        max_upload_bytes=1024 * 1024,
        auth_enabled=False,
        backup_dir=str(tmp_path / "backups"),
        knowledge_base_dir=str(tmp_path / "knowledge_base"),
        log_dir=str(tmp_path / "logs"),
    )

    async def override_db():
        yield db_session

    previous_overrides = dict(app.dependency_overrides)
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_settings] = lambda: settings
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as test_client:
            yield test_client
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous_overrides)

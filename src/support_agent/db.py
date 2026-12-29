from __future__ import annotations

import os
from collections.abc import AsyncIterator
from typing import Any

import sqlalchemy as sa
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from .config import Settings, get_settings

LEGACY_SQLITE_ENV = "SUPPORT_AGENT_ALLOW_LEGACY_SQLITE"
_SUPPORTED_PG_DRIVERS = frozenset({"postgresql", "postgresql+asyncpg"})


class Base(DeclarativeBase):
    pass


class DatabaseStartupError(RuntimeError):
    """Sanitized database configuration, connectivity, or schema verification error."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.user_message = message
        super().__init__(f"{code}: {message}")


def is_legacy_sqlite_allowed() -> bool:
    """Only explicit process env enables legacy SQLite compatibility paths."""
    return os.environ.get(LEGACY_SQLITE_ENV) == "1"


def validate_runtime_database_url(
    settings: Settings,
    *,
    allow_legacy_sqlite: bool | None = None,
) -> str:
    """Validate runtime DATABASE_URL without leaking credentials or DSN details."""
    legacy_ok = is_legacy_sqlite_allowed() if allow_legacy_sqlite is None else allow_legacy_sqlite
    explicit_env = bool((os.environ.get("DATABASE_URL") or "").strip())
    if "database_url" not in settings.model_fields_set and not explicit_env:
        raise DatabaseStartupError(
            "DATABASE_URL_MISSING",
            "未显式配置 DATABASE_URL，请指定 PostgreSQL 连接地址后重试。",
        )

    raw_url = (getattr(settings, "database_url", None) or "").strip()
    if not raw_url:
        raise DatabaseStartupError(
            "DATABASE_URL_MISSING",
            "DATABASE_URL 为空，请显式配置 PostgreSQL 连接地址后重试。",
        )

    try:
        parsed = make_url(raw_url)
    except Exception as exc:
        raise DatabaseStartupError(
            "DATABASE_URL_INVALID",
            "DATABASE_URL 格式无效，请检查数据库地址与驱动配置。",
        ) from exc

    backend = (parsed.get_backend_name() or "").strip().lower()
    drivername = (parsed.drivername or "").strip().lower()

    if backend == "postgresql":
        if drivername not in _SUPPORTED_PG_DRIVERS:
            raise DatabaseStartupError(
                "DATABASE_DRIVER_UNSUPPORTED",
                "PostgreSQL 运行入口仅支持 asyncpg 异步驱动（postgresql+asyncpg://）。",
            )
        if not (parsed.host or "").strip() or not (parsed.database or "").strip():
            raise DatabaseStartupError(
                "DATABASE_URL_INVALID",
                "PostgreSQL 连接地址缺少主机或数据库名，请检查配置。",
            )
        if settings.auto_create_schema is True:
            raise DatabaseStartupError(
                "AUTO_CREATE_SCHEMA_FORBIDDEN",
                "PostgreSQL 运行入口禁止启用 AUTO_CREATE_SCHEMA，"
                "请先运行独立迁移 scripts/migrate.py。",
            )
        return raw_url

    if backend == "sqlite":
        if not legacy_ok:
            raise DatabaseStartupError(
                "SQLITE_NOT_ALLOWED",
                "运行入口已统一使用 PostgreSQL，禁止未授权的 SQLite 配置回落。",
            )
        return raw_url

    raise DatabaseStartupError(
        "DATABASE_BACKEND_UNSUPPORTED",
        "不支持的数据库后端，运行入口仅接受 PostgreSQL。",
    )


async def _verify_pg_vector_dimension(database_url: str, expected_dimension: int) -> None:
    check_engine = create_async_engine(database_url, poolclass=sa.pool.NullPool)
    try:
        async with check_engine.connect() as conn:
            actual_type = (
                await conn.execute(
                    sa.text(
                        "SELECT format_type(a.atttypid, a.atttypmod) "
                        "FROM pg_attribute a "
                        "JOIN pg_class c ON a.attrelid = c.oid "
                        "JOIN pg_namespace n ON c.relnamespace = n.oid "
                        "WHERE n.nspname = 'public' AND c.relname = 'document_chunks' "
                        "AND a.attname = 'embedding' AND NOT a.attisdropped;"
                    )
                )
            ).scalar_one_or_none()
    except Exception as exc:
        raise DatabaseStartupError(
            "DATABASE_CONNECT_FAILED",
            "校验向量维度时无法连接 PostgreSQL 数据库，请确认服务可达且凭据正确。",
        ) from exc
    finally:
        await check_engine.dispose()

    expected_type = f"vector({expected_dimension})"
    if actual_type != expected_type:
        raise DatabaseStartupError(
            "VECTOR_DIMENSION_MISMATCH",
            f"数据库向量列维度不匹配（期望 {expected_type}，实际 {actual_type or '缺失'}），"
            "请核对 EMBEDDING_BACKEND / EMBEDDING_DIMENSION 与迁移配置。",
        )


async def verify_runtime_database_ready(
    settings: Settings,
    *,
    allow_legacy_sqlite: bool | None = None,
    verify_vector_dim: bool = True,
) -> bool:
    """Verify runtime DB configuration, Alembic version, schema, and vector dimension.

    Returns ``True`` only when an explicitly opted-in legacy SQLite development/test
    path is permitted to run ``create_schema()``. PostgreSQL always returns ``False``
    and strictly refuses implicit DDL.
    """
    from .migrations_support import verify_database_compatibility

    raw_url = validate_runtime_database_url(
        settings,
        allow_legacy_sqlite=allow_legacy_sqlite,
    )
    backend = make_url(raw_url).get_backend_name().lower()

    if backend == "postgresql":
        try:
            await verify_database_compatibility(raw_url)
        except RuntimeError as exc:
            message = str(exc)
            if "scripts/migrate.py" in message:
                raise DatabaseStartupError("SCHEMA_INCOMPATIBLE", message) from None
            raise DatabaseStartupError(
                "DATABASE_CONNECT_FAILED",
                "无法连接或核验 PostgreSQL 数据库，请确认服务运行正常、凭据有效且已完成迁移。",
            ) from None
        except Exception:
            raise DatabaseStartupError(
                "DATABASE_CONNECT_FAILED",
                "无法连接或核验 PostgreSQL 数据库，请确认服务运行正常、凭据有效且已完成迁移。",
            ) from None
        if verify_vector_dim:
            await _verify_pg_vector_dimension(raw_url, int(settings.vector_dimension))
        return False

    # Legacy SQLite path (only reachable when explicitly opted in via allow_legacy_sqlite / env).
    if settings.app_env in {"production", "pilot"} or settings.auto_create_schema is False:
        await verify_database_compatibility(raw_url)
        return False
    return True


_cached_engine: AsyncEngine | None = None
_cached_url: str | None = None
_cached_session_factory: async_sessionmaker[AsyncSession] | None = None


def _get_engine_and_factory() -> tuple[AsyncEngine, async_sessionmaker[AsyncSession]]:
    global _cached_engine, _cached_url, _cached_session_factory
    current_url = get_settings().database_url
    if _cached_engine is None or _cached_url != current_url:
        _cached_engine = create_async_engine(current_url, pool_pre_ping=True)
        _cached_url = current_url
        _cached_session_factory = async_sessionmaker(_cached_engine, expire_on_commit=False)
    assert _cached_session_factory is not None
    return _cached_engine, _cached_session_factory


def get_engine() -> AsyncEngine:
    return _get_engine_and_factory()[0]


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    return _get_engine_and_factory()[1]


async def dispose_engine() -> None:
    global _cached_engine, _cached_url, _cached_session_factory
    if _cached_engine is not None:
        eng = _cached_engine
        _cached_engine = None
        _cached_url = None
        _cached_session_factory = None
        await eng.dispose()


class _LazyAsyncEngine:
    """Defer SQLAlchemy engine creation until first use so offline CLI imports never fail."""

    def __getattr__(self, name: str) -> Any:
        return getattr(get_engine(), name)

    async def dispose(self) -> None:
        await dispose_engine()


class _LazySessionFactory:
    """Defer sessionmaker creation until first call while remaining compatible with callers."""

    def __call__(self, *args: Any, **kwargs: Any) -> AsyncSession:
        return get_session_factory()(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(get_session_factory(), name)


engine: Any = _LazyAsyncEngine()
SessionFactory: Any = _LazySessionFactory()


async def get_db() -> AsyncIterator[AsyncSession]:
    """为一次请求提供数据库会话，请求结束后自动关闭。"""
    factory = get_session_factory()
    async with factory() as session:
        yield session


async def create_schema() -> None:
    """Create schema tables ONLY for explicitly opted-in legacy SQLite workflows."""
    settings = get_settings()
    backend = (make_url(settings.database_url).get_backend_name() or "").lower()
    if backend == "postgresql":
        raise DatabaseStartupError(
            "AUTO_CREATE_SCHEMA_FORBIDDEN",
            "PostgreSQL 禁止隐式 create_schema，请运行独立迁移脚本 scripts/migrate.py。",
        )
    if backend == "sqlite" and not is_legacy_sqlite_allowed():
        raise DatabaseStartupError(
            "SQLITE_NOT_ALLOWED",
            "未显式授权兼容模式（SUPPORT_AGENT_ALLOW_LEGACY_SQLITE=1），禁止调用 SQLite 建表。",
        )
    # 必须先导入模型，SQLAlchemy 才能把所有表登记到 metadata 中。
    from . import models  # noqa: F401

    async with get_engine().begin() as connection:
        await connection.run_sync(Base.metadata.create_all)

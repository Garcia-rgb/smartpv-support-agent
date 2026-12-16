from datetime import UTC, datetime, timedelta, timezone

import httpx
import pytest
from pydantic import TypeAdapter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from support_agent.config import Settings, get_settings
from support_agent.db import Base, get_db
from support_agent.main import app
from support_agent.models import Conversation, Message
from support_agent.schemas import UtcDatetime


@pytest.mark.parametrize(
    "value",
    [
        datetime(2026, 10, 15, 6, 12, 8),
        datetime(2026, 10, 15, 6, 12, 8, tzinfo=UTC),
        datetime(2026, 10, 15, 14, 12, 8, tzinfo=timezone(timedelta(hours=8))),
        "2026-10-15T06:12:08",
        "2026-10-15T14:12:08+08:00",
    ],
)
def test_api_timestamp_has_explicit_utc_zone_without_shifting_instant(value):
    adapter = TypeAdapter(UtcDatetime)
    parsed = adapter.validate_python(value)
    assert parsed == datetime(2026, 10, 15, 6, 12, 8, tzinfo=UTC)
    assert adapter.dump_json(parsed) == b'"2026-10-15T06:12:08Z"'


async def test_legacy_sqlite_sessions_and_messages_return_utc(tmp_path):
    """历史 SQLite 无时区 datetime 读回兼容验证（使用独立局部 SQLite 库）。"""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'legacy_tz.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    previous = dict(app.dependency_overrides)
    try:
        async with factory() as db_session:
            async def override_db():
                yield db_session

            settings = Settings(
                database_url=f"sqlite+aiosqlite:///{tmp_path / 'legacy_tz.db'}",
                confirmation_secret="test-secret",
                auth_enabled=False,
            )
            app.dependency_overrides[get_db] = override_db
            app.dependency_overrides[get_settings] = lambda: settings
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                raw = datetime(2026, 10, 15, 6, 12, 8)
                conversation = Conversation(user_id="tz-user", created_at=raw)
                db_session.add(conversation)
                await db_session.flush()
                session_id = conversation.id
                db_session.add(
                    Message(
                        session_id=session_id,
                        role="user",
                        content="test timezone",
                        citations=[],
                        created_at=raw,
                    )
                )
                await db_session.commit()
                db_session.expunge_all()  # Exercise SQLite's actual timezone-naive read behavior.
                headers = {"X-User-Id": "tz-user"}
                sessions = await client.get("/sessions", headers=headers)
                assert sessions.status_code == 200
                assert sessions.json()["items"][0]["created_at"] == "2026-10-15T06:12:08Z"
                detail = await client.get(f"/sessions/{session_id}", headers=headers)
                assert detail.status_code == 200
                assert detail.json()["created_at"] == "2026-10-15T06:12:08Z"
                assert detail.json()["messages"][0]["created_at"] == "2026-10-15T06:12:08Z"
                # Fix serialization only; preserve the timestamps and order stored in the database.
                persisted = await db_session.scalar(
                    select(Conversation.created_at).where(Conversation.id == session_id)
                )
                assert persisted == raw
                created = await client.post("/sessions", headers=headers)
                assert created.status_code == 201
                assert created.json()["created_at"].endswith("Z")
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)
        await engine.dispose()


async def test_pg_sessions_and_messages_return_utc(client, db_session):
    """共享 PostgreSQL 夹具下带时区时间戳写入与 UTC 序列化验证。"""
    assert db_session.bind.dialect.name == "postgresql"
    raw_utc = datetime(2026, 10, 15, 6, 12, 8, tzinfo=UTC)
    conversation = Conversation(user_id="pg-tz-user", created_at=raw_utc)
    db_session.add(conversation)
    await db_session.flush()
    session_id = conversation.id
    db_session.add(
        Message(
            session_id=session_id,
            role="user",
            content="pg test timezone",
            citations=[],
            created_at=raw_utc,
        )
    )
    await db_session.commit()
    db_session.expunge_all()
    headers = {"X-User-Id": "pg-tz-user"}
    sessions = await client.get("/sessions", headers=headers)
    assert sessions.status_code == 200
    assert sessions.json()["items"][0]["created_at"] == "2026-10-15T06:12:08Z"
    detail = await client.get(f"/sessions/{session_id}", headers=headers)
    assert detail.status_code == 200
    assert detail.json()["created_at"] == "2026-10-15T06:12:08Z"
    assert detail.json()["messages"][0]["created_at"] == "2026-10-15T06:12:08Z"

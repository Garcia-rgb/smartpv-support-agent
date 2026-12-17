import io
import json
import tarfile

import pytest

from support_agent.config import Settings, get_settings
from support_agent.main import app
from support_agent.models import (
    Conversation,
    Feedback,
    Message,
    MessageImage,
    OamPackageArtifact,
    OamSessionContext,
)


def _mini_tar() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        data = b"<Device/>"
        info = tarfile.TarInfo("backup/device/south_device.xml")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


@pytest.fixture
def open_settings():
    app.dependency_overrides[get_settings] = lambda: Settings(
        _env_file=None,
        auth_enabled=False,
        privacy_routing_enabled=True,
        allow_remote_llm=False,
    )
    yield
    app.dependency_overrides.clear()


async def test_rewind_session_message_truncates_subsequent_turns_and_preserves_oam_context(
    client, db_session, open_settings
):
    conv = Conversation(user_id="demo-user")
    db_session.add(conv)
    await db_session.flush()

    m1 = Message(session_id=conv.id, role="user", content="第一轮问题", citations=[])
    db_session.add(m1)
    await db_session.flush()
    a1 = Message(session_id=conv.id, role="assistant", content="第一轮回答", citations=[])
    db_session.add(a1)
    await db_session.flush()

    m2 = Message(session_id=conv.id, role="user", content="第二轮需要修改的问题", citations=[])
    db_session.add(m2)
    await db_session.flush()
    a2 = Message(session_id=conv.id, role="assistant", content="第二轮错误回答", citations=[])
    db_session.add(a2)
    await db_session.flush()

    db_session.add(
        MessageImage(message_id=m2.id, position=0, content_type="image/png", data=b"png-m2")
    )
    db_session.add(Feedback(message_id=a2.id, rating=-1, comment="不准确"))
    db_session.add(
        OamPackageArtifact(
            session_id=conv.id,
            message_id=a2.id,
            user_id="demo-user",
            filename="out.tar.gz",
            size_bytes=9,
            summary={},
            data=b"tar-bytes",
        )
    )
    db_session.add(
        OamSessionContext(
            session_id=conv.id,
            user_id="demo-user",
            base_backup_name="OAM_backup_test.tar.gz",
            base_backup_data=_mini_tar(),
            north_name="north.xlsx",
            north_data=b"xlsx-bytes",
        )
    )
    await db_session.commit()

    # Non-user message cannot be rewound
    bad_role = await client.post(f"/sessions/{conv.id}/messages/{a2.id}/rewind")
    assert bad_role.status_code == 400

    # Unauthorized user cannot rewind
    other_res = await client.post(
        f"/sessions/{conv.id}/messages/{m2.id}/rewind",
        headers={"X-User-Id": "other-user"},
    )
    assert other_res.status_code == 404

    # Rewind from m2 removes m2 & a2 (plus children) while preserving m1, a1 and OamSessionContext
    res = await client.post(f"/sessions/{conv.id}/messages/{m2.id}/rewind")
    assert res.status_code == 200
    assert res.json()["deleted_count"] == 2

    sess = await client.get(f"/sessions/{conv.id}")
    assert sess.status_code == 200
    payload = sess.json()
    assert [m["id"] for m in payload["messages"]] == [m1.id, a1.id]
    assert set(payload["attachments"]) == {"OAM_backup_test.tar.gz", "north.xlsx"}


async def test_session_attachments_listing_and_download(client, db_session, open_settings):
    conv = Conversation(user_id="demo-user")
    db_session.add(conv)
    await db_session.flush()

    tar_bytes = _mini_tar()
    xlsx_bytes = b"PK\x03\x04fake-xlsx"
    csv_bytes = b"col1,col2\n1,2\n"
    db_session.add(
        OamSessionContext(
            session_id=conv.id,
            user_id="demo-user",
            base_backup_name="OAM_backup_20261202_143448.tar.gz",
            base_backup_data=tar_bytes,
            north_name="安徽主站点表.xlsx",
            north_data=xlsx_bytes,
            south_models_blob=json.dumps({"south.csv": "Y29sMSxjb2wyCjEsMgo="}).encode("utf-8"),
        )
    )
    await db_session.commit()

    sess = await client.get(f"/sessions/{conv.id}")
    assert sess.status_code == 200
    assert set(sess.json()["attachments"]) == {
        "OAM_backup_20261202_143448.tar.gz",
        "安徽主站点表.xlsx",
        "south.csv",
    }

    r_tar = await client.get(
        f"/sessions/{conv.id}/attachments",
        params={"filename": "OAM_backup_20261202_143448.tar.gz"},
    )
    assert r_tar.status_code == 200
    assert r_tar.content == tar_bytes
    assert "application/gzip" in r_tar.headers["content-type"]

    r_xlsx = await client.get(
        f"/sessions/{conv.id}/attachments",
        params={"filename": "安徽主站点表.xlsx"},
    )
    assert r_xlsx.status_code == 200
    assert r_xlsx.content == xlsx_bytes
    assert "spreadsheetml" in r_xlsx.headers["content-type"]

    r_csv = await client.get(
        f"/sessions/{conv.id}/attachments",
        params={"filename": "south.csv"},
    )
    assert r_csv.status_code == 200
    assert r_csv.content == csv_bytes

    r_missing = await client.get(
        f"/sessions/{conv.id}/attachments",
        params={"filename": "not-found.xlsx"},
    )
    assert r_missing.status_code == 404

    r_other = await client.get(
        f"/sessions/{conv.id}/attachments",
        params={"filename": "south.csv"},
        headers={"X-User-Id": "other-user"},
    )
    assert r_other.status_code == 404

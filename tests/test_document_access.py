from support_agent.config import Settings, get_settings
from support_agent.main import app
from support_agent.models import UserAccount
from support_agent.services.auth import hash_password
from support_agent.services.rag import RAGService

PASSWORD = "synthetic-test-password"
QUESTION = "客户甲电站的SUN2000绝缘阻抗低怎么查？"
QUIZ = "哪个选项表示电网频率的单位？\nA. Hz\nB. V"


async def test_document_grant_is_checked_on_search_quiz_and_replay(client, db_session):
    settings = Settings(
        _env_file=None, auth_enabled=True, confirmation_secret="test-secret",
        knowledge_access_enabled=True, privacy_routing_enabled=True,
        approved_remote_payloads=(),
    )
    app.dependency_overrides[get_settings] = lambda: settings
    password = hash_password(PASSWORD)
    for username, role in [("admin", "admin"), ("allowed", "user"), ("other", "user")]:
        db_session.add(UserAccount(username=username, password_hash=password, role=role))
    await db_session.commit()
    rag = RAGService(db_session, settings=settings)
    manual, _, _ = await rag.ingest(
        "synthetic-manual.md", "text/markdown",
        "客户甲电站内部记录：SUN2000 绝缘阻抗低告警，检查直流接线。".encode(),
    )
    bank, _, _ = await rag.ingest(
        "synthetic-题解析.md", "text/markdown",
        "## 测试题\n题目：哪个选项表示电网频率的单位？\n参考答案：Hz。".encode(),
    )

    async def login(username):
        response = await client.post(
            "/auth/login", json={"username": username, "password": PASSWORD}
        )
        assert response.status_code == 200
        return {"X-CSRF-Token": response.json()["csrf_token"]}

    async def question(headers):
        result = await client.post("/input", data={"message": QUESTION}, headers=headers)
        assert result.status_code == 200
        return result.json()["chat"]

    async def quiz(headers):
        result = await client.post(
            "/quiz/analyze", data={"recognized_text": QUIZ}, headers=headers
        )
        assert result.status_code == 200
        return result.json()

    headers = await login("allowed")
    assert not (await question(headers))["citations"]
    assert (await quiz(headers))["status"] == "insufficient_evidence"
    path = f"/admin/documents/{manual.id}/access"
    request = await client.put(path, json={"usernames": ["allowed"]}, headers=headers)
    assert request.status_code == 403

    headers = await login("admin")
    assert (await question(headers))["citations"][0]["document_id"] == manual.id
    for document in (manual, bank):
        changed = await client.put(
            f"/admin/documents/{document.id}/access",
            json={"usernames": ["allowed"]}, headers=headers,
        )
        assert changed.status_code == 200

    headers = await login("allowed")
    headers["X-Request-Id"] = "permission-retry-test"
    granted = await question(headers)
    assert granted["citations"][0]["document_id"] == manual.id
    assert (await quiz(headers))["selected_options"] == ["A"]
    assert (await client.get(f"/sessions/{granted['session_id']}")).status_code == 200
    assert await question(headers) == granted

    headers = await login("other")
    assert not (await question(headers))["citations"]
    assert (await quiz(headers))["status"] == "insufficient_evidence"

    headers = await login("admin")
    assert (await client.put(path, json={"usernames": []}, headers=headers)).status_code == 200
    headers = await login("allowed")
    assert not (await question(headers))["citations"]
    assert (await client.get(f"/sessions/{granted['session_id']}")).status_code == 403
    continued = await client.post(
        "/input", data={"message": "把刚才的答案总结一下", "session_id": granted["session_id"]},
        headers=headers,
    )
    assert continued.status_code == 403
    refused = await client.post(
        "/input", data={"message": QUESTION},
        headers={**headers, "X-Request-Id": "permission-retry-test"},
    )
    assert refused.status_code == 403

"""PostgreSQL + Redis 集成测试。

本地默认跳过；GitHub Actions 会启动 postgres/redis service 并设置：
    TEST_DATABASE_URL, TEST_REDIS_URL
需要可丢弃的测试数据库（名称包含 test），测试会先 DROP 所有业务表。
"""
from __future__ import annotations

import asyncio
import json
import os
import uuid

import asyncpg
import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.database import SCHEMA_SQL
from app.main import app
from app.routers import chat_ws
from app.services.deepseek import StreamEvent

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_INTEGRATION") != "1",
    reason="需要 TEST_DATABASE_URL 指向可丢弃的 PostgreSQL 测试库",
)


@pytest.fixture(scope="module")
def client():
    if "test" not in settings.database_url.lower():
        pytest.skip("TEST_DATABASE_URL 必须指向名称包含 test 的数据库")

    async def reset_database() -> None:
        conn = await asyncpg.connect(settings.database_url)
        try:
            await conn.execute(
                "DROP TABLE IF EXISTS usage_logs, api_keys, messages, chat_sessions, users CASCADE"
            )
        finally:
            await conn.close()

    asyncio.run(reset_database())
    with TestClient(app) as test_client:
        yield test_client


def login(client: TestClient, username: str, password: str) -> str:
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    return response.json()["access_token"]


@pytest.fixture(scope="module")
def admin_headers(client: TestClient) -> dict:
    token = login(
        client,
        os.environ.get("ADMIN_USERNAME", "admin"),
        os.environ.get("ADMIN_PASSWORD", "Test-Admin-123456"),
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(scope="module")
def member(client: TestClient, admin_headers: dict) -> dict:
    username = f"pytest_{uuid.uuid4().hex[:8]}"
    password = "Member-123456"
    response = client.post(
        "/api/admin/users",
        headers=admin_headers,
        json={"username": username, "password": password, "role": "member"},
    )
    assert response.status_code == 201, response.text
    user = response.json()
    return {"id": user["id"], "username": username, "password": password}


@pytest.fixture(scope="module")
def member_headers(client: TestClient, member: dict) -> dict:
    token = login(client, member["username"], member["password"])
    return {"Authorization": f"Bearer {token}"}


def test_admin_user_management(client: TestClient, admin_headers: dict, member: dict) -> None:
    users = client.get("/api/admin/users", headers=admin_headers)
    assert users.status_code == 200
    assert users.json()["total"] >= 2
    assert any(item["username"] == member["username"] for item in users.json()["items"])

    stats = client.get("/api/admin/stats", headers=admin_headers)
    assert stats.status_code == 200
    assert stats.json()["users_total"] >= 2
    assert len(stats.json()["daily_usage"]) == 7

    forbidden = client.get("/api/admin/users", headers={"Authorization": "Bearer invalid"})
    assert forbidden.status_code == 401


def test_websocket_chat_persists_and_exports(
    client: TestClient, member_headers: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    create = client.post("/api/sessions", headers=member_headers)
    assert create.status_code == 201, create.text
    session_id = create.json()["id"]

    async def fake_config(user_id, *, row=None):
        from app.services.ai_config import AIConfig

        return AIConfig(
            configured=True,
            source="user",
            base_url="https://api.deepseek.com",
            api_key="sk-test",
            key_hint="…test",
            model_chat="deepseek-chat",
            model_reasoner="deepseek-reasoner",
            context_window=128000,
            max_output_tokens=8192,
            temperature=1.0,
        )

    async def fake_stream(history, *, mode="chat", config=None):
        assert history[-1]["role"] == "user"
        assert mode == "chat"
        assert config is not None
        yield StreamEvent(content="**你好**，")
        yield StreamEvent(content="这是集成测试回复。")
        yield StreamEvent(
            usage={"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20}
        )

    monkeypatch.setattr(chat_ws, "get_ai_config", fake_config)
    monkeypatch.setattr(chat_ws, "stream_completion", fake_stream)

    token = member_headers["Authorization"].split(" ", 1)[1]
    events: list[dict] = []
    with client.websocket_connect(f"/ws/chat?token={token}") as websocket:
        ready = websocket.receive_json()
        assert ready["type"] == "ready"
        websocket.send_json(
            {
                "type": "chat",
                "session_id": session_id,
                "content": "请回复一条测试消息",
                "client_id": "pytest-client",
            }
        )
        while True:
            event = websocket.receive_json()
            events.append(event)
            if event["type"] == "assistant_done":
                break
            if event["type"] == "error":
                pytest.fail(f"WebSocket 返回错误：{event}")

    deltas = "".join(event["content"] for event in events if event["type"] == "delta")
    assert deltas == "**你好**，这是集成测试回复。"
    done = events[-1]
    assert done["status"] == "complete"
    assert done["message"]["content"] == deltas
    assert done["message"]["usage"]["total_tokens"] == 20

    messages = client.get(f"/api/sessions/{session_id}/messages", headers=member_headers)
    assert messages.status_code == 200
    items = messages.json()["items"]
    assert [item["role"] for item in items] == ["user", "assistant"]
    assert items[1]["content"] == deltas
    assert items[1]["status"] == "complete"

    exported = client.get(f"/api/sessions/{session_id}/export?format=json", headers=member_headers)
    assert exported.status_code == 200
    assert exported.json()["session"]["id"] == session_id
    assert exported.json()["messages"][1]["content"] == deltas
    markdown = client.get(
        f"/api/sessions/{session_id}/export?format=markdown", headers=member_headers
    )
    assert markdown.status_code == 200
    assert "这是集成测试回复" in markdown.text

    renamed = client.patch(
        f"/api/sessions/{session_id}",
        headers=member_headers,
        json={"title": "集成测试会话"},
    )
    assert renamed.status_code == 200
    assert renamed.json()["title"] == "集成测试会话"

    deleted = client.delete(f"/api/sessions/{session_id}", headers=member_headers)
    assert deleted.status_code == 200
    hidden = client.get("/api/sessions", headers=member_headers)
    assert all(item["id"] != session_id for item in hidden.json())
    restored = client.post(f"/api/sessions/{session_id}/restore", headers=member_headers)
    assert restored.status_code == 200
    assert restored.json()["title"] == "集成测试会话"
    assert restored.json()["message_count"] == 2


def test_api_key_lifecycle(client: TestClient, member_headers: dict) -> None:
    created = client.post("/api/keys", headers=member_headers, json={"name": "pytest-key"})
    assert created.status_code == 201, created.text
    payload = created.json()
    assert payload["key"].startswith("sk-chat-")
    key_id = payload["id"]

    me = client.get("/api/auth/me", headers={"Authorization": f"Bearer {payload['key']}"})
    assert me.status_code == 200

    keys = client.get("/api/keys", headers=member_headers)
    assert keys.status_code == 200
    assert any(item["id"] == key_id for item in keys.json())

    revoked = client.delete(f"/api/keys/{key_id}", headers=member_headers)
    assert revoked.status_code == 200
    after = client.get("/api/auth/me", headers={"Authorization": f"Bearer {payload['key']}"})
    assert after.status_code == 401


def test_reasoner_progress_with_file_attachment(
    client: TestClient, member_headers: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = client.post("/api/sessions", headers=member_headers, json={"mode": "reasoner"})
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]
    assert created.json()["mode"] == "reasoner"

    extracted = client.post(
        "/api/files/extract",
        headers=member_headers,
        files={"file": ("brief.txt", "项目代号 Dreikanter\n预算 42 万".encode(), "text/plain")},
    )
    assert extracted.status_code == 200, extracted.text
    file_text = extracted.json()["text"]
    assert "Dreikanter" in file_text

    async def fake_config(user_id, *, row=None):
        from app.services.ai_config import AIConfig

        return AIConfig(
            configured=True,
            source="user",
            base_url="https://api.deepseek.com",
            api_key="sk-test",
            key_hint="…test",
            model_chat="deepseek-chat",
            model_reasoner="deepseek-reasoner",
            context_window=128000,
            max_output_tokens=65536,
            temperature=1.0,
        )

    async def fake_stream(history, *, mode="chat", config=None):
        assert mode == "reasoner"
        assert "[附件：brief.txt]" in history[-1]["content"]
        assert "预算 42 万" in history[-1]["content"]
        yield StreamEvent(reasoning="先确认项目代号。")
        yield StreamEvent(reasoning="再核对预算。")
        yield StreamEvent(content="项目代号是 Dreikanter，预算 42 万。")
        yield StreamEvent(usage={"prompt_tokens": 20, "completion_tokens": 12, "total_tokens": 32})

    monkeypatch.setattr(chat_ws, "get_ai_config", fake_config)
    monkeypatch.setattr(chat_ws, "stream_completion", fake_stream)
    token = member_headers["Authorization"].split(" ", 1)[1]
    events: list[dict] = []
    with client.websocket_connect(f"/ws/chat?token={token}") as websocket:
        assert websocket.receive_json()["type"] == "ready"
        websocket.send_json(
            {
                "type": "chat",
                "session_id": session_id,
                "content": "",
                "mode": "reasoner",
                "client_id": "pytest-reasoner",
                "attachments": [
                    {
                        "name": "brief.txt",
                        "size": len(file_text.encode()),
                        "mime": "text/plain",
                        "text": file_text,
                    }
                ],
            }
        )
        while True:
            event = websocket.receive_json()
            events.append(event)
            if event["type"] == "assistant_done":
                break
            if event["type"] == "error":
                pytest.fail(f"WebSocket 返回错误：{event}")

    reasoning = "".join(e["content"] for e in events if e["type"] == "reasoning_delta")
    assert reasoning == "先确认项目代号。再核对预算。"
    assert any(e["type"] == "reasoning_done" for e in events)
    done = events[-1]
    assert done["status"] == "complete"
    assert done["message"]["reasoning"] == reasoning
    assert done["message"]["mode"] == "reasoner"

    history = client.get(f"/api/sessions/{session_id}/messages", headers=member_headers)
    assert history.status_code == 200
    items = history.json()["items"]
    user_message = next(item for item in items if item["role"] == "user")
    assistant_message = next(item for item in items if item["role"] == "assistant")
    assert user_message["attachments"][0]["name"] == "brief.txt"
    assert assistant_message["reasoning"] == reasoning


def test_import_deepseek_conversation(client: TestClient, member_headers: dict) -> None:
    payload = {
        "conversations": [
            {
                "title": "导入的官方对话",
                "messages": [
                    {"role": "user", "content": "第一个问题"},
                    {
                        "role": "assistant",
                        "content": "第一个回答",
                        "reasoning_content": "这是思考过程",
                    },
                ],
            }
        ]
    }
    imported = client.post(
        "/api/imports/deepseek",
        headers=member_headers,
        files={
            "file": (
                "deepseek-export.json",
                json.dumps(payload, ensure_ascii=False).encode(),
                "application/json",
            )
        },
    )
    assert imported.status_code == 200, imported.text
    data = imported.json()
    assert data["imported_sessions"] == 1
    assert data["imported_messages"] == 2
    assert data["continue_session_id"] in data["session_ids"]
    imported_session = client.get(
        f"/api/sessions/{data['continue_session_id']}", headers=member_headers
    )
    assert imported_session.status_code == 200
    assert imported_session.json()["message_count"] == 2

    messages = client.get(
        f"/api/sessions/{data['continue_session_id']}/messages", headers=member_headers
    )
    assert messages.status_code == 200
    items = messages.json()["items"]
    assert [item["content"] for item in items] == ["第一个问题", "第一个回答"]
    assert items[1]["reasoning"] == "这是思考过程"
    assert items[1]["mode"] == "reasoner"


def test_legacy_schema_migration_and_message_counts() -> None:
    if "test" not in settings.database_url.lower():
        pytest.skip("TEST_DATABASE_URL 必须指向名称包含 test 的数据库")
    schema = f"migration_{uuid.uuid4().hex[:12]}"

    async def run() -> None:
        conn = await asyncpg.connect(settings.database_url)
        try:
            await conn.execute(f'CREATE SCHEMA "{schema}"')
            await conn.execute(f'SET search_path TO "{schema}"')
            await conn.execute(
                """
                CREATE TABLE users (
                    id BIGSERIAL PRIMARY KEY,
                    username VARCHAR(64) NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL,
                    role VARCHAR(16) NOT NULL DEFAULT 'member',
                    is_active BOOLEAN NOT NULL DEFAULT TRUE,
                    token_version INTEGER NOT NULL DEFAULT 0,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    last_login_at TIMESTAMPTZ
                );
                CREATE TABLE chat_sessions (
                    id BIGSERIAL PRIMARY KEY,
                    user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    title VARCHAR(200) NOT NULL DEFAULT '新对话',
                    mode VARCHAR(16) NOT NULL DEFAULT 'chat',
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    is_deleted BOOLEAN NOT NULL DEFAULT FALSE
                );
                CREATE TABLE messages (
                    id BIGSERIAL PRIMARY KEY,
                    session_id BIGINT NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
                    role VARCHAR(16) NOT NULL,
                    content TEXT NOT NULL DEFAULT '',
                    reasoning TEXT NOT NULL DEFAULT '',
                    mode VARCHAR(16) NOT NULL DEFAULT 'chat',
                    attachments JSONB,
                    parent_id BIGINT REFERENCES messages(id) ON DELETE SET NULL,
                    status VARCHAR(16) NOT NULL DEFAULT 'complete',
                    usage JSONB,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                INSERT INTO users (username, password_hash) VALUES ('legacy', 'x');
                INSERT INTO chat_sessions (user_id, title) VALUES (1, 'legacy');
                INSERT INTO messages (session_id, role, content) VALUES
                    (1, 'user', 'one'), (1, 'assistant', 'two');
                """
            )
            await conn.execute(SCHEMA_SQL)
            assert await conn.fetchval("SELECT message_count FROM chat_sessions WHERE id = 1") == 2
            await conn.execute("INSERT INTO messages (session_id, role, content) VALUES (1, 'user', 'three')")
            assert await conn.fetchval("SELECT message_count FROM chat_sessions WHERE id = 1") == 3
            await conn.execute("DELETE FROM messages WHERE session_id = 1 AND role = 'assistant'")
            assert await conn.fetchval("SELECT message_count FROM chat_sessions WHERE id = 1") == 2
            await conn.execute(
                "INSERT INTO messages (session_id, role, content, status) VALUES (1, 'assistant', 'partial', 'streaming')"
            )
            await conn.execute(SCHEMA_SQL)
            assert await conn.fetchval("SELECT status FROM messages WHERE content = 'partial'") == "error"
        finally:
            await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await conn.close()

    asyncio.run(run())

"""不依赖数据库的核心逻辑测试。"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.deps import CurrentUser
from app.models import RegisterRequest
from app.routers import chat_ws
from app.security import (
    PasswordPolicyError,
    create_access_token,
    decode_access_token,
    generate_api_key,
    hash_api_key,
    hash_password,
    validate_password_policy,
    verify_password,
)
from app.serializers import message_public, session_public, user_public
from app.services.ai_config import AIConfig
from app.services.deepseek import (
    DeepSeekError,
    build_context,
    close_http_client,
    deepseek_configured,
    estimate_tokens,
    get_client,
    get_http_client,
    load_history,
    trim_history,
)
from app.services.rate_limit import (
    QuotaExceeded,
    _local_counts,
    _local_session_locks,
    _pending_quota_refunds,
    _session_lock_backends,
    acquire_session_lock,
    consume_daily_quota,
    peek_daily_quota,
    refund_daily_quota,
    release_session_lock,
    renew_session_lock,
    role_limit,
)


def test_password_hash_and_policy() -> None:
    hashed = hash_password("Hello-123456")
    assert verify_password("Hello-123456", hashed)
    assert not verify_password("wrong-password", hashed)
    with pytest.raises(PasswordPolicyError):
        validate_password_policy("short")
    with pytest.raises(PasswordPolicyError):
        validate_password_policy("onlyletters")
    with pytest.raises(Exception):
        RegisterRequest(username="alice", password="onlyletters", role="member")


def test_jwt_contains_version_and_expiry() -> None:
    token, expires, jti = create_access_token(7, "member", token_version=3)
    payload = decode_access_token(token)
    assert payload["sub"] == "7"
    assert payload["role"] == "member"
    assert payload["ver"] == 3
    assert payload["jti"] == jti
    assert abs((expires - datetime.now(timezone.utc)).days - 30) <= 1


def test_api_key_is_hashed_not_recoverable() -> None:
    plaintext, prefix, digest = generate_api_key()
    assert plaintext.startswith("sk-chat-")
    assert plaintext.startswith(prefix)
    assert hash_api_key(plaintext) == digest
    assert len(digest) == 64
    assert plaintext not in digest


def test_daily_quota_local_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "guest_daily_limit", 2)
    asyncio.run(_quota_tests())


async def _quota_tests() -> None:
    _local_counts.clear()
    admin_quota = await consume_daily_quota(9001, "admin")
    assert admin_quota.limit is None
    assert admin_quota.remaining is None
    await consume_daily_quota(9002, "guest")
    await consume_daily_quota(9002, "guest")
    with pytest.raises(QuotaExceeded):
        await consume_daily_quota(9002, "guest")
    quota = await peek_daily_quota(9002, "guest")
    assert quota.used == 3
    assert quota.remaining == 0
    assert role_limit("member") == 1000
    assert role_limit("guest") == 2


def test_context_trimming_keeps_recent_messages() -> None:
    history = [
        {"role": "user", "content": "a" * 100},
        {"role": "assistant", "content": "b" * 100},
        {"role": "user", "content": "current question"},
    ]
    trimmed, dropped = trim_history(history, 150)
    assert len(trimmed) == 2
    assert trimmed[-1]["content"] == "current question"
    assert dropped == 1
    context = build_context(history)
    assert context.messages[0]["role"] == "system"
    assert context.messages[-1]["role"] == "user"


def test_serializers() -> None:
    record = {
        "id": 1,
        "session_id": 2,
        "role": "assistant",
        "content": "hi",
        "parent_id": 1,
        "status": "complete",
        "created_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
        "usage": {"total_tokens": 3},
    }
    public = message_public(record)
    assert public["created_at"].endswith("Z")
    assert public["usage"]["total_tokens"] == 3
    session = session_public(
        {
            "id": 2,
            "title": "t",
            "created_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
            "updated_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
            "message_count": 4,
            "last_message": "x" * 300,
            "is_deleted": False,
        }
    )
    assert len(session["last_message"]) == 160
    user = user_public(
        {
            "id": 1,
            "username": "alice",
            "role": "member",
            "is_active": True,
            "created_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
            "last_login_at": None,
        }
    )
    assert user["username"] == "alice"


def test_openapi_and_health_without_database() -> None:
    from app.main import app

    schema = app.openapi()
    assert len(schema["paths"]) >= 26
    assert "/api/auth/login" in schema["paths"]
    assert "/api/admin/users" in schema["paths"]

    client = TestClient(app)
    version = client.get("/api/version")
    assert version.status_code == 200
    assert version.headers["x-content-type-options"] == "nosniff"
    health = client.get("/api/health")
    assert health.status_code == 503
    assert health.json()["database"] is False


def test_placeholder_deepseek_key_is_not_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "deepseek_api_key", "sk-please-replace-me")
    assert deepseek_configured() is False
    monkeypatch.setattr(settings, "deepseek_api_key", "")
    assert deepseek_configured() is False
    monkeypatch.setattr(settings, "deepseek_api_key", "sk-real-looking-key")
    assert deepseek_configured() is True


def _config(*, model: str = "deepseek-chat", window: int = 128_000) -> AIConfig:
    return AIConfig(
        configured=True,
        source="user",
        base_url="https://api.deepseek.com",
        api_key="sk-test",
        key_hint="…test",
        model_chat=model,
        model_reasoner=model,
        context_window=window,
        max_output_tokens=8_192,
        temperature=1.0,
    )


def test_token_estimation_matches_reference_rules() -> None:
    assert estimate_tokens("") == 1
    assert estimate_tokens("abc") == 1
    assert estimate_tokens("中文abc") == 3
    assert estimate_tokens("한かな") == 3


def test_context_window_is_mode_specific_and_oversized_input_is_rejected() -> None:
    config = _config(window=2_000_000)
    assert build_context([], mode="chat", config=config).context_window == 131_072
    local = _config(model="local/test", window=2_000_000)
    assert build_context([], mode="chat", config=local).context_window == 32_768
    with pytest.raises(DeepSeekError) as exc:
        build_context([{"role": "user", "content": "a" * 500_000}], config=config)
    assert exc.value.code == "context_too_long"


def test_cached_token_counts_are_not_sent_to_model() -> None:
    context = build_context(
        [{"role": "user", "content": "hello", "_tokens": 2}],
        config=_config(),
    )
    assert context.estimated_tokens > 2
    assert all("_tokens" not in message for message in context.messages)


def test_history_loading_is_bounded_and_selects_only_needed_columns() -> None:
    class Pool:
        def __init__(self) -> None:
            self.calls: list[tuple[str, tuple]] = []

        async def fetch(self, query: str, *args) -> list[dict]:
            self.calls.append((query, args))
            after_id, limit = args[1], args[2]
            return [
                {"id": index, "role": "user", "content": "a" * 100, "attachments": None}
                for index in range(after_id, max(after_id - limit, 0), -1)
            ]

    pool = Pool()

    async def run() -> list[dict]:
        return await load_history(
            pool,
            123,
            10_000,
            mode="chat",
            config=_config(window=8_192),
            batch_size=64,
        )

    history = asyncio.run(run())
    assert 0 < len(history) < 1_000
    assert len(pool.calls) < 16
    assert all("SELECT id, role, content, attachments" in query for query, _ in pool.calls)
    assert all("SELECT *" not in query for query, _ in pool.calls)
    assert history[-1]["role"] == "user"


def test_model_clients_share_one_http_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "model_http_trust_env", False)
    first = get_client("sk-test-one", "https://example.com/v1")
    second = get_client("sk-test-two", "https://example.com/v1")
    assert first._client is second._client
    asyncio.run(close_http_client())


def test_invalid_proxy_environment_falls_back_to_direct(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "model_http_trust_env", True)
    monkeypatch.setenv("NO_PROXY", "localhost,[::1],::1")
    client = get_http_client()
    assert client._trust_env is False
    asyncio.run(close_http_client())


def test_quota_refund_and_owner_checked_lock_renewal() -> None:
    from app.services import rate_limit

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(rate_limit, "get_redis", lambda: None)
    monkeypatch.setattr(settings, "guest_daily_limit", 2)
    _local_counts.clear()

    async def run() -> None:
        quota = await consume_daily_quota(9100, "guest")
        assert quota.used == 1
        await refund_daily_quota(quota)
        assert (await peek_daily_quota(9100, "guest")).used == 0
        assert await acquire_session_lock(77, "owner", ttl=2)
        assert await renew_session_lock(77, "owner", ttl=2)
        assert not await renew_session_lock(77, "other", ttl=2)
        await release_session_lock(77, "owner")
        assert not await renew_session_lock(77, "owner", ttl=2)

    try:
        asyncio.run(run())
    finally:
        monkeypatch.undo()
        _local_counts.clear()
        _local_session_locks.clear()
        _session_lock_backends.clear()
        _pending_quota_refunds.clear()


def test_redis_reservation_failures_never_fall_back_to_local_state(monkeypatch: pytest.MonkeyPatch) -> None:
    from redis.exceptions import RedisError
    from app.services import rate_limit

    class Pipeline:
        def __init__(self, redis: "Redis") -> None:
            self.redis = redis
            self.key = ""

        def incr(self, key: str) -> None:
            self.key = key

        def expire(self, key: str, ttl: int) -> None:
            return None

        async def execute(self) -> tuple[int, int]:
            self.redis.values[self.key] = self.redis.values.get(self.key, 0) + 1
            return self.redis.values[self.key], 1

    class Redis:
        def __init__(self) -> None:
            self.fail = False
            self.values: dict[str, int] = {}

        def pipeline(self) -> Pipeline:
            return Pipeline(self)

        async def set(self, key: str, value: str, *, nx: bool, ex: int) -> bool:
            if key in self.values:
                return False
            self.values[key] = 1
            return True

        async def eval(self, script: str, numkeys: int, key: str, *args) -> int:
            if self.fail:
                raise RedisError("unavailable")
            if "decrby" in script:
                count = int(args[0])
                refunded = min(self.values.get(key, 0), count)
                self.values[key] = self.values.get(key, 0) - refunded
                return refunded
            if "pexpire" in script:
                return 1 if key in self.values else 0
            if "del" in script:
                self.values.pop(key, None)
                return 1
            current = self.values.get(key, 0)
            if current > 0:
                self.values[key] = current - 1
                return 1
            return 0

        async def get(self, key: str) -> int:
            return self.values.get(key, 0)

    redis = Redis()
    monkeypatch.setattr(rate_limit, "get_redis", lambda: redis)
    monkeypatch.setattr(settings, "guest_daily_limit", 5)
    _local_counts.clear()
    _pending_quota_refunds.clear()
    _session_lock_backends.clear()

    async def run() -> None:
        quota = await consume_daily_quota(9200, "guest")
        redis.fail = True
        await refund_daily_quota(quota)
        assert not _local_counts
        assert sum(_pending_quota_refunds.values()) == 1
        redis.fail = False
        await peek_daily_quota(9200, "guest")
        assert not _pending_quota_refunds

        redis.fail = False
        assert await acquire_session_lock(88, "owner", ttl=2)
        _local_session_locks["chat:lock:88"] = ("other", 9_999_999_999)
        redis.fail = True
        assert not await renew_session_lock(88, "owner", ttl=2)
        assert _local_session_locks["chat:lock:88"][0] == "other"
        redis.fail = False
        await release_session_lock(88, "owner")

    try:
        asyncio.run(run())
    finally:
        _local_counts.clear()
        _local_session_locks.clear()
        _session_lock_backends.clear()
        _pending_quota_refunds.clear()


def test_checkpoint_writes_coalesce_without_blocking_generation() -> None:
    class Pool:
        def __init__(self) -> None:
            self.started = asyncio.Event()
            self.release = asyncio.Event()
            self.snapshots: list[tuple[str, str]] = []

        async def execute(self, query: str, content: str, reasoning: str, message_id: int) -> None:
            self.snapshots.append((content, reasoning))
            self.started.set()
            await self.release.wait()

    pool = Pool()

    async def run() -> None:
        writer = chat_ws._CheckpointWriter(pool, 5, interval=0)
        writer.append(content="first")
        writer.request()
        await pool.started.wait()
        writer.append(content=" second", reasoning="thinking")
        writer.request()
        assert len(pool.snapshots) == 1
        pool.release.set()
        await writer.flush()
        assert writer.content == "first second"
        assert writer.reasoning == "thinking"

    asyncio.run(run())


def test_stop_during_finalization_still_persists_terminal_status(monkeypatch: pytest.MonkeyPatch) -> None:
    finalizing = asyncio.Event()
    started = asyncio.Event()
    release = asyncio.Event()
    persisted: list[tuple[str, str]] = []

    class Pool:
        async def execute(self, *args) -> None:
            return None

    class Socket:
        async def send_text(self, payload: str) -> None:
            started.set()

    async def fake_load_history(*args, **kwargs) -> list[dict]:
        return []

    async def fake_stream(*args, **kwargs):
        from app.services.deepseek import StreamEvent

        yield StreamEvent(content="partial")
        await asyncio.Event().wait()

    async def fake_finalize(self, message_id: int, content: str, status: str, usage, reasoning: str = ""):
        persisted.append((content, status))
        finalizing.set()
        await release.wait()
        return {"id": message_id, "content": content, "status": status}

    async def no_op(*args, **kwargs) -> None:
        return None

    monkeypatch.setattr(chat_ws, "get_pool", lambda: Pool())
    monkeypatch.setattr(chat_ws, "load_history", fake_load_history)
    monkeypatch.setattr(chat_ws, "stream_completion", fake_stream)
    monkeypatch.setattr(chat_ws, "renew_session_lock", no_op)
    monkeypatch.setattr(chat_ws, "release_session_lock", no_op)
    monkeypatch.setattr(chat_ws, "log_usage", no_op)
    monkeypatch.setattr(chat_ws.ChatConnection, "_finalize_message", fake_finalize)
    user = CurrentUser(id=1, username="tester", role="member", is_active=True)
    connection = chat_ws.ChatConnection(Socket(), user)

    async def run() -> None:
        task = asyncio.create_task(
            connection._stream_reply(
                session_id=1,
                user_message_id=2,
                assistant_message_id=3,
                lock_owner="owner",
                mode="chat",
                ai_config=_config(),
            )
        )
        await started.wait()
        task.cancel()
        await finalizing.wait()
        task.cancel()
        release.set()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert persisted == [("partial", "stopped")]

    asyncio.run(run())

"""PostgreSQL 连接池、自动建表与管理员引导。

设计要点：
- 后端本身无状态，所有会话/消息/用户数据均落 PostgreSQL；
- 建表全部使用 IF NOT EXISTS，可安全地在每次启动时执行；
- 额外字段（messages.status / messages.usage / users.last_login_at）通过
  ALTER TABLE ... IF NOT EXISTS 兼容已有数据库的平滑升级。
"""
from __future__ import annotations

import json
import logging

import asyncpg

from .config import settings
from .security import PasswordPolicyError, hash_password, validate_password_policy

logger = logging.getLogger(__name__)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS users (
    id            BIGSERIAL PRIMARY KEY,
    username      VARCHAR(64) NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role          VARCHAR(16) NOT NULL DEFAULT 'member'
                  CHECK (role IN ('admin', 'member', 'guest')),
    is_active     BOOLEAN NOT NULL DEFAULT TRUE,
    token_version INTEGER NOT NULL DEFAULT 0,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_login_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS chat_sessions (
    id         BIGSERIAL PRIMARY KEY,
    user_id    BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title      VARCHAR(200) NOT NULL DEFAULT '新对话',
    mode       VARCHAR(16) NOT NULL DEFAULT 'chat',
    message_count INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    is_deleted BOOLEAN NOT NULL DEFAULT FALSE
);

CREATE TABLE IF NOT EXISTS messages (
    id          BIGSERIAL PRIMARY KEY,
    session_id  BIGINT NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
    role        VARCHAR(16) NOT NULL CHECK (role IN ('user', 'assistant', 'system')),
    content     TEXT NOT NULL DEFAULT '',
    reasoning   TEXT NOT NULL DEFAULT '',
    mode        VARCHAR(16) NOT NULL DEFAULT 'chat',
    attachments JSONB,
    parent_id   BIGINT REFERENCES messages(id) ON DELETE SET NULL,
    status      VARCHAR(16) NOT NULL DEFAULT 'complete',
    usage       JSONB,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS api_keys (
    id           BIGSERIAL PRIMARY KEY,
    user_id      BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name         VARCHAR(100) NOT NULL,
    key_prefix   VARCHAR(24) NOT NULL,
    key_hash     TEXT NOT NULL UNIQUE,
    is_active    BOOLEAN NOT NULL DEFAULT TRUE,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_used_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS usage_logs (
    id                BIGSERIAL PRIMARY KEY,
    user_id           BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind              VARCHAR(16) NOT NULL,
    tokens_prompt     INTEGER NOT NULL DEFAULT 0,
    tokens_completion INTEGER NOT NULL DEFAULT 0,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- V3：用户自带模型密钥与上下文偏好
CREATE TABLE IF NOT EXISTS user_ai_settings (
    user_id             BIGINT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    provider            VARCHAR(32) NOT NULL DEFAULT 'deepseek',
    base_url            TEXT NOT NULL DEFAULT 'https://api.deepseek.com',
    api_key_encrypted   TEXT,
    key_hint            VARCHAR(16) NOT NULL DEFAULT '',
    model_chat          VARCHAR(120) NOT NULL DEFAULT 'deepseek-flash',
    model_reasoner      VARCHAR(120) NOT NULL DEFAULT 'deepseek-v4-pro',
    context_window      INTEGER NOT NULL DEFAULT 1048576,
    max_output_tokens   INTEGER NOT NULL DEFAULT 393216,
    temperature         DOUBLE PRECISION NOT NULL DEFAULT 1.0,
    -- V3.1：多 Provider Key；JSON 中只存加密值、hint 和 base_url
    provider_keys       JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- V3：记忆库（文件 + 可检索文本）
CREATE TABLE IF NOT EXISTS memory_items (
    id          BIGSERIAL PRIMARY KEY,
    user_id     BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title       VARCHAR(255) NOT NULL,
    kind        VARCHAR(32) NOT NULL DEFAULT 'file',
    mime        VARCHAR(200),
    size        BIGINT NOT NULL DEFAULT 0,
    text_chars  INTEGER NOT NULL DEFAULT 0,
    text_content TEXT NOT NULL DEFAULT '',
    storage_path TEXT,
    sha256      VARCHAR(64),
    tags        JSONB NOT NULL DEFAULT '[]'::jsonb,
    folder      VARCHAR(255) NOT NULL DEFAULT '',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS memory_cloud (
    user_id         BIGINT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    base_url        TEXT NOT NULL,
    username        TEXT NOT NULL,
    password_encrypted TEXT NOT NULL,
    remote_path     VARCHAR(255) NOT NULL DEFAULT 'dreikanterbot',
    enabled         BOOLEAN NOT NULL DEFAULT TRUE,
    last_sync_at    TIMESTAMPTZ,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- V3：声明式插件（只提供提示词/模板，不执行第三方代码）
CREATE TABLE IF NOT EXISTS plugins (
    id          BIGSERIAL PRIMARY KEY,
    owner_id    BIGINT REFERENCES users(id) ON DELETE CASCADE,
    plugin_key  VARCHAR(80) NOT NULL,
    name        VARCHAR(120) NOT NULL,
    version     VARCHAR(40) NOT NULL DEFAULT '1.0.0',
    description TEXT NOT NULL DEFAULT '',
    author      VARCHAR(120) NOT NULL DEFAULT '',
    manifest    JSONB NOT NULL,
    install_path TEXT,
    enabled     BOOLEAN NOT NULL DEFAULT TRUE,
    builtin     BOOLEAN NOT NULL DEFAULT FALSE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (owner_id, plugin_key)
);

CREATE INDEX IF NOT EXISTS idx_memory_user_created
    ON memory_items (user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_memory_user_folder
    ON memory_items (user_id, folder);
CREATE INDEX IF NOT EXISTS idx_plugins_owner
    ON plugins (owner_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_sessions_user_updated
    ON chat_sessions (user_id, updated_at DESC) WHERE is_deleted = FALSE;
CREATE INDEX IF NOT EXISTS idx_sessions_user_updated_all
    ON chat_sessions (user_id, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_messages_session_id
    ON messages (session_id, id);
CREATE INDEX IF NOT EXISTS idx_api_keys_user
    ON api_keys (user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_usage_user_created
    ON usage_logs (user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_usage_created
    ON usage_logs (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_users_role
    ON users (role);

-- 兼容旧版本的平滑升级
ALTER TABLE messages ADD COLUMN IF NOT EXISTS status VARCHAR(16) NOT NULL DEFAULT 'complete';
ALTER TABLE messages ADD COLUMN IF NOT EXISTS usage JSONB;
ALTER TABLE messages ADD COLUMN IF NOT EXISTS reasoning TEXT NOT NULL DEFAULT '';
ALTER TABLE messages ADD COLUMN IF NOT EXISTS mode VARCHAR(16) NOT NULL DEFAULT 'chat';
ALTER TABLE messages ADD COLUMN IF NOT EXISTS attachments JSONB;
CREATE INDEX IF NOT EXISTS idx_messages_streaming
    ON messages (id) WHERE status = 'streaming';
ALTER TABLE chat_sessions ADD COLUMN IF NOT EXISTS mode VARCHAR(16) NOT NULL DEFAULT 'chat';
ALTER TABLE users ADD COLUMN IF NOT EXISTS token_version INTEGER NOT NULL DEFAULT 0;
ALTER TABLE users ADD COLUMN IF NOT EXISTS last_login_at TIMESTAMPTZ;
ALTER TABLE users ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();
ALTER TABLE user_ai_settings ADD COLUMN IF NOT EXISTS provider_keys JSONB NOT NULL DEFAULT '{}'::jsonb;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'chat_sessions'
          AND column_name = 'message_count'
    ) THEN
        ALTER TABLE chat_sessions ADD COLUMN message_count INTEGER NOT NULL DEFAULT 0;
        UPDATE chat_sessions s SET message_count = stats.count
        FROM (SELECT session_id, COUNT(*) AS count FROM messages GROUP BY session_id) stats
        WHERE stats.session_id = s.id;
    END IF;
END;
$$;

CREATE OR REPLACE FUNCTION update_chat_session_message_count() RETURNS TRIGGER AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        UPDATE chat_sessions s SET message_count = s.message_count + stats.delta
        FROM (SELECT session_id, COUNT(*) AS delta FROM new_messages GROUP BY session_id) stats
        WHERE s.id = stats.session_id;
    ELSIF TG_OP = 'DELETE' THEN
        UPDATE chat_sessions s SET message_count = GREATEST(s.message_count - stats.delta, 0)
        FROM (SELECT session_id, COUNT(*) AS delta FROM old_messages GROUP BY session_id) stats
        WHERE s.id = stats.session_id;
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_messages_session_count_insert ON messages;
CREATE TRIGGER trg_messages_session_count_insert
AFTER INSERT ON messages
REFERENCING NEW TABLE AS new_messages
FOR EACH STATEMENT EXECUTE FUNCTION update_chat_session_message_count();

DROP TRIGGER IF EXISTS trg_messages_session_count_delete ON messages;
CREATE TRIGGER trg_messages_session_count_delete
AFTER DELETE ON messages
REFERENCING OLD TABLE AS old_messages
FOR EACH STATEMENT EXECUTE FUNCTION update_chat_session_message_count();

UPDATE messages SET status = 'error' WHERE status = 'streaming';
"""

_pool: asyncpg.Pool | None = None


async def _init_connection(conn: asyncpg.Connection) -> None:
    """让 asyncpg 自动把 JSON/JSONB 转成 Python 对象，而不是字符串。"""
    for type_name in ("json", "jsonb"):
        await conn.set_type_codec(
            type_name,
            encoder=json.dumps,
            decoder=json.loads,
            schema="pg_catalog",
        )


async def init_db() -> None:
    global _pool
    if _pool is not None:
        return

    _pool = await asyncpg.create_pool(
        dsn=settings.database_url,
        min_size=settings.db_pool_min_size,
        max_size=settings.db_pool_max_size,
        command_timeout=60,
        init=_init_connection,
    )
    async with _pool.acquire() as conn:
        await conn.execute(SCHEMA_SQL)
        await _seed_admin(conn)
    logger.info("PostgreSQL 连接池已就绪（池大小 %s-%s）", settings.db_pool_min_size, settings.db_pool_max_size)


async def _seed_admin(conn: asyncpg.Connection) -> None:
    """首次启动时按环境变量创建管理员；不会覆盖已存在的管理员。"""
    has_admin = await conn.fetchval(
        "SELECT EXISTS(SELECT 1 FROM users WHERE role = 'admin' AND is_active = TRUE)"
    )
    if has_admin:
        return
    if not settings.admin_password:
        logger.warning(
            "users 表尚无管理员，但 ADMIN_PASSWORD 为空。"
            "请设置 ADMIN_PASSWORD 后重启，或使用 /api/auth/bootstrap 创建管理员。"
        )
        return

    username = settings.admin_username.strip().lower()
    if not username:
        logger.warning("ADMIN_USERNAME 为空，跳过管理员初始化")
        return
    try:
        validate_password_policy(settings.admin_password)
    except PasswordPolicyError as exc:
        raise RuntimeError(f"ADMIN_PASSWORD 不符合密码策略：{exc}") from exc

    existing = await conn.fetchrow("SELECT id FROM users WHERE username = $1", username)
    if existing:
        await conn.execute(
            "UPDATE users SET role = 'admin', is_active = TRUE, updated_at = NOW() WHERE id = $1",
            existing["id"],
        )
        logger.warning("已存在用户 %s，已将其提升为管理员（请尽快修改密码）", username)
        return

    await conn.execute(
        """
        INSERT INTO users (username, password_hash, role, is_active)
        VALUES ($1, $2, 'admin', TRUE)
        """,
        username,
        hash_password(settings.admin_password),
    )
    logger.warning("已根据环境变量创建管理员账号：%s（请登录后立即修改密码）", username)


def get_pool() -> asyncpg.Pool:
    if _pool is None:
        raise RuntimeError("数据库连接池尚未初始化")
    return _pool


async def close_db() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


async def db_healthy() -> bool:
    try:
        async with get_pool().acquire() as conn:
            return await conn.fetchval("SELECT 1") == 1
    except Exception:  # noqa: BLE001 - 健康检查不应抛出
        return False

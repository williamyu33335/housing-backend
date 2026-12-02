-- =====================================================================
-- V10.0 账号 / 会话 / 消息（手工建表用；后端也会自动建，幂等）
-- 跑法：psql -h <host> -U <user> -d <db> -f migrate_v10.0_accounts.sql
-- =====================================================================
CREATE TABLE IF NOT EXISTS app_users (
    id            BIGSERIAL PRIMARY KEY,
    username      TEXT NOT NULL UNIQUE,
    nickname      TEXT,
    password_hash TEXT NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_login    TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS app_sessions (
    token      TEXT PRIMARY KEY,
    user_id    BIGINT NOT NULL REFERENCES app_users(id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_app_sessions_user ON app_sessions (user_id);

CREATE TABLE IF NOT EXISTS app_messages (
    id         BIGSERIAL PRIMARY KEY,
    thread     TEXT NOT NULL DEFAULT 'general',
    user_id    BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    from_name  TEXT,
    text       TEXT NOT NULL,
    client_id  TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_app_messages_thread ON app_messages (thread, id);

-- 市场调研：登录用户只关联内部数字 id（如 u12），不存用户名
ALTER TABLE user_profiles ADD COLUMN IF NOT EXISTS account_ref TEXT;

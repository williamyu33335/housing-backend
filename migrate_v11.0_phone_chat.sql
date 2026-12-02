-- =====================================================================
-- V11.0 手机号账号 + 验证码 + 一对一聊天 + 系统通知
-- 说明：后端首次调用相关接口会自动建（幂等），这里只是手工迁移版本。
-- 跑法：psql -h <host> -U <user> -d <db> -f migrate_v11.0_phone_chat.sql
-- =====================================================================
ALTER TABLE app_users ADD COLUMN IF NOT EXISTS phone TEXT;
ALTER TABLE app_users ADD COLUMN IF NOT EXISTS email TEXT;
ALTER TABLE app_users ALTER COLUMN username DROP NOT NULL;
ALTER TABLE app_users ALTER COLUMN password_hash DROP NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_app_users_phone ON app_users (phone);
CREATE UNIQUE INDEX IF NOT EXISTS uq_app_users_email ON app_users (email);

-- 公共大厅删除（产品上不做这个功能，留着只会生 bug）
DROP TABLE IF EXISTS app_messages;

CREATE TABLE IF NOT EXISTS app_sms_codes (
    id          BIGSERIAL PRIMARY KEY,
    phone       TEXT NOT NULL,
    scene       TEXT NOT NULL DEFAULT 'login',
    code_hash   TEXT NOT NULL,
    attempts    SMALLINT NOT NULL DEFAULT 0,
    expires_at  TIMESTAMPTZ NOT NULL,
    consumed_at TIMESTAMPTZ,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_app_sms_phone ON app_sms_codes (phone, created_at DESC);

CREATE TABLE IF NOT EXISTS app_conversations (
    id         BIGSERIAL PRIMARY KEY,
    user_a     BIGINT NOT NULL REFERENCES app_users(id) ON DELETE CASCADE,
    user_b     BIGINT NOT NULL REFERENCES app_users(id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (user_a, user_b)
);

CREATE TABLE IF NOT EXISTS app_chat_messages (
    id              BIGSERIAL PRIMARY KEY,
    conversation_id BIGINT NOT NULL REFERENCES app_conversations(id) ON DELETE CASCADE,
    from_user       BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    text            TEXT NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    read_at         TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_chat_msgs_conv ON app_chat_messages (conversation_id, id);

CREATE TABLE IF NOT EXISTS app_notifications (
    id         BIGSERIAL PRIMARY KEY,
    user_id    BIGINT NOT NULL REFERENCES app_users(id) ON DELETE CASCADE,
    title      TEXT,
    body       TEXT,
    kind       TEXT DEFAULT 'system',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    read_at    TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_app_notif_user ON app_notifications (user_id, id);

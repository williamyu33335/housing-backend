-- =====================================================================
-- V14.0 社交层：个人资料 / 头像 / 群聊 / 消息类型 / 聊天媒体 / 浏览收藏记录
-- ---------------------------------------------------------------------
-- 跑法（Neon）：
--   psql "<DATABASE_URL>" -f migrate_v14.0_social.sql
-- 也可以在 backend 里让 _ensure_auth 自动建（幂等），但手工跑一次更保险。
--
-- 只增不删：
--   · app_conversations 仍然保留 user_a/user_b，群聊时 user_b 为 NULL；
--   · app_chat_messages.text 保持 NOT NULL，非文本消息写摘要（如 [图片]）；
--   · 旧的一对一会话会自动补进 app_chat_members，老数据不用回填代码。
-- =====================================================================

-- ---------- 1. 个人资料 ----------
ALTER TABLE app_users ADD COLUMN IF NOT EXISTS bio TEXT;
ALTER TABLE app_users ADD COLUMN IF NOT EXISTS city TEXT;
ALTER TABLE app_users ADD COLUMN IF NOT EXISTS avatar_updated_at TIMESTAMPTZ;

CREATE TABLE IF NOT EXISTS app_user_avatars (
    user_id    BIGINT PRIMARY KEY REFERENCES app_users(id) ON DELETE CASCADE,
    mime       TEXT NOT NULL,
    bytes      BYTEA NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ---------- 2. 会话：direct / group ----------
ALTER TABLE app_conversations ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'direct';
ALTER TABLE app_conversations ADD COLUMN IF NOT EXISTS title TEXT;
ALTER TABLE app_conversations ADD COLUMN IF NOT EXISTS avatar_media_id BIGINT;
ALTER TABLE app_conversations ALTER COLUMN user_b DROP NOT NULL;

-- 旧的 UNIQUE(user_a,user_b) 会让群聊（user_b=NULL）互相冲突，换成部分唯一索引
ALTER TABLE app_conversations DROP CONSTRAINT IF EXISTS app_conversations_user_a_user_b_key;
CREATE UNIQUE INDEX IF NOT EXISTS uq_conv_direct
    ON app_conversations (user_a, user_b) WHERE kind = 'direct';

CREATE TABLE IF NOT EXISTS app_chat_members (
    conversation_id BIGINT NOT NULL REFERENCES app_conversations(id) ON DELETE CASCADE,
    user_id         BIGINT NOT NULL REFERENCES app_users(id) ON DELETE CASCADE,
    role            TEXT NOT NULL DEFAULT 'member',
    joined_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_read_id    BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (conversation_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_chat_members_user ON app_chat_members (user_id);

-- 老的一对一会话补成员（幂等）
INSERT INTO app_chat_members (conversation_id, user_id, role)
SELECT id, user_a, 'owner' FROM app_conversations WHERE kind = 'direct'
ON CONFLICT DO NOTHING;
INSERT INTO app_chat_members (conversation_id, user_id, role)
SELECT id, user_b, 'member' FROM app_conversations
 WHERE kind = 'direct' AND user_b IS NOT NULL
ON CONFLICT DO NOTHING;

-- ---------- 3. 消息：类型 / 负载 / 媒体 ----------
ALTER TABLE app_chat_messages ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'text';
ALTER TABLE app_chat_messages ADD COLUMN IF NOT EXISTS payload JSONB;
ALTER TABLE app_chat_messages ADD COLUMN IF NOT EXISTS media_id BIGINT;

CREATE TABLE IF NOT EXISTS app_chat_media (
    id              BIGSERIAL PRIMARY KEY,
    conversation_id BIGINT NOT NULL REFERENCES app_conversations(id) ON DELETE CASCADE,
    uploader_id     BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    kind            TEXT NOT NULL,          -- image | voice
    mime            TEXT NOT NULL,
    bytes           BYTEA NOT NULL,
    width           INT,
    height          INT,
    duration_ms     INT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_chat_media_conv ON app_chat_media (conversation_id, id);

-- ---------- 4. 浏览 / 收藏 / 推演记录 ----------
CREATE TABLE IF NOT EXISTS app_user_records (
    id         BIGSERIAL PRIMARY KEY,
    user_id    BIGINT NOT NULL REFERENCES app_users(id) ON DELETE CASCADE,
    kind       TEXT NOT NULL,               -- view | fav | sim
    ref        TEXT NOT NULL,               -- 房源 key；推演用时间戳串
    payload    JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (user_id, kind, ref)
);
CREATE INDEX IF NOT EXISTS idx_user_records_recent
    ON app_user_records (user_id, kind, updated_at DESC);

-- ---------- 5. 群公告（V14.1） ----------
ALTER TABLE app_conversations ADD COLUMN IF NOT EXISTS notice TEXT;

-- ---------- 6. 群码（V14.2） ----------
ALTER TABLE app_conversations ADD COLUMN IF NOT EXISTS code TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS uq_conv_code ON app_conversations (code) WHERE code IS NOT NULL;
-- 老群补一个 6 位群码（只补群聊）
UPDATE app_conversations SET code = lpad((100000 + floor(random() * 899999))::int::text, 6, '0')
 WHERE kind = 'group' AND code IS NULL;

-- ---------- 7. 入群申请（V14.3） ----------
CREATE TABLE IF NOT EXISTS app_group_join_requests (
    id              BIGSERIAL PRIMARY KEY,
    conversation_id BIGINT NOT NULL REFERENCES app_conversations(id) ON DELETE CASCADE,
    user_id         BIGINT NOT NULL REFERENCES app_users(id) ON DELETE CASCADE,
    status          TEXT NOT NULL DEFAULT 'pending',   -- pending | approved | rejected
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (conversation_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_group_req_pending
    ON app_group_join_requests (conversation_id, status, created_at DESC);

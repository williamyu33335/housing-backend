-- V14.8：聊天媒体从数据库 bytea 迁到对象存储
ALTER TABLE app_chat_media ADD COLUMN IF NOT EXISTS object_key TEXT;
ALTER TABLE app_chat_media ADD COLUMN IF NOT EXISTS size_bytes BIGINT;
ALTER TABLE app_chat_media ALTER COLUMN bytes DROP NOT NULL;
CREATE INDEX IF NOT EXISTS idx_chat_media_object
    ON app_chat_media (object_key) WHERE object_key IS NOT NULL;

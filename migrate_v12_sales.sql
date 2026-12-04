-- =====================================================================
-- V12.0 迁移：二手房数据扩容 + 销售（经纪人）账号 + 房源照片
-- ---------------------------------------------------------------------
-- 跑法（幂等，可重复执行）：
--   psql "$DATABASE_URL" -f backend/sql/migrate_v12_sales.sql
--   或 python 数据/migrate_v12.py（会按顺序执行本文件 + 同步部分索引）
--
-- 为什么要这三块：
--   1. 1726 套二手房带楼层/朝向/建成/标签/可疑价格标记，字段不能塞进 raw；
--   2. 销售入口：谁想在这里卖房，谁自己上传信息与图片——平台不替他编；
--   3. 房源照片必须能落到库里（Render 的文件系统是临时的，重启就没）。
-- =====================================================================

-- ---------- 1. 二手房单套字段 ----------
ALTER TABLE listings ADD COLUMN IF NOT EXISTS esf_id          TEXT;      -- 安居客房源 id，去重主键
ALTER TABLE listings ADD COLUMN IF NOT EXISTS district_text   TEXT;      -- 来源里写的区县原文（横州市/宾阳不在 8 区里，不硬塞外键）
ALTER TABLE listings ADD COLUMN IF NOT EXISTS block           TEXT;      -- 板块（安居客"商圈"）
ALTER TABLE listings ADD COLUMN IF NOT EXISTS living_rooms    SMALLINT;
ALTER TABLE listings ADD COLUMN IF NOT EXISTS bathrooms       SMALLINT;
ALTER TABLE listings ADD COLUMN IF NOT EXISTS tags            TEXT[];    -- 满五年/近地铁/精装…
ALTER TABLE listings ADD COLUMN IF NOT EXISTS price_suspect   BOOLEAN DEFAULT false;  -- 单价异常，仍入库但降权
ALTER TABLE listings ADD COLUMN IF NOT EXISTS datum_source    TEXT;      -- page_js / 人工 / 高德…
ALTER TABLE listings ADD COLUMN IF NOT EXISTS geo_confidence  TEXT;      -- exact / district / none
ALTER TABLE listings ADD COLUMN IF NOT EXISTS captured_at     DATE;
ALTER TABLE listings ADD COLUMN IF NOT EXISTS status          TEXT NOT NULL DEFAULT 'active';  -- active/pending/rejected/hidden/sold
ALTER TABLE listings ADD COLUMN IF NOT EXISTS source_kind     TEXT NOT NULL DEFAULT 'public';  -- public/agent
ALTER TABLE listings ADD COLUMN IF NOT EXISTS agent_id        BIGINT;    -- 发布这套房的销售（app_users.id）
ALTER TABLE listings ADD COLUMN IF NOT EXISTS description     TEXT;
ALTER TABLE listings ADD COLUMN IF NOT EXISTS cover_photo_id  BIGINT;
ALTER TABLE listings ADD COLUMN IF NOT EXISTS updated_at      TIMESTAMPTZ DEFAULT now();

COMMENT ON COLUMN listings.esf_id        IS '来源平台房源 id；同一平台同一 id 只保留一条';
COMMENT ON COLUMN listings.price_suspect IS '单价明显异常（如 2427 元/㎡）——不删，但排序降权、详情页如实标注';
COMMENT ON COLUMN listings.status        IS 'active 公开展示；pending 待审核；rejected 驳回；hidden 下架；sold 已售';
COMMENT ON COLUMN listings.source_kind   IS 'public 平台采集；agent 销售自己上传';

-- 去重：同一城市内来源房源 id 唯一（NULL 不参与）
CREATE UNIQUE INDEX IF NOT EXISTS idx_listings_city_esf
    ON listings (city_code, esf_id) WHERE esf_id IS NOT NULL AND esf_id <> '';

-- 筛选下推要用的索引（区域/价格/单价/面积/居室/状态）
CREATE INDEX IF NOT EXISTS idx_listings_city_status_price ON listings (city_code, status, total_price);
CREATE INDEX IF NOT EXISTS idx_listings_city_district     ON listings (city_code, district_id);
CREATE INDEX IF NOT EXISTS idx_listings_city_block        ON listings (city_code, block);
CREATE INDEX IF NOT EXISTS idx_listings_price_sqm         ON listings (price_sqm);
CREATE INDEX IF NOT EXISTS idx_listings_area              ON listings (area_sqm);
CREATE INDEX IF NOT EXISTS idx_listings_bedrooms          ON listings (bedrooms);
CREATE INDEX IF NOT EXISTS idx_listings_agent             ON listings (agent_id);
CREATE INDEX IF NOT EXISTS idx_listings_updated           ON listings (updated_at DESC);

-- 旧行补状态/来源：没有 esf_id 的是 V7 时代采集的 34 套，仍是真数据，标 public
UPDATE listings SET status = 'active' WHERE status IS NULL;
UPDATE listings SET source_kind = 'public' WHERE source_kind IS NULL;

-- ---------- 2. 销售账号 ----------
-- 角色只有三种：user（买家）/ agent（销售，需审核）/ admin（平台）。
-- 为什么不用布尔 is_agent：以后还要有机构管理员、经纪人助理，角色会再长。
ALTER TABLE app_users ADD COLUMN IF NOT EXISTS role TEXT NOT NULL DEFAULT 'user';

CREATE TABLE IF NOT EXISTS app_agents (
    user_id       BIGINT PRIMARY KEY REFERENCES app_users(id) ON DELETE CASCADE,
    status        TEXT NOT NULL DEFAULT 'pending',   -- pending / active / rejected / suspended
    display_name  TEXT NOT NULL,                     -- 对外展示的称呼（不是真名也可以，但审核要真名）
    real_name     TEXT,                              -- 只给审核看，不对外
    company       TEXT,                              -- 经纪机构；个人房东可留空
    license_no    TEXT,                              -- 经纪执业证号 / 机构备案号；个人房东留空
    city_code     TEXT DEFAULT '450100',
    service_areas TEXT[],                            -- 常做哪些区
    bio           TEXT,
    avatar_url    TEXT,
    contact_phone TEXT,                              -- 对外联系号码；留空则用账号手机号（不展示完整）
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    reviewed_at   TIMESTAMPTZ,
    review_note   TEXT,
    listings_quota INT DEFAULT 30                    -- 防刷：每个销售最多在售套数
);

CREATE INDEX IF NOT EXISTS idx_app_agents_status ON app_agents (status);

COMMENT ON TABLE app_agents IS '销售/经纪人资料。用户必须先申请并通过审核，才能上传房源。';

-- ---------- 3. 房源照片 ----------
-- 存库不存盘：Render 免费实例的文件系统是临时的，重启就丢。
-- 入库前统一 re-encode 成 JPEG（去 EXIF、限宽 1280），单张 ≤ 800KB。
CREATE TABLE IF NOT EXISTS listing_photos (
    id          BIGSERIAL PRIMARY KEY,
    listing_id  BIGINT NOT NULL REFERENCES listings(id) ON DELETE CASCADE,
    sort_no     SMALLINT NOT NULL DEFAULT 0,
    mime        TEXT NOT NULL DEFAULT 'image/jpeg',
    width       INT NOT NULL,
    height      INT NOT NULL,
    bytes       INT NOT NULL,
    data        BYTEA NOT NULL,
    uploaded_by BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_listing_photos_listing ON listing_photos (listing_id, sort_no);

COMMENT ON TABLE listing_photos IS '房源照片（JPEG，入库前已去 EXIF）。用 /api/photos/{id} 读取，带长缓存。';

-- ---------- 4. 审核日志（谁在什么时候批了哪套房） ----------
CREATE TABLE IF NOT EXISTS moderation_log (
    id         BIGSERIAL PRIMARY KEY,
    target     TEXT NOT NULL,          -- listing / agent
    target_id  BIGINT NOT NULL,
    action     TEXT NOT NULL,          -- approve / reject / hide
    note       TEXT,
    actor_id   BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_moderation_target ON moderation_log (target, target_id);

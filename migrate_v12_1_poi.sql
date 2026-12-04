-- =====================================================================
-- V12.1 迁移：把高德 POI 变成我们自己的实体表（运行时零调用）
-- ---------------------------------------------------------------------
-- 背景：高德开发额度用完，运行时的 /api/poi/around 再查就是 10003。
-- 做法：把历史采集到的 POI 明细（项目周边、房源簇周边、在线查询缓存）
--       统一灌进 pois（category/name/lat/lng/geom），运行时只查 PostGIS。
-- 幂等，可重复执行。
-- =====================================================================

ALTER TABLE pois ADD COLUMN IF NOT EXISTS address     TEXT;
ALTER TABLE pois ADD COLUMN IF NOT EXISTS captured_at TIMESTAMPTZ;
ALTER TABLE pois ADD COLUMN IF NOT EXISTS raw         JSONB;
ALTER TABLE pois ADD COLUMN IF NOT EXISTS updated_at  TIMESTAMPTZ;

COMMENT ON TABLE  pois IS 'POI 实体库：高德历史采集结果入库，运行时按距离查询，不再调用高德';
COMMENT ON COLUMN pois.category IS '与前端 POI_KINDS 一致：metro/bus/school/kindergarten/hospital/pharmacy/mall/supermarket/market/park/bank/food/night';

-- 按类别查询用的索引（geom 已有 GIST）
CREATE INDEX IF NOT EXISTS idx_pois_category ON pois (category);

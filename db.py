"""
V7.0 数据访问层：PostgreSQL + PostGIS
--------------------------------------------------------------------------
· 设置 DATABASE_URL 即启用；未设置时所有接口自动回退到内存常量
· 只做只读查询 + 推演留痕，业务计算仍在 main.py 的引擎里
"""
from __future__ import annotations

import hmac
import json
import logging
import os
import time

try:
    import psycopg2
    from psycopg2.extras import RealDictCursor
except ImportError:  # pragma: no cover
    psycopg2 = None
    RealDictCursor = None

DATABASE_URL = os.getenv("DATABASE_URL", "").strip()


def enabled() -> bool:
    return bool(DATABASE_URL and psycopg2)


# ---------------------------------------------------------------------
# 连接池（V11）：每次 API 都新建一条 Neon 连接，在中国访问要 0.8~1.5 秒，
# 注册一次要连 5~6 次 → 用户等 8 秒。这里放一个小池子（1~10 条），
# 用完"关闭"其实是归还，连接握手只发生一次。
# ---------------------------------------------------------------------
try:
    from psycopg2 import pool as _pg_pool
except ImportError:  # pragma: no cover
    _pg_pool = None

_POOL = None


class _PooledConn:
    """让连接池里的连接也能直接通过 `with conn:` 使用、`.close()` 归还。"""

    def __init__(self, raw, pool):
        self._raw = raw
        self._pool = pool

    def cursor(self, *a, **k):
        return self._raw.cursor(*a, **k)

    def commit(self):
        return self._raw.commit()

    def rollback(self):
        return self._raw.rollback()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type:
                self._raw.rollback()
            else:
                self._raw.commit()
        finally:
            self.close()
        return False

    def close(self):
        if self._raw is not None:
            try:
                if self._pool is not None:
                    self._pool.putconn(self._raw)
                else:
                    self._raw.close()
            except Exception:  # noqa: BLE001
                try:
                    self._raw.close()
                except Exception:  # noqa: BLE001
                    pass
            self._raw = None


def _connect():
    global _POOL
    if _pg_pool is not None:
        if _POOL is None:
            try:
                _POOL = _pg_pool.ThreadedConnectionPool(1, 10, DATABASE_URL, connect_timeout=5)
            except Exception as e:  # noqa: BLE001
                logging.warning("连接池创建失败，回退单连接：%s", e)
                _POOL = None
        if _POOL is not None:
            try:
                return _PooledConn(_POOL.getconn(), _POOL)
            except Exception as e:  # noqa: BLE001
                logging.warning("从连接池取连接失败：%s", e)
    return psycopg2.connect(DATABASE_URL, connect_timeout=5)


def _query(sql: str, params=None) -> list[dict]:
    conn = _connect()
    try:
        with conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(sql, params or ())
                if cur.description is None:   # INSERT/UPDATE/DELETE 没有结果集
                    return []
                return [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()


def list_cities() -> list[dict]:
    return _query("""
        SELECT code, name, tier, tier_label, lat, lng,
               price_sqm::float AS price, rent_sqm::float AS rent,
               avg_salary::float AS salary
        FROM cities
        ORDER BY tier, code
    """)


def list_districts(city_code: str) -> list[dict]:
    return _query("""
        SELECT id, city_code, COALESCE(zone_key, name) AS zone_key, name,
               lat, lng,
               COALESCE(price_sqm, 0)::float AS price_sqm,
               COALESCE(rent_ref, 0)::float AS rent_ref,
               COALESCE(commute_min, 0)::float AS commute_min
        FROM districts
        WHERE city_code = %s
        ORDER BY id
    """, (city_code,))


def list_all_districts() -> list[dict]:
    return _query("""
        SELECT d.city_code, d.name, d.lat, d.lng,
               COALESCE(d.price_sqm, 0)::float AS price_sqm,
               COALESCE(d.rent_ref, 0)::float AS rent_ref,
               COALESCE(d.commute_min, 0)::float AS commute_min
        FROM districts d
        ORDER BY d.city_code, d.id
    """)


def save_run(city_code, params: dict, summary: dict, version: str = "V7.0") -> None:
    """推演留痕：只存参数与结果摘要，不存任何身份信息。"""
    conn = None
    try:
        conn = _connect()
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO simulation_runs (city_code, params, summary, app_version)
                    VALUES (%s, %s::jsonb, %s::jsonb, %s)
                """, (city_code, json.dumps(params, ensure_ascii=False),
                      json.dumps(summary, ensure_ascii=False), version))
    except Exception as e:  # noqa: BLE001
        logging.warning("simulation_runs 写入失败（不影响推演）：%s", e)
    finally:
        if conn is not None:
            conn.close()


def list_listings(city_code=None, max_price=None, min_area=None,
                  bedrooms=None, district_id=None, limit: int = 50) -> list[dict]:
    """V7.1：房源查询。没有坐标的房源用所属区位中心点兜底，并标记 geo_approximate。"""
    sql = """
        SELECT l.id, l.city_code, l.district_id,
               d.name AS district_name,
               l.community, l.title,
               l.total_price::float AS total_price,
               l.area_sqm::float    AS area_sqm,
               -- V8.6：套内面积与装修状态。列还没迁移时 to_jsonb 取值是 NULL，
               -- 前端/匹配层会自动按公摊率折算，不会因为"少一列"整体报错。
               (to_jsonb(l)->>'live_area_sqm')::float AS live_area_sqm,
               (to_jsonb(l)->>'decoration')           AS decoration,
               l.price_sqm::float   AS price_sqm,
               l.bedrooms,
               COALESCE(l.lat, d.lat) AS lat,
               COALESCE(l.lng, d.lng) AS lng,
               (l.lat IS NULL)        AS geo_approximate,
               CASE WHEN l.lat IS NOT NULL THEN 'exact'
                    WHEN d.id  IS NOT NULL THEN 'district'
                    ELSE 'none' END    AS geo_level,
               l.source, l.url, l.listed_at
          FROM listings l
          LEFT JOIN districts d ON d.id = l.district_id
         WHERE (%(city_code)s::text   IS NULL OR l.city_code = %(city_code)s)
           AND (%(max_price)s::numeric IS NULL OR l.total_price <= %(max_price)s)
           AND (%(min_area)s::numeric  IS NULL OR l.area_sqm  >= %(min_area)s)
           AND (%(bedrooms)s::int      IS NULL OR l.bedrooms  =  %(bedrooms)s)
           AND (%(district_id)s::bigint IS NULL OR l.district_id = %(district_id)s)
         ORDER BY l.total_price ASC NULLS LAST, l.id
         LIMIT %(limit)s
    """
    return _query(sql, {
        "city_code": city_code,
        "max_price": max_price,
        "min_area": min_area,
        "bedrooms": bedrooms,
        "district_id": district_id,
        "limit": max(1, min(int(limit or 50), 2000)),
    })


def list_listings_map(city_code=None, limit: int = 400) -> list[dict]:
    """V12：地图打点只需要"位置 + 价格 + 面积"，不要把 30 个字段全搬一遍。

    为什么单独一条：1725 套房源按全字段返回约 350KB，手机 4G 下加上 Neon
    往返要 4~6 秒，地图的 4 秒超时会直接判"接口不可用"。这里只取 10 列。
    """
    return _query("""
        SELECT l.id,
               l.community,
               l.total_price::float AS total_price,
               l.area_sqm::float    AS area_sqm,
               l.price_sqm::float   AS price_sqm,
               l.bedrooms,
               COALESCE(d.name, l.district_text) AS district_name,
               COALESCE(l.lat, d.lat) AS lat,
               COALESCE(l.lng, d.lng) AS lng,
               (l.lat IS NULL)        AS geo_approximate,
               CASE WHEN l.lat IS NOT NULL THEN 'exact'
                    WHEN d.id IS NOT NULL THEN 'district'
                    ELSE 'none' END    AS geo_level,
               l.source
          FROM listings l
          LEFT JOIN districts d ON d.id = l.district_id
         WHERE (%(city_code)s::text IS NULL OR l.city_code = %(city_code)s)
           AND l.status = 'active'
         ORDER BY l.price_suspect ASC NULLS LAST, l.total_price ASC NULLS LAST, l.id
         LIMIT %(limit)s
    """, {"city_code": city_code, "limit": max(1, min(int(limit or 400), 500))})


def list_listings_pool(city_code=None, min_price=None, max_price=None,
                       limit: int = 3000) -> list[dict]:
    """匹配用的轻量房源池：价格/面积/居室/区位/坐标 + 房源级便利分 + 全城概况。

    为什么一条 SQL 全带上：
      Neon 在新加坡，一次往返 1~7 秒。匹配原本要打三条查询（房源池、便利分、
      全城统计），冷的时候 30 秒。这里用 LATERAL 带便利分、用标量子查询带
      全城统计，匹配只要一次往返。
    """
    return _query("""
        SELECT l.id,
               l.community, l.block,
               COALESCE(d.name, l.district_text) AS district_name,
               l.total_price::float AS total_price,
               l.area_sqm::float    AS area_sqm,
               l.price_sqm::float   AS price_sqm,
               l.bedrooms,
               COALESCE(l.lat, d.lat) AS lat,
               COALESCE(l.lng, d.lng) AS lng,
               (l.lat IS NULL)        AS geo_approximate,
               CASE WHEN l.lat IS NOT NULL THEN 'exact'
                    WHEN d.id IS NOT NULL THEN 'district'
                    ELSE 'none' END    AS geo_level,
               l.source, l.url,
               a.scores               AS amenity_scores,
               (SELECT count(*)::int FROM listings x
                 WHERE x.city_code = %(city_code)s AND x.status = 'active') AS inv_n,
               (SELECT min(x.total_price)::float FROM listings x
                 WHERE x.city_code = %(city_code)s AND x.status = 'active') AS inv_min,
               (SELECT max(x.total_price)::float FROM listings x
                 WHERE x.city_code = %(city_code)s AND x.status = 'active') AS inv_max
          FROM listings l
          LEFT JOIN districts d ON d.id = l.district_id
          LEFT JOIN LATERAL (
              SELECT p.scores
                FROM listing_amenities p
               WHERE l.lat IS NOT NULL AND l.lng IS NOT NULL
                 AND p.geom IS NOT NULL
                 AND ST_DWithin(p.geom::geography,
                                ST_SetSRID(ST_MakePoint(l.lng, l.lat), 4326)::geography, 3)
               ORDER BY ST_Distance(p.geom::geography,
                                    ST_SetSRID(ST_MakePoint(l.lng, l.lat), 4326)::geography)
               LIMIT 1
          ) a ON TRUE
         WHERE (%(city_code)s::text IS NULL OR l.city_code = %(city_code)s)
           AND l.status = 'active'
           AND (%(min_price)s::numeric IS NULL OR l.total_price >= %(min_price)s)
           AND (%(max_price)s::numeric IS NULL OR l.total_price <= %(max_price)s)
         ORDER BY l.total_price ASC NULLS LAST, l.id
         LIMIT %(limit)s
    """, {"city_code": city_code, "min_price": min_price, "max_price": max_price,
          "limit": max(1, min(int(limit or 3000), 5000))})


# ---------------------------------------------------------------------
# V12.1 本地 POI 实体库查询（运行时零高德调用）
# ---------------------------------------------------------------------
def pois_near(lat: float, lng: float, kinds: list[str], per_kind: int = 6) -> list[dict]:
    """按类别查最近的 POI：每类最多 per_kind 个点 + 窗口内总数。

    返回扁平行（kind/name/lat/lng/distance/address/cnt），由接口层组装。
    半径是每个类别自己的搜索窗口（地铁 2.5km、药店 1.2km…），和采集时一致。
    """
    import amap as _amap  # 只读 POI_KINDS 元数据
    wanted = [(k, int(_amap.POI_KINDS[k]["radius"])) for k in kinds if k in _amap.POI_KINDS]
    if not wanted:
        return []
    ks = [w[0] for w in wanted]
    rs = [w[1] for w in wanted]
    return _query("""
        WITH wanted(kind, radius) AS (
            SELECT * FROM unnest(%(kinds)s::text[], %(radii)s::int[]) AS t(kind, radius)
        ), pt AS (
            SELECT ST_SetSRID(ST_MakePoint(%(lng)s, %(lat)s), 4326)::geography AS g
        )
        SELECT w.kind, p.name, p.lat, p.lng, p.address, (p.raw->>'type') AS type,
               ST_Distance(p.geom::geography, pt.g)::int AS distance,
               (SELECT count(*)::int FROM pois p2
                 WHERE p2.category = w.kind AND p2.geom IS NOT NULL
                   AND ST_DWithin(p2.geom::geography, pt.g, w.radius)) AS cnt
          FROM wanted w
          JOIN LATERAL (
              SELECT p0.name, p0.lat, p0.lng, p0.address, p0.raw, p0.geom
                FROM pois p0, pt
               WHERE p0.category = w.kind AND p0.geom IS NOT NULL
                 AND ST_DWithin(p0.geom::geography, pt.g, w.radius)
               ORDER BY ST_Distance(p0.geom::geography, pt.g)
               LIMIT %(per_kind)s
          ) p ON TRUE
         CROSS JOIN pt
         ORDER BY w.kind, distance
    """, {"kinds": ks, "radii": rs, "lat": lat, "lng": lng,
          "per_kind": max(1, min(int(per_kind or 6), 25))})


def amenity_scores_for(coords: list[str]) -> dict:
    """按坐标批量取便利分（listing_amenities），给匹配接口用。

    以前匹配用的是 frontend/amenities_listings.json（只有 6 个坐标），
    所以绝大多数房源只能显示"片区级"；现在直接读库里的 777 个坐标。
    """
    keys = [c for c in (coords or []) if c]
    if not keys:
        return {}
    rows = _query("""
        SELECT coord_key, scores, data FROM listing_amenities
         WHERE coord_key = ANY(%(keys)s)
    """, {"keys": keys})
    return {r["coord_key"]: {"scores": r.get("scores") or {}, "data": r.get("data") or {}}
            for r in rows}


def listing_stats(city_code=None) -> list[dict]:
    """V7.1：按城市聚合房源数量与价格区间，前端用来判断这个城市有没有真房源。"""
    return _query("""
        SELECT city_code,
               count(*)::int           AS n,
               min(total_price)::float AS min_price,
               max(total_price)::float AS max_price,
               avg(price_sqm)::float   AS avg_price_sqm,
               avg(area_sqm)::float    AS avg_area
          FROM listings
         WHERE (%(city_code)s::text IS NULL OR city_code = %(city_code)s)
         GROUP BY city_code
         ORDER BY n DESC
    """, {"city_code": city_code})


def health() -> dict:
    if not enabled():
        return {"enabled": False}
    try:
        row = _query("SELECT postgis_version() AS postgis, version() AS pg")[0]
        return {"enabled": True, "ok": True, **row}
    except Exception as e:  # noqa: BLE001
        return {"enabled": True, "ok": False, "error": str(e)}



# =====================================================================
# V9.1 匿名画像（user_profiles）
# ---------------------------------------------------------------------
# 只存 collect.normalize() 产出的一行；没有身份字段。
# 表在第一次写入时自动建（幂等），这样部署时不用记得先跑迁移。
# =====================================================================
_PROFILE_TABLE_READY = False

_PROFILE_DDL = """
CREATE TABLE IF NOT EXISTS user_profiles (
    id              BIGSERIAL PRIMARY KEY,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    session_id      TEXT,
    kind            TEXT,
    app_version     TEXT,
    platform        TEXT,
    city_code       TEXT,
    city_tier       SMALLINT,
    family_size     SMALLINT,
    income_earners  SMALLINT,
    career_type     TEXT,
    industry        TEXT,
    income_band     TEXT,
    income_mid      INTEGER,
    expense_band    TEXT,
    savings_band    TEXT,
    house_total_wan NUMERIC(10,1),
    house_price_band TEXT,
    area_sqm        NUMERIC(8,1),
    rent_year       SMALLINT,
    loan_year       SMALLINT,
    down_strategy   TEXT,
    risk_mode       TEXT,
    buy_car         BOOLEAN,
    house_type      TEXT,
    feasible_count  INTEGER,
    result_state    TEXT
);
-- V10.0：登录用户的市场调研数据只关联内部数字 id（"u12"），不存用户名/手机号。
ALTER TABLE user_profiles ADD COLUMN IF NOT EXISTS account_ref TEXT;
CREATE INDEX IF NOT EXISTS idx_user_profiles_created ON user_profiles (created_at);
CREATE INDEX IF NOT EXISTS idx_user_profiles_city ON user_profiles (city_code);
CREATE INDEX IF NOT EXISTS idx_user_profiles_income ON user_profiles (income_band);
"""

_COLUMNS = ["session_id", "kind", "app_version", "platform", "city_code", "city_tier",
            "family_size", "income_earners", "career_type", "industry", "income_band",
            "income_mid", "expense_band", "savings_band", "house_total_wan",
            "house_price_band", "area_sqm", "rent_year", "loan_year", "down_strategy",
            "risk_mode", "buy_car", "house_type", "feasible_count", "result_state",
            "account_ref"]


def save_profile(row: dict) -> bool:
    """写入一行匿名画像。表不存在就先建；任何异常都只记日志，不影响接口。"""
    global _PROFILE_TABLE_READY
    if not enabled():
        return False
    conn = None
    try:
        conn = _connect()
        with conn:
            with conn.cursor() as cur:
                if not _PROFILE_TABLE_READY:
                    cur.execute(_PROFILE_DDL)
                    _PROFILE_TABLE_READY = True
                cols = [c for c in _COLUMNS if c in row]
                sql = ("INSERT INTO user_profiles (" + ", ".join(cols) + ") VALUES ("
                       + ", ".join(["%s"] * len(cols)) + ")")
                cur.execute(sql, tuple(row.get(c) for c in cols))
        return True
    except Exception as e:  # noqa: BLE001
        logging.warning("user_profiles 写入失败（不影响推演）：%s", e)
        return False
    finally:
        if conn is not None:
            conn.close()


def profile_summary(days: int = 90) -> dict:
    """聚合报告用的只读查询。days 控制回看窗口。"""
    days = max(1, min(int(days or 90), 3650))

    def q(sql, params=None):
        try:
            return _query(sql, params)
        except Exception as e:  # noqa: BLE001
            logging.warning("profile_summary 查询失败：%s", e)
            return []

    where = "WHERE created_at >= now() - make_interval(days => %s)"
    return {
        "totals": q(f"SELECT count(*)::int AS n, count(DISTINCT session_id)::int AS sessions, "
                    f"min(created_at) AS since FROM user_profiles {where}", (days,)),
        "by_city": q(f"SELECT city_code, count(*)::int AS n FROM user_profiles {where} "
                     f"GROUP BY city_code ORDER BY n DESC LIMIT 20", (days,)),
        "by_income": q(f"SELECT income_band, count(*)::int AS n, "
                       f"round(avg(house_total_wan), 1) AS avg_house_wan "
                       f"FROM user_profiles {where} GROUP BY income_band ORDER BY n DESC", (days,)),
        "by_career": q(f"SELECT career_type, count(*)::int AS n FROM user_profiles {where} "
                       f"GROUP BY career_type ORDER BY n DESC", (days,)),
        "by_industry": q(f"SELECT industry, count(*)::int AS n FROM user_profiles {where} "
                         f"GROUP BY industry ORDER BY n DESC", (days,)),
        "by_family": q(f"SELECT family_size, count(*)::int AS n FROM user_profiles {where} "
                       f"GROUP BY family_size ORDER BY family_size", (days,)),
        "by_price": q(f"SELECT house_price_band, count(*)::int AS n FROM user_profiles {where} "
                      f"GROUP BY house_price_band ORDER BY n DESC", (days,)),
        "by_intent": q(f"SELECT result_state, count(*)::int AS n FROM user_profiles {where} "
                       f"GROUP BY result_state", (days,)),
        "plan": q(f"SELECT round(avg(rent_year), 1) AS avg_rent_year, "
                  f"round(avg(loan_year), 1) AS avg_loan_year "
                  f"FROM user_profiles {where} AND result_state = 'feasible'", (days,)),
        "price_by_income": q(f"SELECT income_band, count(*)::int AS n, "
                             f"round(avg(house_total_wan), 1) AS avg_house_wan, "
                             f"round(avg(area_sqm), 1) AS avg_area "
                             f"FROM user_profiles {where} "
                             f"GROUP BY income_band ORDER BY avg_house_wan DESC", (days,)),
    }


# =====================================================================
# V10.0 账号 / 会话 / 消息
# ---------------------------------------------------------------------
# 三条底线：
#   1. 只要「用户名 + 密码 + 昵称」，不要手机号、邮箱、真实姓名、身份证；
#   2. 密码只存 PBKDF2 哈希（见 accounts.hash_password），永不存明文；
#   3. 消息只存文本、楼层、时间，不存 IP / 设备号。
# 表在第一次使用时自动建（幂等），部署时不用记得先跑迁移；
# 需要手工建表的话，SQL 在 backend/sql/migrate_v10.0_accounts.sql。
# =====================================================================
_AUTH_READY = False

_AUTH_DDL = """
CREATE TABLE IF NOT EXISTS app_users (
    id            BIGSERIAL PRIMARY KEY,
    username      TEXT UNIQUE,                -- V10 遗留列，V11 起不再作为登录凭据
    phone         TEXT,                       -- V11：手机号是账号
    email         TEXT,
    nickname      TEXT,
    password_hash TEXT,                       -- 可空：只用验证码登录也可以
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_login    TIMESTAMPTZ
);
ALTER TABLE app_users ADD COLUMN IF NOT EXISTS phone TEXT;
ALTER TABLE app_users ADD COLUMN IF NOT EXISTS email TEXT;
ALTER TABLE app_users ALTER COLUMN username DROP NOT NULL;
ALTER TABLE app_users ALTER COLUMN password_hash DROP NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_app_users_phone ON app_users (phone);
CREATE UNIQUE INDEX IF NOT EXISTS uq_app_users_email ON app_users (email);
CREATE TABLE IF NOT EXISTS app_sessions (
    token      TEXT PRIMARY KEY,
    user_id    BIGINT NOT NULL REFERENCES app_users(id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_app_sessions_user ON app_sessions (user_id);
-- V11：公共大厅已删除（没有需求，只留一对一聊天 + 系统通知）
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
"""



_SOCIAL_DDL = """
ALTER TABLE app_users ADD COLUMN IF NOT EXISTS bio TEXT;
ALTER TABLE app_users ADD COLUMN IF NOT EXISTS city TEXT;
ALTER TABLE app_users ADD COLUMN IF NOT EXISTS avatar_updated_at TIMESTAMPTZ;
CREATE TABLE IF NOT EXISTS app_user_avatars (
    user_id    BIGINT PRIMARY KEY REFERENCES app_users(id) ON DELETE CASCADE,
    mime       TEXT NOT NULL,
    bytes      BYTEA NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE app_conversations ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'direct';
ALTER TABLE app_conversations ADD COLUMN IF NOT EXISTS title TEXT;
ALTER TABLE app_conversations ADD COLUMN IF NOT EXISTS avatar_media_id BIGINT;
ALTER TABLE app_conversations ADD COLUMN IF NOT EXISTS notice TEXT;
ALTER TABLE app_conversations ADD COLUMN IF NOT EXISTS code TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS uq_conv_code ON app_conversations (code) WHERE code IS NOT NULL;
ALTER TABLE app_conversations ALTER COLUMN user_b DROP NOT NULL;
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
INSERT INTO app_chat_members (conversation_id, user_id, role)
SELECT id, user_a, 'owner' FROM app_conversations WHERE kind = 'direct'
ON CONFLICT DO NOTHING;
INSERT INTO app_chat_members (conversation_id, user_id, role)
SELECT id, user_b, 'member' FROM app_conversations
 WHERE kind = 'direct' AND user_b IS NOT NULL
ON CONFLICT DO NOTHING;
ALTER TABLE app_chat_messages ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'text';
ALTER TABLE app_chat_messages ADD COLUMN IF NOT EXISTS payload JSONB;
ALTER TABLE app_chat_messages ADD COLUMN IF NOT EXISTS media_id BIGINT;
CREATE TABLE IF NOT EXISTS app_chat_media (
    id              BIGSERIAL PRIMARY KEY,
    conversation_id BIGINT NOT NULL REFERENCES app_conversations(id) ON DELETE CASCADE,
    uploader_id     BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    kind            TEXT NOT NULL,
    mime            TEXT NOT NULL,
    bytes           BYTEA NOT NULL,
    width           INT,
    height          INT,
    duration_ms     INT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_chat_media_conv ON app_chat_media (conversation_id, id);
ALTER TABLE app_chat_media ADD COLUMN IF NOT EXISTS object_key TEXT;
ALTER TABLE app_chat_media ADD COLUMN IF NOT EXISTS size_bytes BIGINT;
ALTER TABLE app_chat_media ALTER COLUMN bytes DROP NOT NULL;
CREATE TABLE IF NOT EXISTS app_rent_listings (
    id            BIGSERIAL PRIMARY KEY,
    city_code     TEXT NOT NULL,
    rent_id       TEXT NOT NULL,
    source_platform TEXT,
    community     TEXT,
    title         TEXT,
    district_text TEXT,
    block         TEXT,
    address       TEXT,
    bedrooms      INT,
    living_rooms  INT,
    bathrooms     INT,
    area_sqm      NUMERIC,
    orientation   TEXT,
    floor_info    TEXT,
    rent_month    NUMERIC,
    rent_type     TEXT,
    tags          TEXT[],
    facilities    TEXT,
    commute       TEXT,
    image_key     TEXT,
    url           TEXT,
    captured_at   DATE,
    price_suspect BOOLEAN DEFAULT false,
    lat           DOUBLE PRECISION,
    lng           DOUBLE PRECISION,
    geom          GEOGRAPHY(Point, 4326),
    status        TEXT NOT NULL DEFAULT 'active',
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (city_code, rent_id)
);
CREATE INDEX IF NOT EXISTS idx_rent_city_price
    ON app_rent_listings (city_code, status, rent_month);
CREATE INDEX IF NOT EXISTS idx_rent_city_district
    ON app_rent_listings (city_code, district_text);

CREATE TABLE IF NOT EXISTS app_user_records (
    id         BIGSERIAL PRIMARY KEY,
    user_id    BIGINT NOT NULL REFERENCES app_users(id) ON DELETE CASCADE,
    kind       TEXT NOT NULL,
    ref        TEXT NOT NULL,
    payload    JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (user_id, kind, ref)
);
CREATE INDEX IF NOT EXISTS idx_user_records_recent
    ON app_user_records (user_id, kind, updated_at DESC);
"""

def _ensure_auth(conn) -> None:
    global _AUTH_READY
    if _AUTH_READY:
        return
    with conn.cursor() as cur:
        cur.execute(_AUTH_DDL)
        cur.execute(_SOCIAL_DDL)
    _AUTH_READY = True


def _user_row(r: dict) -> dict:
    return {
        "id": int(r["id"]),
        "username": r["username"],
        "nickname": r.get("nickname") or r["username"],
        "bio": r.get("bio") or "",
        "city": r.get("city") or "",
        "avatar_at": r.get("avatar_updated_at").isoformat() if r.get("avatar_updated_at") else None,
        "created_at": r.get("created_at").isoformat() if r.get("created_at") else None,
        "last_login": r.get("last_login").isoformat() if r.get("last_login") else None,
    }


def create_user(username: str, password_hash: str, nickname: str = "") -> dict | None:
    """成功返回用户；用户名已存在返回 None（用 None 而不是抛异常，接口层好处理）。"""
    if not enabled():
        return None
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    INSERT INTO app_users (username, nickname, password_hash)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (username) DO NOTHING
                    RETURNING id, username, nickname, created_at, last_login
                """, (username, nickname, password_hash))
                row = cur.fetchone()
                if not row:
                    return None
                return _user_row(dict(row))
    finally:
        conn.close()


def find_user(username: str) -> dict | None:
    if not enabled():
        return None
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    SELECT id, username, nickname, password_hash, created_at, last_login
                      FROM app_users WHERE username = %s
                """, (str(username or "").strip(),))
                row = cur.fetchone()
                if not row:
                    return None
                d = dict(row)
                out = _user_row(d)
                out["password_hash"] = d["password_hash"]
                return out
    finally:
        conn.close()


def touch_login(user_id: int) -> None:
    if not enabled():
        return
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor() as cur:
                cur.execute("UPDATE app_users SET last_login = now() WHERE id = %s", (int(user_id),))
    finally:
        conn.close()


def create_session(user_id: int, token: str) -> bool:
    if not enabled():
        return False
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor() as cur:
                cur.execute("INSERT INTO app_sessions (token, user_id) VALUES (%s, %s)",
                            (token, int(user_id)))
        return True
    finally:
        conn.close()


def user_by_token(token: str) -> dict | None:
    if not enabled() or not token:
        return None
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    SELECT u.id, u.username, u.phone, u.email, u.nickname,
                           u.bio, u.city, u.avatar_updated_at,
                           u.created_at, u.last_login,
                           (u.password_hash IS NOT NULL) AS has_password,
                           COALESCE(u.role, 'user') AS role
                      FROM app_sessions s JOIN app_users u ON u.id = s.user_id
                     WHERE s.token = %s
                """, (str(token),))
                row = cur.fetchone()
                if not row:
                    return None
                cur.execute("UPDATE app_sessions SET last_seen = now() WHERE token = %s", (str(token),))
                d = dict(row)
                return {
                    "id": int(d["id"]),
                    "username": d.get("username") or "",
                    "phone": d.get("phone") or "",
                    "email": d.get("email") or "",
                    "nickname": d.get("nickname") or "",
                    "bio": d.get("bio") or "",
                    "city": d.get("city") or "",
                    "avatar_at": d["avatar_updated_at"].isoformat() if d.get("avatar_updated_at") else None,
                    "created_at": d["created_at"].isoformat() if d.get("created_at") else None,
                    "last_login": d["last_login"].isoformat() if d.get("last_login") else None,
                    "has_password": bool(d.get("has_password")),
                    "role": d.get("role") or "user",
                }
    finally:
        conn.close()


def delete_session(token: str) -> None:
    if not enabled() or not token:
        return
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor() as cur:
                cur.execute("DELETE FROM app_sessions WHERE token = %s", (str(token),))
    finally:
        conn.close()


def delete_user(username: str) -> bool:
    """注销：删用户，会话与消息按外键级联/置空。用于"删除我的账号"这类功能。"""
    if not enabled():
        return False
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor() as cur:
                cur.execute("DELETE FROM app_users WHERE username = %s", (str(username),))
                return cur.rowcount > 0
    finally:
        conn.close()


# =====================================================================
# V11.0 手机号账号 / 验证码 / 一对一聊天 / 系统通知
# ---------------------------------------------------------------------
# 和 V10 的区别：
#   · 账号是手机号（username 只留作兼容，不再登录）；
#   · 密码可空（验证码登录）；
#   · 公共大厅删除，改成 conversations + chat_messages；
#   · 系统通知单独一张表（欢迎、隐私提示、平台消息）。
# =====================================================================
def _phone_user_row(r: dict) -> dict:
    return {
        "id": int(r["id"]),
        "phone": r.get("phone") or "",
        "nickname": r.get("nickname") or ("用户" + str(r.get("phone") or "")[-4:]),
        "created_at": r.get("created_at").isoformat() if r.get("created_at") else None,
        "last_login": r.get("last_login").isoformat() if r.get("last_login") else None,
    }


def find_users_by_phones(phones: list[str]) -> list[dict]:
    """建群用：一次查完所有手机号，少 N 次 Neon 往返。"""
    wanted = [str(p or "").strip() for p in (phones or []) if str(p or "").strip()]
    wanted = [p for p in wanted if len(p) == 11]
    if not wanted or not enabled():
        return []
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    SELECT id, phone, nickname, avatar_updated_at
                      FROM app_users WHERE phone = ANY(%s)
                """, (wanted,))
                out = []
                for r in cur.fetchall():
                    d = dict(r)
                    out.append({
                        "id": int(d["id"]),
                        "phone": d.get("phone") or "",
                        "nickname": d.get("nickname") or ("用户" + str(d.get("phone") or "")[-4:]),
                        "avatar_at": d["avatar_updated_at"].isoformat() if d.get("avatar_updated_at") else None,
                    })
                return out
    finally:
        conn.close()


def find_user_by_phone(phone: str) -> dict | None:
    if not enabled():
        return None
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    SELECT id, phone, nickname, password_hash, created_at, last_login,
                           (password_hash IS NOT NULL) AS has_password
                      FROM app_users WHERE phone = %s
                """, (str(phone or "").strip(),))
                row = cur.fetchone()
                if not row:
                    return None
                d = dict(row)
                out = _phone_user_row(d)
                out["password_hash"] = d.get("password_hash") or ""
                out["has_password"] = bool(d.get("has_password"))
                return out
    finally:
        conn.close()


def create_user_phone(phone: str, nickname: str, password_hash: str | None = None) -> dict | None:
    if not enabled():
        return None
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    INSERT INTO app_users (phone, nickname, password_hash)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (phone) DO NOTHING
                    RETURNING id, phone, nickname, created_at, last_login,
                              (password_hash IS NOT NULL) AS has_password
                """, (phone, nickname, password_hash))
                row = cur.fetchone()
                if not row:
                    return None
                d = dict(row)
                out = _phone_user_row(d)
                out["has_password"] = bool(d.get("has_password"))
                return out
    finally:
        conn.close()


# ---------------------------------------------------------------------
# V12.0 账号维护（补上 V11 漏掉的三个函数）
# ---------------------------------------------------------------------
# 这三个函数在 main.py 里一直被调用，但 db.py 从来没实现：
#   · 改密码 → data_layer.update_password
#   · 改昵称 → data_layer.update_nickname
#   · 注销   → data_layer.delete_user_by_phone
# 结果是这三个按钮一点就 500。这里补齐，并统一按"手机号账号"处理。
# ---------------------------------------------------------------------
def update_password(user_id: int, password_hash: str) -> bool:
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor() as cur:
                cur.execute("UPDATE app_users SET password_hash = %s WHERE id = %s",
                            (password_hash, int(user_id)))
                return cur.rowcount > 0
    finally:
        conn.close()


def update_nickname(user_id: int, nickname: str) -> bool:
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor() as cur:
                cur.execute("UPDATE app_users SET nickname = %s WHERE id = %s",
                            (str(nickname or "")[:20], int(user_id)))
                return cur.rowcount > 0
    finally:
        conn.close()


def delete_user_by_phone(phone: str) -> bool:
    """注销：账号删掉，会话/聊天/通知/照片按外键级联或置空。

    对象存储里的聊天图片/语音不会随外键级联删除，这里先收集 key，删库后再删对象。
    """
    keys: list[str] = []
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT md.object_key
                      FROM app_chat_media md
                      JOIN app_conversations c ON c.id = md.conversation_id
                     WHERE md.object_key IS NOT NULL
                       AND (c.user_a = (SELECT id FROM app_users WHERE phone = %s)
                            OR c.user_b = (SELECT id FROM app_users WHERE phone = %s)
                            OR EXISTS (SELECT 1 FROM app_chat_members m
                                        WHERE m.conversation_id = c.id
                                          AND m.user_id = (SELECT id FROM app_users WHERE phone = %s)))
                """, (str(phone or "").strip(), str(phone or "").strip(), str(phone or "").strip()))
                keys = [r[0] for r in cur.fetchall() if r[0]]
                cur.execute("DELETE FROM app_users WHERE phone = %s", (str(phone or "").strip(),))
                return cur.rowcount > 0
    finally:
        conn.close()
        if keys:
            try:
                import media_store
                for k in keys:
                    media_store.delete(k)
            except Exception:  # noqa: BLE001
                pass


def save_sms_code(phone: str, scene: str, code_hash: str, ttl_seconds: int) -> None:
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO app_sms_codes (phone, scene, code_hash, expires_at) "
                    "VALUES (%s, %s, %s, now() + make_interval(secs => %s))",
                    (phone, scene, code_hash, int(ttl_seconds)))
    finally:
        conn.close()


def sms_rate(phone: str) -> dict:
    """限频用：最近 60 秒几条、最近 24 小时几条。"""
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    SELECT
                      count(*) FILTER (WHERE created_at > now() - interval '60 seconds')::int AS last_minute,
                      count(*) FILTER (WHERE created_at > now() - interval '24 hours')::int AS last_day
                    FROM app_sms_codes WHERE phone = %s
                """, (phone,))
                return dict(cur.fetchone())
    finally:
        conn.close()


def consume_sms_code(phone: str, code_hash: str) -> str:
    """返回 ok / none / expired / mismatch / too_many。成功后这条码立即作废。"""
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    SELECT id, code_hash, attempts, expires_at, consumed_at
                      FROM app_sms_codes
                     WHERE phone = %s AND consumed_at IS NULL
                     ORDER BY id DESC LIMIT 1
                """, (phone,))
                row = cur.fetchone()
                if not row:
                    return "none"
                d = dict(row)
                if d["consumed_at"] is not None:
                    return "none"
                expires = d["expires_at"]
                if expires is not None and expires.timestamp() < __import__("time").time():
                    return "expired"
                if int(d["attempts"] or 0) >= 5:
                    return "too_many"
                if not hmac.compare_digest(str(d["code_hash"]), str(code_hash)):
                    cur.execute("UPDATE app_sms_codes SET attempts = attempts + 1 WHERE id = %s",
                                (int(d["id"]),))
                    return "mismatch"
                cur.execute("UPDATE app_sms_codes SET consumed_at = now() WHERE id = %s",
                            (int(d["id"]),))
                return "ok"
    finally:
        conn.close()


# =====================================================================
# V14 社交层：资料 / 头像 / 群聊 / 消息类型 / 聊天媒体 / 浏览收藏记录
# ---------------------------------------------------------------------
# 三条不变：只存必要字段；不存 IP / 设备号；手机号只作找人凭据。
# 一条新规矩：**"是不是这个会话的人"一律走 app_chat_members**，
# 不再看 user_a/user_b —— 那两个字段只对一对一有意义，
# 群聊里 user_b 是 NULL，继续拿它判权会把群消息全部 403。
# =====================================================================
def _pair(a: int, b: int) -> tuple[int, int]:
    a, b = int(a), int(b)
    return (a, b) if a < b else (b, a)


def _iso(v):
    return v.isoformat() if v is not None else None


_PREVIEW = {"image": "[图片]", "voice": "[语音]", "listing": "[房源]",
            "link": "[链接]", "system": "", "recalled": "撤回了一条消息"}


def _preview(kind: str, text: str) -> str:
    kind = kind or "text"
    if kind in _PREVIEW:
        return _PREVIEW[kind] or (text or "")[:80]
    return (text or "")[:80]


def _msg_dict(r: dict) -> dict:
    d = dict(r)
    d["id"] = int(d["id"])
    d["conversation_id"] = int(d["conversation_id"])
    d["from_user"] = int(d["from_user"]) if d.get("from_user") is not None else None
    d["kind"] = d.get("kind") or "text"
    d["media_id"] = int(d["media_id"]) if d.get("media_id") is not None else None
    if isinstance(d.get("payload"), str):
        try:
            d["payload"] = json.loads(d["payload"])
        except Exception:  # noqa: BLE001
            d["payload"] = None
    d["created_at"] = _iso(d.get("created_at"))
    d["read_at"] = _iso(d.get("read_at"))
    return d


def open_conversation(me: int, peer: int) -> dict | None:
    """一对一：不存在就建，存在就复用。一条 SQL 同时保证两条成员记录。"""
    a, b = _pair(me, peer)
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    WITH conv AS (
                        INSERT INTO app_conversations (user_a, user_b, kind)
                        VALUES (%(a)s, %(b)s, 'direct')
                        ON CONFLICT (user_a, user_b) WHERE kind = 'direct'
                        DO UPDATE SET last_at = app_conversations.last_at
                        RETURNING id
                    ), mem AS (
                        INSERT INTO app_chat_members (conversation_id, user_id, role)
                        SELECT conv.id, v.uid, v.role
                          FROM conv, (VALUES (%(a)s::bigint, 'owner'),
                                             (%(b)s::bigint, 'member')) AS v(uid, role)
                        ON CONFLICT (conversation_id, user_id) DO NOTHING
                        RETURNING conversation_id
                    )
                    SELECT id FROM conv
                """, {"a": a, "b": b})
                row = cur.fetchone()
                if not row:
                    return None
                conv_id = int(row["id"])
                cur.execute("""
                    SELECT id, nickname, phone, avatar_updated_at
                      FROM app_users WHERE id = %s
                """, (int(peer),))
                p = cur.fetchone() or {}
                return {
                    "id": conv_id,
                    "kind": "direct",
                    "peer_id": int(peer),
                    "peer_nickname": p.get("nickname") or "",
                    "peer_phone_masked": _mask_phone(p.get("phone") or ""),
                    "peer_avatar_at": _iso(p.get("avatar_updated_at")),
                }
    finally:
        conn.close()


def _group_code() -> str:
    import random
    return "%06d" % random.randint(100000, 999999)


def create_group(creator: int, title: str, member_ids: list[int]) -> dict | None:
    """建群：一次写会话 + 全部成员，再补一条系统消息。群码 6 位，冲突重试。"""
    ids = []
    for x in [int(creator)] + [int(i) for i in (member_ids or [])]:
        if x not in ids:
            ids.append(x)
    if len(ids) < 2:
        return None
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                row = None
                for _ in range(6):
                    cur.execute("""
                        WITH c AS (
                            INSERT INTO app_conversations (user_a, kind, title, code)
                            VALUES (%s, 'group', %s, %s)
                            ON CONFLICT (code) WHERE code IS NOT NULL DO NOTHING
                            RETURNING id, title, kind, code, last_at, created_at
                        ), m AS (
                            INSERT INTO app_chat_members (conversation_id, user_id, role)
                            SELECT c.id, u, CASE WHEN u = %s THEN 'owner' ELSE 'member' END
                              FROM c, unnest(%s::bigint[]) AS u
                            ON CONFLICT DO NOTHING
                            RETURNING conversation_id
                        )
                        SELECT id, title, kind, code, last_at, created_at FROM c
                    """, (int(creator), title[:40], _group_code(), int(creator), ids))
                    row = cur.fetchone()
                    if row:
                        break
                if not row:
                    return None
                conv_id = int(row["id"])
                cur.execute("""
                    INSERT INTO app_chat_messages (conversation_id, from_user, text, kind)
                    VALUES (%s, %s, '创建了群聊', 'system')
                """, (conv_id, int(creator)))
                cur.execute("""
                    UPDATE app_conversations SET last_at = now() WHERE id = %s
                """, (conv_id,))
                return {"id": conv_id, "kind": "group", "title": row["title"],
                        "code": row.get("code"), "member_ids": ids,
                        "created_at": _iso(row["created_at"])}
    finally:
        conn.close()


def list_conversations(user_id: int, limit: int = 30, offset: int = 0) -> dict:
    """会话列表：分页返回，按最后一条消息时间倒序。

    返回 {"items": [...], "has_more": bool}；has_more 用"多取一条"判断，
    不做 count(*)，少一次往返。
    """
    limit = max(1, min(int(limit or 30), 60))
    offset = max(0, int(offset or 0))
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    SELECT c.id, c.kind, c.title, c.last_at,
                           p.id AS peer_id, p.nickname AS peer_nickname,
                           p.phone AS peer_phone, p.avatar_updated_at AS peer_avatar_at,
                           m.kind AS last_kind, m.text AS last_text,
                           m.created_at AS last_message_at,
                           (SELECT count(*)::int FROM app_chat_messages x
                             WHERE x.conversation_id = c.id
                               AND x.from_user <> %(me)s AND x.read_at IS NULL) AS unread,
                           (SELECT json_agg(json_build_object(
                                      'id', mm.user_id,
                                      'nickname', mu.nickname,
                                      'role', mm.role) ORDER BY mm.joined_at)
                              FROM app_chat_members mm
                              JOIN app_users mu ON mu.id = mm.user_id
                             WHERE mm.conversation_id = c.id) AS members
                      FROM app_chat_members me
                      JOIN app_conversations c ON c.id = me.conversation_id
                      LEFT JOIN app_chat_members pm
                             ON pm.conversation_id = c.id
                            AND c.kind = 'direct' AND pm.user_id <> %(me)s
                      LEFT JOIN app_users p ON p.id = pm.user_id
                      LEFT JOIN LATERAL (
                           SELECT kind, text, created_at FROM app_chat_messages z
                            WHERE z.conversation_id = c.id
                            ORDER BY z.id DESC LIMIT 1
                      ) m ON true
                     WHERE me.user_id = %(me)s
                     ORDER BY COALESCE(m.created_at, c.last_at) DESC
                     LIMIT %(lim)s OFFSET %(off)s
                """, {"me": int(user_id), "lim": limit + 1, "off": offset})
                rows = cur.fetchall()
                has_more = len(rows) > limit
                out = []
                for r in rows[:limit]:
                    d = dict(r)
                    d["id"] = int(d["id"])
                    d["kind"] = d.get("kind") or "direct"
                    d["peer_id"] = int(d["peer_id"]) if d.get("peer_id") is not None else None
                    d["peer_phone_masked"] = _mask_phone(d.get("peer_phone") or "")
                    d.pop("peer_phone", None)
                    d["unread"] = int(d.get("unread") or 0)
                    if d.get("peer_nickname"):
                        d["display_name"] = d["peer_nickname"]
                    else:
                        d["display_name"] = d.get("title") or "群聊"
                    d["last_text"] = _preview(d.get("last_kind"), d.get("last_text") or "")
                    for k in ("last_at", "last_message_at", "peer_avatar_at"):
                        d[k] = _iso(d.get(k))
                    out.append(d)
                return {"items": out, "has_more": has_more, "limit": limit, "offset": offset}
    finally:
        conn.close()


def chat_reads(conversation_id: int, user_id: int) -> dict | None:
    """已读位置：每个成员的 last_read_id。不是成员返回 None。"""
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    SELECT 1 FROM app_chat_members
                     WHERE conversation_id = %s AND user_id = %s
                """, (int(conversation_id), int(user_id)))
                if not cur.fetchone():
                    return None
                cur.execute("""
                    SELECT user_id, last_read_id FROM app_chat_members
                     WHERE conversation_id = %s
                """, (int(conversation_id),))
                return {"members": [
                    {"id": int(r["user_id"]), "last_read_id": int(r["last_read_id"] or 0)}
                    for r in cur.fetchall()
                ]}
    finally:
        conn.close()


def search_users(q: str, me_id: int, limit: int = 20) -> list[dict]:
    """按手机号 / 昵称 / 城市 / 简介搜人，按匹配度排序。

    只看得到脱敏手机号；返回分值是给前端排序用的，不解释权重。
    """
    q = (q or "").strip()
    if not q:
        return []
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    SELECT u.id, u.nickname, u.bio, u.city, u.phone,
                           u.avatar_updated_at,
                           CASE
                             WHEN u.phone = %(q)s THEN 100
                             WHEN lower(u.nickname) = lower(%(q)s) THEN 90
                             WHEN lower(u.nickname) LIKE lower(%(q)s) || '%%' THEN 80
                             WHEN lower(u.nickname) LIKE '%%' || lower(%(q)s) || '%%' THEN 70
                             WHEN u.city = %(q)s THEN 60
                             WHEN lower(coalesce(u.bio, '')) LIKE '%%' || lower(%(q)s) || '%%' THEN 50
                             WHEN u.phone LIKE %(q)s || '%%' THEN 40
                             ELSE 10
                           END AS score
                      FROM app_users u
                     WHERE u.id <> %(me)s
                       AND (u.phone = %(q)s OR u.phone LIKE %(q)s || '%%'
                            OR lower(u.nickname) LIKE '%%' || lower(%(q)s) || '%%'
                            OR lower(coalesce(u.bio, '')) LIKE '%%' || lower(%(q)s) || '%%'
                            OR lower(coalesce(u.city, '')) LIKE '%%' || lower(%(q)s) || '%%')
                     ORDER BY score DESC, u.last_login DESC NULLS LAST
                     LIMIT %(lim)s
                """, {"q": q, "me": int(me_id), "lim": max(1, min(int(limit or 20), 50))})
                out = []
                for r in cur.fetchall():
                    d = dict(r)
                    out.append({
                        "id": int(d["id"]),
                        "nickname": d.get("nickname") or "用户",
                        "bio": d.get("bio") or "",
                        "city": d.get("city") or "",
                        "phone_masked": _mask_phone(d.get("phone") or ""),
                        "avatar_at": _iso(d.get("avatar_updated_at")),
                        "score": int(d.get("score") or 0),
                    })
                return out
    finally:
        conn.close()


def search_groups(q: str, me_id: int, limit: int = 20) -> list[dict]:
    """按群码或群名搜群。只返回群名/群码/人数，不暴露成员。"""
    q = (q or "").strip()
    if not q:
        return []
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    SELECT c.id, c.title, c.code, c.notice,
                           (SELECT count(*)::int FROM app_chat_members m
                             WHERE m.conversation_id = c.id) AS n,
                           EXISTS (SELECT 1 FROM app_chat_members m2
                                    WHERE m2.conversation_id = c.id
                                      AND m2.user_id = %(me)s) AS joined,
                           EXISTS (SELECT 1 FROM app_group_join_requests r2
                                    WHERE r2.conversation_id = c.id
                                      AND r2.user_id = %(me)s
                                      AND r2.status = 'pending') AS pending
                      FROM app_conversations c
                     WHERE c.kind = 'group'
                       AND (c.code = %(q)s OR c.title ILIKE '%%' || %(q)s || '%%')
                     ORDER BY (c.code = %(q)s) DESC, n DESC
                     LIMIT %(lim)s
                """, {"q": q, "me": int(me_id), "lim": max(1, min(int(limit or 20), 50))})
                out = []
                for r in cur.fetchall():
                    d = dict(r)
                    out.append({
                        "id": int(d["id"]),
                        "title": d.get("title") or "群聊",
                        "code": d.get("code") or "",
                        "notice": d.get("notice") or "",
                        "member_count": int(d.get("n") or 0),
                        "joined": bool(d.get("joined")),
                        "pending": bool(d.get("pending")),
                    })
                return out
    finally:
        conn.close()


def join_group(conversation_id: int, user_id: int) -> dict | None:
    """按群码/群名加入群：已经是成员就返回 joined=False, already=True。"""
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    WITH ok AS (
                        SELECT id, title, code FROM app_conversations
                         WHERE id = %s AND kind = 'group'
                    ), ins AS (
                        INSERT INTO app_chat_members (conversation_id, user_id, role)
                        SELECT id, %s, 'member' FROM ok
                        ON CONFLICT DO NOTHING
                        RETURNING conversation_id
                    )
                    SELECT (SELECT count(*) FROM ok)  AS exists_conv,
                           (SELECT count(*) FROM ins) AS added,
                           (SELECT title FROM ok)     AS title,
                           (SELECT code FROM ok)      AS code
                """, (int(conversation_id), int(user_id)))
                r = cur.fetchone()
                if not r or not int(r.get("exists_conv") or 0):
                    return None
                added = bool(int(r.get("added") or 0))
                if added:
                    cur.execute("""
                        INSERT INTO app_chat_messages (conversation_id, from_user, text, kind)
                        VALUES (%s, %s, '加入了群聊', 'system')
                    """, (int(conversation_id), int(user_id)))
                    cur.execute("UPDATE app_conversations SET last_at = now() WHERE id = %s",
                                (int(conversation_id),))
                return {"id": int(conversation_id), "title": r.get("title") or "",
                        "code": r.get("code") or "", "joined": added,
                        "already": not added}
    finally:
        conn.close()


def request_join_group(conversation_id: int, user_id: int) -> dict | None:
    """申请加入群：写一条 pending 申请；已经是成员/已申请返回状态。"""
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    SELECT id, title, code, user_a FROM app_conversations
                     WHERE id = %s AND kind = 'group'
                """, (int(conversation_id),))
                g = cur.fetchone()
                if not g:
                    return None
                cur.execute("""
                    SELECT 1 FROM app_chat_members
                     WHERE conversation_id = %s AND user_id = %s
                """, (int(conversation_id), int(user_id)))
                if cur.fetchone():
                    return {"joined": True, "pending": False, "id": int(conversation_id),
                            "title": g.get("title") or ""}
                cur.execute("""
                    INSERT INTO app_group_join_requests (conversation_id, user_id, status)
                    VALUES (%s, %s, 'pending')
                    ON CONFLICT (conversation_id, user_id)
                    DO UPDATE SET status = 'pending', updated_at = now()
                    RETURNING id
                """, (int(conversation_id), int(user_id)))
                rid = cur.fetchone()
                cur.execute("""
                    UPDATE app_conversations SET last_at = now() WHERE id = %s
                """, (int(conversation_id),))
                return {"joined": False, "pending": True, "request_id": int(rid["id"]),
                        "id": int(conversation_id), "title": g.get("title") or "",
                        "owner_id": int(g["user_a"])}
    finally:
        conn.close()


def list_join_requests(conversation_id: int, user_id: int) -> list[dict] | None:
    """群主查看待审申请；不是群主返回 None。"""
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    SELECT 1 FROM app_chat_members
                     WHERE conversation_id = %s AND user_id = %s AND role = 'owner'
                """, (int(conversation_id), int(user_id)))
                if not cur.fetchone():
                    return None
                cur.execute("""
                    SELECT r.id, r.user_id, r.created_at, u.nickname, u.city, u.bio,
                           u.avatar_updated_at
                      FROM app_group_join_requests r
                      JOIN app_users u ON u.id = r.user_id
                     WHERE r.conversation_id = %s AND r.status = 'pending'
                     ORDER BY r.created_at ASC
                """, (int(conversation_id),))
                out = []
                for r in cur.fetchall():
                    d = dict(r)
                    out.append({
                        "id": int(d["id"]),
                        "user_id": int(d["user_id"]),
                        "nickname": d.get("nickname") or "用户",
                        "city": d.get("city") or "",
                        "bio": d.get("bio") or "",
                        "avatar_at": _iso(d.get("avatar_updated_at")),
                        "created_at": _iso(d.get("created_at")),
                    })
                return out
    finally:
        conn.close()


def review_join_request(conversation_id: int, owner: int, request_id: int,
                        approve: bool) -> dict | None:
    """群主通过/拒绝入群申请。通过时补成员 + 系统消息，并返回申请人 id 供通知。"""
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    SELECT 1 FROM app_chat_members
                     WHERE conversation_id = %s AND user_id = %s AND role = 'owner'
                """, (int(conversation_id), int(owner)))
                if not cur.fetchone():
                    return None
                cur.execute("""
                    SELECT r.id, r.user_id, u.nickname
                      FROM app_group_join_requests r JOIN app_users u ON u.id = r.user_id
                     WHERE r.id = %s AND r.conversation_id = %s AND r.status = 'pending'
                """, (int(request_id), int(conversation_id)))
                row = cur.fetchone()
                if not row:
                    return {"ok": False, "reason": "gone"}
                uid = int(row["user_id"])
                status = "approved" if approve else "rejected"
                cur.execute("""
                    UPDATE app_group_join_requests SET status = %s, updated_at = now()
                     WHERE id = %s
                """, (status, int(request_id)))
                if approve:
                    cur.execute("""
                        INSERT INTO app_chat_members (conversation_id, user_id, role)
                        VALUES (%s, %s, 'member')
                        ON CONFLICT DO NOTHING
                    """, (int(conversation_id), uid))
                    cur.execute("""
                        INSERT INTO app_chat_messages (conversation_id, from_user, text, kind)
                        VALUES (%s, %s, %s, 'system')
                    """, (int(conversation_id), int(owner),
                          (row.get("nickname") or "成员") + " 加入了群聊"))
                    cur.execute("UPDATE app_conversations SET last_at = now() WHERE id = %s",
                                (int(conversation_id),))
                return {"ok": True, "user_id": uid, "nickname": row.get("nickname") or "用户",
                        "status": status}
    finally:
        conn.close()


def set_group_notice(conversation_id: int, user_id: int, notice: str) -> bool:
    """群公告：只有群主能改。空串表示清空。"""
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    UPDATE app_conversations c SET notice = %s
                     WHERE c.id = %s AND c.kind = 'group'
                       AND EXISTS (SELECT 1 FROM app_chat_members mm
                                    WHERE mm.conversation_id = c.id
                                      AND mm.user_id = %s AND mm.role = 'owner')
                    RETURNING c.id
                """, ((notice or "")[:200], int(conversation_id), int(user_id)))
                return bool(cur.fetchone())
    finally:
        conn.close()


def _mask_phone(p: str) -> str:
    p = str(p or "")
    return p[:3] + "****" + p[-4:] if len(p) == 11 else ""


def list_chat_messages(conversation_id: int, user_id: int, after_id: int = 0,
                       before_id: int = 0, limit: int = 50) -> list[dict] | None:
    """历史消息：after_id 增量轮询；before_id 往上翻。不是成员返回 None。"""
    limit = max(1, min(int(limit or 50), 100))
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    SELECT 1 FROM app_chat_members
                     WHERE conversation_id = %s AND user_id = %s
                """, (int(conversation_id), int(user_id)))
                if not cur.fetchone():
                    return None
                base = """
                    SELECT m.id, m.conversation_id, m.from_user, m.text, m.kind,
                           m.payload, m.media_id, m.created_at, m.read_at,
                           u.nickname AS from_nickname,
                           u.avatar_updated_at AS from_avatar_at
                      FROM app_chat_messages m
                      LEFT JOIN app_users u ON u.id = m.from_user
                     WHERE m.conversation_id = %s
                """
                params = [int(conversation_id)]
                if before_id:
                    sql = base + " AND m.id < %s ORDER BY m.id DESC LIMIT %s"
                    params += [int(before_id), limit]
                    cur.execute(sql, params)
                    rows = list(reversed(cur.fetchall()))
                else:
                    sql = base + " AND m.id > %s ORDER BY m.id ASC LIMIT %s"
                    params += [int(after_id or 0), limit]
                    cur.execute(sql, params)
                    rows = cur.fetchall()
                out = []
                for r in rows:
                    d = _msg_dict(r)
                    d["from_nickname"] = d.get("from_nickname") or "用户"
                    d["from_avatar_at"] = _iso(d.get("from_avatar_at"))
                    out.append(d)
                return out
    finally:
        conn.close()


def add_chat_message(conversation_id: int, from_user: int, text: str) -> dict | None:
    return send_chat_message(conversation_id, from_user, text)


def mark_chat_read(conversation_id: int, user_id: int) -> None:
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor() as cur:
                cur.execute("""
                    WITH ok AS (
                        SELECT 1 FROM app_chat_members
                         WHERE conversation_id = %(c)s AND user_id = %(u)s
                    ), mx AS (
                        SELECT max(id) AS mid FROM app_chat_messages
                         WHERE conversation_id = %(c)s
                    ), upd AS (
                        UPDATE app_chat_messages SET read_at = now()
                         WHERE conversation_id = %(c)s
                           AND from_user <> %(u)s AND read_at IS NULL
                           AND EXISTS (SELECT 1 FROM ok)
                    )
                    UPDATE app_chat_members
                       SET last_read_id = GREATEST(last_read_id, COALESCE((SELECT mid FROM mx), 0))
                     WHERE conversation_id = %(c)s AND user_id = %(u)s
                """, {"c": int(conversation_id), "u": int(user_id)})
    finally:
        conn.close()


def send_chat_message(conversation_id: int, from_user: int, text: str,
                      kind: str = "text", payload: dict | None = None,
                      media_id: int | None = None) -> dict | None:
    """一条 SQL 完成"校验成员 + 插消息 + 更新会话时间"。"""
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    WITH ok AS (
                        SELECT 1 FROM app_chat_members
                         WHERE conversation_id = %(c)s AND user_id = %(u)s
                    ), ins AS (
                        INSERT INTO app_chat_messages
                            (conversation_id, from_user, text, kind, payload, media_id)
                        SELECT %(c)s, %(u)s, %(t)s, %(k)s, %(p)s::jsonb, %(m)s
                         WHERE EXISTS (SELECT 1 FROM ok)
                        RETURNING id, conversation_id, from_user, text, kind, payload,
                                  media_id, created_at
                    ), upd AS (
                        UPDATE app_conversations SET last_at = now()
                         WHERE id IN (SELECT conversation_id FROM ins)
                        RETURNING id
                    )
                    SELECT * FROM ins
                """, {"c": int(conversation_id), "u": int(from_user),
                      "t": text or "", "k": kind or "text",
                      "p": json.dumps(payload, ensure_ascii=False) if payload else None,
                      "m": int(media_id) if media_id else None})
                row = cur.fetchone()
                if not row:
                    return None
                return _msg_dict(row)
    finally:
        conn.close()


# ---------- 群管理（V14.1）：改名 / 拉人 / 移除 / 退群 ----------
def _nick_of(cur, user_id: int) -> str:
    cur.execute("SELECT nickname FROM app_users WHERE id = %s", (int(user_id),))
    row = cur.fetchone()
    return (row or {}).get("nickname") or "成员"


def group_info(conversation_id: int, user_id: int) -> dict | None:
    """群资料 + 成员；不是成员返回 None。"""
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    SELECT c.id, c.kind, c.title, c.notice, c.code, c.last_at, c.created_at,
                           (SELECT mm.role FROM app_chat_members mm
                             WHERE mm.conversation_id = c.id AND mm.user_id = %s) AS my_role
                      FROM app_conversations c
                     WHERE c.id = %s
                """, (int(user_id), int(conversation_id)))
                conv = cur.fetchone()
                if not conv or not conv.get("my_role"):
                    return None
                cur.execute("""
                    SELECT u.id, u.nickname, u.avatar_updated_at, mm.role, mm.joined_at
                      FROM app_chat_members mm
                      JOIN app_users u ON u.id = mm.user_id
                     WHERE mm.conversation_id = %s
                     ORDER BY mm.joined_at ASC, u.id ASC
                """, (int(conversation_id),))
                members = []
                for r in cur.fetchall():
                    d = dict(r)
                    members.append({
                        "id": int(d["id"]),
                        "nickname": d.get("nickname") or "成员",
                        "avatar_at": _iso(d.get("avatar_updated_at")),
                        "role": d.get("role") or "member",
                        "joined_at": _iso(d.get("joined_at")),
                    })
                return {
                    "id": int(conv["id"]),
                    "kind": conv.get("kind") or "direct",
                    "title": conv.get("title") or "",
                    "notice": conv.get("notice") or "",
                    "code": conv.get("code") or "",
                    "last_at": _iso(conv.get("last_at")),
                    "created_at": _iso(conv.get("created_at")),
                    "my_role": conv["my_role"],
                    "can_manage": conv["my_role"] == "owner",
                    "members": members,
                }
    finally:
        conn.close()


def rename_group(conversation_id: int, user_id: int, title: str) -> bool:
    """只有群主能改名。"""
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    UPDATE app_conversations c SET title = %s
                     WHERE c.id = %s AND c.kind = 'group'
                       AND EXISTS (SELECT 1 FROM app_chat_members mm
                                    WHERE mm.conversation_id = c.id
                                      AND mm.user_id = %s AND mm.role = 'owner')
                    RETURNING c.id
                """, (title[:40], int(conversation_id), int(user_id)))
                if not cur.fetchone():
                    return False
                cur.execute("""
                    INSERT INTO app_chat_messages (conversation_id, from_user, text, kind)
                    VALUES (%s, %s, %s, 'system')
                """, (int(conversation_id), int(user_id), "把群名改成「" + title[:40] + "」"))
                cur.execute("UPDATE app_conversations SET last_at = now() WHERE id = %s",
                            (int(conversation_id),))
                return True
    finally:
        conn.close()


def add_group_members(conversation_id: int, user_id: int, member_ids: list[int]) -> list[dict] | None:
    """任何群成员都能拉人；已经是成员的自动跳过。返回新加入的人。"""
    ids = [int(x) for x in (member_ids or [])]
    if not ids:
        return []
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    SELECT 1 FROM app_chat_members
                     WHERE conversation_id = %s AND user_id = %s
                """, (int(conversation_id), int(user_id)))
                if not cur.fetchone():
                    return None
                cur.execute("""
                    WITH ins AS (
                        INSERT INTO app_chat_members (conversation_id, user_id, role)
                        SELECT %s, u, 'member'
                          FROM unnest(%s::bigint[]) AS u
                         WHERE EXISTS (SELECT 1 FROM app_users au WHERE au.id = u)
                        ON CONFLICT DO NOTHING
                        RETURNING user_id
                    )
                    SELECT ins.user_id, au.nickname
                      FROM ins JOIN app_users au ON au.id = ins.user_id
                """, (int(conversation_id), ids))
                added = [dict(r) for r in cur.fetchall()]
                if added:
                    names = "、".join([(a.get("nickname") or "成员") for a in added][:6])
                    cur.execute("""
                        INSERT INTO app_chat_messages (conversation_id, from_user, text, kind)
                        VALUES (%s, %s, %s, 'system')
                    """, (int(conversation_id), int(user_id), "邀请 " + names + " 加入群聊"))
                    cur.execute("UPDATE app_conversations SET last_at = now() WHERE id = %s",
                                (int(conversation_id),))
                return [{"id": int(a["user_id"]), "nickname": a.get("nickname") or "成员"} for a in added]
    finally:
        conn.close()


def remove_group_member(conversation_id: int, operator: int, target: int) -> dict | None:
    """群主可以移除别人；任何人可以移除自己（=退群）。

    返回 {removed, left, reason}；不是成员或没权限返回 None。
    最后一个人退群时，会话连同消息一起删掉。
    """
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    SELECT role FROM app_chat_members
                     WHERE conversation_id = %s AND user_id = %s
                """, (int(conversation_id), int(operator)))
                op = cur.fetchone()
                if not op:
                    return None
                self_leave = int(operator) == int(target)
                if not self_leave and op.get("role") != "owner":
                    return None
                cur.execute("""
                    SELECT role FROM app_chat_members
                     WHERE conversation_id = %s AND user_id = %s
                """, (int(conversation_id), int(target)))
                tgt = cur.fetchone()
                if not tgt:
                    return {"removed": False, "reason": "not_member"}
                name = _nick_of(cur, int(target))
                cur.execute("""
                    DELETE FROM app_chat_members
                     WHERE conversation_id = %s AND user_id = %s
                """, (int(conversation_id), int(target)))
                cur.execute("""
                    SELECT count(*)::int AS n FROM app_chat_members WHERE conversation_id = %s
                """, (int(conversation_id),))
                left_n = int(cur.fetchone()["n"])
                if left_n == 0:
                    cur.execute("DELETE FROM app_conversations WHERE id = %s",
                                (int(conversation_id),))
                    return {"removed": True, "left": True, "empty": True}
                # 群主走了：把最早的成员提成群主，别让群变成没人能管
                if tgt.get("role") == "owner":
                    cur.execute("""
                        SELECT user_id FROM app_chat_members
                         WHERE conversation_id = %s
                         ORDER BY joined_at ASC, user_id ASC LIMIT 1
                    """, (int(conversation_id),))
                    nxt = cur.fetchone()
                    if nxt:
                        cur.execute("""
                            UPDATE app_chat_members SET role = 'owner'
                             WHERE conversation_id = %s AND user_id = %s
                        """, (int(conversation_id), int(nxt["user_id"])))
                text = (name + " 退出了群聊") if self_leave else (name + " 被移出群聊")
                cur.execute("""
                    INSERT INTO app_chat_messages (conversation_id, from_user, text, kind)
                    VALUES (%s, %s, %s, 'system')
                """, (int(conversation_id), int(operator), text))
                cur.execute("UPDATE app_conversations SET last_at = now() WHERE id = %s",
                            (int(conversation_id),))
                return {"removed": True, "left": self_leave}
    finally:
        conn.close()


def recall_message(message_id: int, user_id: int, window_seconds: int = 120) -> str:
    """撤回自己的消息（两分钟内）。返回 ok / denied / gone。

    撤回时把消息和它带的图片/语音一起删掉——这也是媒体唯一的回收路径。
    """
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    SELECT m.id, m.from_user, m.media_id, m.created_at,
                           (extract(epoch from (now() - m.created_at)))::int AS age
                      FROM app_chat_messages m
                     WHERE m.id = %s
                """, (int(message_id),))
                row = cur.fetchone()
                if not row:
                    return "gone"
                if row.get("from_user") is None or int(row["from_user"]) != int(user_id):
                    return "denied"
                if int(row.get("age") or 0) > int(window_seconds):
                    return "denied"
                # 软撤回：留一行占位，对方轮询时能看到"撤回了一条消息"，
                # 而不是消息凭空消失（那会让人以为是丢消息）。
                cur.execute("""
                    UPDATE app_chat_messages
                       SET kind = 'recalled', text = '', payload = NULL, media_id = NULL
                     WHERE id = %s
                """, (int(message_id),))
                if row.get("media_id"):
                    cur.execute("SELECT object_key FROM app_chat_media WHERE id = %s",
                                (int(row["media_id"]),))
                    mk = cur.fetchone()
                    cur.execute("DELETE FROM app_chat_media WHERE id = %s",
                                (int(row["media_id"]),))
                    if mk and mk.get("object_key"):
                        try:
                            import media_store
                            media_store.delete(mk["object_key"])
                        except Exception:  # noqa: BLE001
                            pass
                return "ok"
    finally:
        conn.close()


# ---------------- 聊天媒体（图片 / 语音） ----------------
def add_chat_media(conversation_id: int, user_id: int, kind: str, mime: str,
                   blob: bytes | None, width: int | None = None, height: int | None = None,
                   duration_ms: int | None = None,
                   object_key: str | None = None,
                   size_bytes: int | None = None) -> dict | None:
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    INSERT INTO app_chat_media
                        (conversation_id, uploader_id, kind, mime, bytes, width, height,
                         duration_ms, object_key, size_bytes)
                    SELECT %(c)s, %(u)s, %(k)s, %(mime)s, %(b)s, %(w)s, %(h)s, %(d)s,
                           %(key)s, %(size)s
                     WHERE EXISTS (
                        SELECT 1 FROM app_chat_members
                         WHERE conversation_id = %(c)s AND user_id = %(u)s
                     )
                    RETURNING id, kind, mime, width, height, duration_ms, object_key, size_bytes
                """, {"c": int(conversation_id), "u": int(user_id), "k": kind,
                      "mime": mime, "b": blob, "w": width, "h": height, "d": duration_ms,
                      "key": object_key, "size": size_bytes})
                row = cur.fetchone()
                if not row:
                    return None
                d = dict(row)
                d["id"] = int(d["id"])
                return d
    finally:
        conn.close()


def cleanup_stale_conversations(months: int = 24, do_delete: bool = False) -> int:
    """清理 N 个月没有动静的会话（用户要求：1~2 年没继续聊/没打开就删）。

    last_at 是会话最后活跃时间；删会话会级联删成员、消息、媒体、入群申请。
    默认只统计，do_delete=True 才真删；删之前把对象存储里的媒体 key 也清掉。
    """
    months = max(1, int(months))
    keys: list[str] = []
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT count(*) FROM app_conversations "
                    "WHERE last_at < now() - (%s || ' months')::interval",
                    (months,),
                )
                n = int(cur.fetchone()[0])
                if do_delete:
                    cur.execute(
                        "SELECT md.object_key FROM app_chat_media md "
                        "JOIN app_conversations c ON c.id = md.conversation_id "
                        "WHERE c.last_at < now() - (%s || ' months')::interval "
                        "AND md.object_key IS NOT NULL",
                        (months,),
                    )
                    keys = [r[0] for r in cur.fetchall() if r[0]]
                    cur.execute(
                        "DELETE FROM app_conversations "
                        "WHERE last_at < now() - (%s || ' months')::interval",
                        (months,),
                    )
                return n
    finally:
        conn.close()
        if keys:
            try:
                import media_store
                for k in keys:
                    media_store.delete(k)
            except Exception:  # noqa: BLE001
                pass


def migrate_chat_media_to_cos(limit: int = 200, do_migrate: bool = False) -> dict:
    """把还在 bytea 里的聊天媒体迁到对象存储（幂等，供脚本/管理员接口复用）。"""
    try:
        import media_store
    except Exception:  # noqa: BLE001
        return {"ok": False, "reason": "media_store 不可用"}
    if not media_store.enabled():
        return {"ok": False, "reason": "对象存储未配置（S3_*）"}

    def ext_for(mime: str, kind: str) -> str:
        m = (mime or "").lower()
        if kind == "voice":
            if "mp4" in m or "aac" in m:
                return "m4a"
            return "webm"
        if "png" in m:
            return "png"
        return "jpg"

    migrated = failed = 0
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT id, conversation_id, kind, mime, bytes
                      FROM app_chat_media
                     WHERE bytes IS NOT NULL AND object_key IS NULL
                     ORDER BY id LIMIT %s
                """, (max(1, int(limit)),))
                rows = cur.fetchall()
                if not do_migrate:
                    return {"ok": True, "pending": len(rows), "migrated": 0,
                            "failed": 0, "dry_run": True}
                for r in rows:
                    mid, conv, kind, mime, blob = r
                    if isinstance(blob, memoryview):
                        blob = blob.tobytes()
                    key = f"chat/{int(conv)}/{int(mid)}.{ext_for(mime, kind)}"
                    if not media_store.put(key, blob, mime):
                        failed += 1
                        continue
                    back = media_store.get(key)
                    if back is None or len(back) != len(blob):
                        failed += 1
                        continue
                    cur.execute(
                        "UPDATE app_chat_media SET object_key=%s, size_bytes=%s, bytes=NULL "
                        "WHERE id=%s", (key, len(blob), int(mid)))
                    migrated += 1
                return {"ok": True, "pending": len(rows), "migrated": migrated,
                        "failed": failed, "dry_run": False}
    finally:
        conn.close()


def cleanup_orphan_media(days: int = 7, do_delete: bool = False) -> int:
    """清理没有任何消息引用的聊天媒体（撤回后遗留的、上传到一半的）。

    默认只数不删；`do_delete=True` 才真删。对象存储里的 key 一起删。
    """
    keys: list[str] = []
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor() as cur:
                if do_delete:
                    cur.execute("""
                        SELECT md.object_key FROM app_chat_media md
                         WHERE md.created_at < now() - make_interval(days => %s)
                           AND NOT EXISTS (
                               SELECT 1 FROM app_chat_messages m WHERE m.media_id = md.id
                           )
                           AND md.object_key IS NOT NULL
                    """, (int(days),))
                    keys = [r[0] for r in cur.fetchall() if r[0]]
                    cur.execute("""
                        DELETE FROM app_chat_media md
                         WHERE md.created_at < now() - make_interval(days => %s)
                           AND NOT EXISTS (
                               SELECT 1 FROM app_chat_messages m WHERE m.media_id = md.id
                           )
                        RETURNING md.id
                    """, (int(days),))
                    return len(cur.fetchall())
                cur.execute("""
                    SELECT count(*)::int FROM app_chat_media md
                     WHERE md.created_at < now() - make_interval(days => %s)
                       AND NOT EXISTS (
                           SELECT 1 FROM app_chat_messages m WHERE m.media_id = md.id
                       )
                """, (int(days),))
                row = cur.fetchone()
                return int(row[0] if row else 0)
    finally:
        conn.close()
        if keys:
            try:
                import media_store
                for k in keys:
                    media_store.delete(k)
            except Exception:  # noqa: BLE001
                pass


def get_chat_media(media_id: int, user_id: int) -> dict | None:
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    SELECT md.id, md.mime, md.bytes, md.object_key, md.size_bytes,
                           md.kind, md.duration_ms
                      FROM app_chat_media md
                     WHERE md.id = %s
                       AND EXISTS (
                           SELECT 1 FROM app_chat_members mm
                            WHERE mm.conversation_id = md.conversation_id
                              AND mm.user_id = %s
                       )
                """, (int(media_id), int(user_id)))
                row = cur.fetchone()
                return dict(row) if row else None
    finally:
        conn.close()


# ---------------- 个人资料 / 头像 ----------------
# ---------------- 租房 ----------------
def rent_facets(city_code: str = "450100") -> dict:
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    SELECT district_text AS name, count(*)::int AS n,
                           round(avg(rent_month))::int AS avg_rent
                      FROM app_rent_listings
                     WHERE city_code=%s AND status='active' AND district_text <> ''
                     GROUP BY district_text ORDER BY n DESC
                """, (city_code,))
                districts = [dict(r) for r in cur.fetchall()]
                cur.execute("""
                    SELECT rent_type AS name, count(*)::int AS n
                      FROM app_rent_listings
                     WHERE city_code=%s AND status='active' AND rent_type <> ''
                     GROUP BY rent_type ORDER BY n DESC
                """, (city_code,))
                types = [dict(r) for r in cur.fetchall()]
                cur.execute("SELECT count(*)::int, min(rent_month)::int, max(rent_month)::int "
                            "FROM app_rent_listings WHERE city_code=%s AND status='active'",
                            (city_code,))
                row = cur.fetchone()
                return {"districts": districts, "rent_types": types,
                        "total": int(row["count"]), "min_rent": row["min"],
                        "max_rent": row["max"]}
    finally:
        conn.close()


def list_rent(city_code: str = "450100", districts: str = "", min_rent: float = 0,
              max_rent: float = 0, rooms: str = "", rent_type: str = "", q: str = "",
              sort: str = "default", limit: int = 20, offset: int = 0) -> dict:
    where = ["city_code = %(city)s", "status = 'active'"]
    params: dict = {"city": city_code, "limit": max(1, min(int(limit or 20), 60)),
                    "offset": max(0, int(offset or 0))}
    ds = [x.strip() for x in str(districts or "").split(",") if x.strip()]
    if ds:
        where.append("district_text = ANY(%(ds)s)")
        params["ds"] = ds
    if min_rent and float(min_rent) > 0:
        where.append("rent_month >= %(minr)s")
        params["minr"] = float(min_rent)
    if max_rent and float(max_rent) > 0:
        where.append("rent_month <= %(maxr)s")
        params["maxr"] = float(max_rent)
    rs = [int(x) for x in str(rooms or "").split(",") if str(x).strip().isdigit()]
    if rs:
        where.append("bedrooms = ANY(%(rs)s)")
        params["rs"] = rs
    if rent_type:
        where.append("rent_type = %(rt)s")
        params["rt"] = rent_type
    if q:
        where.append("(community ILIKE %(q)s OR title ILIKE %(q)s OR block ILIKE %(q)s)")
        params["q"] = "%" + str(q).strip() + "%"
    order = {
        "priceAsc": "rent_month ASC NULLS LAST, id DESC",
        "priceDesc": "rent_month DESC NULLS LAST, id DESC",
        "areaDesc": "area_sqm DESC NULLS LAST, id DESC",
        "default": "COALESCE(price_suspect,false) ASC, captured_at DESC NULLS LAST, id DESC",
    }.get(sort, "COALESCE(price_suspect,false) ASC, captured_at DESC NULLS LAST, id DESC")
    wsql = " AND ".join(where)
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(f"SELECT count(*)::int AS n FROM app_rent_listings WHERE {wsql}", params)
                total = int(cur.fetchone()["n"])
                cur.execute(f"""
                    SELECT id, rent_id, source_platform, community, title, district_text,
                           block, address, bedrooms, living_rooms, bathrooms, area_sqm,
                           orientation, floor_info, rent_month, rent_type, tags,
                           facilities, commute, image_key, url, captured_at,
                           COALESCE(price_suspect,false) AS price_suspect,
                           lat, lng
                      FROM app_rent_listings WHERE {wsql}
                     ORDER BY {order}
                     LIMIT %(limit)s OFFSET %(offset)s
                """, params)
                items = []
                for r in cur.fetchall():
                    d = dict(r)
                    if d.get("area_sqm") is not None:
                        d["area_sqm"] = float(d["area_sqm"])
                    if d.get("rent_month") is not None:
                        d["rent_month"] = float(d["rent_month"])
                    items.append(d)
                return {"items": items, "total": total}
    finally:
        conn.close()


def get_rent(rid: int) -> dict | None:
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("SELECT * FROM app_rent_listings WHERE id=%s", (int(rid),))
                r = cur.fetchone()
                if not r:
                    return None
                d = dict(r)
                for k in ("area_sqm", "rent_month"):
                    if d.get(k) is not None:
                        d[k] = float(d[k])
                return d
    finally:
        conn.close()


def platform_contact_user() -> dict | None:
    """平台兜底客服：优先 role=admin，其次 id=1。用于没有经纪人的采集房源。"""
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("SELECT id, nickname FROM app_users WHERE role='admin' ORDER BY id LIMIT 1")
                r = cur.fetchone()
                if not r:
                    cur.execute("SELECT id, nickname FROM app_users ORDER BY id LIMIT 1")
                    r = cur.fetchone()
                return {"id": int(r["id"]), "nickname": r.get("nickname") or "平台顾问"} if r else None
    finally:
        conn.close()


def public_profile(user_id: int, viewer_id: int = 0) -> dict | None:
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    SELECT u.id, u.nickname, u.bio, u.city, u.phone,
                           u.created_at, u.avatar_updated_at, u.last_login,
                           (SELECT count(*)::int FROM app_user_records r
                             WHERE r.user_id = u.id AND r.kind = 'fav') AS fav_count
                      FROM app_users u WHERE u.id = %s
                """, (int(user_id),))
                row = cur.fetchone()
                if not row:
                    return None
                d = dict(row)
                d["id"] = int(d["id"])
                d["phone_masked"] = _mask_phone(d.pop("phone", "") or "")
                d["nickname"] = d.get("nickname") or "用户"
                d["bio"] = d.get("bio") or ""
                d["city"] = d.get("city") or ""
                d["avatar_at"] = _iso(d.get("avatar_updated_at"))
                d["created_at"] = _iso(d.get("created_at"))
                d["last_login"] = _iso(d.get("last_login"))
                d["is_self"] = int(user_id) == int(viewer_id or 0)
                return d
    finally:
        conn.close()


def update_profile(user_id: int, nickname: str | None = None,
                   bio: str | None = None, city: str | None = None) -> dict | None:
    sets, params = [], []
    if nickname is not None:
        sets.append("nickname = %s"); params.append(nickname)
    if bio is not None:
        sets.append("bio = %s"); params.append(bio)
    if city is not None:
        sets.append("city = %s"); params.append(city)
    if not sets:
        return public_profile(user_id, user_id)
    params.append(int(user_id))
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor() as cur:
                cur.execute("UPDATE app_users SET " + ", ".join(sets) + " WHERE id = %s",
                            params)
        return public_profile(user_id, user_id)
    finally:
        conn.close()


def set_avatar(user_id: int, mime: str, blob: bytes) -> dict | None:
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO app_user_avatars (user_id, mime, bytes)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (user_id) DO UPDATE
                       SET mime = EXCLUDED.mime, bytes = EXCLUDED.bytes, updated_at = now()
                """, (int(user_id), mime, blob))
                cur.execute("UPDATE app_users SET avatar_updated_at = now() WHERE id = %s",
                            (int(user_id),))
        return public_profile(user_id, user_id)
    finally:
        conn.close()


def avatar_blob(user_id: int) -> dict | None:
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("SELECT mime, bytes, updated_at FROM app_user_avatars WHERE user_id = %s",
                            (int(user_id),))
                row = cur.fetchone()
                if not row:
                    return None
                d = dict(row)
                d["updated_at"] = _iso(d.get("updated_at"))
                return d
    finally:
        conn.close()


# ---------------- 浏览 / 收藏 / 推演记录 ----------------
def record_upsert(user_id: int, kind: str, ref: str, payload: dict | None = None) -> dict | None:
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    INSERT INTO app_user_records (user_id, kind, ref, payload)
                    VALUES (%s, %s, %s, %s::jsonb)
                    ON CONFLICT (user_id, kind, ref)
                    DO UPDATE SET payload = EXCLUDED.payload, updated_at = now()
                    RETURNING id, kind, ref, created_at, updated_at
                """, (int(user_id), kind, ref,
                      json.dumps(payload, ensure_ascii=False) if payload else None))
                row = cur.fetchone()
                if not row:
                    return None
                d = dict(row)
                d["id"] = int(d["id"])
                d["created_at"] = _iso(d.get("created_at"))
                d["updated_at"] = _iso(d.get("updated_at"))
                return d
    finally:
        conn.close()


def records_summary(user_id: int) -> dict:
    """一次往返拿到三个角标的数量。"""
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    SELECT kind, count(*)::int AS n
                      FROM app_user_records WHERE user_id = %s
                     GROUP BY kind
                """, (int(user_id),))
                out = {"view": 0, "fav": 0, "sim": 0}
                for r in cur.fetchall():
                    k = r["kind"]
                    if k in out:
                        out[k] = int(r["n"] or 0)
                return out
    finally:
        conn.close()


def list_user_records(user_id: int, kind: str = "", limit: int = 50,
                      offset: int = 0) -> list[dict]:
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    SELECT id, kind, ref, payload, created_at, updated_at
                      FROM app_user_records
                     WHERE user_id = %s AND (%s = '' OR kind = %s)
                     ORDER BY updated_at DESC
                     LIMIT %s OFFSET %s
                """, (int(user_id), kind, kind,
                      max(1, min(int(limit or 50), 200)), max(0, int(offset or 0))))
                out = []
                for r in cur.fetchall():
                    d = dict(r)
                    d["id"] = int(d["id"])
                    if isinstance(d.get("payload"), str):
                        try:
                            d["payload"] = json.loads(d["payload"])
                        except Exception:  # noqa: BLE001
                            d["payload"] = None
                    d["created_at"] = _iso(d.get("created_at"))
                    d["updated_at"] = _iso(d.get("updated_at"))
                    out.append(d)
                return out
    finally:
        conn.close()


def delete_record(user_id: int, kind: str, ref: str) -> bool:
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor() as cur:
                cur.execute("DELETE FROM app_user_records WHERE user_id = %s AND kind = %s AND ref = %s",
                            (int(user_id), kind, ref))
                return cur.rowcount > 0
    finally:
        conn.close()


# ---------------- 系统通知 ----------------
def add_notification(user_id: int, title: str, body: str, kind: str = "system") -> None:
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO app_notifications (user_id, title, body, kind)
                    VALUES (%s, %s, %s, %s)
                """, (int(user_id), title[:60], body[:500], kind))
    finally:
        conn.close()


def list_notifications(user_id: int, after_id: int = 0, limit: int = 50) -> list[dict]:
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    SELECT id, title, body, kind, created_at, read_at
                      FROM app_notifications
                     WHERE user_id = %s AND id > %s
                     ORDER BY id ASC LIMIT %s
                """, (int(user_id), int(after_id or 0), max(1, min(int(limit or 50), 200))))
                out = []
                for r in cur.fetchall():
                    d = dict(r)
                    d["id"] = int(d["id"])
                    d["created_at"] = _iso(d.get("created_at"))
                    d["read_at"] = _iso(d.get("read_at"))
                    out.append(d)
                return out
    finally:
        conn.close()


def mark_notifications_read(user_id: int) -> None:
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor() as cur:
                cur.execute("UPDATE app_notifications SET read_at = now() "
                            "WHERE user_id = %s AND read_at IS NULL", (int(user_id),))
    finally:
        conn.close()


def unread_total(user_id: int) -> dict:
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    SELECT
                      (SELECT count(*)::int FROM app_chat_messages m
                         JOIN app_chat_members mm ON mm.conversation_id = m.conversation_id
                        WHERE mm.user_id = %s
                          AND m.from_user <> %s AND m.read_at IS NULL) AS chats,
                      (SELECT count(*)::int FROM app_notifications
                        WHERE user_id = %s AND read_at IS NULL) AS notices
                """, (int(user_id), int(user_id), int(user_id)))
                d = dict(cur.fetchone())
                return {"chats": int(d.get("chats") or 0),
                        "notices": int(d.get("notices") or 0),
                        "total": int(d.get("chats") or 0) + int(d.get("notices") or 0)}
    finally:
        conn.close()


# =====================================================================
# V12.0 房源检索（筛选下推）+ 详情
# ---------------------------------------------------------------------
# SQL 由 listings_search.py 拼（纯函数、可单测），这里只负责执行。
# 注意：接口层只查 status='active'；销售/后台用自己的查询，别混。
# =====================================================================
def search_listings(where: str, params: dict, sort: str = "default",
                    limit: int = 20, offset: int = 0,
                    work: tuple[float, float] | None = None,
                    budget_wan: float = 0) -> list[dict]:
    import listings_search
    return _query(listings_search.search_sql(where, sort, limit, offset, work, budget_wan), params)


def count_listings(where: str, params: dict) -> int:
    import listings_search
    rows = _query(listings_search.count_sql(where), params)
    return int(rows[0]["n"]) if rows else 0


def listing_facets(where: str, params: dict) -> dict:
    """一次查询拿区域 + 板块两组聚合（见 listings_search.facets_sql）。"""
    import listings_search
    rows = _query(listings_search.facets_sql(where), params)
    out = {"districts": [], "blocks": []}
    for r in rows:
        item = {"name": r.get("name"), "n": int(r.get("n") or 0),
                "avg_price_sqm": r.get("avg_price_sqm"),
                "avg_price_wan": r.get("avg_price_wan"),
                "min_price_wan": r.get("min_price_wan"),
                "max_price_wan": r.get("max_price_wan")}
        if r.get("kind") == "block":
            out["blocks"].append(item)
        else:
            out["districts"].append(item)
    return out


def listing_blocks(where: str, params: dict, limit: int = 80) -> list[dict]:
    import listings_search
    return _query(listings_search.blocks_sql(where, limit), params)


def listing_detail(listing_id: int) -> dict | None:
    import listings_search
    rows = _query(listings_search.DETAIL_SQL, {"id": int(listing_id)})
    return rows[0] if rows else None


def listing_photos(listing_id: int) -> list[dict]:
    import listings_search
    return _query(listings_search.PHOTOS_SQL, {"id": int(listing_id)})


def photo_blob(photo_id: int) -> dict | None:
    rows = _query("""
        SELECT id, listing_id, mime, data, bytes, width, height, created_at
          FROM listing_photos WHERE id = %s
    """, (int(photo_id),))
    return rows[0] if rows else None

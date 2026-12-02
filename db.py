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
        "limit": max(1, min(int(limit or 50), 500)),
    })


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


def _ensure_auth(conn) -> None:
    global _AUTH_READY
    if _AUTH_READY:
        return
    with conn.cursor() as cur:
        cur.execute(_AUTH_DDL)
    _AUTH_READY = True


def _user_row(r: dict) -> dict:
    return {
        "id": int(r["id"]),
        "username": r["username"],
        "nickname": r.get("nickname") or r["username"],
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
                           u.created_at, u.last_login,
                           (u.password_hash IS NOT NULL) AS has_password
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
                    "created_at": d["created_at"].isoformat() if d.get("created_at") else None,
                    "last_login": d["last_login"].isoformat() if d.get("last_login") else None,
                    "has_password": bool(d.get("has_password")),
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


# ---------------- 一对一聊天 ----------------
def _pair(a: int, b: int) -> tuple[int, int]:
    a, b = int(a), int(b)
    return (a, b) if a < b else (b, a)


def open_conversation(me: int, peer: int) -> dict | None:
    a, b = _pair(me, peer)
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    INSERT INTO app_conversations (user_a, user_b) VALUES (%s, %s)
                    ON CONFLICT (user_a, user_b) DO NOTHING
                """, (a, b))
                cur.execute("""
                    SELECT id, user_a, user_b, created_at, last_at
                      FROM app_conversations WHERE user_a = %s AND user_b = %s
                """, (a, b))
                row = cur.fetchone()
                if not row:
                    return None
                d = dict(row)
                d["peer_id"] = int(b if int(d["user_a"]) == int(me) else d["user_a"])
                d["id"] = int(d["id"])
                for k in ("created_at", "last_at"):
                    if d.get(k) is not None:
                        d[k] = d[k].isoformat()
                return d
    finally:
        conn.close()


def list_conversations(user_id: int) -> list[dict]:
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    SELECT c.id, c.last_at,
                           p.id AS peer_id, p.nickname AS peer_nickname, p.phone AS peer_phone,
                           m.text AS last_text, m.created_at AS last_message_at,
                           (SELECT count(*)::int FROM app_chat_messages x
                             WHERE x.conversation_id = c.id
                               AND x.from_user <> %s AND x.read_at IS NULL) AS unread
                      FROM app_conversations c
                      JOIN app_users p ON p.id = CASE WHEN c.user_a = %s THEN c.user_b ELSE c.user_a END
                      LEFT JOIN LATERAL (
                           SELECT text, created_at FROM app_chat_messages z
                            WHERE z.conversation_id = c.id ORDER BY z.id DESC LIMIT 1
                      ) m ON true
                     WHERE c.user_a = %s OR c.user_b = %s
                     ORDER BY COALESCE(m.created_at, c.last_at) DESC
                """, (int(user_id), int(user_id), int(user_id), int(user_id)))
                out = []
                for r in cur.fetchall():
                    d = dict(r)
                    d["id"] = int(d["id"])
                    d["peer_id"] = int(d["peer_id"])
                    d["unread"] = int(d.get("unread") or 0)
                    d["peer_phone_masked"] = _mask_phone(d.get("peer_phone") or "")
                    d.pop("peer_phone", None)
                    for k in ("last_at", "last_message_at"):
                        if d.get(k) is not None:
                            d[k] = d[k].isoformat()
                    out.append(d)
                return out
    finally:
        conn.close()


def _mask_phone(p: str) -> str:
    p = str(p or "")
    return p[:3] + "****" + p[-4:] if len(p) == 11 else ""


def list_chat_messages(conversation_id: int, user_id: int, after_id: int = 0,
                       limit: int = 50) -> list[dict] | None:
    """先验证会话成员身份；不是成员返回 None（接口层给 403）。"""
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("SELECT user_a, user_b FROM app_conversations WHERE id = %s",
                            (int(conversation_id),))
                row = cur.fetchone()
                if not row:
                    return None
                if int(user_id) not in (int(row["user_a"]), int(row["user_b"])):
                    return None
                cur.execute("""
                    SELECT id, conversation_id, from_user, text, created_at, read_at
                      FROM app_chat_messages
                     WHERE conversation_id = %s AND id > %s
                     ORDER BY id ASC LIMIT %s
                """, (int(conversation_id), int(after_id or 0), max(1, min(int(limit or 50), 200))))
                out = []
                for r in cur.fetchall():
                    d = dict(r)
                    d["id"] = int(d["id"])
                    d["conversation_id"] = int(d["conversation_id"])
                    d["from_user"] = int(d["from_user"]) if d.get("from_user") is not None else None
                    d["created_at"] = d["created_at"].isoformat() if d.get("created_at") else None
                    d["read_at"] = d["read_at"].isoformat() if d.get("read_at") else None
                    out.append(d)
                return out
    finally:
        conn.close()


def add_chat_message(conversation_id: int, from_user: int, text: str) -> dict | None:
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    INSERT INTO app_chat_messages (conversation_id, from_user, text)
                    VALUES (%s, %s, %s)
                    RETURNING id, conversation_id, from_user, text, created_at
                """, (int(conversation_id), int(from_user), text))
                row = cur.fetchone()
                cur.execute("UPDATE app_conversations SET last_at = now() WHERE id = %s",
                            (int(conversation_id),))
                if not row:
                    return None
                d = dict(row)
                d["id"] = int(d["id"])
                d["conversation_id"] = int(d["conversation_id"])
                d["from_user"] = int(d["from_user"])
                d["created_at"] = d["created_at"].isoformat() if d.get("created_at") else None
                return d
    finally:
        conn.close()


def mark_chat_read(conversation_id: int, user_id: int) -> None:
    conn = _connect()
    try:
        with conn:
            _ensure_auth(conn)
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE app_chat_messages SET read_at = now()
                     WHERE conversation_id = %s AND from_user <> %s AND read_at IS NULL
                """, (int(conversation_id), int(user_id)))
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
                    d["created_at"] = d["created_at"].isoformat() if d.get("created_at") else None
                    d["read_at"] = d["read_at"].isoformat() if d.get("read_at") else None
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
                         JOIN app_conversations c ON c.id = m.conversation_id
                        WHERE (c.user_a = %s OR c.user_b = %s)
                          AND m.from_user <> %s AND m.read_at IS NULL) AS chats,
                      (SELECT count(*)::int FROM app_notifications
                        WHERE user_id = %s AND read_at IS NULL) AS notices
                """, (int(user_id), int(user_id), int(user_id), int(user_id)))
                d = dict(cur.fetchone())
                return {"chats": int(d.get("chats") or 0),
                        "notices": int(d.get("notices") or 0),
                        "total": int(d.get("chats") or 0) + int(d.get("notices") or 0)}
    finally:
        conn.close()

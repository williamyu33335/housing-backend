# -*- coding: utf-8 -*-
"""
V12.0 销售（经纪人）数据层
==========================================================================
产品判断（队长原话）：
  "以后不可能说什么数据都让我们收集……谁想要在这里卖房，自己上传图片、
   上传信息就好了。"

所以这里是"销售自己提交、平台审核、买家看到"的通道：
  · app_agents：销售资料（实名只给审核看，对外只展示 display_name）；
  · listings.source_kind='agent'：销售上传的房源，status 从 pending 开始；
  · listing_photos：照片入 Neon（Render 的磁盘是临时的，存盘等于丢图）；
  · moderation_log：谁批的、什么时候批的，留痕。

权限（接口层调）：
  · 普通用户：只能看自己的申请状态；
  · agent（status=active）：才能建/改/提交自己的房源；
  · admin：审核房源与销售。
"""
from __future__ import annotations

import json
from datetime import datetime

from db import _connect, _query

try:  # 兼容单测环境：没装 psycopg2 也能 import 本模块
    from psycopg2.extras import RealDictCursor
except ImportError:  # pragma: no cover
    RealDictCursor = None


# ---------------------------------------------------------------------
# 角色 / 销售资料
# ---------------------------------------------------------------------
def role_of(user_id: int) -> str:
    rows = _query("SELECT role FROM app_users WHERE id = %s", (int(user_id),))
    return (rows[0].get("role") or "user") if rows else "user"


def set_role(user_id: int, role: str) -> bool:
    if role not in ("user", "agent", "admin"):
        return False
    _query("UPDATE app_users SET role = %s WHERE id = %s", (role, int(user_id)))
    return True


def get_agent(user_id: int) -> dict | None:
    rows = _query("""
        SELECT user_id, status, display_name, real_name, company, license_no,
               city_code, service_areas, bio, avatar_url, contact_phone,
               listings_quota, created_at, reviewed_at, review_note
          FROM app_agents WHERE user_id = %s
    """, (int(user_id),))
    return rows[0] if rows else None


def public_agent(row: dict | None) -> dict | None:
    if not row:
        return None
    return {
        "display_name": row.get("display_name") or "经纪人",
        "company": row.get("company") or "",
        "bio": row.get("bio") or "",
        "avatar_url": row.get("avatar_url") or "",
        "city_code": row.get("city_code") or "450100",
        "service_areas": row.get("service_areas") or [],
        "status": row.get("status") or "",
    }


def apply_agent(user_id: int, data: dict) -> dict | None:
    """申请成为销售；重复申请做更新（状态退回 pending，要重新审）。"""
    conn = _connect()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO app_agents (user_id, status, display_name, real_name, company,
                                            license_no, city_code, service_areas, bio, contact_phone,
                                            avatar_url)
                    VALUES (%s, 'pending', %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (user_id) DO UPDATE SET
                        status = CASE WHEN app_agents.status = 'active' THEN 'active' ELSE 'pending' END,
                        display_name = EXCLUDED.display_name,
                        real_name = EXCLUDED.real_name,
                        company = EXCLUDED.company,
                        license_no = EXCLUDED.license_no,
                        city_code = EXCLUDED.city_code,
                        service_areas = EXCLUDED.service_areas,
                        bio = EXCLUDED.bio,
                        contact_phone = EXCLUDED.contact_phone,
                        avatar_url = EXCLUDED.avatar_url
                """, (int(user_id), data["display_name"][:20], (data.get("real_name") or "")[:20],
                      (data.get("company") or "")[:60], (data.get("license_no") or "")[:40],
                      (data.get("city_code") or "450100"), data.get("service_areas") or [],
                      (data.get("bio") or "")[:300], (data.get("contact_phone") or "")[:20],
                      (data.get("avatar_url") or "")[:500]))
        return get_agent(user_id)
    finally:
        conn.close()


def review_agent(user_id: int, action: str, note: str = "", actor_id: int | None = None) -> bool:
    status = {"approve": "active", "reject": "rejected", "suspend": "suspended"}.get(action)
    if not status:
        return False
    conn = _connect()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE app_agents SET status=%s, reviewed_at=now(), review_note=%s "
                            "WHERE user_id=%s", (status, (note or "")[:200], int(user_id)))
                if cur.rowcount == 0:
                    return False
                cur.execute("UPDATE app_users SET role=%s WHERE id=%s",
                            ("agent" if status == "active" else "user", int(user_id)))
                cur.execute("""INSERT INTO moderation_log (target, target_id, action, note, actor_id)
                               VALUES ('agent', %s, %s, %s, %s)""",
                            (int(user_id), action, (note or "")[:200], actor_id))
        return True
    finally:
        conn.close()


def list_agents(status: str = "pending", limit: int = 50) -> list[dict]:
    return _query("""
        SELECT a.user_id, a.status, a.display_name, a.real_name, a.company, a.license_no,
               a.created_at, a.reviewed_at, a.review_note, u.phone
          FROM app_agents a JOIN app_users u ON u.id = a.user_id
         WHERE a.status = %s
         ORDER BY a.created_at ASC
         LIMIT %s
    """, (status, max(1, min(int(limit or 50), 200))))


# ---------------------------------------------------------------------
# 销售自己的房源
# ---------------------------------------------------------------------
_LISTING_COLS = """
    listings.id, listings.city_code, listings.district_id, listings.district_text,
    listings.block, listings.community, listings.title, listings.description,
    listings.total_price::float AS total_price, listings.area_sqm::float AS area_sqm,
    listings.price_sqm::float AS price_sqm,
    listings.bedrooms, listings.living_rooms, listings.bathrooms,
    listings.orientation, listings.floor, listings.total_floors, listings.built_year,
    listings.tags, listings.status, listings.source_kind, listings.agent_id,
    listings.lat, listings.lng,
    listings.cover_photo_id,
    (SELECT count(*) FROM listing_photos p WHERE p.listing_id = listings.id)::int AS photo_count,
    listings.created_at::text AS created_at, listings.updated_at::text AS updated_at
"""


def my_listings(user_id: int) -> list[dict]:
    return _query(f"""
        SELECT {_LISTING_COLS} FROM listings
         WHERE agent_id = %s AND source_kind = 'agent'
         ORDER BY updated_at DESC NULLS LAST, id DESC
    """, (int(user_id),))


def get_listing_full(listing_id: int) -> dict | None:
    rows = _query(f"SELECT {_LISTING_COLS} FROM listings WHERE id = %s", (int(listing_id),))
    return rows[0] if rows else None


def create_listing(user_id: int, d: dict) -> dict | None:
    new_id = None
    conn = _connect()
    try:
        with conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("""
                    INSERT INTO listings
                        (city_code, district_id, district_text, block, community, title, description,
                         total_price, area_sqm, bedrooms, living_rooms, bathrooms, orientation,
                         floor, total_floors, built_year, elevator, listing_type, tags,
                         lat, lng, geom, source, url, raw,
                         esf_id, price_suspect, datum_source, geo_confidence, captured_at,
                         status, source_kind, agent_id, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s,
                            %s, %s, %s, %s, %s, %s,
                            %s, %s, %s, %s, 'used', %s,
                            %s, %s,
                            CASE WHEN %s::float8 IS NULL THEN NULL
                                 ELSE ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography END,
                            %s, NULL, %s::jsonb,
                            NULL, false, 'agent_form',
                            CASE WHEN %s::float8 IS NULL THEN 'district' ELSE 'exact' END,
                            current_date, 'pending', 'agent', %s, now())
                    RETURNING id
                """, (
                    d["city_code"], d.get("district_id"), d.get("district_text"), d.get("block"),
                    d["community"], d.get("title"), d.get("description", ""),
                    d["total_price"], d["area_sqm"], d.get("bedrooms"), d.get("living_rooms"),
                    d.get("bathrooms"), d.get("orientation"),
                    d.get("floor"), d.get("total_floors"), d.get("built_year"), d.get("elevator"),
                    d.get("tags") or [],
                    d.get("lat"), d.get("lng"),
                    d.get("lng"), d.get("lng"), d.get("lat"),
                    "销售自主上传", json.dumps({"submitted_by": int(user_id)}, ensure_ascii=False),
                    d.get("lat"), int(user_id),
                ))
                row = cur.fetchone()
                if not row:
                    return None
                new_id = int(row["id"])
    finally:
        conn.close()
    # 注意：必须在提交之后再用另一条连接读——否则跨连接读不到未提交的行
    return get_listing_full(new_id) if new_id else None


def update_listing(listing_id: int, user_id: int, d: dict) -> dict | None:
    """只允许改自己的、来源是 agent 的房源；改完回到 pending（要重新审）。"""
    conn = _connect()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE listings SET
                        district_id=%s, district_text=%s, block=%s, community=%s, title=%s,
                        description=%s, total_price=%s, area_sqm=%s, bedrooms=%s,
                        living_rooms=%s, bathrooms=%s, orientation=%s, floor=%s,
                        total_floors=%s, built_year=%s, elevator=%s, tags=%s,
                        lat=%s, lng=%s,
                        geom=CASE WHEN %s::float8 IS NULL THEN NULL
                                  ELSE ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography END,
                        status='pending', updated_at=now()
                     WHERE id=%s AND agent_id=%s AND source_kind='agent'
                """, (
                    d.get("district_id"), d.get("district_text"), d.get("block"), d["community"],
                    d.get("title"), d.get("description", ""), d["total_price"], d["area_sqm"],
                    d.get("bedrooms"), d.get("living_rooms"), d.get("bathrooms"),
                    d.get("orientation"), d.get("floor"), d.get("total_floors"),
                    d.get("built_year"), d.get("elevator"), d.get("tags") or [],
                    d.get("lat"), d.get("lng"),
                    d.get("lng"), d.get("lng"), d.get("lat"),
                    int(listing_id), int(user_id),
                ))
                if cur.rowcount == 0:
                    return None
        return get_listing_full(int(listing_id))
    finally:
        conn.close()


def delete_listing(listing_id: int, user_id: int) -> bool:
    conn = _connect()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM listings WHERE id=%s AND agent_id=%s AND source_kind='agent'",
                            (int(listing_id), int(user_id)))
                return cur.rowcount > 0
    finally:
        conn.close()


def submit_listing(listing_id: int, user_id: int) -> str:
    """提交审核。返回 ok / not_found / empty（没有照片不算"完成"）。"""
    conn = _connect()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""SELECT id,
                                      (SELECT count(*) FROM listing_photos p WHERE p.listing_id = listings.id)
                                 FROM listings WHERE id=%s AND agent_id=%s AND source_kind='agent'""",
                            (int(listing_id), int(user_id)))
                row = cur.fetchone()
                if not row:
                    return "not_found"
                if int(row[1]) <= 0:
                    return "empty"
                cur.execute("UPDATE listings SET status='pending', updated_at=now() WHERE id=%s",
                            (int(listing_id),))
        return "ok"
    finally:
        conn.close()


def active_listing_count(user_id: int) -> int:
    rows = _query("SELECT count(*)::int AS n FROM listings WHERE agent_id=%s AND status='active'",
                  (int(user_id),))
    return int(rows[0]["n"]) if rows else 0


def review_listing(listing_id: int, action: str, note: str = "",
                   actor_id: int | None = None) -> bool:
    status = {"approve": "active", "reject": "rejected", "hide": "hidden"}.get(action)
    if not status:
        return False
    conn = _connect()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE listings SET status=%s, updated_at=now() WHERE id=%s",
                            (status, int(listing_id)))
                if cur.rowcount == 0:
                    return False
                cur.execute("""INSERT INTO moderation_log (target, target_id, action, note, actor_id)
                               VALUES ('listing', %s, %s, %s, %s)""",
                            (int(listing_id), action, (note or "")[:200], actor_id))
        return True
    finally:
        conn.close()


def pending_listings(limit: int = 50) -> list[dict]:
    return _query(f"""
        SELECT {_LISTING_COLS}, ag.display_name AS agent_name, ag.company AS agent_company,
               u.phone AS agent_phone
          FROM listings
          LEFT JOIN app_agents ag ON ag.user_id = listings.agent_id
          LEFT JOIN app_users u ON u.id = listings.agent_id
         WHERE listings.source_kind='agent' AND listings.status='pending'
         ORDER BY listings.updated_at ASC NULLS LAST
         LIMIT %s
    """, (max(1, min(int(limit or 50), 200)),))


# ---------------------------------------------------------------------
# 照片
# ---------------------------------------------------------------------
def add_photo(listing_id: int, user_id: int, jpeg: bytes, width: int, height: int,
              sort_no: int | None = None) -> dict | None:
    conn = _connect()
    try:
        with conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("SELECT agent_id, source_kind FROM listings WHERE id=%s", (int(listing_id),))
                row = cur.fetchone()
                if not row or row["source_kind"] != "agent" or int(row["agent_id"] or 0) != int(user_id):
                    return None
                if sort_no is None:
                    cur.execute("SELECT COALESCE(max(sort_no), -1) + 1 AS n FROM listing_photos "
                                "WHERE listing_id=%s", (int(listing_id),))
                    sort_no = int(cur.fetchone()["n"])
                cur.execute("""
                    INSERT INTO listing_photos (listing_id, sort_no, mime, width, height, bytes,
                                                data, uploaded_by)
                    VALUES (%s, %s, 'image/jpeg', %s, %s, %s, %s, %s)
                    RETURNING id, sort_no, width, height, bytes
                """, (int(listing_id), int(sort_no), int(width), int(height), len(jpeg), jpeg,
                      int(user_id)))
                out = dict(cur.fetchone())
                out["id"] = int(out["id"])
                # 第一张自动做封面
                cur.execute("""UPDATE listings SET cover_photo_id = COALESCE(cover_photo_id, %s),
                                                      updated_at = now()
                                WHERE id = %s""", (out["id"], int(listing_id)))
                return out
    finally:
        conn.close()


def delete_photo(photo_id: int, user_id: int) -> bool:
    conn = _connect()
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("""DELETE FROM listing_photos p USING listings l
                                WHERE p.id=%s AND l.id=p.listing_id
                                  AND l.agent_id=%s AND l.source_kind='agent'""",
                            (int(photo_id), int(user_id)))
                if cur.rowcount == 0:
                    return False
                cur.execute("""UPDATE listings SET cover_photo_id = (
                                   SELECT id FROM listing_photos x WHERE x.listing_id = listings.id
                                    ORDER BY sort_no, id LIMIT 1)
                                WHERE cover_photo_id = %s""", (int(photo_id),))
                return True
    finally:
        conn.close()


def photos_of(listing_id: int) -> list[dict]:
    return _query("""
        SELECT id, sort_no, width, height, bytes
          FROM listing_photos WHERE listing_id=%s ORDER BY sort_no, id
    """, (int(listing_id),))


def photo_for_read(photo_id: int) -> dict | None:
    rows = _query("SELECT id, mime, data, width, height FROM listing_photos WHERE id=%s",
                  (int(photo_id),))
    return rows[0] if rows else None


def admin_summary() -> dict:
    rows = _query("""
        SELECT
          (SELECT count(*)::int FROM listings WHERE status='pending') AS pending_listings,
          (SELECT count(*)::int FROM app_agents WHERE status='pending')  AS pending_agents,
          (SELECT count(*)::int FROM listings WHERE status='active')     AS active_listings,
          (SELECT count(*)::int FROM listings WHERE source_kind='agent') AS agent_listings
    """)
    return rows[0] if rows else {}

# -*- coding: utf-8 -*-
"""
V12.0 房源筛选下推（纯函数 + SQL 只读查询）
==========================================================================
为什么要把筛选下推到服务端：
  · V11 之前前端一次拉 500 套（limit=500），在本地 filter。这是"能跑"的做法，
    不是"能长"的做法：房源到 5000 套时，手机要下 3MB JSON、还要在内存里排序；
  · 而且分页是假的——前端只能显示已加载的那 500 套，"第 3 页"永远不存在。

这一版的边界：
  · 档位（"50~80 万"这种 UI 概念）留在前端 js/70-filter-sheet.js；
  · 服务端只认数字区间、区域/板块、居室、排序、分页——参数是"条件"，不是"界面"；
  · 返回 items + total + facets，前端不再自己算"还有多少套"。

纪律：
  · 只查 status='active'（下架/待审核的不出现在买家面前）；
  · 单价疑似异常（price_suspect）不删，但排序沉底，并在接口里标出来；
  · 没有坐标就返回 geo_level='district'，让前端如实标"区位中心"，不画假点。
"""
from __future__ import annotations

from typing import Any, Iterable

MAX_LIMIT = 60
SORTABLE = {
    "default": "COALESCE(l.price_suspect, false) ASC, l.updated_at DESC NULLS LAST, l.id DESC",
    "newest": "COALESCE(l.price_suspect, false) ASC, l.captured_at DESC NULLS LAST, l.id DESC",
    "priceAsc": "COALESCE(l.price_suspect, false) ASC, l.total_price ASC NULLS LAST, l.id DESC",
    "priceDesc": "COALESCE(l.price_suspect, false) ASC, l.total_price DESC NULLS LAST, l.id DESC",
    "unitAsc": "COALESCE(l.price_suspect, false) ASC, l.price_sqm ASC NULLS LAST, l.id DESC",
    "unitDesc": "COALESCE(l.price_suspect, false) ASC, l.price_sqm DESC NULLS LAST, l.id DESC",
    "areaDesc": "COALESCE(l.price_suspect, false) ASC, l.area_sqm DESC NULLS LAST, l.id DESC",
    # 便利分只影响排序，不影响"有没有对得上"（V8.10 的定位：预算是第一约束）
    "amenity": "COALESCE(l.price_suspect, false) ASC, (a.scores->>'commute')::float DESC NULLS LAST, l.id DESC",
    # recommend 的排序在 search_sql 里按工作点动态生成
    "recommend": "COALESCE(l.price_suspect, false) ASC, l.id DESC",
}


def _split_csv(v: Any) -> list[str]:
    if v is None:
        return []
    if isinstance(v, (list, tuple, set)):
        items = [str(x).strip() for x in v]
    else:
        items = [p.strip() for p in str(v).split(",")]
    return [p for p in items if p]


def _num(v: Any) -> float | None:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def build_where(city_code: str = "450100",
                districts: Iterable[str] | None = None,
                blocks: Iterable[str] | None = None,
                min_price_wan: float | None = None,
                max_price_wan: float | None = None,
                min_unit_price: float | None = None,
                max_unit_price: float | None = None,
                min_area: float | None = None,
                max_area: float | None = None,
                rooms: Iterable[int] | None = None,
                rooms_gte: int | None = None,
                house_type: str = "used",
                q: str = "",
                include_status: tuple[str, ...] = ("active",)) -> tuple[str, dict]:
    """把接口参数翻译成 WHERE 片段与绑定参数。纯函数，可脱库单测。

    单位约定（和界面一致，不做二次换算）：
      · 价格 → 万元；单价 → 元/㎡；面积 → ㎡；居室 → 整数。
    """
    where = ["l.city_code = %(city_code)s"]
    params: dict[str, Any] = {"city_code": city_code or "450100"}

    if include_status:
        where.append("l.status = ANY(%(statuses)s)")
        params["statuses"] = list(include_status)

    if house_type in ("used", "new"):
        where.append("l.listing_type = %(house_type)s")
        params["house_type"] = house_type

    ds = _split_csv(districts)
    if ds:
        where.append("COALESCE(d.name, l.district_text) = ANY(%(districts)s)")
        params["districts"] = ds

    bs = _split_csv(blocks)
    if bs:
        where.append("l.block = ANY(%(blocks)s)")
        params["blocks"] = bs

    lo = _num(min_price_wan)
    hi = _num(max_price_wan)
    if lo is not None:
        where.append("l.total_price >= %(min_price)s")
        params["min_price"] = lo * 10000.0
    if hi is not None:
        where.append("l.total_price <= %(max_price)s")
        params["max_price"] = hi * 10000.0

    ulo = _num(min_unit_price)
    uhi = _num(max_unit_price)
    if ulo is not None:
        where.append("l.price_sqm >= %(min_unit)s")
        params["min_unit"] = ulo
    if uhi is not None:
        where.append("l.price_sqm <= %(max_unit)s")
        params["max_unit"] = uhi

    alo = _num(min_area)
    ahi = _num(max_area)
    if alo is not None:
        where.append("l.area_sqm >= %(min_area)s")
        params["min_area"] = alo
    if ahi is not None:
        where.append("l.area_sqm <= %(max_area)s")
        params["max_area"] = ahi

    rs = [int(r) for r in (rooms or []) if str(r).strip().isdigit() and 0 < int(r) < 10]
    gte = int(rooms_gte) if str(rooms_gte or "").strip().isdigit() else 0
    if rs and gte:
        # 界面上"5 室"是 5 室及以上，不能翻译成 bedrooms=5
        where.append("(l.bedrooms = ANY(%(rooms)s) OR l.bedrooms >= %(rooms_gte)s)")
        params["rooms"] = rs
        params["rooms_gte"] = gte
    elif rs:
        where.append("l.bedrooms = ANY(%(rooms)s)")
        params["rooms"] = rs
    elif gte:
        where.append("l.bedrooms >= %(rooms_gte)s")
        params["rooms_gte"] = gte

    text = str(q or "").strip()
    if text:
        # 只搜"用户看得见的字段"，不搜 raw（raw 里有来源页原文，搜中会误报）
        where.append("(l.community ILIKE %(q)s OR l.title ILIKE %(q)s OR l.block ILIKE %(q)s)")
        params["q"] = "%" + text + "%"

    return " AND ".join(where), params


BASE_FROM = """
    FROM listings l
    LEFT JOIN districts d ON d.id = l.district_id
    LEFT JOIN LATERAL (
        SELECT a.scores, a.data
          FROM listing_amenities a
         WHERE l.lat IS NOT NULL AND l.lng IS NOT NULL
           AND a.geom IS NOT NULL
           AND ST_DWithin(a.geom::geography,
                          ST_SetSRID(ST_MakePoint(l.lng, l.lat), 4326)::geography, 3)
         ORDER BY ST_Distance(a.geom::geography,
                              ST_SetSRID(ST_MakePoint(l.lng, l.lat), 4326)::geography)
         LIMIT 1
    ) a ON TRUE
"""

# 计数/聚合不需要周边与照片：只保留 WHERE 里用得到的表。
# 少了 LATERAL，首屏聚合从数秒降到几百毫秒。
SIMPLE_FROM = """
    FROM listings l
    LEFT JOIN districts d ON d.id = l.district_id
"""

SELECT_COLS = """
    l.id, l.esf_id, l.city_code,
    COALESCE(d.name, l.district_text)      AS district_name,
    l.district_text, l.block, l.community, l.title,
    l.total_price::float                   AS total_price,
    l.area_sqm::float                      AS area_sqm,
    l.price_sqm::float                     AS price_sqm,
    l.bedrooms, l.living_rooms, l.bathrooms,
    l.orientation, l.floor, l.total_floors, l.built_year,
    l.tags, COALESCE(l.price_suspect, false) AS price_suspect,
    l.geo_confidence,
    l.lat, l.lng,
    (l.geo_confidence IS DISTINCT FROM 'exact') AS geo_approximate,
    CASE WHEN l.geo_confidence = 'exact' THEN 'exact'
         WHEN l.district_id IS NOT NULL OR l.district_text IS NOT NULL THEN 'district'
         ELSE 'none' END                   AS geo_level,
    l.source, l.source_kind, l.status, l.description,
    l.captured_at::text                    AS captured_at,
    EXTRACT(YEAR FROM l.captured_at)::int  AS captured_year,
    (SELECT count(*) FROM listing_photos p WHERE p.listing_id = l.id)::int AS photo_count,
    l.cover_photo_id,
    (a.scores->>'commute')::float          AS amenity_score,
    a.scores                               AS amenity_scores,
    l.agent_id,
    ag.display_name                        AS agent_name,
    ag.company                             AS agent_company,
    count(*) OVER ()                       AS total_count
"""


def search_sql(where: str, sort: str = "default", limit: int = 20, offset: int = 0,
               work: tuple[float, float] | None = None, budget_wan: float = 0) -> str:
    order = SORTABLE.get(sort or "default", SORTABLE["default"])
    limit = max(1, min(int(limit or 20), MAX_LIMIT))
    offset = max(0, int(offset or 0))
    if sort == "recommend" and work:
        lat, lng = float(work[0]), float(work[1])
        budget = float(budget_wan or 0)
        budget_expr = (
            f"GREATEST(0, 100 - ABS(l.total_price / 10000.0 - {budget}) / NULLIF({budget}, 0) * 100)"
            if budget > 0 else "60"
        )
        objective = "COALESCE((a.scores->>'commute')::float, 50)"
        commute = (
            f"GREATEST(0, 100 - ("
            f"COALESCE(6371.0 * acos(LEAST(1.0,"
            f"cos(radians(l.lat)) * cos(radians({lat})) *"
            f"cos(radians(l.lng) - radians({lng})) +"
            f"sin(radians(l.lat)) * sin(radians({lat}))"
            f")), 30.0)) * 2.0)"
        )
        rec_index = f"(0.55 * {objective} + 0.30 * {commute} + 0.15 * ({budget_expr}))::numeric(6,2)"
        inner = f"""
            SELECT {SELECT_COLS},
                   {objective} AS objective_score,
                   {rec_index} AS rec_index
            {BASE_FROM}
            LEFT JOIN app_agents ag ON ag.user_id = l.agent_id
            WHERE {where}
        """
        return f"""
            SELECT q.*,
                   row_number() OVER (ORDER BY q.rec_index DESC, q.id DESC) AS rec_rank,
                   count(*) OVER () AS rec_count
              FROM ({inner}) q
             ORDER BY q.rec_index DESC, q.id DESC
             LIMIT {limit} OFFSET {offset}
        """
    return f"""
        SELECT {SELECT_COLS}
        {BASE_FROM}
        LEFT JOIN app_agents ag ON ag.user_id = l.agent_id
        WHERE {where}
        ORDER BY {order}
        LIMIT {limit} OFFSET {offset}
    """


def count_sql(where: str) -> str:
    return f"SELECT count(*)::int AS n {SIMPLE_FROM} WHERE {where}"


def facets_sql(where: str) -> str:
    """区域/板块聚合，一次往返拿两组。

    为什么 UNION ALL 而不是两条查询：Neon 在中国访问，每条 SQL 都有一次
    网络往返（0.5~1.5 秒）；首屏要 4 条查询就会到 5 秒以上。合成一条后，
    首屏只剩"列表 + 聚合"两次往返。
    注意：这里故意不吃 districts/blocks 过滤条件，否则选了青秀，左栏只剩青秀。
    """
    return f"""
        SELECT 'district' AS kind, name, n, avg_price_sqm,
               avg_price_wan, min_price_wan, max_price_wan
          FROM (
            SELECT COALESCE(d.name, l.district_text) AS name,
                   count(*)::int                     AS n,
                   round(avg(l.price_sqm))::float    AS avg_price_sqm,
                   round(avg(l.total_price) / 10000.0)::float AS avg_price_wan,
                   (min(l.total_price) / 10000.0)::float AS min_price_wan,
                   (max(l.total_price) / 10000.0)::float AS max_price_wan
              {SIMPLE_FROM}
             WHERE {where} AND COALESCE(d.name, l.district_text) IS NOT NULL
             GROUP BY 1
             ORDER BY n DESC, name
          ) t
        UNION ALL
        SELECT 'block' AS kind, name, n, avg_price_sqm,
               NULL AS avg_price_wan, NULL AS min_price_wan, NULL AS max_price_wan
          FROM (
            SELECT l.block AS name, count(*)::int AS n,
                   round(avg(l.price_sqm))::float AS avg_price_sqm
              {SIMPLE_FROM}
             WHERE {where} AND l.block IS NOT NULL AND l.block <> ''
             GROUP BY 1
             ORDER BY n DESC
             LIMIT 80
          ) b
    """


def blocks_sql(where: str, limit: int = 80) -> str:
    return f"""
        SELECT l.block AS name, count(*)::int AS n,
               round(avg(l.price_sqm))::float AS avg_price_sqm
        {BASE_FROM}
        WHERE {where} AND l.block IS NOT NULL AND l.block <> ''
        GROUP BY 1
        ORDER BY n DESC
        LIMIT {max(1, min(int(limit or 80), 200))}
    """


DETAIL_SQL = f"""
    SELECT {SELECT_COLS}
    {BASE_FROM}
    LEFT JOIN app_agents ag ON ag.user_id = l.agent_id
    WHERE l.id = %(id)s
"""

PHOTOS_SQL = """
    SELECT id, sort_no, width, height, bytes, created_at::text AS created_at
      FROM listing_photos
     WHERE listing_id = %(id)s
     ORDER BY sort_no, id
"""


def normalize_row(r: dict) -> dict:
    """把查询行整理成前端好用的形状（价格仍是元；前端自己 /10000）。"""
    row = dict(r)
    row["price_wan"] = round((row.get("total_price") or 0) / 10000.0, 2)
    row["tags"] = row.get("tags") or []
    row["photo_count"] = int(row.get("photo_count") or 0)
    row["price_suspect"] = bool(row.get("price_suspect"))
    row["geo_approximate"] = bool(row.get("geo_approximate"))
    if row.get("amenity_scores") is None:
        row["amenity_scores"] = {}
    row.pop("amenity_data", None)
    row.pop("total_count", None)
    return row

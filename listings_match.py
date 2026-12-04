# -*- coding: utf-8 -*-
"""
房源匹配（V8.6 · 纯函数，不碰数据库、不依赖 fastapi）
--------------------------------------------------------------------------
为什么单独一个文件：reno.py 当年能脱离 FastAPI 单独测，救了后面无数次返工。
匹配规则一旦和 HTTP 层粘在一起，就只敢在真库上试——而真库只有 34 套。

这里的唯一职责：**给定一批真实房源行 + 用户预算，说清楚"有没有对得上的"**。
没有就返回空列表和原因，绝不凑一个"最接近的推荐"冒充匹配结果。
最接近的几套可以给，但必须单独放在 nearest 里，并标清楚"不是匹配"。

字段口径（和 db.list_listings 对齐）：
    total_price  总价（元）
    area_sqm     建筑面积（房产证上那个数）
    price_sqm    单价（元/㎡，建面口径）
    live_area_sqm 套内面积（可选；没有就按公摊率折算）
"""
from __future__ import annotations

from typing import Any

try:                       # 单测可以直接跑，不要求包路径正确
    from amenity_score import score as _amenity_score
except ImportError:        # pragma: no cover
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from amenity_score import score as _amenity_score


def _num(v, default=0.0) -> float:
    try:
        if v is None:
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def coord_key(lat, lng) -> str | None:
    """房源坐标的索引键。5 位小数 ≈ 1 米，同一个楼盘共用同一个键是常态。"""
    la, ln = _num(lat, None), _num(lng, None)
    if la is None or ln is None:
        return None
    return f"{la:.5f},{ln:.5f}"


def amenity_of(row: dict, amenity_by_coord: dict | None, pref: str) -> dict | None:
    """这套房的便利分：房源级数据优先，其次片区级，都没有就是 None。

    返回 None 和返回 0 分是两件事——
    None = 没采到（界面写"暂无周边数据"），0 = 采到了但确实很荒。
    """
    if not amenity_by_coord:
        return None
    hit = amenity_by_coord.get(coord_key(row.get("lat"), row.get("lng")) or "")
    if not isinstance(hit, dict):
        return None
    scores = hit.get("scores") if isinstance(hit.get("scores"), dict) else None
    s = (scores or {}).get(pref)
    if s is None:
        s = _amenity_score(hit, pref)
    if s is None:
        return None
    return {"score": int(s), "level": "listing"}


def live_area_of(row: dict, public_share: float) -> float:
    """套内面积：有 live_area_sqm 就用真值，没有才按公摊率折算。

    为什么优先用真值：公摊率是我们按城市档次估的，房源如果自带实测套内，
    那不是"估得准不准"的问题，是"别拿估算覆盖实测"。
    """
    live = _num(row.get("live_area_sqm"))
    if live > 0:
        return live
    built = _num(row.get("area_sqm"))
    if built <= 0:
        return 0.0
    return built * max(0.55, 1.0 - public_share)


def _decorate(row: dict, public_share: float, budget_wan: float, target_area: float,
              amenity: dict | None = None) -> dict:
    total = _num(row.get("total_price"))
    live = live_area_of(row, public_share)
    price_wan = total / 10000.0
    out: dict[str, Any] = {
        "id": row.get("id"),
        "community": row.get("community") or row.get("title") or "未命名小区",
        "title": row.get("title"),
        "district_name": row.get("district_name"),
        "total_price": total,
        "price_wan": round(price_wan, 2),
        "area_sqm": round(_num(row.get("area_sqm")), 1),
        "live_area_sqm": round(live, 1),
        "price_sqm": round(_num(row.get("price_sqm")), 0),
        "bedrooms": row.get("bedrooms"),
        "decoration": row.get("decoration"),
        "source": row.get("source"),
        "url": row.get("url"),
        "listed_at": str(row.get("listed_at")) if row.get("listed_at") else None,
        "geo_level": row.get("geo_level"),
        "geo_approximate": bool(row.get("geo_approximate")),
        "lat": row.get("lat"),
        "lng": row.get("lng"),
    }
    # 🧭 V8.10：便利分挂在每一套房上，前端不再自己算
    if amenity:
        out["amenity_score"] = amenity["score"]
        out["amenity_level"] = amenity["level"]
    if budget_wan > 0:
        out["price_delta_pct"] = round((price_wan - budget_wan) / budget_wan * 100.0, 1)
    if target_area > 0 and live > 0:
        out["area_delta_pct"] = round((live - target_area) / target_area * 100.0, 1)
    return out


def match_listings(rows, budget_wan: float = 0.0, target_area_sqm: float = 0.0,
                   public_share: float = 0.15, price_tol: float = 0.10,
                   area_tol: float = 0.15, limit: int = 20,
                   amenity_by_coord: dict | None = None, pref: str = "commute",
                   amenity_weight: float = 0.12,
                   inventory: dict | None = None) -> dict:
    """在真实房源里按"总价±10% / 套内±15%"找对得上的房子。

    budget_wan=0 表示用户没填总价（只看面积）；target_area_sqm=0 表示没填面积。
    两个都填 → 双条件；只填一个 → 单条件；都不填 → 不猜，直接说不知道要找什么。

    amenity_by_coord（V8.10）：{"22.85356,108.39446": {..., "scores": {...}}}。
    便利分只做排序里的润色（权重 0.12），预算贴合度永远是第一约束——
    这是豆包的提醒：很多推荐算法翻车，就是把配套权重拉太高，让"钱"变成次要条件。

    inventory（V12）：全城房源统计（n / min_wan / max_wan）。调用方可能先在
    SQL 里按预算区间收窄了 rows；这时"库里有多少套"要用全城口径，
    不能拿收窄后的池子冒充全城。
    """
    budget_wan = _num(budget_wan)
    target_area_sqm = _num(target_area_sqm)
    price_tol = max(0.02, min(_num(price_tol, 0.10), 0.5))
    area_tol = max(0.05, min(_num(area_tol, 0.15), 0.5))
    public_share = max(0.0, min(_num(public_share, 0.15), 0.45))

    pool = []
    for r in rows or []:
        if _num(r.get("total_price")) > 0:
            pool.append(r)

    result: dict[str, Any] = {
        "matched": [],
        "count": 0,
        "pool": {"n": len(pool)},
        "band": {},
        "reason": None,
        "message": "",
        "nearest": [],
    }

    if not pool:
        if inventory and int(inventory.get("n") or 0) > 0:
            result["reason"] = "no_match"
            result["pool"] = {
                "n": int(inventory["n"]),
                "min_wan": round(float(inventory.get("min_wan") or 0), 1),
                "max_wan": round(float(inventory.get("max_wan") or 0), 1),
            }
            result["message"] = "库里 %d 套在售，总价 %s~%s 万；你要的 %s 万（±%d%%）里一套都没有。" % (
                int(inventory["n"]), result["pool"]["min_wan"], result["pool"]["max_wan"],
                round(budget_wan, 1), int(price_tol * 100))
            return result
        result["reason"] = "no_pool"
        result["message"] = "这个城市还没有入库房源。我们不编数据，所以这里就是空的。"
        return result

    prices = [_num(r["total_price"]) / 10000.0 for r in pool]
    lives = [live_area_of(r, public_share) for r in pool]
    lives = [x for x in lives if x > 0]
    if inventory and int(inventory.get("n") or 0) > 0:
        # 全城口径（调用方在 SQL 里收窄了 rows，这里不能拿收窄后的池子冒充全城）
        result["pool"] = {
            "n": int(inventory["n"]),
            "min_wan": round(float(inventory.get("min_wan") or 0), 1),
            "max_wan": round(float(inventory.get("max_wan") or 0), 1),
        }
    else:
        result["pool"].update({
            "min_wan": round(min(prices), 1),
            "max_wan": round(max(prices), 1),
        })
        if lives:
            result["pool"].update({"min_live": round(min(lives), 1), "max_live": round(max(lives), 1)})

    if budget_wan <= 0 and target_area_sqm <= 0:
        result["reason"] = "no_budget"
        result["message"] = "先填「房屋总价」或「想住多大」，我才能去库里找对得上的房子。"
        return result

    price_lo, price_hi = (0.0, float("inf"))
    if budget_wan > 0:
        price_lo = budget_wan * (1.0 - price_tol)
        price_hi = budget_wan * (1.0 + price_tol)
        result["band"]["price_min_wan"] = round(price_lo, 1)
        result["band"]["price_max_wan"] = round(price_hi, 1)

    area_lo, area_hi = (0.0, float("inf"))
    if target_area_sqm > 0:
        area_lo = target_area_sqm * (1.0 - area_tol)
        area_hi = target_area_sqm * (1.0 + area_tol)
        result["band"]["area_min"] = round(area_lo, 1)
        result["band"]["area_max"] = round(area_hi, 1)

    hits = []
    weight = max(0.0, min(_num(amenity_weight, 0.12), 0.30))
    for r in pool:
        price_wan = _num(r["total_price"]) / 10000.0
        if not (price_lo <= price_wan <= price_hi):
            continue
        live = live_area_of(r, public_share)
        if target_area_sqm > 0 and not (area_lo <= live <= area_hi):
            continue
        amen = amenity_of(r, amenity_by_coord, pref)
        item = _decorate(r, public_share, budget_wan, target_area_sqm, amen)
        # 打分：两个条件都填时，价格和面积各占一半；只填一个就只看那个。
        # 便利分是减法项：最多扣 12（≈ 预算偏差 12 个百分点），永远压不过"钱"。
        score = 0.0
        if budget_wan > 0:
            score += abs(item.get("price_delta_pct", 0)) * (0.5 if target_area_sqm > 0 else 1.0)
        if target_area_sqm > 0:
            score += abs(item.get("area_delta_pct", 0)) * (0.5 if budget_wan > 0 else 1.0)
        if amen:
            score -= amen["score"] * weight
        item["_score"] = score
        hits.append(item)

    hits.sort(key=lambda x: x["_score"])
    for h in hits:
        h.pop("_score", None)

    result["matched"] = hits[:max(1, min(int(limit or 20), 50))]
    result["count"] = len(hits)
    result["order"] = {
        "by": "预算贴合（第一约束）+ 便利分",
        "pref": pref,
        "amenity_weight": round(weight, 2),
        "amenity_rows": sum(1 for h in hits if h.get("amenity_score") is not None),
        "note": "便利分只影响排序，不改变'有没有对得上'的判断。没有周边数据的房源不加不减。",
    }

    if not hits:
        result["reason"] = "no_match"
        lo = result["pool"]["min_wan"]
        hi = result["pool"]["max_wan"]
        msg = f"库里 {len(pool)} 套在售，总价 {lo}~{hi} 万"
        if "min_live" in result["pool"]:
            msg += f"、套内 {result['pool']['min_live']}~{result['pool']['max_live']} ㎡"
        if budget_wan > 0:
            msg += f"；你要的 {round(budget_wan, 1)} 万（±{int(price_tol * 100)}%）里没有对得上的"
        if target_area_sqm > 0:
            msg += f"；套内 {round(target_area_sqm, 0)} ㎡（±{int(area_tol * 100)}%）也没有"
        result["message"] = msg + "。"
        # 最接近的 3 套：单独给，名字就叫 nearest，不叫推荐
        near = sorted(pool, key=lambda r: abs(_num(r["total_price"]) / 10000.0 - budget_wan)
                      if budget_wan > 0 else abs(live_area_of(r, public_share) - target_area_sqm))
        result["nearest"] = [_decorate(r, public_share, budget_wan, target_area_sqm,
                                       amenity_of(r, amenity_by_coord, pref)) for r in near[:3]]

    return result

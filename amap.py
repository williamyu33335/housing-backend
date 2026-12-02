# -*- coding: utf-8 -*-
"""
高德 Web 服务客户端（V8.7 · 周边设施数据的唯一入口）
--------------------------------------------------------------------------
为什么单独一个模块：和 reno.py / listings_match.py 一样，它必须能脱离
fastapi 和数据库单独测。网络会断、配额会满、key 会过期——这些都不是
"业务逻辑错误"，但如果不隔离，就会变成页面上莫名其妙的空白。

三条纪律：
1. **key 只从环境变量读**（AMAP_KEY）。绝不写进仓库、绝不写进 index.html。
   Web 服务 key 一旦进前端，等于把配额送给全世界。
2. **失败返回 None，不返回空列表**。
   None = 没采集到（要显示"暂无数据"）；[] = 采集到了，周边真的一所都没有。
   这两种在界面上是完全不同的两句话，混用就是撒谎。
3. **有缓存，带采集时间**。周边设施变化很慢，没必要每次都问；
   但缓存里必须写清"这是哪天采的"，不能让人以为是实时数据。

配额提醒：个人开发者每日调用量有限（见控制台「配额」页），所以
默认限速 0.35s/次，且批量采集走缓存。
"""
from __future__ import annotations

# 2. 然后才是标准库
import json
import math
import os
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any

# 3. 再然后是第三方库和我们自己的加载逻辑
# key 的来源，优先级从高到低：
#   1) 环境变量 AMAP_KEY —— Render 上必须走这个（密码/ 在 .gitignore 里，不会上传）
#   2) 本地 密码/gaode.env —— 开发机专用
#   3) 都没有 → enabled() = False，采集脚本明确报错，绝不静默产出 0
# 注意：python-dotenv 是**可选**依赖。没有它不能让整个后端 import 失败——
#      那是"一个本地便利功能拖垮线上服务"的经典事故。
try:
    from dotenv import load_dotenv
except ImportError:      # pragma: no cover
    load_dotenv = None

def _env_candidates() -> list[str]:
    """key 文件的候选位置。

    部署时用环境变量，本地用 密码/gaode.env。但"密码"目录到底在仓库根还是
    backend/ 下，历史上两种都出现过（脚本从不同目录跑）。所以这里按优先级
    全找一遍：找不到就继续用环境变量，绝不因为一个文件路径把服务拖垮。
    """
    here = os.path.dirname(os.path.abspath(__file__))
    root = os.path.dirname(here)
    return [
        os.path.join(here, "密码", "gaode.env"),
        os.path.join(root, "密码", "gaode.env"),
        os.path.join(os.path.dirname(root), "密码", "gaode.env"),
    ]


def _load_env_files() -> None:
    for p in _env_candidates():
        if not os.path.exists(p):
            continue
        if load_dotenv is not None:
            try:
                load_dotenv(p, override=False)
                continue
            except Exception:    # noqa: BLE001
                pass
        # 没有 python-dotenv 也不影响：自己读一遍 KEY=VALUE
        try:
            with open(p, "r", encoding="utf-8-sig") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    k, v = k.strip(), v.strip().strip('"').strip("'")
                    if k and k not in os.environ:
                        os.environ[k] = v
        except Exception:    # noqa: BLE001
            pass


_load_env_files()

# =====================================================================
# 🌏 坐标系：高德只认 GCJ-02，我们的库只存 WGS-84（V9.8 补齐）
# ---------------------------------------------------------------------
# 两张底图：Esri 卫星影像 = WGS-84，高德矢量 = GCJ-02（火星坐标）。
# 规矩（和前端 15-coords.js 完全一致）：
#   · 存储、接口入参、接口出参 → 一律 WGS-84；
#   · 只有"发给高德的那一公里"是 GCJ-02。
# 所以：进来先 wgs2gcj 再发请求，出去把 GCJ 转回 wgs 再返回。
#
# 以前不是这样：直接把 WGS 当 GCJ 发给高德，圆心偏 500 米，
# "最近的地铁 780 米"其实是从 500 米外的圆心量的。用户一眼看出不对。
# =====================================================================
A_AXIS = 6378245.0
EE = 0.00669342162296594323


def _t_dlat(x: float, y: float) -> float:
    r = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
    r += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    r += (20.0 * math.sin(y * math.pi) + 40.0 * math.sin(y / 3.0 * math.pi)) * 2.0 / 3.0
    r += (160.0 * math.sin(y / 12.0 * math.pi) + 320 * math.sin(y * math.pi / 30.0)) * 2.0 / 3.0
    return r


def _t_dlng(x: float, y: float) -> float:
    r = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
    r += (20.0 * math.sin(6.0 * x * math.pi) + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    r += (20.0 * math.sin(x * math.pi) + 40.0 * math.sin(x / 3.0 * math.pi)) * 2.0 / 3.0
    r += (150.0 * math.sin(x / 12.0 * math.pi) + 300.0 * math.sin(x / 30.0 * math.pi)) * 2.0 / 3.0
    return r


def wgs2gcj(lat: float, lng: float) -> tuple[float, float]:
    """WGS-84 → GCJ-02。给高德发请求之前必须调一次。"""
    dlat = _t_dlat(lng - 105.0, lat - 35.0)
    dlng = _t_dlng(lng - 105.0, lat - 35.0)
    rad = lat / 180.0 * math.pi
    magic = 1 - EE * math.sin(rad) ** 2
    sq = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((A_AXIS * (1 - EE)) / (magic * sq) * math.pi)
    dlng = (dlng * 180.0) / (A_AXIS / sq * math.cos(rad) * math.pi)
    return lat + dlat, lng + dlng


def gcj2wgs(lat: float, lng: float, iterations: int = 3) -> tuple[float, float]:
    """GCJ-02 → WGS-84（迭代法，误差 < 1 米）。高德返回的坐标必须过这一道。"""
    wlat, wlng = lat, lng
    for _ in range(iterations):
        glat, glng = wgs2gcj(wlat, wlng)
        wlat -= (glat - lat)
        wlng -= (glng - lng)
    return wlat, wlng


BASE = "https://restapi.amap.com/v3"
DEFAULT_QPS_INTERVAL = 0.5           # 两次请求之间至少隔这么久（高德 QPS 3/s，留余量）
DEFAULT_TTL_DAYS = 30                # 周边设施的缓存有效期
CN_TZ = timezone(timedelta(hours=8))

# 高德错误码 → 人话。前端/脚本直接显示这个，不显示错误码。
ERRORS = {
    "10001": "key 无效：确认是「Web服务」类型的 key，且账号已实名认证",
    "10002": "key 已过期或被删除",
    "10003": "今日调用量已用完",
    "10004": "请求过于频繁（单位时间超限）",
    "10005": "IP 白名单限制：这个 IP 不在允许列表里",
    "10009": "key 与绑定的服务平台不符（Web服务 key 不能用于 JS API）",
    "10044": "账号维度日调用量超限",
    "20000": "请求参数错误",
}

# 周边设施：用关键词搜而不是分类码。
# 原因：分类码（如 150500 地铁站）一旦记错，结果会安静地变成 0，
# 而关键词搜错了至少看得出来（数量明显不对）。等 key 通了再用分类码校准。
#
# 半径的口径（V8.10 统一）：
#   · 半径是"搜索窗口"，不是"我声称的距离"。最近的 POI 在窗口内多近，
#     就报多远；窗口外的当然报不出来，这一点必须写在数据说明里。
#   · 片区级与房源级用同一套窗口，两个分数才能直接比较——
#     "这套房 300 米"和"这个区 1202 米"用不同窗口量，比了也没意义。
#   · night（夜市）只用来扣分，不进便利分，见 amenity_score.py。
CATEGORIES = {
    "metro": {"label": "地铁站", "keywords": "地铁站", "radius": 3000},
    "school": {"label": "小学", "keywords": "小学", "radius": 3000},
    "hospital": {"label": "医院", "keywords": "医院", "radius": 3000},
    "mall": {"label": "购物中心", "keywords": "购物中心", "radius": 3000},
    "park": {"label": "公园", "keywords": "公园", "radius": 2000},
    "market": {"label": "菜市场", "keywords": "菜市场", "radius": 2000},
    "food": {"label": "美食街", "keywords": "美食街", "radius": 2500},
    "night": {"label": "夜市", "keywords": "夜市", "radius": 1500},
}

# 房源级：窗口和片区级一致，只是圆心从"区中心"换成"这套房的坐标"。
LISTING_CATEGORIES = dict(CATEGORIES)

_last_error: str | None = None
_last_call_ts = 0.0


def api_key() -> str:
    return (os.getenv("AMAP_KEY") or "").strip()


def enabled() -> bool:
    return bool(api_key())


def last_error() -> str | None:
    return _last_error


def _now_iso() -> str:
    return datetime.now(CN_TZ).strftime("%Y-%m-%dT%H:%M:%S%z")


def _cache_path(cache_file: str | None) -> str | None:
    if cache_file:
        return cache_file
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(here, "数据", "amap_cache.json")


def _load_cache(path: str | None) -> dict:
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _save_cache(path: str | None, cache: dict) -> None:
    if not path:
        return
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except Exception:  # noqa: BLE001
        pass    # 缓存写不进去不影响主流程


def _http(path: str, params: dict, _retry: int = 2) -> dict | None:
    """发一次请求。任何失败都返回 None 并记下 last_error（人话）。

    V9.8：对"限速类"错误自动退避重试。高德的 CUQPS（10021）不是配额用完，
    只是瞬间并发超了——批量采集时偶发，重试一次就好，不该让整个区变成空数据。
    """
    global _last_error, _last_call_ts
    key = api_key()
    if not key:
        _last_error = "没有配置 AMAP_KEY（服务端起一个环境变量即可）"
        return None

    q = dict(params)
    q["key"] = key
    url = f"{BASE}/{path}?{urllib.parse.urlencode(q)}"

    for attempt in range(_retry + 1):
        gap = time.time() - _last_call_ts
        if gap < DEFAULT_QPS_INTERVAL:
            time.sleep(DEFAULT_QPS_INTERVAL - gap)
        _last_call_ts = time.time()
        try:
            with urllib.request.urlopen(url, timeout=10) as r:
                payload = json.loads(r.read().decode("utf-8", "replace"))
        except Exception as e:  # noqa: BLE001
            _last_error = f"网络请求失败：{type(e).__name__}"
            if attempt < _retry:
                time.sleep(1.0 + attempt)
                continue
            return None

        if str(payload.get("status")) == "1":
            _last_error = None
            return payload

        code = str(payload.get("infocode") or "")
        _last_error = ERRORS.get(code) or f"高德返回错误 {code}：{payload.get('info')}"
        # 10004 请求过于频繁 / 10021 并发超限 —— 退避后重试
        if code in ("10004", "10021") and attempt < _retry:
            time.sleep(1.2 + attempt * 1.2)
            continue
        return None
    return None


def poi_count(lat: float, lng: float, keywords: str, radius: int = 1000,
              cache_file: str | None = None, ttl_days: int = DEFAULT_TTL_DAYS,
              use_cache: bool = True) -> int | None:
    """某个坐标半径内，关键词命中的 POI 数量。

    返回 None 表示"没问到"（没 key / 超配额 / 网络断了），
    返回 0 表示"问到了，周边确实是 0 个"。调用方必须区分。
    """
    if lat is None or lng is None:
        globals()["_last_error"] = "坐标为空"
        return None

    cache_path = _cache_path(cache_file)
    # 缓存键用 WGS（调用方口径），请求用 GCJ（高德口径）
    ck = f"poi2|{lat:.4f},{lng:.4f}|{keywords}|{radius}"
    cache = _load_cache(cache_path) if use_cache else {}
    hit = cache.get(ck)
    if hit:
        try:
            at = datetime.fromisoformat(hit["at"])
            if datetime.now(CN_TZ) - at < timedelta(days=ttl_days):
                return int(hit["count"])
        except Exception:  # noqa: BLE001
            pass

    glat, glng = wgs2gcj(lat, lng)
    payload = _http("place/around", {
        "location": f"{glng:.6f},{glat:.6f}",
        "keywords": keywords,
        "radius": radius,
        "offset": 1,        # 只要总数，不拉明细，省流量也省解析
        "page": 1,
        "extensions": "base",
    })
    if payload is None:
        return None

    try:
        count = int(payload.get("count") or 0)
    except (TypeError, ValueError):
        return None

    if use_cache:
        cache[ck] = {"at": _now_iso(), "count": count,
                     "lat": round(lat, 4), "lng": round(lng, 4),
                     "keywords": keywords, "radius": radius}
        _save_cache(cache_path, cache)
    return count


def nearby_counts(lat: float, lng: float, cache_file: str | None = None,
                  categories: dict | None = None) -> dict | None:
    """一个坐标的周边设施汇总。任何一类没问到，整条返回 None（不做部分填充）。"""
    cats = categories or CATEGORIES
    out: dict[str, Any] = {}
    for name, cfg in cats.items():
        n = poi_count(lat, lng, cfg["keywords"], cfg["radius"], cache_file=cache_file)
        if n is None:
            return None
        out[name] = n
    out["radius_m"] = max(c["radius"] for c in cats.values())
    out["captured_at"] = _now_iso()
    return out


def nearby_nearest(lat: float, lng: float, cache_file: str | None = None,
                   categories: dict | None = None) -> dict | None:
    """一个坐标的"最近多远 + 窗口内几处"。

    和 poi_count 的区别：那个只要总数，这个要每类最近的一个 POI 的距离。
    为什么一次就够：高德 place/around 支持 sortrule=distance，第一页就是最近的。
    入参 lat/lng 是 WGS-84，发给高德之前转 GCJ-02。
    任何一类没问到，整条返回 None——不允许"三类有数据、两类空着"混着用。
    """
    cats = categories or CATEGORIES
    out: dict[str, Any] = {}
    glat, glng = wgs2gcj(lat, lng)
    for name, cfg in cats.items():
        payload = _http("place/around", {
            "location": f"{glng:.6f},{glat:.6f}",
            "keywords": cfg["keywords"],
            "radius": cfg["radius"],
            "offset": 25,
            "page": 1,
            "extensions": "base",
            "sortrule": "distance",
        })
        if payload is None:
            return None
        pois = payload.get("pois") or []
        dists = []
        for p in pois:
            d = p.get("distance")
            try:
                dists.append(int(float(d)))
            except (TypeError, ValueError):
                pass
        try:
            total = int(payload.get("count") or len(pois))
        except (TypeError, ValueError):
            total = len(pois)
        out[name] = {"near": min(dists) if dists else None, "n": total}

    out["radius_m"] = max(c["radius"] for c in cats.values())
    out["captured_at"] = _now_iso()
    return out


def district_centers(city_name: str) -> list[dict] | None:
    """一个城市的区县列表（真实行政区，不是"核心区/主城区/近郊新区"）。

    高德 config/district 返回的 center 是 GCJ-02，调用方负责转 WGS-84
    （数据/coords.py 里的 gcj2wgs）——底图是 Esri 卫星影像，不转会偏 500 米。

    为什么 subdistrict=2 还要自己压平：
      · 直辖市（北京/上海/天津/重庆）的第一层是 province，里面才是 city，
        再里面才是 district；只取 roots[0] 会得到"北京城区"一个点。
      · 东莞、中山这类不设区的市，下一级是"街道/镇"（level=street），
        那也是真实地方，只能用它。
    所以：抓两层，压平，优先取 level=district，没有就退到 street。

    返回 None = 没问到；返回 [] = 问到了，但这个城市没有下级（如省直辖）。
    """
    payload = _http("config/district", {
        "keywords": city_name,
        "subdistrict": 2,          # 直辖市要钻两层才到区
        "extensions": "base",
    })
    if payload is None:
        return None

    roots = payload.get("districts") or []
    if not roots:
        return []

    flat: list[dict] = []

    def walk(nodes, depth=0):
        if depth > 3:
            return
        for d in nodes or []:
            center = str(d.get("center") or "")
            if "," in center:
                lng_s, lat_s = center.split(",", 1)
                try:
                    flat.append({
                        "name": d.get("name"),
                        "adcode": d.get("adcode"),
                        "level": d.get("level"),
                        "lat": float(lat_s),
                        "lng": float(lng_s),
                    })
                except (TypeError, ValueError):
                    pass
            walk(d.get("districts"), depth + 1)

    walk(roots)
    if not flat:
        return []

    want = {"district": [], "street": [], "city": []}
    for d in flat:
        want.setdefault(str(d.get("level")), []).append(d)

    for level in ("district", "street", "city"):
        if want.get(level):
            # 同一份数据里可能出现重名（如"城区"），按 adcode+name 去重。
            # 注意不能只用 adcode：东莞/中山这类不设区的市，下面 32 个镇
            # 共用市本级 adcode（441900），只用 adcode 去重会塌成 1 个。
            seen, out = set(), []
            for d in want[level]:
                key = f"{d.get('adcode') or ''}|{d.get('name') or ''}"
                if key in seen:
                    continue
                seen.add(key)
                out.append(d)
            return out
    return []


# =====================================================================
# V9.5 POI 周边明细 + 路网通勤
# ---------------------------------------------------------------------
# 和 poi_count 的区别：这两个要返回"点在哪"，前端要画到地图上。
# 仍然遵守：没有 key / 超额 / 网络失败 → 返回 None，前端如实说"没取到"。
# =====================================================================
def poi_around(lat: float, lng: float, radius: int = 1500,
               keywords: str = "", limit: int = 25) -> list[dict] | None:
    """坐标半径内的 POI 明细（名称、类型、坐标、距离）。

    入参 lat/lng 是 WGS-84；返回的坐标也已转回 WGS-84。
    """
    if lat is None or lng is None:
        globals()["_last_error"] = "坐标为空"
        return None
    glat, glng = wgs2gcj(lat, lng)
    payload = _http("place/around", {
        "location": f"{glng:.6f},{glat:.6f}",
        "keywords": keywords or "",
        "radius": max(100, min(int(radius or 1500), 5000)),
        "offset": max(1, min(int(limit or 25), 25)),
        "page": 1,
        "extensions": "base",
        "sortrule": "distance",
    })
    if payload is None:
        return None
    out: list[dict] = []
    for p in payload.get("pois") or []:
        try:
            loc = str(p.get("location") or "").split(",")
            plng, plat = float(loc[0]), float(loc[1])
        except (ValueError, IndexError):
            continue
        wlat, wlng = gcj2wgs(plat, plng)
        out.append({
            "name": p.get("name"),
            "type": p.get("type"),
            "address": p.get("address"),
            "lat": round(wlat, 6),
            "lng": round(wlng, 6),
            "distance": int(float(p.get("distance") or 0)),
        })
    return out


# =====================================================================
# V9.8 周边 POI 分类明细（用户：只有餐饮/生活/商场三类，太少了）
# ---------------------------------------------------------------------
# 为什么要分类查：一次 keywords="" 的 place/around 只按距离返回最近的 25 个点，
# 结果永远是"餐饮、商场、生活服务"——因为它们在市区里最密集。
# 想回答"最近的地铁多远、最近的菜市场在哪"，只能每类单独问一次。
#
# 代价：一次详情页要 12 次调用。所以：
#   · 有文件缓存（按坐标 4 位小数 + 类别，60 天）；
#   · 在售楼盘的这批数据用 数据/fetch_project_pois.py 提前算好、随前端静态发布，
#     手机上打开详情不需要等 Render 冷启动，也不需要每次烧配额。
# =====================================================================
POI_KINDS: dict[str, dict] = {
    "metro": {"label": "地铁", "icon": "🚇", "color": "#38bdf8", "keywords": "地铁站", "radius": 2500},
    "bus": {"label": "公交", "icon": "🚌", "color": "#60a5fa", "keywords": "公交站", "radius": 1200},
    "school": {"label": "学校", "icon": "🏫", "color": "#fbbf24", "keywords": "学校", "radius": 2500},
    "kindergarten": {"label": "幼儿园", "icon": "🧒", "color": "#fcd34d", "keywords": "幼儿园", "radius": 1500},
    "hospital": {"label": "医院", "icon": "🏥", "color": "#f87171", "keywords": "医院", "radius": 3000},
    "pharmacy": {"label": "药店", "icon": "💊", "color": "#fb7185", "keywords": "药店", "radius": 1200},
    "mall": {"label": "商场", "icon": "🛍️", "color": "#a78bfa", "keywords": "购物中心", "radius": 3000},
    "supermarket": {"label": "超市", "icon": "🛒", "color": "#c084fc", "keywords": "超市", "radius": 1500},
    "market": {"label": "菜市场", "icon": "🥬", "color": "#4ade80", "keywords": "菜市场", "radius": 2000},
    "park": {"label": "公园", "icon": "🌳", "color": "#34d399", "keywords": "公园", "radius": 2000},
    "bank": {"label": "银行", "icon": "🏦", "color": "#22d3ee", "keywords": "银行", "radius": 1200},
    "food": {"label": "餐饮", "icon": "🍜", "color": "#fb923c", "keywords": "美食街", "radius": 2500},
}
POI_CACHE_TTL_DAYS = 60


def _poi_cache_path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "数据", "amap_poi_cache.json")


def _short_type(t: str) -> str:
    """'交通设施服务;地铁站;地铁站' → '地铁站'（省一半体积）"""
    parts = [x for x in str(t or "").split(";") if x]
    return parts[-1] if parts else ""


def poi_one_kind(lat: float, lng: float, kind: str, per_kind: int = 6,
                 use_cache: bool = True, cache: dict | None = None) -> dict | None:
    """某一类设施：最近的距离 + 窗口内总数 + 前几个点的坐标。

    返回 None = 没问到（没 key / 超配额 / 网络断），和"问到了但是 0 个"必须分开。
    """
    cfg = POI_KINDS.get(kind)
    if not cfg:
        return None
    # 缓存键用 WGS（调用方口径），请求用 GCJ（高德口径），出参再转回 WGS。
    # 键前缀带 v2：V9.7 之前的缓存是"拿 WGS 当 GCJ 问"的结果，不能复用。
    ck = "poiv2|%.4f,%.4f|%s|%d" % (lat, lng, kind, per_kind)
    path = _poi_cache_path()
    own_cache = cache is None
    if own_cache:
        cache = _load_cache(path)
    if use_cache and ck in cache:
        hit = cache[ck]
        try:
            at = datetime.fromisoformat(hit["at"])
            if datetime.now(CN_TZ) - at < timedelta(days=POI_CACHE_TTL_DAYS):
                return hit["data"]
        except Exception:  # noqa: BLE001
            pass

    glat, glng = wgs2gcj(lat, lng)
    payload = _http("place/around", {
        "location": "%.6f,%.6f" % (glng, glat),
        "keywords": cfg["keywords"],
        "radius": cfg["radius"],
        "offset": max(1, min(int(per_kind or 6), 25)),
        "page": 1,
        "extensions": "base",
        "sortrule": "distance",
    })
    if payload is None:
        return None

    items = []
    for p in payload.get("pois") or []:
        loc = str(p.get("location") or "").split(",")
        if len(loc) != 2:
            continue
        try:
            plng, plat = float(loc[0]), float(loc[1])
            dist = int(float(p.get("distance") or 0))
        except (TypeError, ValueError):
            continue
        wlat, wlng = gcj2wgs(plat, plng)
        items.append({
            "name": p.get("name"),
            "type": _short_type(p.get("type")),
            "lat": round(wlat, 6), "lng": round(wlng, 6),
            "distance": dist,
            "address": p.get("address") or "",
        })
    items.sort(key=lambda x: x["distance"])
    try:
        total = int(payload.get("count") or len(items))
    except (TypeError, ValueError):
        total = len(items)
    data = {
        "kind": kind,
        "label": cfg["label"],
        "near": items[0]["distance"] if items else None,
        "n": total,
        "items": items,
    }
    if use_cache:
        cache[ck] = {"at": _now_iso(), "data": data,
                     "lat": round(lat, 4), "lng": round(lng, 4)}
        if own_cache:
            _save_cache(path, cache)
    return data


def poi_around_multi(lat: float, lng: float, kinds: list[str] | None = None,
                     per_kind: int = 6, use_cache: bool = True) -> dict | None:
    """按类别拉周边 POI。任何一类没问到就整体返回 None（不做部分填充）。"""
    kinds = [k for k in (kinds or list(POI_KINDS.keys())) if k in POI_KINDS]
    cache = _load_cache(_poi_cache_path())
    out = {}
    for k in kinds:
        d = poi_one_kind(lat, lng, k, per_kind=per_kind, use_cache=use_cache, cache=cache)
        if d is None:
            return None
        out[k] = d
    if use_cache:
        _save_cache(_poi_cache_path(), cache)
    return {
        "kinds": {k: {"label": POI_KINDS[k]["label"], "icon": POI_KINDS[k]["icon"],
                      "color": POI_KINDS[k]["color"], "radius": POI_KINDS[k]["radius"]}
                  for k in kinds},
        "by_kind": out,
        "captured_at": _now_iso(),
    }


def route_driving(from_lat: float, from_lng: float,
                  to_lat: float, to_lng: float) -> dict | None:
    """高德驾车路径规划（带实时路况的耗时）。返回米 / 秒。

    入参是 WGS-84（我们的口径）；高德的 origin/destination 只认 GCJ-02，
    不转换的话，起点会落在 500 米外的另一条路上——"23 分钟"就成了别处的通勤。
    """
    flat, flng = wgs2gcj(from_lat, from_lng)
    tlat, tlng = wgs2gcj(to_lat, to_lng)
    payload = _http("direction/driving", {
        "origin": f"{flng:.6f},{flat:.6f}",
        "destination": f"{tlng:.6f},{tlat:.6f}",
        "strategy": 0,
        "extensions": "base",
    })
    if payload is None:
        return None
    paths = ((payload.get("route") or {}).get("paths") or [])
    if not paths:
        return None
    p0 = paths[0]
    try:
        return {
            "distance_m": int(float(p0.get("distance") or 0)),
            "duration_s": int(float(p0.get("duration") or 0)),
            "traffic_lights": int(float(p0.get("traffic_lights") or 0)),
            "tolls": int(float(p0.get("tolls") or 0)),
        }
    except (TypeError, ValueError):
        return None

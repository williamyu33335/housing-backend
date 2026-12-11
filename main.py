from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field, ConfigDict
import base64
import io
import math
import json
import logging
import os
import time
from typing import Any, List, Dict, Optional

try:
    import db as data_layer
except Exception:  # noqa: BLE001
    data_layer = None

try:
    import sales_db
except Exception:  # noqa: BLE001
    sales_db = None

try:
    import listings_search as ls
except Exception:  # noqa: BLE001
    ls = None


try:
    import amap as amap_client
except Exception:  # noqa: BLE001
    amap_client = None

from listings_match import match_listings  # V8.6 房源匹配（纯函数，可脱库单测）
import collect  # V9.1 匿名画像：纯函数，不依赖数据库
import accounts  # 账号密码哈希 / 用户名与消息校验（纯标准库）
import sms  # V11.0 短信验证码（provider: none/dev/webhook）
import media_store  # V14.8 聊天媒体对象存储（COS/S3）

# =====================================================================
# 🧭 V8.10 房源级周边设施（可选数据）
# ---------------------------------------------------------------------
# 数据由 数据/fetch_listing_amenities.py 采集，落在 amenities_listings.json，
# 索引键是"纬度,经度"（5 位小数 ≈ 1 米）。这里只在文件存在时加载：
# 没有这份数据时，匹配完全按预算/面积跑，不会因为"缺周边"而少给一套房。
# 部署到 Render 时把文件放进 backend/数据/ 或设 AMENITIES_LISTINGS_JSON。
# =====================================================================
_AMENITY_CACHE: Dict[str, object] = {"path": None, "mtime": None, "map": {}}


def _amenity_json_candidates() -> List[str]:
    env = (os.getenv("AMENITIES_LISTINGS_JSON") or "").strip()
    here = os.path.dirname(os.path.abspath(__file__))
    out = [env] if env else []
    out.append(os.path.join(here, "数据", "amenities_listings.json"))
    out.append(os.path.join(os.path.dirname(here), "frontend", "amenities_listings.json"))
    return out


def amenity_map() -> Dict[str, dict]:
    """按坐标索引的房源级周边数据；文件不存在就返回空字典（不是报错）。"""
    for path in _amenity_json_candidates():
        try:
            if not path or not os.path.exists(path):
                continue
            mtime = os.path.getmtime(path)
            if _AMENITY_CACHE["path"] == path and _AMENITY_CACHE["mtime"] == mtime:
                return _AMENITY_CACHE["map"]  # type: ignore[return-value]
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            data = raw.get("by_coord") if isinstance(raw, dict) else None
            data = data if isinstance(data, dict) else {}
            _AMENITY_CACHE.update({"path": path, "mtime": mtime, "map": data})
            logging.info("房源级周边数据已加载：%s（%d 个坐标）", path, len(data))
            return data
        except Exception as e:  # noqa: BLE001
            logging.warning("读取房源级周边数据失败（%s）：%s", path, e)
    return {}

# =====================================================================
# V12.2 轻量响应缓存（进程内，TTL 秒级）
# ---------------------------------------------------------------------
# 为什么：Neon 在新加坡，一次查询 0.5~1.5 秒；同样的筛选/匹配/周边，
# 用户来回点两下就要再算一遍。数据本身分钟级不变，缓存 30~300 秒足够。
# 多 worker 各自一份，不影响正确性；写操作（发布/审核）后最多等一个 TTL。
# =====================================================================
_CACHE: Dict[str, tuple[float, Any]] = {}


def _cache_get(key: str):
    hit = _CACHE.get(key)
    if not hit:
        return None
    ttl, ts, val = hit
    if time.time() - ts > ttl:
        _CACHE.pop(key, None)
        return None
    return val


def _cache_set(key: str, val, ttl: float = 30.0):
    if len(_CACHE) > 256:
        now = time.time()
        for k, (t, ts, _v) in list(_CACHE.items()):
            if now - ts > t:
                _CACHE.pop(k, None)
        if len(_CACHE) > 256:
            _CACHE.clear()
    _CACHE[key] = (ttl, time.time(), val)
    return val


# 日志配置
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s"
)

# =====================================================================
# 🌐 全局常量与配置
# =====================================================================
SIM_TOTAL_YEARS = 30
RENT_CANDIDATES = list(range(0, 21))  # 完整保留 0 到 20 年
LOAN_CANDIDATES = list(range(5, 31))  # 完整保留 5 到 30 年
RENT_LEVELS_FOR_ABSOLUTE = [0, 1200, 1500, 1800, 2200, 2600, 3000, 3500, 4000]
DOWN_STRATEGIES = ["min", "balanced", "max"]  # 新增：首付策略（最低、折中、倾尽全力）

TOP_N = 20
PER_GROUP_N = 3
STYLE_TOP_N = 5
EPS_YUAN = 0.01
EPS_FLOAT = 1e-9
EPS_LOG = 1e-12

DEFICIT_REF_MONTH = 6
RENT_SALE_RATIO = 0.03

SUITABILITY_WEIGHTS = {"comfort": 0.30, "adapt": 0.30, "happiness": 0.25, "time": 0.15}

# =====================================================================
# 🏙️ 空间异质性系数（V2.0 核心）
# ---------------------------------------------------------------------
# 队长最核心的洞察：“同样的钱，在南宁和在北上广，买到的是两种人生。”
# 不把城市能级折算进模型，全国 WebGIS 就只是一张好看的壁纸。
# =====================================================================
CITY_TIER_LABELS = {
    1: "超一线",
    2: "新一线",
    3: "二线",
    4: "三线",
    5: "四线及以下",
}

# 城市能级 → 资源溢价贴现（医疗/教育/就业天花板的相对价值，1.0 为天花板）
CITY_RESOURCE_INDEX = {1: 1.00, 2: 0.94, 3: 0.88, 4: 0.80, 5: 0.72}

# 城市能级 → 生活成本指数（同样 2200 元，在超一线只能算“活着”）
CITY_COST_INDEX = {1: 1.28, 2: 1.14, 3: 1.00, 4: 0.90, 5: 0.82}

# 通勤时间成本折现：单程分钟数 → 0~100 分（15 分钟满分区，60 分钟后加速惩罚）
COMMUTE_FREE_MIN = 15
COMMUTE_PENALTY_PER_MIN = 1.25
COMMUTE_HEAVY_MIN = 60
COMMUTE_HEAVY_EXTRA = 0.8

# 空间舒适度在最终五维中的占比
COMFORT_SPATIAL_WEIGHT = 0.55
# V8.11：时间效率不再混入通勤（通勤是"哪套房"的属性，不是"租几年/贷几年"的属性）。
# 常量留着只为记录历史口径，代码里已不再使用。
TIME_COMMUTE_WEIGHT = 0.0

FAMILY_LABELS = {1: "单身贵族", 2: "二人世界", 3: "三口之家"}

# =====================================================================
# 📈 职业薪资曲线（V6.3）
# ---------------------------------------------------------------------
# 队长指出：原“前5年复利、6-15年减半、15年后0.5%”仍然是指数骨架，
# 3% 复利 30 年 = 2.43 倍，对普通企业员工明显偏高。
#
# 现实是一条会撞天花板的 S 曲线：前几年爬坡、中期晋升、后期平台。
# 锚点来自国家统计局《2024年城镇单位就业人员年平均工资情况》：
#   · 城镇非私营单位 124,110 元/年（名义 +2.8%）
#   · 教育行业 126,185 元/年（+1.7%）
#   · 信息传输/软件 238,966 元/年（+3.1%）
# 以及一个常识：起薪越低，相对成长空间越大（4000→8000 的翻倍，
# 远比 20000→40000 常见）。
# =====================================================================
CAREER_TYPES = {
    "public": {
        "label": "体制内 / 事业单位",
        "cap_bonus": -0.05,
        "mid_bonus": 2.0,
        "note": "职称台阶：前期慢、后期稳，天花板不高但很少掉下来",
    },
    "corporate": {
        "label": "企业职员",
        "cap_bonus": 0.00,
        "mid_bonus": 0.0,
        "note": "早快后平：35 岁前后到平台，天花板由行业决定",
    },
    "freelance": {
        "label": "自由职业 / 销售",
        "cap_bonus": 0.25,
        "mid_bonus": -2.0,
        "note": "上限更高，但收入波动大，需要更厚的现金缓冲",
    },
}

# 行业细分：用国家统计局 2024 年分行业年平均工资相对全国均值（124,110 元）校准
INDUSTRY_PROFILES = {
    "it":            {"label": "信息技术 / 互联网", "wage_ratio": 1.93, "cap_factor": 1.15},
    "finance":       {"label": "金融",             "wage_ratio": 1.63, "cap_factor": 1.10},
    "research":      {"label": "科研 / 技术服务",   "wage_ratio": 1.41, "cap_factor": 1.08},
    "health":        {"label": "医疗 / 卫生",       "wage_ratio": 1.15, "cap_factor": 1.03},
    "education":     {"label": "教育",             "wage_ratio": 1.02, "cap_factor": 1.00},
    "public_admin":  {"label": "公共管理",          "wage_ratio": 0.93, "cap_factor": 0.98},
    "manufacturing": {"label": "制造 / 建筑",       "wage_ratio": 0.87, "cap_factor": 0.95},
    "services":      {"label": "住餐 / 居民服务",   "wage_ratio": 0.49, "cap_factor": 0.85},
    "other":         {"label": "其他 / 综合",       "wage_ratio": 1.00, "cap_factor": 1.00},
}

# 职业类型的收入波动率（用于计算应急现金缓冲月数）
CAREER_VOLATILITY = {"public": 0.05, "corporate": 0.10, "freelance": 0.30}

CAREER_CAP_BASE = 2.10        # 起薪 4000 时的上限倍数
CAREER_CAP_SLOPE = 0.55       # 起薪每翻一倍，上限倍数下降的斜率
CAREER_MIN_MULTIPLE = 1.35
CAREER_MAX_MULTIPLE = 2.40
CAREER_TIER_BONUS = {1: 0.12, 2: 0.06, 3: 0.00, 4: -0.05, 5: -0.10}
CAREER_S_SCALE = 4.5          # S 曲线陡峭度


def career_cap_multiple(start_income: float, city_tier: int = 3, career_type: str = "corporate", industry: str = "other") -> float:
    """起薪 → 职业天花板倍数：起薪越低，相对成长空间越大；职业类型微调。"""
    start = max(1000.0, float(start_income))
    m = CAREER_CAP_BASE - CAREER_CAP_SLOPE * math.log(start / 4000.0)
    m += CAREER_TIER_BONUS.get(int(city_tier), 0.0)
    m += CAREER_TYPES.get(career_type, CAREER_TYPES["corporate"])["cap_bonus"]
    m *= INDUSTRY_PROFILES.get(industry, INDUSTRY_PROFILES["other"])["cap_factor"]
    return max(CAREER_MIN_MULTIPLE, min(CAREER_MAX_MULTIPLE, m))


# =====================================================================
# 🧭 风险姿态（V6.1）
# ---------------------------------------------------------------------
# 队长定调：70% 红线是默认承诺，不能被“优化”掉；
# 90% 只属于一条显式的、需要用户自己按下的分支——悬崖方案。
# =====================================================================
RISK_MODES = {
    "steady": {
        "label": "稳健红线",
        "loan_cap": 0.70,
        "rent_cap": None,   # 租房期只受现金流约束，压力通过抗风险得分体现
        "note": "70% 还贷红线 + 隐形支出摊销，为生病、失业、人情往来留出 30% 的呼吸空间",
    },
    "aggressive": {
        "label": "激进·悬崖方案",
        "loan_cap": 0.90,
        "rent_cap": 0.90,   # 擦着生存线过，不给自己留退路
        "note": "90% 生存线：用安全垫换时间，任何一次意外都可能让你踩空",
    },
}

# 激进模式下可选的“节衣缩食”：把可支配生活开销压缩到这个比例
SQUEEZE_EXPENSE_FACTOR = 0.80

# 隐形支出：不作为默认值强加给用户，默认 0。
# 我们只负责提醒“请自己估算红包/旅行/医疗/意外”，由用户决定填多少。
DEFAULT_HIDDEN_EXPENSE_MONTH = 0.0

# =====================================================================
# 🏠 V8.2 新房 / 二手房：两套交易成本口径
# ---------------------------------------------------------------------
# 契税按“首套”简化：90㎡ 及以下 1%，90㎡ 以上 1.5%（不区分二套三套）。
# 新房：契税 + 维修基金（约 2%，多数城市 1%~3%）
# 二手房：契税 + 个税（1%，按非“满五唯一”）+ 中介费（2%，买卖双方合计口径）
# 增值税按“满二免征”简化；不满二的实际更贵，这里不制造“交易很便宜”的错觉。
HOUSE_TYPES = {
    "new": {"label": "新房", "maintenance": 0.02, "agent": 0.0, "income_tax": 0.0},
    "used": {"label": "二手房", "maintenance": 0.0, "agent": 0.02, "income_tax": 0.01},
}
DEED_TAX_SMALL = 0.01
DEED_TAX_LARGE = 0.015

# 🏗️ V8.3 公摊：房产证上的建筑面积 ≠ 能住的面积。
# 数据来自南宁的普遍口径（豆包核过）：
#   新房电梯 18%~24%（取 22%）；二手房老楼梯 6%~12%、次新电梯 18%~24%（取 15% 折中）。
# 用户可以在界面上改，这里只是默认值。
DEFAULT_PUBLIC_SHARE = {"new": 0.22, "used": 0.15, "unspecified": 0.18}

# 💰 净值口径：期末资产 = 现金 + 房子价值 − 剩余房贷
#    原来只数现金，会出现“现金少的人其实更有钱”的错觉（V7.10.1 的教训）。
ENTROPY_INDICATORS = [
    ("asset", "net_worth_end_wan"),
    ("adapt", "adapt_score"),
    ("comfort", "comfort_score"),
    ("happiness", "surplus_happiness"),
    ("time", "time_efficiency"),
]

MODEL_ASSUMPTIONS = [
    "期末资产＝现金理财余额 ＋ 房子价值（按买入价与你设定的年增值估算）− 剩余房贷；它不是挂牌价，房价涨跌由你自己设定",
    "公积金缴存基数简化等同于输入的月收入；housing_fund_pct为个人+单位合计缴存比例，双边上限24%",
    "公积金只能用于购房/还贷，不计入每月可支配现金；输入按税后到手理解，公积金账户余额不计入期末现金资产",
    "不交公积金的 opt-out 现金流（只省个人部分、企业配缴同时消失）暂未建模，避免把企业配缴误当现金",
    "租房阶段：公积金不计入可支配现金流（只能用于购房/还贷）；购房还贷阶段，公积金按月对冲抵扣月供",
    "租金按年度复利调价，同一年内12个月租金固定不变",
    "严苛财务红线：无论何种方案，购房还贷期（真实月供+生活开销+物业费）超过月收入 70% 的组合将被直接一票否决剔除",
    "小康家庭定义：全周期平均月度纯现金结余必须达到或超过总收入的 50%，抗拒沦为被账单绑架的打工机器",
    "反资本剥削：贷款年限越短、首付比例越高，时间效率得分越高，鼓励尽早赎清贷款",
    "抗风险稳健度算法升级：基于周期中最紧绷月份的“真实支出占比”距离70%红线的安全余量来计算",
    "交易成本按房屋类型区分：新房＝契税＋维修基金（约 2%）；二手房＝契税＋个税 1%＋中介费 2%（增值税按满二免征简化）",
    "30年周期内未结清贷款的组合直接剔除，不跨周期挂账",
    "绝对模式采用离散租金档位抽样遍历，保留全部0至20年租期",
    "空间异质性折算：房价按片区真实单价（元/㎡）折算可购面积，居住舒适度50%以上由“人均居住面积×城市资源溢价”决定，拒绝用总价幻想豪宅",
    "建筑面积不等于能住的面积：房产证按建筑面积计价，公摊部分同样付钱。模型按公摊率把建面折成套内，人均面积用套内算","",
    "通勤折现：租房期与还贷期分别使用各自的单程通勤分钟，按周期加权得到时间效率；单程15分钟为满分，60分钟后进入加速惩罚区",
    "通勤交通费按月计入现金流：租房期与买房期分别扣减，默认按 120元 + 4元/分钟 估算，可显式覆盖",
    "相对收入位置：结余幸福感乘以本地收入分位系数（你的收入/城市平均薪资），同样的结余在不同城市体感完全不同",
    "稳健模式：70%红线只用于还贷期；租房期不设硬顶，租房压力通过抗风险得分体现",
    "激进模式（悬崖方案）：租贷两期都放宽到90%生存线，追求最快时间效率，代价是几乎没有安全垫",
    "隐形支出不设默认值：红包、旅行、医疗、意外、人情往来由用户自行估算（建议覆盖年度人情与意外），填 0 表示暂不计入",
    "薪资为 S 型曲线而非指数复利：起薪决定职业天花板（4000 起薪约 2.2 倍、10000 起薪约 1.6 倍），增长输入是实际增速，名义工资再叠加通胀",
    "薪资曲线锚点参考国家统计局 2024 年数据：城镇非私营单位年均 124,110 元、教育业 126,185 元、信息业 238,966 元，名义增速 2.8%、1.7%、3.1%",
    "30年期末流动资产额外给出“按今日物价折算的真实购买力”，戳破名义资产的纸面幻觉",
    "房价按当前名义价格静止处理，不做增值假设：我们只推演现金流与真实居住体感，不制造“房价永远涨”的纸面财富",
]

NANNING_REGIONS = [
    {
        "name": "青秀区",
        "lat": 22.79,
        "lng": 108.38,
        "house_ref": 140,
        "rent_ref": 3000,
        "price_sqm": 15500,
        "commute_min": 15,
        "desc": "核心城区，配套完善，名校云集",
    },
    {
        "name": "西乡塘区",
        "lat": 22.84,
        "lng": 108.28,
        "house_ref": 85,
        "rent_ref": 1600,
        "price_sqm": 9500,
        "commute_min": 28,
        "desc": "科教片区，高校林立，生活成本低",
    },
    {
        "name": "江南区",
        "lat": 22.78,
        "lng": 108.28,
        "house_ref": 78,
        "rent_ref": 1500,
        "price_sqm": 8700,
        "commute_min": 30,
        "desc": "老城区，刚需友好，烟火气浓",
    },
    {
        "name": "兴宁区",
        "lat": 22.85,
        "lng": 108.33,
        "house_ref": 92,
        "rent_ref": 1900,
        "price_sqm": 10200,
        "commute_min": 22,
        "desc": "老城商圈，火车站附近，交通便利",
    },
    {
        "name": "良庆区",
        "lat": 22.74,
        "lng": 108.36,
        "house_ref": 110,
        "rent_ref": 2300,
        "price_sqm": 12200,
        "commute_min": 25,
        "desc": "五象新区核心地带，发展潜力大",
    },
    {
        "name": "邕宁区",
        "lat": 22.76,
        "lng": 108.48,
        "house_ref": 82,
        "rent_ref": 1600,
        "price_sqm": 9100,
        "commute_min": 35,
        "desc": "五象东扩区，价格洼地，生态宜居",
    },
    {
        "name": "武鸣区",
        "lat": 23.16,
        "lng": 108.27,
        "house_ref": 55,
        "rent_ref": 1200,
        "price_sqm": 6100,
        "commute_min": 55,
        "desc": "教育园区，大学城，价格极低",
    },
    {
        "name": "五象新区",
        "lat": 22.72,
        "lng": 108.35,
        "house_ref": 120,
        "rent_ref": 2500,
        "price_sqm": 13300,
        "commute_min": 20,
        "desc": "自治区级重点发展新区，总部基地",
    },
]

LOAN_SCHEDULE_CACHE: Dict[tuple, List[float]] = {}


class SimulationRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    # 汽车变量
    buy_car: bool = Field(default=False)
    car_buy_year: int = Field(
        ge=0, default=0
    )  # 🌟 新增：计划购车年份（0代表现在，5代表第5年）
    car_total_wan: float = Field(ge=0, default=0)
    car_loan_year: int = Field(ge=0, default=0)
    car_monthly_expense: float = Field(ge=0, default=0)

    # 基础资产
    house_total_wan: float = Field(ge=0, default=0,
                                   description="房屋总价（万元）；可以为 0，此时按 target_area_sqm 反推")
    # 🏗️ V8.3 面积与公摊
    target_area_sqm: float = Field(ge=0, default=0,
                                   description="期望的套内（实际居住）面积，㎡；与总价至少填一个")
    public_share_pct: float = Field(ge=0, le=45, default=-1,
                                    description="公摊率 %；-1 = 按房屋类型取默认（新房22%/二手房15%）")
    # 🏠 V8.2：新房 / 二手房，交易税费与装修默认值不同
    house_type: str = Field(pattern="^(new|used|unspecified)$", default="unspecified",
                            description="new 新房（契税+维修基金，默认毛坯）/ used 二手房（契税+个税+中介费，默认已装修）/ unspecified 老口径 2.5%")
    initial_savings_wan: float = Field(ge=0)
    down_payment_ratio: float = Field(ge=15, le=80)

    # 收入与开销
    monthly_income_net: float = Field(gt=0)
    annual_income_growth_pct: float = Field(ge=0, default=3.0)
    monthly_expense: float = Field(gt=0)
    property_fee_monthly: float = Field(ge=0)

    # 购房摩擦成本
    purchase_tax_rate: float = Field(ge=0, default=2.5)
    # 🧱 V7.4 装修：买毛坯房的人，首付之外还有一笔硬装钱
    house_decoration: str = Field(default="finished", description="rough 毛坯 / finished 已装修（默认不装修）")
    reno_level: str = Field(default="standard", description="none 毛坯入住 / simple / standard / quality")
    reno_budget_wan: float = Field(ge=0, default=0, description="装修预算（万元）；0 = 按当地水平自动估算")

    # 🧭 V6.1 风险姿态与隐形支出
    risk_mode: str = Field(pattern="^(steady|aggressive)$", default="steady")
    squeeze_life: bool = Field(default=False)   # 仅激进模式生效：节衣缩食
    hidden_expense_month: float = Field(
        ge=0, default=DEFAULT_HIDDEN_EXPENSE_MONTH
    )  # 红包/旅行/医疗/意外 的月度摊销
    # 📈 职业类型与行业：决定薪资曲线的形状与天花板
    career_type: str = Field(pattern="^(public|corporate|freelance)$", default="corporate")
    industry: str = Field(default="other")
    income_volatility_pct: float = Field(ge=0, le=100, default=0)  # 0=按职业类型自动
    income_earners: int = Field(ge=1, le=4, default=1)  # 家庭就业人数（双人模式=2）
    house_price_growth_pct: float = Field(ge=0, le=20, default=0)  # 0=不预测涨跌

    # 🏙️ V2.0 空间异质性参数（前端由城市库与几何通勤计算注入）
    city_code: str = Field(default="450100")
    city_name: str = Field(default="南宁")
    city_tier: int = Field(ge=1, le=5, default=3)
    city_avg_price_sqm: float = Field(gt=0, default=10500)
    city_avg_rent_sqm: float = Field(gt=0, default=27)
    city_avg_salary: float = Field(gt=0, default=7200)
    district_price_sqm: float = Field(gt=0, default=10500)
    family_size: int = Field(ge=1, le=6, default=2)
    rent_commute_min: float = Field(ge=0, le=180, default=20)
    own_commute_min: float = Field(ge=0, le=180, default=40)
    rent_transport_month: float = Field(ge=0, default=0)
    own_transport_month: float = Field(ge=0, default=0)
    # 🚦 早晚高峰假设倍数：1.0 = 不假设（默认）；1.45 = "堵 45%" 的推演。
    # 真实路况数据到位后，这个字段退役，换成按 OD 实测的分钟数。
    commute_peak_factor: float = Field(ge=1.0, le=2.0, default=1.0)


    # 金融假设
    housing_fund_pct: float = Field(ge=0, le=24, default=16)
    provident_loan_cap_wan: float = Field(ge=0, default=60.0)
    annual_inflation_pct: float = Field(ge=0, default=2.5)

    rent_monthly_base: float = Field(ge=0, default=1800)
    invest_annual_yield_pct: float = Field(ge=0)
    rent_inflation_year_pct: float = Field(ge=0)

    loan_annual_rate_pct: float = Field(gt=0)
    provident_loan_rate_pct: float = Field(gt=0, default=3.1)

    repay_kind: str = Field(pattern="^(equal_principal_interest|equal_principal)$")


class AbsoluteSimulationRequest(SimulationRequest):
    pass


# =====================================================================
# 🏦 仿真引擎
# =====================================================================
class HousingFinanceEngine:
    def __init__(self, req: SimulationRequest):
        self.req = req
        self.house_total_yuan = req.house_total_wan * 10000
        self.init_saving = req.initial_savings_wan * 10000

        self.min_down_ratio = req.down_payment_ratio / 100.0
        self.min_down_payment_yuan = self.house_total_yuan * self.min_down_ratio

        self.base_income = req.monthly_income_net
        self.income_growth_rate = req.annual_income_growth_pct / 100.0  # 实际增速（已扣通胀）

        # 👫 收入口径：家庭合计收入 / 就业人数 = 单人起薪
        self.income_earners = max(1, int(req.income_earners))
        self.per_earner_income = self.base_income / self.income_earners

        # 📈 职业天花板：起薪越低，相对成长空间越大；职业类型与行业微调
        self.career_type = req.career_type if req.career_type in CAREER_TYPES else "corporate"
        self.career_conf = CAREER_TYPES[self.career_type]
        self.industry = req.industry if req.industry in INDUSTRY_PROFILES else "other"
        self.industry_conf = INDUSTRY_PROFILES[self.industry]
        self.career_multiple = career_cap_multiple(
            self.per_earner_income, req.city_tier, self.career_type, self.industry
        )
        self.career_ceiling = self.per_earner_income * self.career_multiple * self.income_earners

        # 💨 收入波动 → 应急现金缓冲要求（3~7 个月）
        self.volatility = (
            req.income_volatility_pct / 100.0
            if req.income_volatility_pct > 0
            else CAREER_VOLATILITY.get(self.career_type, 0.10)
        )
        self.buffer_months_required = round(3.0 + 12.0 * self.volatility, 1)
        self.house_growth = req.house_price_growth_pct / 100.0

        # =============================================================
        # 🧭 V6.1 风险姿态：红线不是参数，是承诺
        # =============================================================
        self.risk_mode = req.risk_mode if req.risk_mode in RISK_MODES else "steady"
        self.risk_conf = RISK_MODES[self.risk_mode]
        self.loan_cap = self.risk_conf["loan_cap"]
        self.rent_cap = self.risk_conf["rent_cap"]
        self.squeeze_life = bool(req.squeeze_life) and self.risk_mode == "aggressive"
        self.expense_factor = SQUEEZE_EXPENSE_FACTOR if self.squeeze_life else 1.0
        self.hidden_expense_month = req.hidden_expense_month

        self.month_base_exp = req.monthly_expense * self.expense_factor
        self.month_property = req.property_fee_monthly
        self.month_fund_inflow = self.base_income * (req.housing_fund_pct / 100.0)

        # 🌟 汽车相关（修复报错！）
        self.buy_car = req.buy_car
        self.car_buy_year = req.car_buy_year  # 补上这一行，解决 500 报错
        self.car_total_yuan = req.car_total_wan * 10000
        self.car_loan_months = req.car_loan_year * 12
        self.car_monthly_expense = req.car_monthly_expense
        self.car_loan_rate = 0.05 / 12.0

        self.base_rent = req.rent_monthly_base
        self.invest_year_rate = req.invest_annual_yield_pct / 100.0
        self.month_invest_rate = (1 + self.invest_year_rate) ** (1 / 12) - 1
        self.rent_inflation = req.rent_inflation_year_pct / 100.0
        self.consumption_inflation = req.annual_inflation_pct / 100.0

        self.loan_year_rate = req.loan_annual_rate_pct / 100.0
        self.prov_loan_rate = req.provident_loan_rate_pct / 100.0
        self.prov_cap_yuan = req.provident_loan_cap_wan * 10000
        self.repay_kind = req.repay_kind
        self.purchase_tax_rate = req.purchase_tax_rate / 100.0

        # 🧱 V7.4 装修：毛坯房在首付之外还有一笔钱
        #    · rough = 毛坯，要装修；finished = 已装修（二手房默认），我们不替用户算
        #    · reno_budget_wan > 0 用用户填的；= 0 按当地水平自动估算
        #    · reno_level = none 表示毛坯入住 / 自己找人装，模型不扣钱
        self.house_decoration = req.house_decoration if req.house_decoration in ("rough", "finished") else "finished"
        self.reno_level = req.reno_level if req.reno_level in ("none", "simple", "standard", "quality") else "standard"
        self.reno_budget_yuan = max(0.0, float(req.reno_budget_wan)) * 10000
        self.reno_enabled = self.house_decoration == "rough" and self.reno_level != "none"
        self.reno_unit_sqm = 0.0

        # =============================================================
        # 🏙️ V2.0 空间异质性：把“地域”折算成可计算的系数
        # =============================================================
        self.city_name = req.city_name
        self.city_tier = req.city_tier
        self.city_avg_price_sqm = req.city_avg_price_sqm
        self.city_avg_rent_sqm = req.city_avg_rent_sqm
        self.city_avg_salary = req.city_avg_salary
        self.district_price_sqm = req.district_price_sqm
        self.family_size = max(1, req.family_size)

        # 🏗️ V8.3 公摊：先算公摊率，再算建面 / 套内。
        # 这是“85 万在南宁是两居，在北京是远郊老破小”的数学表达，
        # 但房产证写的是建筑面积——公摊那部分也按同一个单价收钱。
        self.house_type = req.house_type if req.house_type in HOUSE_TYPES else "unspecified"
        self.public_share = (
            req.public_share_pct / 100.0
            if req.public_share_pct is not None and req.public_share_pct >= 0
            else DEFAULT_PUBLIC_SHARE.get(self.house_type, DEFAULT_PUBLIC_SHARE["unspecified"])
        )
        self.target_area_sqm = max(0.0, float(req.target_area_sqm or 0))

        # 只知道“我想住 90 平”，不知道总价：按片区单价反推建筑面积
        if self.house_total_yuan <= 0 and self.target_area_sqm > 0:
            built = self.target_area_sqm / max(0.55, 1.0 - self.public_share)
            self.house_total_yuan = built * self.district_price_sqm
            self.min_down_payment_yuan = self.house_total_yuan * self.min_down_ratio

        self.own_area_sqm = self.house_total_yuan / max(self.district_price_sqm, EPS_YUAN)  # 建面
        self.live_area_sqm = max(0.0, self.own_area_sqm * (1.0 - self.public_share))         # 套内
        self.area_per_person = self.live_area_sqm / self.family_size

        # 🏠 面积 × 总价 的匹配结论（先匹配，再计算）
        #   fit   能对上（±10%）
        #   over  这个预算能买到更大的 —— 这不是错误，是“还能更好”
        #   short 钱不够 —— 这一种才需要拦下来
        self.area_match = None
        if self.target_area_sqm > 0 and self.live_area_sqm > 0:
            ratio = self.live_area_sqm / self.target_area_sqm
            share = max(0.55, 1.0 - self.public_share)
            need_total = (self.target_area_sqm / share) * self.district_price_sqm / 10000
            if ratio < 0.90:
                self.area_match = {
                    "status": "short",
                    "live_area_sqm": round(self.live_area_sqm, 1),
                    "target_area_sqm": round(self.target_area_sqm, 1),
                    "need_total_wan": round(need_total, 1),
                }
            elif ratio > 1.10:
                self.area_match = {
                    "status": "over",
                    "live_area_sqm": round(self.live_area_sqm, 1),
                    "target_area_sqm": round(self.target_area_sqm, 1),
                    "need_total_wan": round(need_total, 1),
                }
            else:
                self.area_match = {
                    "status": "fit",
                    "live_area_sqm": round(self.live_area_sqm, 1),
                    "target_area_sqm": round(self.target_area_sqm, 1),
                    "need_total_wan": round(need_total, 1),
                }

        # 🏠 V8.2 交易成本：按新房/二手房分别算，别拿一个 2.5% 糊过去。
        #    用户显式传了 purchase_tax_rate，就以用户的为准（老接口仍然兼容）。
        self.house_type = req.house_type if req.house_type in HOUSE_TYPES else "unspecified"
        self.house_type_label = (
            HOUSE_TYPES[self.house_type]["label"] if self.house_type in HOUSE_TYPES else "未指定"
        )
        deed = DEED_TAX_SMALL if self.own_area_sqm <= 90 else DEED_TAX_LARGE
        # ⚠️ 没声明房屋类型（老接口 / 老脚本 / 老链接）保持原来的 2.5%，
        #    不偷偷改历史结论——这条是 V7.4 装修默认值换来的教训。
        if self.house_type in HOUSE_TYPES:
            conf = HOUSE_TYPES[self.house_type]
            self.purchase_tax_rate = (
                deed + conf["maintenance"] + conf["agent"] + conf["income_tax"]
            )
            self.tax_breakdown = {
                "deed": deed,
                "maintenance": conf["maintenance"],
                "agent": conf["agent"],
                "income_tax": conf["income_tax"],
            }
        else:
            self.purchase_tax_rate = req.purchase_tax_rate / 100.0
            self.tax_breakdown = {"deed": 0.0, "maintenance": 0.0, "agent": 0.0, "income_tax": 0.0}

        # 新房默认毛坯（要装修），二手房默认已装修（装修费由用户自己填）
        # 装修口径由前端显式给：新房切换过去时前端会把默认值改成「毛坯」，
        # 用户想选精装也能改回来——引擎不替用户猜。
        self.reno_enabled = self.house_decoration == "rough" and self.reno_level != "none"
        self.reno_unit_sqm = 0.0

        # 居住体感分：10㎡/人 = 30 分，45㎡/人 = 100 分（线性，封顶）
        self.own_comfort_spatial = min(
            100.0, max(0.0, 30.0 + (self.area_per_person - 10.0) * 2.0)
        )

        # 当地“体面两居”的月租基准（70㎡），用于衡量租房阶段的相对体感
        self.local_2bed_rent = max(self.city_avg_rent_sqm * 70.0, EPS_YUAN)

        # 通勤：租房期与买房期分别计算，时间成本按周期加权
        #
        # 🚦 V8.11 早晚高峰（**假设值**，不是算出来的）
        # 真实的分时段路况我们还没采（要 8 区 × 3 时段 × N 条 OD，见数据缺口文档）。
        # 在那之前只接受一个用户能看见、能关掉的倍数：
        #   peak_factor = 1.0 → 完全按平峰算（默认，老结论一个数字都不变）
        #   peak_factor = 1.45 → "如果早晚高峰堵 45%" 的推演
        # 有了真实数据之后，把这个倍数换成实测分钟数即可，模型结构不用动。
        self.peak_factor = max(1.0, min(float(getattr(req, "commute_peak_factor", 1.0) or 1.0), 2.0))
        self.rent_commute_min_raw = req.rent_commute_min
        self.own_commute_min_raw = req.own_commute_min
        self.rent_commute_min = req.rent_commute_min * self.peak_factor
        self.own_commute_min = req.own_commute_min * self.peak_factor
        self.rent_commute_score = self.commute_score(self.rent_commute_min)
        self.own_commute_score = self.commute_score(self.own_commute_min)
        self.rent_transport_month = (
            req.rent_transport_month
            if req.rent_transport_month > 0
            else 120.0 + 4.0 * self.rent_commute_min
        )
        self.own_transport_month = (
            req.own_transport_month
            if req.own_transport_month > 0
            else 120.0 + 4.0 * self.own_commute_min
        )

        # 相对收入位置：你在本地到底是“人上人”还是“被平均”
        self.rel_income = self.base_income / max(self.city_avg_salary * self.income_earners, EPS_YUAN)
        self.cost_index = CITY_COST_INDEX.get(self.city_tier, 1.0)
        self.resource_index = CITY_RESOURCE_INDEX.get(self.city_tier, 0.85)

        # 通勤时间货币化：按当地时薪折算（21.75 工作日 × 8 小时）
        self.hourly_wage = self.base_income / (21.75 * 8.0)

    @staticmethod
    def estimate_reno_unit(avg_salary: float, district_price_sqm: float,
                           city_tier: int, area_sqm: float, level: str = "standard") -> float:
        """装修单价估算（元/㎡，建筑面积口径，不含家具家电）。实现见 reno.py。"""
        try:
            import reno as _reno
        except ImportError:  # pragma: no cover
            return 0.0
        return _reno.estimate_unit(avg_salary, district_price_sqm, city_tier, area_sqm, level)

    def reno_total_yuan(self) -> float:
        """这套房子的装修总价：用户填了就用用户的，否则按当地水平估。"""
        if not self.reno_enabled:
            self.reno_unit_sqm = 0.0
            return 0.0
        area = self.house_total_yuan / max(self.district_price_sqm, EPS_YUAN)
        if self.reno_budget_yuan > 0:
            self.reno_unit_sqm = self.reno_budget_yuan / max(area, 1.0)
            return self.reno_budget_yuan
        self.reno_unit_sqm = self.estimate_reno_unit(
            self.city_avg_salary, self.district_price_sqm, self.city_tier, area, self.reno_level
        )
        return self.reno_unit_sqm * area

    @staticmethod
    def commute_score(minutes: float) -> float:
        """单程通勤分钟 → 0~100 分（15 分钟满分，60 分钟后加速惩罚）。"""
        m = max(0.0, float(minutes))
        penalty = max(0.0, m - COMMUTE_FREE_MIN) * COMMUTE_PENALTY_PER_MIN
        if m > COMMUTE_HEAVY_MIN:
            penalty += (m - COMMUTE_HEAVY_MIN) * COMMUTE_HEAVY_EXTRA
        return max(5.0, min(100.0, 100.0 - penalty))

    def risk_summary(self) -> Dict:
        return {
            "mode": self.risk_mode,
            "label": self.risk_conf["label"],
            "loan_cap_pct": int(round(self.loan_cap * 100)),
            "rent_cap_pct": int(round(self.rent_cap * 100)) if self.rent_cap is not None else None,
            "squeeze_life": self.squeeze_life,
            "expense_factor": self.expense_factor,
            "hidden_expense_month": self.hidden_expense_month,
            "note": self.risk_conf["note"],
        }

    def spatial_summary(self) -> Dict:
        """输出城市级空间折算结果（与具体租贷组合无关，供前端叙事使用）。"""
        infl_factor = (1 + self.consumption_inflation) ** SIM_TOTAL_YEARS
        pir = self.house_total_yuan / max(self.base_income * 12.0, EPS_YUAN)
        rent_yield = (
            self.base_rent * 12.0 / self.house_total_yuan * 100.0
            if self.house_total_yuan > 0
            else 0.0
        )
        commute_cost_month = (
            self.own_commute_min * 2 * 22 / 60.0 * self.hourly_wage
        )
        commute_cost_month_rent = (
            self.rent_commute_min * 2 * 22 / 60.0 * self.hourly_wage
        )
        return {
            "city_name": self.city_name,
            "city_tier": self.city_tier,
            "tier_label": CITY_TIER_LABELS.get(self.city_tier, "未知"),
            "resource_index": round(self.resource_index, 3),
            "cost_index": round(self.cost_index, 3),
            "district_price_sqm": round(self.district_price_sqm, 1),
            "city_avg_price_sqm": round(self.city_avg_price_sqm, 1),
            "city_avg_salary": round(self.city_avg_salary, 1),
            "rel_income": round(self.rel_income, 3),
            "family_size": self.family_size,
            "family_label": FAMILY_LABELS.get(self.family_size, "自定义"),
            "own_area_sqm": round(self.own_area_sqm, 1),
            "live_area_sqm": round(self.live_area_sqm, 1),
            "public_share_pct": round(self.public_share * 100, 1),
            "area_per_person": round(self.area_per_person, 1),
            "target_area_sqm": round(self.target_area_sqm, 1),
            "area_match": self.area_match,
            "own_comfort_spatial": round(self.own_comfort_spatial, 2),
            "local_2bed_rent": round(self.local_2bed_rent, 0),
            "commute": {
                "rent_min": self.rent_commute_min,
                "own_min": self.own_commute_min,
                "rent_score": round(self.rent_commute_score, 2),
                "own_score": round(self.own_commute_score, 2),
                "time_cost_month": round(commute_cost_month, 0),
                "time_cost_month_rent": round(commute_cost_month_rent, 0),
                "transport_month": {
                    "rent": round(self.rent_transport_month, 0),
                    "own": round(self.own_transport_month, 0),
                },
                # 🚦 假设值要可见：倍数、原始分钟、以及"这是假设不是实测"
                "peak_factor": round(self.peak_factor, 2),
                "peak_applied": self.peak_factor > 1.0 + 1e-9,
                "rent_min_raw": round(self.rent_commute_min_raw, 1),
                "own_min_raw": round(self.own_commute_min_raw, 1),
                "peak_note": (
                    f"已按早晚高峰 ×{self.peak_factor:g} 估算（假设值：真实分时段路况还没采，"
                    "不是实测数据）" if self.peak_factor > 1.0 + 1e-9
                    else "按平峰单程时间算（没有叠加拥堵假设）"
                ),
            },
            "pir": round(pir, 2),
            "rent_yield_pct": round(rent_yield, 3),
            "inflation_factor_30y": round(infl_factor, 3),
            "area_note": (
                f"按 {self.district_price_sqm:,.0f} 元/㎡ 折算，"
                f"{self.house_total_yuan / 10000:.0f} 万可购约 {self.own_area_sqm:.1f} ㎡，"
                f"人均 {self.area_per_person:.1f} ㎡"
            ),
        }

    def set_base_rent(self, new_rent: float):
        self.base_rent = new_rent

    # 📈 职业 S 曲线：起薪决定天花板，增长输入决定爬坡速度
    def career_mid_year(self) -> float:
        """增长越快，越早到达晋升平台（但天花板不变）。"""
        return max(4.0, min(16.0, 14.0 - self.income_growth_rate * 100.0 * 1.5 + self.career_conf["mid_bonus"]))

    def _career_progress(self, year_idx: int) -> float:
        """0~1 的 S 曲线进度：前段慢、中段快、后段趋平。"""
        if self.income_growth_rate <= 0 or self.career_ceiling <= self.base_income + 1:
            return 0.0
        mid = self.career_mid_year()
        s = CAREER_S_SCALE

        def f(t):
            return 1.0 / (1.0 + math.exp(-(t - mid) / s))

        f0, f30 = f(0), f(30)
        if f30 - f0 < EPS_FLOAT:
            return 1.0
        shape = max(0.0, min(1.0, (f(year_idx) - f0) / (f30 - f0)))
        # 增速决定 30 年后能吃到多少天花板：3% 吃满，1% 只吃三分之一
        end_fraction = min(1.0, self.income_growth_rate / 0.03)
        return shape * end_fraction

    def salary_curve(self, year_idx: int) -> float:
        """
        模型口径的“名义工资”：S 曲线，撞天花板后不再上涨。
        刻意不做通胀指数化——30 年后名义 1.6 万，按今日购买力可能只剩七八千。
        这不是悲观，是拒绝用“工资永远跑赢通胀”的假设去画大饼。
        """
        return self.base_income + (
            self.career_ceiling - self.base_income
        ) * self._career_progress(year_idx)

    def get_current_income(self, year_idx: int) -> float:
        """现金流使用的名义工资。"""
        return self.salary_curve(year_idx)

    def career_summary(self) -> Dict:
        years = (0, 5, 10, 15, 20, 25, 30)
        infl = (1 + self.consumption_inflation) ** SIM_TOTAL_YEARS
        nominal_30 = self.salary_curve(SIM_TOTAL_YEARS)
        return {
            "start_monthly": round(self.base_income, 0),
            "income_earners": self.income_earners,
            "per_earner_start": round(self.per_earner_income, 0),
            "career_type": self.career_type,
            "career_label": self.career_conf["label"],
            "career_note": self.career_conf["note"],
            "industry": self.industry,
            "industry_label": self.industry_conf["label"],
            "volatility_pct": round(self.volatility * 100, 1),
            "buffer_months_required": self.buffer_months_required,
            "cap_multiple": round(self.career_multiple, 2),
            "ceiling_monthly": round(self.career_ceiling, 0),
            "mid_year": round(self.career_mid_year(), 1),
            "growth_pct_input": round(self.income_growth_rate * 100, 2),
            "nominal_curve": {str(y): round(self.salary_curve(y), 0) for y in years},
            "real_curve": {
                str(y): round(self.salary_curve(y) / ((1 + self.consumption_inflation) ** y), 0)
                for y in years
            },
            "nominal_30y_monthly": round(nominal_30, 0),
            "real_30y_monthly": round(nominal_30 / infl, 0),
            "real_30y_ratio": round(nominal_30 / infl / self.base_income, 3),
            "inflation_factor_30y": round(infl, 3),
            "note": (
                f"起薪 {self.base_income:,.0f} 元 → 天花板约 {self.career_ceiling:,.0f} 元"
                f"（{self.career_multiple:.2f} 倍，名义口径）；30 年后按今日物价约 "
                f"{nominal_30 / infl:,.0f} 元"
                if self.income_growth_rate > 0
                else f"你设定了 0% 增长：名义工资停在 {self.base_income:,.0f} 元，"
                f"30 年后按今日物价只剩 {self.base_income / infl:,.0f} 元"
            ),
        }

    def market_summary(self) -> Dict:
        return {
            "house_price_growth_pct": round(self.house_growth * 100, 2),
            "rent_growth_pct": round(self.rent_inflation * 100, 2),
            "inflation_pct": round(self.consumption_inflation * 100, 2),
            "note": "房价增速为 0 表示不做涨跌预测；租金与物价按输入复利",
        }

    def get_current_expense(self, year_idx: int) -> float:
        # 生活开销 + 隐形支出（红包/旅行/医疗/意外），一起随通胀膨胀
        base = self.month_base_exp + self.hidden_expense_month
        return base * ((1 + self.consumption_inflation) ** year_idx)

    def get_current_fund(self, year_idx: int) -> float:
        """当年每月公积金入账（个人+单位），随薪资 S 曲线增长。

        V7.10.1：公积金只能用于购房/还贷，不是可支配现金。
        个人部分是从工资里扣的，企业部分是配的；不交时只省下个人部分。
        """
        return self.get_current_income(year_idx) * (self.req.housing_fund_pct / 100.0)

    def get_current_cash_income(self, year_idx: int) -> float:
        """到手现金。

        `monthly_income_net` 按“税后到手”理解；公积金是独立账户，
        不从这里再加一次，也不从中扣一次。opt-out 的现金增量暂不建模。
        """
        return self.get_current_income(year_idx)

    def _fail(self, code: str, **detail):
        """记录这一组组合为什么不可行，供锚点接口给出具体原因。"""
        self.last_failure = {"code": code, **detail}
        return None

    def build_combo_loan_schedule(self, loan_year: int, total_loan_principal_yuan: float) -> List[float]:
        if total_loan_principal_yuan <= EPS_YUAN:
            return [0.0] * (loan_year * 12)

        prov_loan_yuan = min(total_loan_principal_yuan, self.prov_cap_yuan)
        comm_loan_yuan = total_loan_principal_yuan - prov_loan_yuan
        n = loan_year * 12

        def calc_schedule(principal, year_rate):
            if principal <= EPS_YUAN: return [0.0] * n
            month_rate = year_rate / 12.0
            if self.repay_kind == "equal_principal_interest":
                m = principal * month_rate * (1 + month_rate) ** n / ((1 + month_rate) ** n - 1)
                return [m] * n
            else:
                principal_m = principal / n
                remain = principal
                sch = []
                for _ in range(n):
                    sch.append(principal_m + remain * month_rate)
                    remain -= principal_m
                return sch

        prov_schedule = calc_schedule(prov_loan_yuan, self.prov_loan_rate)
        comm_schedule = calc_schedule(comm_loan_yuan, self.loan_year_rate)
        return [prov_schedule[i] + comm_schedule[i] for i in range(n)]

    def single_scenario_sim(self, rent_year: int, loan_year: int, down_strategy: str,
                            with_timeline: bool = False) -> Optional[Dict]:
        self.last_failure = None
        if loan_year > (SIM_TOTAL_YEARS - rent_year):
            return self._fail("period_overrun", rent_year=rent_year, loan_year=loan_year,
                              total_years=SIM_TOTAL_YEARS)

        rent_month = rent_year * 12
        loan_month = loan_year * 12
        remain_cash = self.init_saving

        car_down = 0.0
        car_monthly_mortgage = 0.0
        if self.buy_car:
            if self.car_loan_months == 0:
                car_down = self.car_total_yuan
            else:
                car_down = self.car_total_yuan * 0.3
            if self.car_loan_months > 0:
                car_loan_principal = self.car_total_yuan * 0.7
                car_monthly_mortgage = (car_loan_principal * self.car_loan_rate * (1 + self.car_loan_rate) ** self.car_loan_months / ((1 + self.car_loan_rate) ** self.car_loan_months - 1))

        car_buy_month_idx = self.car_buy_year * 12 

        def get_car_cost(current_idx):
            cost = 0.0
            if not self.buy_car: return cost
            if current_idx >= car_buy_month_idx:
                cost += self.car_monthly_expense
                if current_idx < car_buy_month_idx + self.car_loan_months:
                    cost += car_monthly_mortgage
            return cost

        max_deficit = 0.0
        total_months_surplus_rate = 0.0
        max_outflow_ratio = 0.0
        min_cash = self.init_saving
        min_buffer_months = float('inf')
        # 📊 V7.5 逐年明细（只在锚点方案要展示时收集，不拖慢 1800 组遍历）
        timeline_raw = [] if with_timeline else None
        month_raw = [] if with_timeline else None   # 完整 360 个月，前端按年下钻

        # 阶段1：租房攒首付
        for t in range(rent_month):
            if self.buy_car and t == car_buy_month_idx:
                if remain_cash < car_down:
                    return self._fail("car_down_short", phase="rent", month=t + 1)
                remain_cash -= car_down

            year_idx = t // 12
            current_cash = self.get_current_cash_income(year_idx)
            current_fund = self.get_current_fund(year_idx)
            current_rent = self.base_rent * ((1 + self.rent_inflation) ** year_idx)

            car_cost = get_car_cost(t)
            # 🏙️ 通勤交通费：租房期也要算进去，别把“住得远”当成免费的
            real_monthly_outflow = (
                self.get_current_expense(year_idx)
                + current_rent
                + car_cost
                + self.rent_transport_month
            )
            ratio = real_monthly_outflow / current_cash
            if ratio > max_outflow_ratio: max_outflow_ratio = ratio
            # 稳健模式不设租房硬顶（压力交给抗风险得分）；
            # 悬崖模式用 90% 生存线兜底，擦边通过。
            if self.rent_cap is not None and ratio > self.rent_cap:
                return self._fail("rent_cap", phase="rent", year=year_idx + 1,
                                  ratio=round(ratio, 4), cap=self.rent_cap)

            # 公积金专款专用，只能购房/还贷，不进可支配现金。
            monthly_net = current_cash - real_monthly_outflow
            total_months_surplus_rate += monthly_net / current_cash
            remain_cash = remain_cash * (1 + self.month_invest_rate) + monthly_net
            if remain_cash < -EPS_YUAN:
                return self._fail("cash_negative", phase="rent", year=year_idx + 1,
                                  month=t + 1)
            remain_cash = max(0.0, remain_cash)
            if remain_cash < min_cash: min_cash = remain_cash
            if real_monthly_outflow > 1:
                min_buffer_months = min(min_buffer_months, remain_cash / real_monthly_outflow)
            if timeline_raw is not None:
                timeline_raw.append((year_idx, current_cash, real_monthly_outflow,
                                     monthly_net, remain_cash, "rent",
                                     0.0, current_fund, 0.0, 0.0))
            if month_raw is not None:
                month_raw.append((t + 1, "rent", current_cash, real_monthly_outflow,
                                  monthly_net, remain_cash,
                                  0.0, current_fund, 0.0, 0.0))

        # 🏠 购房时点的房价：可选年增值（默认 0 = 不预测涨跌）
        purchase_price_yuan = self.house_total_yuan * ((1 + self.house_growth) ** rent_year)
        min_down_yuan = purchase_price_yuan * self.min_down_ratio
        purchase_tax_yuan = purchase_price_yuan * self.purchase_tax_rate
        total_upfront_needed = min_down_yuan + purchase_tax_yuan
        if remain_cash < total_upfront_needed - EPS_YUAN:
            return self._fail("down_short", phase="purchase", year=rent_year + 1,
                              need_wan=round(total_upfront_needed / 10000, 2),
                              cash_wan=round(remain_cash / 10000, 2),
                              short_wan=round((total_upfront_needed - remain_cash) / 10000, 2))

        actual_down_payment_yuan = 0.0
        if down_strategy == "min":
            actual_down_payment_yuan = min_down_yuan
        elif down_strategy == "max":
            actual_down_payment_yuan = min(remain_cash - purchase_tax_yuan, purchase_price_yuan)
        elif down_strategy == "balanced":
            extra = (remain_cash - total_upfront_needed) * 0.5
            actual_down_payment_yuan = min(min_down_yuan + extra, purchase_price_yuan)

        actual_loan_principal = purchase_price_yuan - actual_down_payment_yuan
        remain_cash -= actual_down_payment_yuan + purchase_tax_yuan
        remain_cash = max(0.0, remain_cash)

        # 🧱 V7.4 装修：毛坯房这笔钱在首付之后马上要花。
        #    不够也不枪毙方案——现实里很多人借钱装修、或者自己动手。
        #    记缺口，扣抗风险分，期末把借款扣回去。
        reno_total_yuan = self.reno_total_yuan()
        reno_gap_yuan = 0.0
        if reno_total_yuan > 0:
            if remain_cash >= reno_total_yuan:
                remain_cash -= reno_total_yuan
            else:
                reno_gap_yuan = reno_total_yuan - remain_cash
                remain_cash = 0.0

        # 阶段2：还贷期
        loan_schedule = self.build_combo_loan_schedule(loan_year, actual_loan_principal)
        for m in range(loan_month):
            current_idx = rent_month + m
            if self.buy_car and current_idx == car_buy_month_idx:
                if remain_cash < car_down:
                    return self._fail("car_down_short", phase="loan", month=current_idx + 1)
                remain_cash -= car_down

            year_idx = rent_year + (m // 12)
            current_cash = self.get_current_cash_income(year_idx)
            current_fund = self.get_current_fund(year_idx)

            # 公积金先抵扣月供；抵不完的部分才是自付。
            # 公积金是专款专用的账户余额，不能当现金花；结余也不进现金。
            fund_deduct = min(current_fund, loan_schedule[m])
            actual_out_of_pocket = loan_schedule[m] - fund_deduct
            fund_surplus = 0.0
            car_cost = get_car_cost(current_idx)
            
            real_monthly_outflow = self.get_current_expense(year_idx) + self.month_property + actual_out_of_pocket + car_cost + self.own_transport_month
            ratio = real_monthly_outflow / current_cash
            if ratio > max_outflow_ratio: max_outflow_ratio = ratio
            if real_monthly_outflow > (current_cash * self.loan_cap):
                return self._fail("loan_cap", phase="loan", year=year_idx + 1,
                                  ratio=round(ratio, 4), cap=self.loan_cap)

            monthly_net = current_cash - real_monthly_outflow
            total_months_surplus_rate += monthly_net / current_cash
            remain_cash = remain_cash * (1 + self.month_invest_rate) + monthly_net
            if remain_cash < -EPS_YUAN:
                return self._fail("cash_negative", phase="loan", year=year_idx + 1,
                                  month=current_idx + 1)
            remain_cash = max(0.0, remain_cash)
            if remain_cash < min_cash: min_cash = remain_cash
            if real_monthly_outflow > 1:
                min_buffer_months = min(min_buffer_months, remain_cash / real_monthly_outflow)
            if timeline_raw is not None:
                timeline_raw.append((year_idx, current_cash, real_monthly_outflow,
                                     monthly_net, remain_cash, "loan",
                                     loan_schedule[m], current_fund,
                                     actual_out_of_pocket, fund_surplus))
            if month_raw is not None:
                month_raw.append((current_idx + 1, "loan", current_cash, real_monthly_outflow,
                                  monthly_net, remain_cash,
                                  loan_schedule[m], current_fund,
                                  actual_out_of_pocket, fund_surplus))

        # 阶段3：自由期
        rest_month = SIM_TOTAL_YEARS * 12 - rent_month - loan_month
        for m in range(rest_month):
            current_idx = rent_month + loan_month + m
            if self.buy_car and current_idx == car_buy_month_idx:
                if remain_cash < car_down:
                    return self._fail("car_down_short", phase="free", month=current_idx + 1)
                remain_cash -= car_down

            year_idx = rent_year + loan_year + (m // 12)
            current_cash = self.get_current_cash_income(year_idx)
            current_fund = self.get_current_fund(year_idx)
            car_cost = get_car_cost(current_idx)
            
            real_monthly_outflow = self.get_current_expense(year_idx) + self.month_property + car_cost + self.own_transport_month
            ratio = real_monthly_outflow / current_cash
            if ratio > max_outflow_ratio: max_outflow_ratio = ratio

            # 贷款还完了，公积金仍然只能用于购房/还贷，不是可支配现金。
            monthly_net = current_cash - real_monthly_outflow
            total_months_surplus_rate += monthly_net / current_cash
            remain_cash = remain_cash * (1 + self.month_invest_rate) + monthly_net
            remain_cash = max(0.0, remain_cash)
            if remain_cash < min_cash: min_cash = remain_cash
            if real_monthly_outflow > 1:
                min_buffer_months = min(min_buffer_months, remain_cash / real_monthly_outflow)
            if timeline_raw is not None:
                timeline_raw.append((year_idx, current_cash, real_monthly_outflow,
                                     monthly_net, remain_cash, "free",
                                     0.0, current_fund, 0.0, 0.0))
            if month_raw is not None:
                month_raw.append((current_idx + 1, "free", current_cash, real_monthly_outflow,
                                  monthly_net, remain_cash,
                                  0.0, current_fund, 0.0, 0.0))

        safety_margin = 0.70 - max_outflow_ratio
        adapt_score = min(100.0, max(0.0, (safety_margin / 0.40) * 100))

        # 💨 现金缓冲：最低现金能覆盖几个月支出？覆盖不足按比例扣分
        if min_buffer_months == float("inf"):
            min_buffer_months = self.buffer_months_required
        buffer_score = min(1.0, min_buffer_months / max(self.buffer_months_required, 0.1))
        adapt_score = adapt_score * (0.55 + 0.45 * buffer_score)

        # 🧱 装修缺口：借钱装出来的房子，抗风险能力是要打折的（最高扣 35%）
        if reno_gap_yuan > 0:
            gap_ratio = min(1.0, reno_gap_yuan / max(reno_total_yuan, 1.0))
            adapt_score *= (1.0 - 0.35 * gap_ratio)
            # 借的钱终归要还：期末资产里扣回去（不制造"借来的钱也是资产"的幻觉）
            remain_cash = max(0.0, remain_cash - reno_gap_yuan)

            # ⚠️ 这一步必须同步写回逐年 / 逐月的最后一行。
            # 否则会出现：摘要说"你家底少 5.3 万"，而逐年明细里"你的现金"反而更多——
            # 差的正是这笔装修借款（用户的真实反馈：2026-11-05）。
            # 摘要与明细对不上，比算错更伤信任：用户会以为模型在骗他。
            if timeline_raw:
                row = timeline_raw[-1]
                timeline_raw[-1] = row[:4] + (remain_cash,) + row[5:]
            if month_raw:
                row = month_raw[-1]
                month_raw[-1] = row[:5] + (remain_cash,) + row[6:]

        # 💰 V8.2 净值口径：期末资产 = 现金 + 房子价值 − 剩余房贷
        #    · 房子价值按“买入价 × 年增值^(持有时长)”估，默认涨幅 0 就是买入价
        #    · 30 年内贷款必须还清（period_overrun 已拦截），所以剩余房贷恒为 0；
        #      仍显式列出来，避免以后放宽周期时又被漏掉。
        house_value_end_yuan = purchase_price_yuan * (
            (1 + self.house_growth) ** max(0, SIM_TOTAL_YEARS - rent_year)
        )
        remaining_loan_yuan = 0.0
        equity_end_yuan = house_value_end_yuan - remaining_loan_yuan
        net_worth_end_yuan = remain_cash + equity_end_yuan
        deflator = (1 + self.consumption_inflation) ** SIM_TOTAL_YEARS

        implied_rent_house = (self.base_rent * 12 / RENT_SALE_RATIO) / 10000
        target_house = self.req.house_total_wan
        rent_comfort = 82.0 if implied_rent_house >= target_house else 60.0 + 22.0 * (implied_rent_house / target_house)
        buy_comfort = 88.0
        occupied_years = SIM_TOTAL_YEARS - rent_year
        comfort_base = (rent_year * rent_comfort + occupied_years * buy_comfort) / SIM_TOTAL_YEARS

        # 🏙️ 空间居住体感：租房期看“这份租金在本地能租到什么”，买房期看“人均真实面积”
        rent_ratio_local = self.base_rent / self.local_2bed_rent
        rent_comfort_spatial = min(98.0, max(40.0, 45.0 + 45.0 * min(rent_ratio_local, 1.8)))
        own_month = SIM_TOTAL_YEARS * 12 - rent_month
        comfort_spatial_life = (
            rent_month * rent_comfort_spatial + own_month * self.own_comfort_spatial
        ) / (SIM_TOTAL_YEARS * 12)
        comfort_score = min(
            100.0,
            max(
                0.0,
                comfort_base * (1 - COMFORT_SPATIAL_WEIGHT)
                + comfort_spatial_life * COMFORT_SPATIAL_WEIGHT,
            ),
        )

        avg_surplus_rate = total_months_surplus_rate / (SIM_TOTAL_YEARS * 12)
        happiness_base = 100.0 if avg_surplus_rate >= 0.50 else max(0.0, (avg_surplus_rate / 0.50) * 100)
        # 相对收入位置：同样的结余，在平均薪资 1.4 万的城市和 7 千的城市，体感完全不同
        rel_mult = min(1.15, max(0.85, 0.85 + 0.15 * self.rel_income))
        happiness = min(100.0, happiness_base * rel_mult)

        # ⏱️ 时间效率（V8.11 修正口径）
        # 这个词的意思是"离买完房还有多久"：租得越久、贷得越久，分越低。
        # 它 **不含通勤**——通勤是"哪套房"的属性，不是"租几年/贷几年"这个组合的属性：
        #   · 把通勤塞进组合分，等于给所有组合加同一个常数；
        #   · 更糟的是它按 rent_month/own_month 加权，会让"租久一点"和"贷久一点"
        #     因为通勤权重不同而互相比出假差异。
        # 通勤单独在 spatial.commute 里报（分钟 / 分数 / 时间成本），
        # 房源匹配时再看（房源级通勤数据到位后接进 listings_match）。
        time_eff_raw = max(0.0, 100.0 - (rent_year / SIM_TOTAL_YEARS * 30 + loan_year / SIM_TOTAL_YEARS * 70))
        time_eff = 60.0 + time_eff_raw * 0.4
        # 仍保留这个数字用于展示"这条时间线里，通勤折现掉多少"，但不进综合分
        commute_life = (
            rent_month * self.rent_commute_score + own_month * self.own_commute_score
        ) / (SIM_TOTAL_YEARS * 12)

        months = None
        if month_raw is not None:
            months = [{
                "month": m,
                "phase": phase,
                "income": round(income, 0),
                "outflow": round(outflow, 0),
                "surplus": round(net, 0),
                "end_cash": round(cash, 0),
                # V7.10：把房贷、公积金、自付拆开，前端才能解释“为什么两边支出一样”
                "mortgage": round(mortgage, 0),
                "fund_inflow": round(fund, 0),
                "self_pay": round(self_pay, 0),
                "fund_surplus": round(fund_surplus, 0),
            } for m, phase, income, outflow, net, cash,
                mortgage, fund, self_pay, fund_surplus in month_raw]

        timeline = None
        if timeline_raw is not None:
            years = {}
            for (year_idx, income, outflow, net, cash, phase,
                 mortgage, fund, self_pay, fund_surplus) in timeline_raw:
                y = years.setdefault(year_idx, {
                    "year": year_idx + 1, "phase": phase,
                    "income": 0.0, "outflow": 0.0, "net": 0.0, "end_cash": cash,
                    "mortgage": 0.0, "fund": 0.0, "self_pay": 0.0, "fund_surplus": 0.0,
                })
                y["income"] += income
                y["outflow"] += outflow
                y["net"] += net
                y["end_cash"] = cash
                y["phase"] = phase
                y["mortgage"] += mortgage
                y["fund"] += fund
                y["self_pay"] += self_pay
                y["fund_surplus"] += fund_surplus
            timeline = [{
                "year": v["year"],
                "phase": v["phase"],
                "income_wan": round(v["income"] / 10000, 2),
                "outflow_wan": round(v["outflow"] / 10000, 2),
                "surplus_wan": round(v["net"] / 10000, 2),
                "end_cash_wan": round(v["end_cash"] / 10000, 2),
                "mortgage_wan": round(v["mortgage"] / 10000, 2),
                "fund_inflow_wan": round(v["fund"] / 10000, 2),
                "self_pay_wan": round(v["self_pay"] / 10000, 2),
                "fund_surplus_wan": round(v["fund_surplus"] / 10000, 2),
            } for v in sorted(years.values(), key=lambda x: x["year"])]

        return {
            "rent_year": rent_year, "loan_year": loan_year, "down_strategy": down_strategy,
            "occupied_years": round(occupied_years, 2),
            "down_payment_wan": round(actual_down_payment_yuan / 10000, 2),
            "loan_principal_wan": round(actual_loan_principal / 10000, 2),
            "liquid_asset_end_wan": round(remain_cash / 10000, 2),
            # 💰 V8.2：把房子算进来，才是“这个人 30 年后到底有多少”
            "house_value_end_wan": round(house_value_end_yuan / 10000, 2),
            "loan_remaining_wan": round(remaining_loan_yuan / 10000, 2),
            "equity_end_wan": round(equity_end_yuan / 10000, 2),
            "net_worth_end_wan": round(net_worth_end_yuan / 10000, 2),
            "real_net_worth_end_wan": round(net_worth_end_yuan / deflator / 10000, 2),
            # 🏠 V8.2：交易成本口径，前端要能显示“这笔钱花在哪”
            "house_type": self.house_type,
            "purchase_tax_wan": round(purchase_tax_yuan / 10000, 2),
            "purchase_tax_rate_pct": round(self.purchase_tax_rate * 100, 2),
            # 💸 名义资产 × 通胀折现 = 真实购买力，戳破“30年后千万富翁”的幻觉
            "real_asset_wan": round(
                remain_cash / ((1 + self.consumption_inflation) ** SIM_TOTAL_YEARS) / 10000, 2
            ),
            "min_cash_wan": round(min_cash / 10000, 2),
            "buffer_months": round(min_buffer_months, 2),
            "buffer_required": self.buffer_months_required,
            "purchase_price_wan": round(purchase_price_yuan / 10000, 2),
            # 💸 总利息：用户凭直觉做判断时，脑子里算的就是这个数
            "total_interest_wan": round((sum(loan_schedule) - actual_loan_principal) / 10000, 2),
            "reno_budget_wan": round(reno_total_yuan / 10000, 2),
            "reno_gap_wan": round(reno_gap_yuan / 10000, 2),
            "reno_unit_sqm": round(self.reno_unit_sqm, 0),
            "timeline": timeline,
            "months": months,
            "max_deficit_wan": round(max_deficit / 10000, 2),
            "comfort_spatial": round(comfort_spatial_life, 2),
            "rent_comfort_spatial": round(rent_comfort_spatial, 2),
            "commute_lifecycle": round(commute_life, 2),
            # 通勤效率：0~100，租房期/买房后按月份加权；和"时间效率（多久买完）"分开
            "commute_efficiency": round(commute_life, 2),
            "risk_score": round(100.0 - adapt_score, 2),
            "adapt_score": round(adapt_score, 2),
            "comfort_score": round(comfort_score, 2),
            "surplus_happiness": round(happiness, 2),
            "time_efficiency": round(time_eff, 2),
        }

# =====================================================================
# 📊 熵权与综合得分计算
# =====================================================================
def entropy_weight_multi(scheme_list: List[Dict]) -> Dict[str, float]:
    n = len(scheme_list)
    if n <= 1:
        w = 1.0 / len(ENTROPY_INDICATORS)
        return {f"weight_{k}": round(w, 4) for k, _ in ENTROPY_INDICATORS} | {
            f"entropy_{k}": 0.0 for k, _ in ENTROPY_INDICATORS
        }

    ew = {}
    d_list = []
    for short, field in ENTROPY_INDICATORS:
        vec = [s[field] for s in scheme_list]
        min_v, max_v = min(vec), max(vec)
        if max_v - min_v < EPS_FLOAT:
            norm = [1.0 / n for _ in vec]
        else:
            norm = [
                max(EPS_LOG, min(1 - EPS_LOG, (v - min_v) / (max_v - min_v)))
                for v in vec
            ]
        p = [x / sum(norm) if sum(norm) > 0 else 0 for x in norm]
        e = -sum(x * math.log(x) for x in p if x > EPS_LOG) / math.log(n)
        ew[f"entropy_{short}"] = round(e, 4)
        d_list.append(1 - e)

    sum_d = sum(d_list)
    for idx, (short, _) in enumerate(ENTROPY_INDICATORS):
        w = d_list[idx] / sum_d if sum_d > EPS_FLOAT else 1.0 / len(ENTROPY_INDICATORS)
        ew[f"weight_{short}"] = round(w, 4)

    w_sum = sum(ew[f"weight_{k}"] for k, _ in ENTROPY_INDICATORS)
    ew["weight_warning"] = (
        f"权重之和异常({w_sum:.3f})" if not (0.98 <= w_sum <= 1.02) else None
    )
    return ew


def attach_comprehensive(scheme_list: List[Dict], ew: Dict) -> List[Dict]:
    if not scheme_list:
        return []

    if len(scheme_list) == 1:
        item = scheme_list[0]
        item["comprehensive_score"] = 100.0
        item["suitability_score"] = round(
            item["comfort_score"] * SUITABILITY_WEIGHTS["comfort"]
            + item["adapt_score"] * SUITABILITY_WEIGHTS["adapt"]
            + item["surplus_happiness"] * SUITABILITY_WEIGHTS["happiness"]
            + item["time_efficiency"] * SUITABILITY_WEIGHTS["time"],
            2,
        )
        return scheme_list

    mins = {k: min(s[f] for s in scheme_list) for k, f in ENTROPY_INDICATORS}
    maxs = {k: max(s[f] for s in scheme_list) for k, f in ENTROPY_INDICATORS}

    for item in scheme_list:
        comp = 0.0
        for k, f in ENTROPY_INDICATORS:
            if maxs[k] - mins[k] < EPS_FLOAT:
                norm_val = 0.0
            else:
                norm_val = (item[f] - mins[k]) / (maxs[k] - mins[k])
            comp += norm_val * ew[f"weight_{k}"]

        item["comprehensive_score"] = round(comp * 100, 2)
        item["suitability_score"] = round(
            item["comfort_score"] * SUITABILITY_WEIGHTS["comfort"]
            + item["adapt_score"] * SUITABILITY_WEIGHTS["adapt"]
            + item["surplus_happiness"] * SUITABILITY_WEIGHTS["happiness"]
            + item["time_efficiency"] * SUITABILITY_WEIGHTS["time"],
            2,
        )
    return sorted(scheme_list, key=lambda x: x["comprehensive_score"], reverse=True)


def build_diversified_by_rent(out_list: List[Dict]) -> Dict[str, List[Dict]]:
    groups: Dict[str, List[Dict]] = {}
    for item in out_list:
        k = str(item["rent_year"])
        groups.setdefault(k, [])
        if len(groups[k]) < PER_GROUP_N:
            groups[k].append(item)
    return groups


# ⚡ 速度型：四维都及格的前提下，谁最早"完成任务"（租房 + 还贷 年限最短）
SPEED_PASS = 60.0
SPEED_RELAX = 50.0


def build_style_boards(out_list: List[Dict]) -> Dict[str, List[Dict]]:
    """风格看板。

    · 稳健型：抗风险分最高（首付不激进，留缓冲）
    · 速度型：四项（抗风险/舒适/幸福/时间）都过及格线，然后按"租+贷 总年限"最短排——
      它的含义是"别为了快把别的维度搞崩"，而不是"越快越好"
    · 进取型：最低首付、把现金留在理财，看期末资产
    """
    dims = ("adapt_score", "comfort_score", "surplus_happiness", "time_efficiency")

    def all_pass(x, line):
        return all(x[d] >= line for d in dims)

    qualified = [x for x in out_list if all_pass(x, SPEED_PASS)]
    if not qualified:
        qualified = [x for x in out_list if sum(x[d] >= SPEED_RELAX for d in dims) >= 3]
    if not qualified:
        qualified = out_list

    return {
        "稳健型": sorted(
            [x for x in out_list if x["down_strategy"] in ("max", "balanced")],
            key=lambda x: x["adapt_score"],
            reverse=True,
        )[:STYLE_TOP_N],
        "速度型": sorted(
            qualified,
            key=lambda x: (x["rent_year"] + x["loan_year"], -x["comprehensive_score"]),
        )[:STYLE_TOP_N],
        "进取型": sorted(
            [x for x in out_list if x["down_strategy"] == "min"],
            key=lambda x: x["liquid_asset_end_wan"],
            reverse=True,
        )[:STYLE_TOP_N],
    }


def _log_run(req, summary: Dict) -> None:
    """推演留痕：失败不影响主流程。"""
    if not (data_layer and data_layer.enabled()):
        return
    try:
        data_layer.save_run(getattr(req, "city_code", None), req.model_dump(), summary)
    except Exception as e:  # noqa: BLE001
        logging.warning("推演留痕失败：%s", e)


# =====================================================================
# 🚀 FastAPI 接口
# =====================================================================
app = FastAPI(title="房产金融WebGIS租购决策仿真系统 V7.0 · PostgreSQL/PostGIS")
app.add_middleware(GZipMiddleware, minimum_size=1000)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(RequestValidationError)
async def validation_err_handler(request: Request, exc: RequestValidationError):
    err_msg = "; ".join([f"{err['loc'][-1]}: {err['msg']}" for err in exc.errors()])
    return JSONResponse(
        status_code=422, content={"code": 422, "detail": f"参数校验失败: {err_msg}"}
    )


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logging.exception("全局异常")
    # 🌟 强制带上跨域头，防止报错被浏览器当成跨域拦截
    return JSONResponse(
        status_code=500, 
        content={"code": 500, "detail": f"服务计算异常: {str(exc)}"},
        headers={"Access-Control-Allow-Origin": "*"}
    )


def _validate_area_input(req: "SimulationRequest") -> None:
    """总价与居住面积至少要有一个；两个都填但差太远时，直接说清楚。"""
    if req.house_total_wan <= 0 and (req.target_area_sqm or 0) <= 0:
        raise HTTPException(
            400,
            "房屋总价和期望居住面积至少要填一个：知道总价就填总价，只知道想住多大就填面积。",
        )


def _area_mismatch_message(engine: "HousingFinanceEngine", req: "SimulationRequest") -> Optional[str]:
    """先匹配，再计算——而且只拦“钱不够”这一种。

    · 90 万买到 115㎡：这不是错配，是买得更好，放行，结果里提示“还能更便宜”。
    · 90 万只买到 49㎡：这是真买不起，拦下来，把缺口和达标价说清楚。
    · 若干年后接了真实房源：这一层换成“去房源库查”，文案不用重写。
    """
    info = engine.area_match
    if not info or info.get("status") != "short":
        return None
    gap = info["target_area_sqm"] - info["live_area_sqm"]
    return (
        f"这套房子没对上：{engine.city_name}这个片区，{req.house_total_wan:.0f} 万大约只能买到"
        f"套内 {info['live_area_sqm']:.0f} ㎡（建面 {engine.own_area_sqm:.0f} ㎡），"
        f"比你要的 {info['target_area_sqm']:.0f} ㎡ 少了 {gap:.0f} ㎡。\n\n"
        f"想在这个片区住到 {info['target_area_sqm']:.0f} ㎡ 套内，按目前的单价大约要 "
        f"{info['need_total_wan']:.0f} 万。\n"
        "你可以把总价提到这个数，或者把面积放宽一点——只填其中一个，我们就能直接算。"
    )


@app.post("/api/simulate")
def simulate_relative(req: SimulationRequest):
    if req.monthly_income_net <= req.monthly_expense:
        raise HTTPException(400, "税后月收入必须大于每月基础生活开销")

    start_time = time.time()
    _validate_area_input(req)
    engine = HousingFinanceEngine(req)
    _mismatch = _area_mismatch_message(engine, req)
    if _mismatch:
        raise HTTPException(400, _mismatch)
    spatial_payload = engine.spatial_summary()
    result_list = []
    sk_down, sk_loan, total = 0, 0, 0

    LOAN_SCHEDULE_CACHE.clear()

    for ry in RENT_CANDIDATES:
        for ly in LOAN_CANDIDATES:
            if ly > SIM_TOTAL_YEARS - ry:
                sk_loan += 1
                continue

            # 对每个租贷年限组合，遍历 3 种首付策略
            for ds in DOWN_STRATEGIES:
                total += 1
                res = engine.single_scenario_sim(ry, ly, ds)
                if res is None:
                    sk_down += 1
                else:
                    result_list.append(res)

    if not result_list:
        raise HTTPException(
            400,
            f"无可行方案：共尝试 {total} 组；{sk_down} 组因首付不足或支出占比超 70% 触发风控红线被剔除，{sk_loan} 组贷款年限超限。建议提高首付或增加收入。",
        )

    ew = entropy_weight_multi(result_list)
    out_list = attach_comprehensive(result_list, ew)

    warning = None
    if len(out_list) < 10:
        warning = (
            "当前参数下可行方案极少（部分被70%支出红线强杀），说明该方案风险极高！"
        )

    top_asset = sorted(out_list, key=lambda x: x.get("net_worth_end_wan", x["liquid_asset_end_wan"]), reverse=True)[
        :TOP_N
    ]
    top_adapt = sorted(out_list, key=lambda x: x["adapt_score"], reverse=True)[:TOP_N]
    top_comfort = sorted(out_list, key=lambda x: x["comfort_score"], reverse=True)[
        :TOP_N
    ]

    cost = time.time() - start_time
    logging.info(f"相对仿真完成，可行方案：{len(result_list)}组，耗时：{cost:.2f}s")

    if out_list:
        _log_run(req, {
            "mode": "relative",
            "feasible": len(out_list),
            "top": {k: out_list[0].get(k) for k in (
                "rent_year", "loan_year", "down_strategy",
                "liquid_asset_end_wan", "real_asset_wan", "comprehensive_score")},
        })

    return {
        "code": 200,
        "mode": "relative",
        "warning": warning,
        "assumptions": MODEL_ASSUMPTIONS,
        "spatial": spatial_payload,
        "risk": engine.risk_summary(),
        "career": engine.career_summary(),
        "market": engine.market_summary(),
        "entropy_result": ew,
        "all_scheme": out_list,
        "top_comprehensive": out_list[:TOP_N],
        "top_asset": top_asset,
        "top_adapt": top_adapt,
        "top_comfort": top_comfort,
        "diversified_by_rent": build_diversified_by_rent(out_list),
        "style_boards": build_style_boards(out_list),
        "skipped": {
            "by_downpay": sk_down,
            "by_loan_overrun": sk_loan,
            "total_attempted": total,
        },
    }


@app.post("/api/simulate/absolute")
def simulate_absolute(req: AbsoluteSimulationRequest):
    if req.monthly_income_net <= req.monthly_expense:
        raise HTTPException(400, "税后月收入必须大于每月基础生活开销")

    start_time = time.time()
    base_payload = req.model_dump()
    all_candidates = []
    feasible_by_level = {}
    seen_zero_rent_combos = set()

    LOAN_SCHEDULE_CACHE.clear()
    _validate_area_input(req)
    engine = HousingFinanceEngine(SimulationRequest(**base_payload))
    _mismatch = _area_mismatch_message(engine, req)
    if _mismatch:
        raise HTTPException(400, _mismatch)
    spatial_payload = engine.spatial_summary()

    for level in RENT_LEVELS_FOR_ABSOLUTE:
        engine.set_base_rent(level)
        cnt = 0
        for ry in RENT_CANDIDATES:
            for ly in LOAN_CANDIDATES:
                if ly > SIM_TOTAL_YEARS - ry:
                    continue

                for ds in DOWN_STRATEGIES:
                    if ry == 0:
                        combo_key = (ry, ly, ds)
                        if combo_key in seen_zero_rent_combos:
                            continue
                        seen_zero_rent_combos.add(combo_key)

                    res = engine.single_scenario_sim(ry, ly, ds)
                    if res is not None:
                        res["rent_level"] = 0 if ry == 0 else level
                        all_candidates.append(res)
                        cnt += 1
        feasible_by_level[str(level)] = cnt

    if not all_candidates:
        raise HTTPException(
            400,
            "所有候选租金档位下均无可行方案。可能是您的收入无法覆盖 70% 支出的硬性红线。",
        )

    ew = entropy_weight_multi(all_candidates)
    out_list = attach_comprehensive(all_candidates, ew)

    warning = None
    if len(out_list) < 10:
        warning = "极端严苛的 70% 财务红线过滤了绝大多数平庸方案，当前留下的均为极限承压方案。"

    rent_board = {}
    for item in out_list:
        k = str(item["rent_level"])
        rent_board.setdefault(k, [])
        if len(rent_board[k]) < PER_GROUP_N:
            rent_board[k].append(item)

    cost = time.time() - start_time
    logging.info(
        f"绝对寻优完成，档位：{len(RENT_LEVELS_FOR_ABSOLUTE)}，可行方案：{len(all_candidates)}，耗时：{cost:.2f}s"
    )

    if out_list:
        _log_run(req, {
            "mode": "absolute",
            "feasible": len(out_list),
            "top": {k: out_list[0].get(k) for k in (
                "rent_year", "loan_year", "down_strategy", "rent_level",
                "liquid_asset_end_wan", "real_asset_wan", "comprehensive_score")},
        })

    return {
        "code": 200,
        "mode": "absolute",
        "warning": warning,
        "assumptions": MODEL_ASSUMPTIONS,
        "spatial": spatial_payload,
        "risk": engine.risk_summary(),
        "career": engine.career_summary(),
        "market": engine.market_summary(),
        "entropy_result": ew,
        "global_best": out_list[0],
        "rent_level_board": rent_board,
        "all_scheme": out_list,
        "top_comprehensive": out_list[:TOP_N],
        "top_asset": sorted(
            out_list, key=lambda x: x["liquid_asset_end_wan"], reverse=True
        )[:TOP_N],
        "top_adapt": sorted(out_list, key=lambda x: x["adapt_score"], reverse=True)[
            :TOP_N
        ],
        "top_comfort": sorted(out_list, key=lambda x: x["comfort_score"], reverse=True)[
            :TOP_N
        ],
        "style_boards": build_style_boards(out_list),
        "cross_level_note": "绝对寻优模式：已启用多维首付策略自动组合。",
        "skipped_summary": {"feasible_by_rent_level": feasible_by_level},
    }



# =====================================================================
# 🧭 V7.5 锚点方案：让用户先验算自己的打算
# ---------------------------------------------------------------------
# 信任不是靠"我算得准"这句话建立的，是靠"我的方案你算得跟我心里一样"建立的。
# 所以：用户报出他打算怎么买（租几年、贷几年、首付怎么付），我们原样算一遍，
# 把逐年明细摊开给他对账；对得上，他才有理由看我们推荐的那个。
# =====================================================================
class AnchorRequest(SimulationRequest):
    anchor_rent_year: int = Field(ge=0, le=SIM_TOTAL_YEARS, default=5)
    anchor_loan_year: int = Field(ge=1, le=SIM_TOTAL_YEARS, default=10)
    anchor_down_strategy: str = Field(default="balanced")


def score_against_reference(scheme: Dict, reference: List[Dict], ew: Dict) -> Dict:
    """用全量方案的极差给单个方案打分，保证和排名里的分数可比。"""
    item = dict(scheme)
    mins = {k: min(x[f] for x in reference) for k, f in ENTROPY_INDICATORS}
    maxs = {k: max(x[f] for x in reference) for k, f in ENTROPY_INDICATORS}
    comp = 0.0
    for k, f in ENTROPY_INDICATORS:
        span = maxs[k] - mins[k]
        if span < EPS_FLOAT:
            norm_val = 0.0
        else:
            v = min(max(item[f], mins[k]), maxs[k])
            norm_val = (v - mins[k]) / span
        comp += norm_val * ew[f"weight_{k}"]
    item["comprehensive_score"] = round(comp * 100, 2)
    item["suitability_score"] = round(
        item["comfort_score"] * SUITABILITY_WEIGHTS["comfort"]
        + item["adapt_score"] * SUITABILITY_WEIGHTS["adapt"]
        + item["surplus_happiness"] * SUITABILITY_WEIGHTS["happiness"]
        + item["time_efficiency"] * SUITABILITY_WEIGHTS["time"], 2)
    return item


def _anchor_failure_reason(fail: Optional[Dict], ry: int, ly: int) -> str:
    """把引擎记录的失败点翻译成人话。前端据此明确说“你这个预期实现不了”。"""
    fail = fail or {}
    code = fail.get("code")
    if code == "period_overrun":
        return (f"租 {ry} 年 + 贷 {ly} 年 = {ry + ly} 年，超过模型 30 年的推演周期。"
                "要把总年限压在 30 年内，才能算完整的一辈子。")
    if code == "down_short":
        return (f"买房那年（第 {fail.get('year')} 年）首付+税费要 {fail.get('need_wan')} 万，"
                f"你手上只有 {fail.get('cash_wan')} 万，差 {fail.get('short_wan')} 万。"
                "这个首付策略凑不齐。")
    if code == "loan_cap":
        return (f"还贷期第 {fail.get('year')} 年，支出占收入 {fail.get('ratio', 0) * 100:.1f}%，"
                f"超过 {fail.get('cap', 0) * 100:.0f}% 红线。月供自付太高，过不了风控。")
    if code == "rent_cap":
        return (f"租房期第 {fail.get('year')} 年，支出占收入 {fail.get('ratio', 0) * 100:.1f}%，"
                f"超过 {fail.get('cap', 0) * 100:.0f}% 生存线。")
    if code == "cash_negative":
        return (f"第 {fail.get('year')} 年（第 {fail.get('month')} 个月）现金流断裂，现金耗尽。")
    if code == "car_down_short":
        return "买车那一年现金不够付车首付。"
    return "这个组合在你的收入、首付和支出下过不了风控。"


def _no_self_pay_from(rows: List[Dict]) -> Optional[int]:
    """从哪一年起，这套方案不再有“自付房贷”。

    包含两种情况：
      · 已经还完（free）；
      · 还在还贷，但月供被公积金全额覆盖（self_pay = 0）。
    租房期不算——房租仍然是支出。
    """
    for i, row in enumerate(rows):
        if row.get("phase") == "rent":
            continue
        if all(
            later.get("phase") != "rent" and later.get("self_pay_wan", 0) <= 0.02
            for later in rows[i:]
        ):
            return row["year"]
    return None


def _compare_diagnostics(anchor: Dict, best_raw: Optional[Dict]) -> Dict:
    """解释“为什么你的贷款还完了，两边支出却一样”。

    不要求用户已经还完：只要两边都进入“没有自付房贷”的状态
    （已还完，或月供被公积金全覆盖），后面的支出就都只剩生活、物业、交通。
    如果在仍有自付房贷的情况下支出却相同，才是算法问题，前端要显式报警。
    """
    a_rows = anchor.get("timeline") or []
    b_rows = (best_raw or {}).get("timeline") or []
    if not a_rows or not b_rows:
        return {}

    a_by = {r["year"]: r for r in a_rows}
    b_by = {r["year"]: r for r in b_rows}
    user_free = next((r["year"] for r in a_rows if r["phase"] == "free"), None)
    best_free = next((r["year"] for r in b_rows if r["phase"] == "free"), None)
    user_cut = _no_self_pay_from(a_rows)
    best_cut = _no_self_pay_from(b_rows)
    both_cut = max([x for x in (user_cut, best_cut) if x], default=None)

    equal_from = None
    a_at_equal = None
    b_at_equal = None
    if both_cut:
        for i, row in enumerate(a_rows):
            y = row["year"]
            if y < both_cut:
                continue
            b = b_by.get(y)
            if b is None or abs(row["outflow_wan"] - b["outflow_wan"]) > 0.01:
                continue
            later_rows = a_rows[i:]
            if all(
                b_by.get(later["year"]) is not None
                and abs(later["outflow_wan"] - b_by[later["year"]]["outflow_wan"]) <= 0.01
                for later in later_rows
            ):
                equal_from = y
                a_at_equal = row
                b_at_equal = b
                break

    equal_reason = None
    if equal_from is not None and a_at_equal and b_at_equal:
        if a_at_equal.get("phase") == "free" and b_at_equal.get("phase") == "free":
            equal_reason = "both_free"
        elif a_at_equal.get("self_pay_wan", 0) <= 0.02 and b_at_equal.get("self_pay_wan", 0) <= 0.02:
            equal_reason = "fund_covers"
        else:
            equal_reason = "unexplained"

    # 真 bug 的信号：还有明显自付，支出却相同
    unexplained_from = None
    for y in range(1, SIM_TOTAL_YEARS + 1):
        a, b = a_by.get(y), b_by.get(y)
        if not a or not b:
            continue
        if abs(a["outflow_wan"] - b["outflow_wan"]) > 0.01:
            continue
        if a.get("self_pay_wan", 0) > 0.02 or b.get("self_pay_wan", 0) > 0.02:
            unexplained_from = y
            break

    # 追平之前，你的支出更低的那一段（只取紧挨着追平点的一段）
    lower_from = lower_to = None
    lower_diffs = []
    if equal_from:
        y = equal_from - 1
        while y >= 1:
            a, b = a_by.get(y), b_by.get(y)
            if not a or not b or not (a["outflow_wan"] < b["outflow_wan"] - 0.01):
                break
            lower_from = y
            lower_diffs.append(b["outflow_wan"] - a["outflow_wan"])
            y -= 1
        lower_to = equal_from - 1 if lower_from else None

    return {
        "user_loan_end_year": user_free,
        "best_loan_end_year": best_free,
        "user_no_self_pay_from_year": user_cut,
        "best_no_self_pay_from_year": best_cut,
        "outflow_equal_from_year": equal_from,
        "user_phase_at_equal": (a_at_equal or {}).get("phase"),
        "best_phase_at_equal": (b_at_equal or {}).get("phase"),
        "equal_outflow_reason": equal_reason,
        "user_lower_from_year": lower_from,
        "user_lower_to_year": lower_to,
        "user_lower_avg_wan": round(sum(lower_diffs) / len(lower_diffs), 2) if lower_diffs else 0.0,
        "unexplained_from_year": unexplained_from,
        "same_outflow_explained": bool(
            equal_from and equal_reason in ("both_free", "fund_covers") and not unexplained_from
        ),
    }


@app.post("/api/simulate/anchor")
def simulate_with_anchor(req: AnchorRequest):
    """先跑全量，再把用户自己的组合单独算一遍，返回对比与逐年明细。"""
    base = simulate_relative(req)
    all_scheme = base["all_scheme"]
    ew = base["entropy_result"]

    engine = HousingFinanceEngine(req)
    ry = int(req.anchor_rent_year)
    ly = int(req.anchor_loan_year)
    ds = req.anchor_down_strategy if req.anchor_down_strategy in DOWN_STRATEGIES else "balanced"

    LOAN_SCHEDULE_CACHE.clear()
    raw = engine.single_scenario_sim(ry, ly, ds, with_timeline=True)

    if raw is None:
        # 不可行：不糊弄，给出同一租房年限下最接近的可选项
        same_rent = [x for x in all_scheme if x["rent_year"] == ry]
        if not same_rent:
            # 用户报的年限超出可行域（例如租 25 年，但模拟只有 30 年）
            same_rent = all_scheme
        near = sorted(
            same_rent,
            key=lambda x: (abs(x["rent_year"] - ry) * 100 + abs(x["loan_year"] - ly),
                           -x["comprehensive_score"]),
        )[:3]
        result = dict(base)
        result.update({
            "mode": "anchor",
            "feasible": False,
            "anchor_request": {"rent_year": ry, "loan_year": ly, "down_strategy": ds},
            "failure_code": (engine.last_failure or {}).get("code"),
            "reason": _anchor_failure_reason(engine.last_failure, ry, ly),
            "near_feasible": near,
        })
        return result

    anchor = score_against_reference(raw, all_scheme, ew)
    best = base["top_comprehensive"][0] if base["top_comprehensive"] else anchor

    # 推荐方案也要一份逐月/逐年明细，前端才能做左右对比
    best_raw = engine.single_scenario_sim(
        best["rent_year"], best["loan_year"], best["down_strategy"], with_timeline=True
    ) if best else None

    # 排名：在全部可行方案里的位次
    rank = 1 + sum(1 for x in all_scheme if x["comprehensive_score"] > anchor["comprehensive_score"])

    delta = {
        "asset_wan": round(
            best.get("net_worth_end_wan", best["liquid_asset_end_wan"])
            - anchor.get("net_worth_end_wan", anchor["liquid_asset_end_wan"]), 2
        ),
        "cash_wan": round(best["liquid_asset_end_wan"] - anchor["liquid_asset_end_wan"], 2),
        "real_asset_wan": round(best["real_asset_wan"] - anchor["real_asset_wan"], 2),
        "interest_wan": round(best.get("total_interest_wan", 0) - anchor.get("total_interest_wan", 0), 2),
        "comprehensive": round(best["comprehensive_score"] - anchor["comprehensive_score"], 2),
        "risk_score": round(best["risk_score"] - anchor["risk_score"], 2),
        "buffer_months": round(best["buffer_months"] - anchor["buffer_months"], 2),
    }

    # ⚠️ 以全量结果为底再覆盖：style_boards / top_* 这些字段一个都不能漏，
    #    漏了前端三个风格 tab 就是空的（V7.7 的 bug 就出在这里）
    result = dict(base)
    result.update({
        "mode": "anchor",
        "feasible": True,
        "anchor_request": {"rent_year": ry, "loan_year": ly, "down_strategy": ds},
        "anchor": anchor,
        "best": best,
        "rank": rank,
        "total": len(all_scheme),
        "delta": delta,
        "timeline": anchor.get("timeline"),
        "best_months": (best_raw or {}).get("months"),
        "best_timeline": (best_raw or {}).get("timeline"),
        "compare_diagnostics": _compare_diagnostics(anchor, best_raw),
    })
    return result


@app.get("/api/cities")
def api_cities():
    """V7.0：城市列表。数据库不可用时返回空，前端自动回退到内置 CITY_DB。"""
    if data_layer and data_layer.enabled():
        try:
            return {"code": 200, "data": data_layer.list_cities()}
        except Exception as e:  # noqa: BLE001
            logging.warning("读取 cities 失败：%s", e)
    return {"code": 200, "data": [], "fallback": True}


@app.get("/api/cities/{city_code}/districts")
def api_districts(city_code: str):
    if data_layer and data_layer.enabled():
        try:
            return {"code": 200, "data": data_layer.list_districts(city_code)}
        except Exception as e:  # noqa: BLE001
            logging.warning("读取 districts 失败：%s", e)
    if city_code == "450100":
        return {"code": 200, "data": NANNING_REGIONS, "fallback": True}
    return {"code": 200, "data": [], "fallback": True}


@app.get("/api/listings")
def api_listings(
    city_code: Optional[str] = None,
    max_price_wan: Optional[float] = None,
    min_area: Optional[float] = None,
    bedrooms: Optional[int] = None,
    district_id: Optional[int] = None,
    limit: int = 50,
):
    """V12：地图打点用的轻量房源列表（只返回位置/价格/面积）。

    为什么不再返回全字段：1725 套 × 30 列约 350KB，手机 4G 加 Neon 往返
    要 4~6 秒，地图 4 秒超时会误判"接口不通"。列表页走 /api/listings/search。
    参数保留，方便老链接和测试继续用。
    """
    if not (data_layer and data_layer.enabled()):
        return {"code": 200, "data": [], "fallback": True, "reason": "数据库未启用"}
    try:
        rows = data_layer.list_listings_map(city_code=city_code, limit=limit or 400)
        if max_price_wan is not None:
            rows = [r for r in rows if (r.get("total_price") or 0) <= max_price_wan * 10000]
        if min_area is not None:
            rows = [r for r in rows if (r.get("area_sqm") or 0) >= min_area]
        if bedrooms is not None:
            rows = [r for r in rows if r.get("bedrooms") == bedrooms]
        return {"code": 200, "data": rows, "count": len(rows), "compact": True}
    except Exception as e:  # noqa: BLE001
        logging.warning("读取 listings 失败：%s", e)
        return {"code": 200, "data": [], "fallback": True, "reason": str(e)}


@app.get("/api/listings/stats")
def api_listing_stats(city_code: Optional[str] = None):
    """V7.1：按城市汇总房源数与价格区间。空表就是空数组，用来诚实显示"暂无数据"。"""
    if not (data_layer and data_layer.enabled()):
        return {"code": 200, "data": [], "fallback": True, "reason": "数据库未启用"}
    try:
        return {"code": 200, "data": data_layer.listing_stats(city_code=city_code)}
    except Exception as e:  # noqa: BLE001
        logging.warning("统计 listings 失败：%s", e)
        return {"code": 200, "data": [], "fallback": True, "reason": str(e)}


# =====================================================================
# 🏠 V8.6 房源闭环第一步：先匹配，再计算
# ---------------------------------------------------------------------
# 用户打开「房源」屏，第一件事不该是"我们有多少套房"，
# 而是"我这个预算，库里到底有没有对得上的房子"。
# 规则全部在 listings_match.py 里（纯函数、可脱库单测），这层只负责搬数据。
# 没有就说没有：matched 为空时把库里真实的价格/面积区间告诉用户。
# =====================================================================
class ListingMatchRequest(BaseModel):
    city_code: str = Field(default="450100", min_length=6, max_length=6)
    budget_wan: float = Field(default=0, ge=0, le=100000, description="总价预算（万元）")
    target_area_sqm: float = Field(default=0, ge=0, le=2000, description="想要的套内面积 ㎡")
    house_type: str = Field(default="unspecified", description="new / used / unspecified")
    public_share_pct: float = Field(default=-1, ge=-1, le=45)
    price_tol: float = Field(default=0.10, ge=0.02, le=0.5)
    area_tol: float = Field(default=0.15, ge=0.05, le=0.5)
    limit: int = Field(default=20, ge=1, le=50)
    # V8.10：便利分只影响排序，不影响"有没有对得上"
    pref: str = Field(default="commute", description="commute / family / leisure")
    amenity_weight: float = Field(default=0.12, ge=0, le=0.3)


@app.post("/api/listings/match")
def api_listings_match(req: ListingMatchRequest):
    """在真实房源里按"总价±10% / 套内±15%"找对得上的房子。找不到就直说。"""
    house_type = req.house_type if req.house_type in ("new", "used", "unspecified") else "unspecified"
    share = (req.public_share_pct / 100.0
             if req.public_share_pct is not None and req.public_share_pct >= 0
             else DEFAULT_PUBLIC_SHARE.get(house_type, DEFAULT_PUBLIC_SHARE["unspecified"]))

    mkey = "match|" + json.dumps(req.model_dump(), ensure_ascii=False, sort_keys=True)
    cached = _cache_get(mkey)
    if cached is not None:
        return cached

    if not (data_layer and data_layer.enabled()):
        return {"code": 200, "data": [], "count": 0, "reason": "no_db",
                "message": "数据库没连上，房源匹配暂时不可用（这不是没有房子）。",
                "pool": {"n": 0}, "band": {}, "nearest": [], "fallback": True}

    try:
        # V12：房源从 34 涨到 1725。这里先在 SQL 里按预算±容差过滤（通常剩几十套），
        # 不再把 2000 行整表搬进 Python 再筛——那条 SQL 每行做一次 to_jsonb，要几十秒。
        budget = float(req.budget_wan or 0)
        lo = hi = None
        if budget > 0:
            lo = budget * (1 - req.price_tol) * 10000
            hi = budget * (1 + req.price_tol) * 10000
        rows = data_layer.list_listings_pool(city_code=req.city_code, min_price=lo, max_price=hi)
    except Exception as e:  # noqa: BLE001
        logging.warning("房源匹配读取失败：%s", e)
        return {"code": 200, "data": [], "count": 0, "reason": "error",
                "message": "读房源表失败：" + str(e), "pool": {"n": 0}, "band": {},
                "nearest": [], "fallback": True}

    # 全城概况 + 房源级便利分都已经随房源池一次带回来（少两次 Neon 往返）
    inventory = None
    amenity_by_coord = {}
    if rows:
        r0 = rows[0]
        try:
            if r0.get("inv_n"):
                inventory = {"n": int(r0["inv_n"]),
                             "min_wan": float(r0.get("inv_min") or 0) / 10000.0,
                             "max_wan": float(r0.get("inv_max") or 0) / 10000.0}
        except Exception:  # noqa: BLE001
            inventory = None
        for r in rows:
            lat, lng = r.get("lat"), r.get("lng")
            if lat is None or lng is None:
                continue
            key = "%.5f,%.5f" % (float(lat), float(lng))
            if r.get("amenity_scores"):
                amenity_by_coord[key] = {"scores": r["amenity_scores"]}
    else:
        # 预算区间内一套都没有时，才补一次全城统计（用来把"库里有多少套"说对）
        try:
            stats = data_layer.listing_stats(city_code=req.city_code)
            if stats:
                s = stats[0]
                inventory = {"n": int(s.get("n") or 0),
                             "min_wan": float(s.get("min_price") or 0) / 10000.0,
                             "max_wan": float(s.get("max_price") or 0) / 10000.0}
        except Exception:  # noqa: BLE001
            inventory = None

    try:
        res = match_listings(
            rows,
            budget_wan=req.budget_wan,
            target_area_sqm=req.target_area_sqm,
            public_share=share,
            price_tol=req.price_tol,
            area_tol=req.area_tol,
            limit=req.limit,
            amenity_by_coord=amenity_by_coord,
            pref=req.pref if req.pref in ("commute", "family", "leisure") else "commute",
            amenity_weight=req.amenity_weight,
            inventory=inventory,
        )
    except TypeError:
        # 兼容旧版 listings_match.py（不认 inventory）：少一次全城口径，
        # 但不让整个匹配接口 500。上线时仍应把 listings_match.py 一起传。
        logging.warning("listings_match 版本偏旧，降级为不带 inventory 调用")
        res = match_listings(
            rows,
            budget_wan=req.budget_wan,
            target_area_sqm=req.target_area_sqm,
            public_share=share,
            price_tol=req.price_tol,
            area_tol=req.area_tol,
            limit=req.limit,
            amenity_by_coord=amenity_by_coord,
            pref=req.pref if req.pref in ("commute", "family", "leisure") else "commute",
            amenity_weight=req.amenity_weight,
        )
    res.update({
        "code": 200,
        "data": res.pop("matched"),
        "public_share_pct": round(share * 100, 1),
        "city_code": req.city_code,
        "source_note": "价格是挂牌价，不是成交价；坐标只到「区」的会标区位中心近似。",
    })
    res.pop("code", None)
    return _cache_set(mkey, res, ttl=30)


# =====================================================================
# V9.1 匿名画像采集：只收"能用来做报告"的参数，不收身份
# ---------------------------------------------------------------------
# · 客户端在「我的 → 匿名数据」里可以随时关掉；
# · 服务端只存 collect.normalize() 的区间化结果；
# · 没有 DATABASE_URL 时接口不会报错，只是 stored=false（本地开发友好）。
# =====================================================================
class CollectMeta(BaseModel):
    session_id: Optional[str] = None
    app_version: Optional[str] = None
    platform: Optional[str] = "web"
    kind: Optional[str] = "simulate"


class CollectRequest(BaseModel):
    params: Dict[str, Any] = Field(default_factory=dict)
    result: Optional[Dict[str, Any]] = None
    meta: Optional[CollectMeta] = None


@app.get("/api/collect")
def api_collect_describe():
    """说明收什么、不收什么。公开可读，方便写隐私政策时直接引用。"""
    return {"ok": True, **collect.describe()}


@app.post("/api/collect")
def api_collect(req: CollectRequest, request: Request):
    payload_size = len(json.dumps({"p": req.params, "r": req.result}, ensure_ascii=False))
    if payload_size > 20000:
        raise HTTPException(status_code=413, detail="采集载荷过大（>20KB），已拒绝")
    meta = (req.meta.model_dump() if req.meta else {}) or {}
    row = collect.normalize(req.params, req.result, meta)
    # V10.0：登录用户只关联内部数字 id（不存用户名），方便把"同一设备换机后"的
    # 统计数据接起来；不等于实名，也不含任何联系方式。
    try:
        _u = _current_user(request)
        if _u:
            row["account_ref"] = "u%d" % int(_u["id"])
    except Exception:  # noqa: BLE001
        pass
    if not row.get("session_id"):
        raise HTTPException(status_code=400, detail="缺少合法的 session_id（8~64 位字母数字）")
    stored = False
    if data_layer is not None:
        try:
            stored = data_layer.save_profile(row)
        except Exception as e:  # noqa: BLE001
            logging.warning("匿名画像写入失败（不影响前端）：%s", e)
    return {"ok": True, "stored": stored}


@app.get("/api/collect/summary")
def api_collect_summary(days: int = 90, token: str = ""):
    """聚合报告。必须配置 STATS_TOKEN 环境变量，且请求带上相同的 token。"""
    expected = os.getenv("STATS_TOKEN", "").strip()
    if not expected or token != expected:
        raise HTTPException(status_code=403, detail="统计接口未开放（需要 STATS_TOKEN）")
    if data_layer is None or not data_layer.enabled():
        return {"ok": False, "enabled": False, "detail": "数据库未配置"}
    return {"ok": True, "enabled": True, "days": days, **data_layer.profile_summary(days)}


def _cache_listing_amenities(lat: float, lng: float, multi: dict) -> None:
    """把在线取到的周边写回 listing_amenities（按坐标），下次谁看都不用再打高德。

    只写"这次真的取到"的类目，合并已有数据——不能拿 6 类覆盖掉之前的 8 类。
    """
    if not (data_layer and data_layer.enabled()):
        return
    import amenity_score
    by_kind = (multi or {}).get("by_kind") or {}
    simple = {k: {"near": v.get("near"), "n": v.get("n")} for k, v in by_kind.items()}
    scores = amenity_score.scores_all(simple)
    coord_key = "%.5f,%.5f" % (lat, lng)
    try:
        data_layer._query("""
            INSERT INTO listing_amenities (coord_key, city_code, lat, lng, radius_m, data, scores,
                                           captured_at, geom)
            VALUES (%s, '450100', %s, %s, 3000, %s::jsonb, %s::jsonb, now(),
                    ST_SetSRID(ST_MakePoint(%s, %s), 4326))
            ON CONFLICT (coord_key) DO UPDATE SET
                data = listing_amenities.data || EXCLUDED.data,
                scores = EXCLUDED.scores,
                captured_at = now(),
                geom = EXCLUDED.geom
        """, (coord_key, lat, lng, json.dumps(simple, ensure_ascii=False),
              json.dumps(scores, ensure_ascii=False), lng, lat))
    except Exception as e:  # noqa: BLE001
        logging.warning("周边数据回写失败（不影响本次展示）：%s", e)


@app.get("/api/poi/around")
def api_poi_around(lat: float, lng: float, radius: int = 1500,
                   keywords: str = "", limit: int = 25,
                   kinds: str = "", per_kind: int = 6, live: int = 0):
    """选中房源后，按类别返回它周边的 POI。

    V12.1 起默认查**本地 POI 实体库**（pois 表，7672 个点，高德历史采集），
    运行时零高德调用——额度用完也不影响看周边。
      · `live=1` 才会实时问高德（额度恢复后调试用，平时不要开）；
      · 本地库没有这一带的数据时，如实说没有，不调用高德、不编距离。
    """
    want = [k.strip() for k in str(kinds or "").split(",") if k.strip()]
    if amap_client is not None:
        want = want or list(amap_client.POI_KINDS.keys())

    if live:
        if amap_client is None or not hasattr(amap_client, "poi_around_multi"):
            return {"ok": False, "items": [], "message": "高德模块未加载 / 版本过旧"}
        multi = amap_client.poi_around_multi(lat, lng, kinds=want or None,
                                             per_kind=max(1, min(int(per_kind or 6), 12)))
        if multi is None:
            return {"ok": False, "items": [],
                    "message": amap_client.last_error() or "高德没有返回数据"}
        try:
            _cache_listing_amenities(lat, lng, multi)
        except Exception:  # noqa: BLE001
            pass
        flat, counts = [], {}
        for k, d in (multi.get("by_kind") or {}).items():
            counts[k] = {"label": d["label"], "n": d["n"], "near": d["near"],
                         "count": len(d["items"])}
            for it in d["items"]:
                flat.append({**it, "kind": k, "kind_label": d["label"]})
        flat.sort(key=lambda x: x.get("distance") or 0)
        return {"ok": True, "radius": radius, "kinds": multi.get("kinds"),
                "by_kind": multi.get("by_kind"), "counts": counts, "items": flat,
                "captured_at": multi.get("captured_at"),
                "source": "amap_place_around", "distance_note": "直线距离，不是步行时间"}

    if not (data_layer and data_layer.enabled()):
        return {"ok": False, "items": [], "message": "数据库没连上，本地 POI 库不可用"}
    pkey = "poi|%.5f|%.5f|%s|%d" % (lat, lng, ",".join(sorted(want)), per_kind)
    cached = _cache_get(pkey)
    if cached is not None:
        return cached
    try:
        rows = data_layer.pois_near(lat, lng, want,
                                    per_kind=max(1, min(int(per_kind or 6), 12)))
    except Exception as e:  # noqa: BLE001
        logging.warning("本地 POI 查询失败：%s", e)
        return {"ok": False, "items": [], "message": "本地 POI 查询失败：" + str(e)}

    if not rows:
        return {"ok": True, "radius": radius, "kinds": {}, "by_kind": {}, "counts": {},
                "items": [], "source": "local_poi_store",
                "message": "本地 POI 库在这一带没有记录。不调用高德（额度为零），也不猜距离。",
                "distance_note": "直线距离，不是步行时间"}

    by_kind, flat = {}, []
    for r in rows:
        k = r["kind"]
        meta = (amap_client.POI_KINDS.get(k) if amap_client else None) or {}
        cell = by_kind.get(k)
        if cell is None:
            cell = by_kind[k] = {"kind": k, "label": meta.get("label", k),
                                 "near": int(r["distance"]) if r.get("distance") is not None else None,
                                 "n": int(r.get("cnt") or 0), "items": []}
        item = {"name": r.get("name"), "type": r.get("type") or "",
                "lat": r.get("lat"), "lng": r.get("lng"),
                "address": r.get("address") or "",
                "distance": int(r["distance"]) if r.get("distance") is not None else None,
                "kind": k, "kind_label": cell["label"]}
        cell["items"].append(item)
        flat.append(item)
    counts = {k: {"label": v["label"], "n": v["n"], "near": v["near"],
                  "count": len(v["items"])} for k, v in by_kind.items()}
    flat.sort(key=lambda x: x.get("distance") or 0)
    result = {
        "ok": True, "radius": radius,
        "kinds": {k: {"label": v["label"]} for k, v in by_kind.items()},
        "by_kind": by_kind, "counts": counts, "items": flat,
        "source": "local_poi_store",
        "poi_count": len(rows),
        "distance_note": "直线距离，不是步行时间；来自本地 POI 库（高德历史采集），库里没有的设施可能把距离估大",
    }
    return _cache_set(pkey, result, ttl=300)


@app.get("/api/commute")
def api_commute(from_lat: float, from_lng: float, to_lat: float, to_lng: float):
    """V9.5：路网通勤（实时路况耗时），不是直线距离。"""
    if amap_client is None:
        return {"ok": False, "message": "高德模块未加载"}
    route = amap_client.route_driving(from_lat, from_lng, to_lat, to_lng)
    if route is None:
        return {"ok": False, "message": amap_client.last_error() or "没有可用路线"}
    return {"ok": True, **route, "source": "amap_driving"}


@app.get("/api/health/db")
def api_db_health():
    if not data_layer:
        return {"enabled": False, "reason": "db module not importable"}
    return data_layer.health()


@app.get("/api/gis/regions")
def get_regions():
    if data_layer and data_layer.enabled():
        try:
            rows = data_layer.list_districts("450100")
            if rows:
                data = [{
                    "name": r["name"], "lat": r["lat"], "lng": r["lng"],
                    "price_sqm": r["price_sqm"], "rent_ref": r["rent_ref"],
                    "commute_min": r["commute_min"],
                    "house_ref": round(r["price_sqm"] * 90 / 10000),
                    "desc": "数据库片区",
                } for r in rows]
                return {"code": 200, "data": data, "source": "db"}
        except Exception as e:  # noqa: BLE001
            logging.warning("读取南宁片区失败：%s", e)
    return {"code": 200, "data": NANNING_REGIONS, "source": "fallback"}



# =====================================================================
# V11.0 手机号账号 / 短信验证码 / 一对一聊天 / 系统通知
# ---------------------------------------------------------------------
# 为什么改：
#   · 用户明确要求"手机号 + 验证码"作为账号凭据，和主流 App 一致；
#   · 公共大厅删除（没有需求、留着生 bug），只保留一对一聊天 + 系统通知；
#   · 同一台设备登录一次后 token 保存在本机，下次免验证码；
#     换设备 / 换浏览器必须重新获取验证码。
# 隐私：手机号只用于登录与账号安全，不写进市场调研表；密码只存哈希。
# =====================================================================
class SmsSendBody(BaseModel):
    phone: str = Field(min_length=11, max_length=11)
    scene: str = Field(default="login", max_length=16)


class RegisterBody(BaseModel):
    phone: str = Field(min_length=11, max_length=11)
    code: str = Field(min_length=4, max_length=8)
    password: str = Field(default="", max_length=64)
    nickname: str = Field(default="", max_length=20)


class LoginBody(BaseModel):
    phone: str = Field(min_length=11, max_length=11)
    code: str = Field(default="", max_length=8)
    password: str = Field(default="", max_length=64)


class PasswordBody(BaseModel):
    old_password: str = Field(default="", max_length=64)
    new_password: str = Field(min_length=6, max_length=64)


class ProfilePatch(BaseModel):
    nickname: str = Field(default="", max_length=20)
    bio: str | None = None
    city: str | None = None


class OpenChatBody(BaseModel):
    peer_phone: str = Field(min_length=11, max_length=11)


class OpenChatUserBody(BaseModel):
    user_id: int


class ChatSendBody(BaseModel):
    # V14：text 不再必填——图片/语音/房源卡片按 kind 走
    text: str = Field(default="", max_length=500)
    kind: str = Field(default="text", max_length=12)
    payload: dict | None = None
    media_id: int | None = None


class AvatarBody(BaseModel):
    image: str = Field(min_length=32, description="data:image/...;base64,...")


class RecordBody(BaseModel):
    kind: str = Field(min_length=3, max_length=6)
    ref: str = Field(min_length=1, max_length=80)
    payload: dict | None = None


class GroupBody(BaseModel):
    title: str = Field(default="", max_length=40)
    member_phones: list[str] = []
    member_ids: list[int] = []


class ChatMediaBody(BaseModel):
    kind: str = Field(min_length=5, max_length=5)   # image | voice
    data: str = Field(min_length=16)
    mime: str = Field(default="", max_length=40)
    duration_ms: int = 0


def _bearer(request: Request) -> str:
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return (request.headers.get("x-token") or "").strip()


def _authorized(request: Request) -> tuple[dict | None, str]:
    token = _bearer(request)
    if not token or not (data_layer and data_layer.enabled()):
        return None, token
    try:
        return data_layer.user_by_token(token), token
    except Exception as e:  # noqa: BLE001
        logging.warning("会话校验失败：%s", e)
        return None, token


def _current_user(request: Request) -> dict | None:
    return _authorized(request)[0]


def _need_db():
    if not (data_layer and data_layer.enabled()):
        raise HTTPException(status_code=503,
                            detail="账号功能需要数据库（DATABASE_URL 未配置或连不上）")


def _require_user(request: Request) -> dict:
    user = _current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="先登录")
    return user


def _public_user(u: dict) -> dict:
    """对外只给脱敏手机号：客户端不需要、也不应该拿到完整号码。"""
    phone = str(u.get("phone") or "")
    out = {
        "id": int(u["id"]),
        "nickname": u.get("nickname") or ("用户" + phone[-4:]),
        "phone_masked": sms.mask_phone(phone),
        "bio": u.get("bio") or "",
        "city": u.get("city") or "",
        "avatar_at": u.get("avatar_at"),
        "created_at": u.get("created_at"),
        "has_password": bool(u.get("has_password")),
        "role": u.get("role") or "user",
    }
    # 销售状态：前端决定"销售中心"入口显示什么（未申请/审核中/已通过）
    try:
        if sales_db is not None and data_layer and data_layer.enabled():
            agent = sales_db.get_agent(int(u["id"]))
            out["agent_status"] = (agent or {}).get("status") or ""
            out["agent_name"] = (agent or {}).get("display_name") or ""
    except Exception:  # noqa: BLE001
        out["agent_status"] = ""
    return out


# 很轻的防刷（内存计数，多实例不共享；真正的限流在 DB 里按手机号算）
_MSG_LAST: dict[str, float] = {}
_MSG_BUCKET: dict[str, list[float]] = {}
_LOGIN_BUCKET: dict[str, list[float]] = {}


def _rate_limit(key: str) -> None:
    now = time.time()
    if now - _MSG_LAST.get(key, 0) < 2:
        raise HTTPException(status_code=429, detail="发得太快了，喘口气再发")
    bucket = [t for t in _MSG_BUCKET.get(key, []) if now - t < 60]
    if len(bucket) >= 30:
        raise HTTPException(status_code=429, detail="一分钟最多 30 条，先歇一会儿")
    bucket.append(now)
    _MSG_BUCKET[key] = bucket
    _MSG_LAST[key] = now


def _login_guard(phone: str) -> None:
    now = time.time()
    key = str(phone or "")
    bucket = [t for t in _LOGIN_BUCKET.get(key, []) if now - t < 60]
    if len(bucket) >= 10:
        raise HTTPException(status_code=429, detail="尝试太频繁，歇一分钟再试")
    bucket.append(now)
    _LOGIN_BUCKET[key] = bucket


def _mask_public(u: dict) -> dict:
    return u


@app.post("/api/auth/sms/send")
def auth_sms_send(body: SmsSendBody):
    """发验证码。默认不发（SMS_PROVIDER=none），配置 dev/webhook 后才可用。"""
    _need_db()
    phone = body.phone.strip()
    if not sms.valid_phone(phone):
        raise HTTPException(status_code=400, detail="手机号格式不对（要 11 位大陆手机号）")
    scene = body.scene if body.scene in ("login", "register", "reset") else "login"
    rate = data_layer.sms_rate(phone)
    if int(rate.get("last_minute") or 0) >= 1:
        raise HTTPException(status_code=429, detail="验证码刚发过，60 秒后再试")
    if int(rate.get("last_day") or 0) >= 5:
        raise HTTPException(status_code=429, detail="这个手机号今天的验证码次数用完了")
    code = sms.new_code()
    data_layer.save_sms_code(phone, scene, sms.hash_code(phone, code), sms.CODE_TTL_SECONDS)
    ok, dev_code, err = sms.send_code(phone, code, scene)
    if not ok:
        raise HTTPException(status_code=503, detail=err or "短信发送失败")
    return {"ok": True, "expires_in": sms.CODE_TTL_SECONDS,
            "phone_masked": sms.mask_phone(phone),
            "dev_code": dev_code}


@app.post("/api/auth/register")
def auth_register(body: RegisterBody):
    _need_db()
    phone = body.phone.strip()
    if not sms.valid_phone(phone):
        raise HTTPException(status_code=400, detail="手机号格式不对")
    # 先看手机号是否已注册：已注册就别浪费用户一条验证码
    if data_layer.find_user_by_phone(phone):
        raise HTTPException(status_code=409, detail="这个手机号已经注册过，直接登录")
    status = data_layer.consume_sms_code(phone, sms.hash_code(phone, body.code.strip()))
    if status != "ok":
        msg = {"none": "验证码不存在，先点「获取验证码」",
               "expired": "验证码过期了，重新获取",
               "mismatch": "验证码不对",
               "too_many": "验证码错误次数太多，重新获取"}.get(status, "验证码不可用")
        raise HTTPException(status_code=400, detail=msg)
    if body.password and len(body.password) < 6:
        raise HTTPException(status_code=400, detail="密码至少 6 位，或者留空只用验证码登录")
    pw_hash = accounts.hash_password(body.password) if body.password else None
    nick = accounts.clean_nickname(body.nickname, "用户" + phone[-4:])
    user = data_layer.create_user_phone(phone, nick, pw_hash)
    if not user:
        raise HTTPException(status_code=409, detail="这个手机号已经注册过，直接登录")
    token = accounts.new_token()
    data_layer.create_session(user["id"], token)
    data_layer.touch_login(user["id"])
    try:
        data_layer.add_notification(user["id"], "欢迎来到经纬置业",
                                    "这里只做一件事：把 30 年的账算给你看。把城市、预算、收入填进去，"
                                    "我们会告诉你租几年、贷几年、首付怎么留。\n\n"
                                    "隐私：我们不收姓名、身份证；手机号只用于登录。")
        data_layer.add_notification(user["id"], "隐私与数据说明",
                                    "为了做市场调研，我们只收集：城市、职业方向、行业、收入区间、"
                                    "目标房价与租贷结构。不收集姓名、手机号（调研表里不存）、"
                                    "IP、设备号、精确位置。可在「我的 → 设置 → 隐私管理」随时关闭。")
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "token": token, "user": _public_user({**user, "phone": phone})}


@app.post("/api/auth/login")
def auth_login(body: LoginBody):
    _need_db()
    phone = body.phone.strip()
    if not sms.valid_phone(phone):
        raise HTTPException(status_code=400, detail="手机号格式不对")
    _login_guard(phone)
    row = data_layer.find_user_by_phone(phone)
    if not row:
        raise HTTPException(status_code=404, detail="这个手机号还没注册")
    code = body.code.strip()
    password = body.password
    if code:
        status = data_layer.consume_sms_code(phone, sms.hash_code(phone, code))
        if status != "ok":
            msg = {"none": "验证码不存在，先点「获取验证码」",
                   "expired": "验证码过期了，重新获取",
                   "mismatch": "验证码不对",
                   "too_many": "验证码错误次数太多，重新获取"}.get(status, "验证码不可用")
            raise HTTPException(status_code=401, detail=msg)
    elif password:
        if not row.get("password_hash") or not accounts.verify_password(password, row["password_hash"]):
            raise HTTPException(status_code=401, detail="手机号或密码不对")
    else:
        raise HTTPException(status_code=400, detail="需要验证码或密码")
    token = accounts.new_token()
    data_layer.create_session(row["id"], token)
    data_layer.touch_login(row["id"])
    return {"ok": True, "token": token, "user": _public_user(row)}


@app.post("/api/auth/logout")
def auth_logout(request: Request):
    _user, token = _authorized(request)
    if token and data_layer and data_layer.enabled():
        try:
            data_layer.delete_session(token)
        except Exception as e:  # noqa: BLE001
            logging.warning("退出登录清理会话失败：%s", e)
    return {"ok": True}


@app.get("/api/auth/me")
def auth_me(request: Request):
    user = _current_user(request)
    if not user:
        return {"ok": False, "user": None}
    return {"ok": True, "user": _public_user(user)}


@app.post("/api/auth/password")
def auth_change_password(body: PasswordBody, request: Request):
    user = _require_user(request)
    _need_db()
    row = data_layer.find_user_by_phone(user.get("phone") or "")
    if row and row.get("password_hash"):
        if not accounts.verify_password(body.old_password, row["password_hash"]):
            raise HTTPException(status_code=401, detail="旧密码不对")
    data_layer.update_password(user["id"], accounts.hash_password(body.new_password))
    return {"ok": True}


@app.patch("/api/auth/profile")
def auth_patch_profile(body: ProfilePatch, request: Request):
    user = _require_user(request)
    _need_db()
    nick = None
    if (body.nickname or "").strip():
        nick = accounts.clean_nickname(body.nickname, user.get("nickname") or "用户")
    bio = None
    if body.bio is not None:
        bio = body.bio.strip()[:80]
    city = None
    if body.city is not None:
        city = body.city.strip()[:20]
    data_layer.update_profile(user["id"], nickname=nick, bio=bio, city=city)
    fresh = data_layer.user_by_token(_bearer(request)) or user
    return {"ok": True, "user": _public_user(fresh)}


@app.delete("/api/auth/account")
def auth_delete_account(request: Request):
    user = _require_user(request)
    _need_db()
    data_layer.delete_user_by_phone(user.get("phone") or "")
    return {"ok": True}


# ---------------- 一对一聊天 ----------------
@app.get("/api/chats/unread")
def chats_unread(request: Request):
    user = _require_user(request)
    if not (data_layer and data_layer.enabled()):
        return {"ok": True, "chats": 0, "notices": 0, "total": 0}
    return {"ok": True, **data_layer.unread_total(user["id"])}


@app.get("/api/chats")
def chats_list(request: Request, limit: int = 30, offset: int = 0):
    user = _require_user(request)
    if not (data_layer and data_layer.enabled()):
        return {"ok": True, "chats": [], "has_more": False, "fallback": True}
    page = data_layer.list_conversations(user["id"], limit=limit, offset=offset)
    return {"ok": True, "chats": page["items"], "has_more": page["has_more"],
            "limit": page["limit"], "offset": page["offset"]}


@app.post("/api/chats/open")
def chats_open(body: OpenChatBody, request: Request):
    user = _require_user(request)
    _need_db()
    peer = data_layer.find_user_by_phone(body.peer_phone.strip())
    if not peer:
        raise HTTPException(status_code=404, detail="这个手机号还没有注册")
    if int(peer["id"]) == int(user["id"]):
        raise HTTPException(status_code=400, detail="不能和自己聊天")
    conv = data_layer.open_conversation(user["id"], peer["id"])
    if not conv:
        raise HTTPException(status_code=500, detail="会话创建失败")
    return {"ok": True, "chat": {
        "id": conv["id"],
        "peer": {"id": int(peer["id"]), "nickname": peer.get("nickname"),
                 "phone_masked": sms.mask_phone(peer.get("phone") or "")},
        "last_at": conv.get("last_at"),
    }}


@app.get("/api/chats/{chat_id}/messages")
def chats_messages(chat_id: int, after_id: int = 0, before_id: int = 0,
                   limit: int = 50, request: Request = None):
    user = _require_user(request)
    if not (data_layer and data_layer.enabled()):
        return {"ok": True, "items": [], "fallback": True}
    items = data_layer.list_chat_messages(chat_id, user["id"], after_id=after_id,
                                          before_id=before_id, limit=limit)
    if items is None:
        raise HTTPException(status_code=403, detail="你不在这个会话里")
    return {"ok": True, "chat_id": chat_id, "items": items}


@app.post("/api/chats/{chat_id}/messages")
def chats_send(chat_id: int, body: ChatSendBody, request: Request):
    user = _require_user(request)
    _need_db()
    kind = (body.kind or "text").strip() or "text"
    if kind not in ("text", "image", "voice", "listing", "link"):
        raise HTTPException(status_code=400, detail="不支持的消息类型")
    if kind == "text":
        text = accounts.clean_message(body.text)
        if not text:
            raise HTTPException(status_code=400, detail="消息不能是空的")
    elif kind in ("image", "voice"):
        if not body.media_id:
            raise HTTPException(status_code=400, detail="先上传图片/语音，再发消息")
        text = "[图片]" if kind == "image" else "[语音]"
    else:
        text = (body.text or "").strip()[:120]
        if not body.payload:
            raise HTTPException(status_code=400, detail="这条消息缺少内容")
    _rate_limit(str(user["id"]))
    # 一条 SQL 完成成员校验 + 写入 + 会话时间更新（少两次 Neon 往返）
    msg = data_layer.send_chat_message(chat_id, user["id"], text, kind=kind,
                                       payload=body.payload, media_id=body.media_id)
    if not msg:
        raise HTTPException(status_code=403, detail="你不在这个会话里，或者消息没发出去")
    return {"ok": True, "message": msg}


@app.post("/api/chats/{chat_id}/read")
def chats_read(chat_id: int, request: Request):
    user = _require_user(request)
    _need_db()
    data_layer.mark_chat_read(chat_id, user["id"])
    return {"ok": True}



# =====================================================================
# V14.0 社交层：资料 / 头像 / 群聊 / 媒体消息 / 浏览收藏记录
# ---------------------------------------------------------------------
# 设计口径：
#   · 头像/昵称/简介是"公开资料"，登录用户可见；手机号永远只给脱敏值；
#   · 聊天图片与语音只有会话成员能取，鉴权走 ?t=<token>（<img> 带不了头）；
#   · 记录（浏览/收藏/推演）服务端各存一份，换设备也在；本机 localStorage
#     仍然保留，断网时当缓存用。
# =====================================================================
def _user_soft(request: Request, token_q: str = ""):
    """取当前用户：优先 Bearer，其次 ?t= 查询参数（给 <img>/<audio> 用）。"""
    if token_q:
        if data_layer and data_layer.enabled():
            try:
                return data_layer.user_by_token(token_q)
            except Exception:  # noqa: BLE001
                return None
        return None
    return _current_user(request)


@app.get("/api/users/search")
def api_user_search(request: Request, q: str = "", limit: int = 20):
    """按手机号 / 昵称 / 城市 / 简介搜人。必须定义在 /users/{id} 之前。"""
    _require_user(request)
    if not (data_layer and data_layer.enabled()):
        return {"ok": True, "items": [], "fallback": True}
    return {"ok": True, "items": data_layer.search_users(q, (_current_user(request) or {}).get("id") or 0, limit)}


@app.get("/api/groups/search")
def api_group_search(request: Request, q: str = "", limit: int = 20):
    user = _require_user(request)
    if not (data_layer and data_layer.enabled()):
        return {"ok": True, "items": [], "fallback": True}
    return {"ok": True, "items": data_layer.search_groups(q, user["id"], limit)}


class JoinReviewBody(BaseModel):
    approve: bool = True


@app.post("/api/chats/{chat_id}/apply")
def api_chat_apply(chat_id: int, request: Request):
    """申请加入群：不直接进，等群主审。"""
    user = _require_user(request)
    _need_db()
    r = data_layer.request_join_group(chat_id, user["id"])
    if r is None:
        raise HTTPException(status_code=404, detail="群不存在，或者不是群聊")
    if r.get("joined"):
        return {"ok": True, "joined": True, "pending": False}
    if r.get("owner_id"):
        try:
            data_layer.add_notification(
                int(r["owner_id"]), "新的入群申请",
                (user.get("nickname") or "有人") + " 申请加入「" + (r.get("title") or "群聊") + "」",
                "group_join")
        except Exception:  # noqa: BLE001
            pass
    return {"ok": True, "joined": False, "pending": True, "request_id": r.get("request_id")}


@app.get("/api/chats/{chat_id}/requests")
def api_chat_requests(chat_id: int, request: Request):
    user = _require_user(request)
    _need_db()
    rows = data_layer.list_join_requests(chat_id, user["id"])
    if rows is None:
        raise HTTPException(status_code=403, detail="只有群主能看待审申请")
    return {"ok": True, "items": rows}


@app.post("/api/chats/{chat_id}/requests/{rid}")
def api_chat_review(chat_id: int, rid: int, body: JoinReviewBody, request: Request):
    user = _require_user(request)
    _need_db()
    r = data_layer.review_join_request(chat_id, user["id"], rid, body.approve)
    if r is None:
        raise HTTPException(status_code=403, detail="只有群主能审")
    if not r.get("ok"):
        raise HTTPException(status_code=404, detail="这条申请已经处理过了")
    try:
        data_layer.add_notification(
            int(r["user_id"]),
            "入群申请" + ("通过" if body.approve else "未通过"),
            "你申请加入的群" + ("已通过，可以开始聊天了" if body.approve else "没有通过"),
            "group_join")
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, **r}


@app.post("/api/chats/{chat_id}/join")
def api_chat_join(chat_id: int, request: Request):
    user = _require_user(request)
    _need_db()
    r = data_layer.join_group(chat_id, user["id"])
    if r is None:
        raise HTTPException(status_code=404, detail="群不存在，或者不是群聊")
    return {"ok": True, **r}


@app.get("/api/users/{user_id}")
def api_user_profile(user_id: int, request: Request):
    _require_user(request)
    _need_db()
    p = data_layer.public_profile(user_id, (_current_user(request) or {}).get("id") or 0)
    if not p:
        raise HTTPException(status_code=404, detail="这个人不存在")
    return {"ok": True, "profile": p}


@app.get("/api/users/{user_id}/avatar")
def api_user_avatar(user_id: int):
    """公开头像：登录用户都看得到，靠 id + 版本号缓存。"""
    if not (data_layer and data_layer.enabled()):
        raise HTTPException(status_code=503, detail="数据库没连上")
    row = data_layer.avatar_blob(user_id)
    if not row:
        raise HTTPException(status_code=404, detail="没有头像")
    data = row.get("bytes")
    if isinstance(data, memoryview):
        data = data.tobytes()
    return Response(content=data, media_type=row.get("mime") or "image/jpeg",
                    headers={"Cache-Control": "public, max-age=86400",
                             "Content-Disposition": "inline"})


@app.post("/api/me/avatar")
def api_me_avatar(body: AvatarBody, request: Request):
    user = _require_user(request)
    _need_db()
    jpeg, w, h = _decode_photo(body.image, max_side=320)
    if not jpeg or len(jpeg) > 400 * 1024:
        raise HTTPException(status_code=413, detail="头像太大了，换一张小点的")
    p = data_layer.set_avatar(user["id"], "image/jpeg", jpeg)
    return {"ok": True, "profile": p, "size": [w, h]}


@app.get("/api/me/records/summary")
def api_me_records_summary(request: Request):
    user = _require_user(request)
    if not (data_layer and data_layer.enabled()):
        return {"ok": True, "counts": {"view": 0, "fav": 0, "sim": 0}, "fallback": True}
    return {"ok": True, "counts": data_layer.records_summary(user["id"])}


@app.get("/api/me/records")
def api_me_records(request: Request, kind: str = "", limit: int = 50, offset: int = 0):
    user = _require_user(request)
    if not (data_layer and data_layer.enabled()):
        return {"ok": True, "items": [], "fallback": True}
    if kind and kind not in ("view", "fav", "sim"):
        raise HTTPException(status_code=400, detail="kind 只能是 view/fav/sim")
    return {"ok": True, "items": data_layer.list_user_records(user["id"], kind, limit, offset)}


@app.post("/api/me/records")
def api_me_record_add(body: RecordBody, request: Request):
    user = _require_user(request)
    _need_db()
    if body.kind not in ("view", "fav", "sim"):
        raise HTTPException(status_code=400, detail="kind 只能是 view/fav/sim")
    row = data_layer.record_upsert(user["id"], body.kind, body.ref, body.payload)
    if not row:
        raise HTTPException(status_code=500, detail="没写进去")
    return {"ok": True, "item": row}


@app.delete("/api/me/records")
def api_me_record_delete(request: Request, kind: str = "", ref: str = ""):
    user = _require_user(request)
    _need_db()
    if not kind or not ref:
        raise HTTPException(status_code=400, detail="要给 kind 和 ref")
    return {"ok": True, "deleted": data_layer.delete_record(user["id"], kind, ref)}


@app.post("/api/chats/open_user")
def chats_open_user(body: OpenChatUserBody, request: Request):
    """从公开资料页直接开聊：只知道 user_id，不需要对方手机号。"""
    user = _require_user(request)
    _need_db()
    if int(body.user_id) == int(user["id"]):
        raise HTTPException(status_code=400, detail="不能和自己聊天")
    peer = data_layer.public_profile(int(body.user_id), user["id"])
    if not peer:
        raise HTTPException(status_code=404, detail="这个人不存在")
    conv = data_layer.open_conversation(user["id"], int(body.user_id))
    if not conv:
        raise HTTPException(status_code=500, detail="会话创建失败")
    return {"ok": True, "chat": {
        "id": conv["id"],
        "kind": "direct",
        "peer": {"id": int(body.user_id), "nickname": peer.get("nickname"),
                 "phone_masked": peer.get("phone_masked"), "avatar_at": peer.get("avatar_at")},
    }}



class GroupTitleBody(BaseModel):
    title: str = Field(min_length=1, max_length=40)


class GroupMembersBody(BaseModel):
    member_phones: list[str] = []
    member_ids: list[int] = []


class GroupNoticeBody(BaseModel):
    notice: str = Field(default="", max_length=200)


@app.get("/api/chats/{chat_id}/reads")
def api_chat_reads(chat_id: int, request: Request):
    user = _require_user(request)
    _need_db()
    r = data_layer.chat_reads(chat_id, user["id"])
    if not r:
        raise HTTPException(status_code=403, detail="你不在这个会话里")
    return {"ok": True, **r}


@app.patch("/api/chats/{chat_id}/notice")
def api_chat_notice(chat_id: int, body: GroupNoticeBody, request: Request):
    user = _require_user(request)
    _need_db()
    if not data_layer.set_group_notice(chat_id, user["id"], body.notice):
        raise HTTPException(status_code=403, detail="只有群主能改群公告")
    return {"ok": True}


@app.post("/api/admin/chats/cleanup")
def api_admin_chats_cleanup(request: Request, months: int = 24, apply: int = 0):
    """清理 N 个月没动静的会话（默认 24 个月，只统计；apply=1 才删）。"""
    _require_admin(request)
    _need_db()
    n = data_layer.cleanup_stale_conversations(months=max(1, months), do_delete=bool(apply))
    return {"ok": True, "months": months, "count": n, "applied": bool(apply)}


@app.get("/api/admin/media/store")
def api_admin_media_store(request: Request):
    """看聊天媒体现在存哪：enabled=false 表示还在数据库 bytea 里。"""
    _require_admin(request)
    return {"ok": True, **media_store.status()}


@app.post("/api/admin/media/migrate")
def api_admin_media_migrate(request: Request, limit: int = 100, apply: int = 0):
    """把数据库里的聊天媒体迁到对象存储（先 apply=0 看数量，再 apply=1）。"""
    _require_admin(request)
    _need_db()
    return {"ok": True, **data_layer.migrate_chat_media_to_cos(
        limit=max(1, min(500, limit)), do_migrate=bool(apply))}


@app.get("/api/rent/listings")
def api_rent_listings(city_code: str = "450100", districts: str = "",
                      min_rent: float = 0, max_rent: float = 0, rooms: str = "",
                      rent_type: str = "", q: str = "", sort: str = "default",
                      limit: int = 20, offset: int = 0):
    _need_db()
    return {"ok": True, **data_layer.list_rent(
        city_code=city_code, districts=districts, min_rent=min_rent,
        max_rent=max_rent, rooms=rooms, rent_type=rent_type, q=q,
        sort=sort, limit=limit, offset=offset)}


@app.get("/api/rent/facets")
def api_rent_facets(city_code: str = "450100"):
    _need_db()
    return {"ok": True, "data": data_layer.rent_facets(city_code)}


@app.get("/api/rent/listings/{rid}")
def api_rent_detail(rid: int):
    _need_db()
    item = data_layer.get_rent(rid)
    if not item:
        raise HTTPException(status_code=404, detail="这套租房不在了")
    return {"ok": True, "item": item}


@app.post("/api/admin/media/cleanup")
def api_admin_media_cleanup(request: Request, days: int = 7, apply: int = 0):
    """给 Render cron 用：清理没有被任何消息引用的聊天媒体。"""
    _require_admin(request)
    if not (data_layer and data_layer.enabled()):
        raise HTTPException(status_code=503, detail="数据库没连上")
    n = data_layer.cleanup_orphan_media(days=max(0, days), do_delete=bool(apply))
    return {"ok": True, "deleted" if apply else "candidates": n, "days": days}

@app.get("/api/chats/{chat_id}/info")
def api_chat_group_info(chat_id: int, request: Request):
    user = _require_user(request)
    _need_db()
    info = data_layer.group_info(chat_id, user["id"])
    if not info:
        raise HTTPException(status_code=403, detail="你不在这个会话里")
    return {"ok": True, "chat": info}


@app.patch("/api/chats/{chat_id}")
def api_chat_rename(chat_id: int, body: GroupTitleBody, request: Request):
    user = _require_user(request)
    _need_db()
    if not data_layer.rename_group(chat_id, user["id"], body.title.strip()):
        raise HTTPException(status_code=403, detail="只有群主能改群名")
    return {"ok": True}


@app.post("/api/chats/{chat_id}/members")
def api_chat_add_members(chat_id: int, body: GroupMembersBody, request: Request):
    user = _require_user(request)
    _need_db()
    found = data_layer.find_users_by_phones(body.member_phones)
    ids = [int(x["id"]) for x in found] + [int(i) for i in (body.member_ids or [])]
    ids = [i for i in ids if i != int(user["id"])]
    if not ids:
        raise HTTPException(status_code=404, detail="没有找到可以拉的人")
    added = data_layer.add_group_members(chat_id, user["id"], ids)
    if added is None:
        raise HTTPException(status_code=403, detail="你不在这个会话里")
    return {"ok": True, "added": added}


@app.delete("/api/chats/{chat_id}/members/{user_id}")
def api_chat_remove_member(chat_id: int, user_id: int, request: Request):
    user = _require_user(request)
    _need_db()
    r = data_layer.remove_group_member(chat_id, user["id"], user_id)
    if r is None:
        raise HTTPException(status_code=403, detail="只有群主能移除成员")
    if not r.get("removed"):
        raise HTTPException(status_code=404, detail="这个人已经不在群里")
    return {"ok": True, **r}


@app.post("/api/chats/{chat_id}/leave")
def api_chat_leave(chat_id: int, request: Request):
    user = _require_user(request)
    _need_db()
    r = data_layer.remove_group_member(chat_id, user["id"], user["id"])
    if r is None:
        raise HTTPException(status_code=403, detail="你不在这个会话里")
    if not r.get("removed"):
        raise HTTPException(status_code=404, detail="你本来就不在群里")
    return {"ok": True, **r}


@app.delete("/api/chats/{chat_id}/messages/{message_id}")
def api_chat_recall(chat_id: int, message_id: int, request: Request):
    user = _require_user(request)
    _need_db()
    status = data_layer.recall_message(message_id, user["id"])
    if status == "gone":
        raise HTTPException(status_code=404, detail="消息不在了")
    if status == "denied":
        raise HTTPException(status_code=403, detail="只能撤回自己两分钟内的消息")
    return {"ok": True}


@app.post("/api/chats/group")
def api_chat_group(body: GroupBody, request: Request):
    user = _require_user(request)
    _need_db()
    found = data_layer.find_users_by_phones(body.member_phones)
    ids = [int(x["id"]) for x in found] + [int(i) for i in (body.member_ids or [])]
    ids = [i for i in ids if i != int(user["id"])]
    if len(ids) < 1:
        raise HTTPException(status_code=404, detail="至少要拉一个已注册的人")
    title = (body.title or "").strip()
    if not title:
        names = [(x.get("nickname") or "用户") for x in found][:3]
        me_name = user.get("nickname") or "我"
        title = "、".join([me_name] + names) + " 的群聊"
    conv = data_layer.create_group(user["id"], title[:40], ids)
    if not conv:
        raise HTTPException(status_code=400, detail="建群失败：至少要有一个人跟你一起")
    return {"ok": True, "chat": {**conv, "display_name": title}}


@app.post("/api/chats/{chat_id}/media")
def api_chat_media_upload(chat_id: int, body: ChatMediaBody, request: Request):
    user = _require_user(request)
    _need_db()
    if body.kind == "image":
        blob, w, h = _decode_photo(body.data, max_side=1280)
        mime = "image/jpeg"
        kind = "image"
    elif body.kind == "voice":
        blob, mime = _decode_voice(body.data, body.mime)
        kind = "voice"
    else:
        raise HTTPException(status_code=400, detail="kind 只能是 image 或 voice")

    # 优先对象存储；没配置/失败时退回数据库 bytea（本地开发不阻塞）
    object_key = None
    if media_store.enabled():
        key = media_store.new_key(chat_id, mime, kind)
        if media_store.put(key, blob, mime):
            object_key = key
    row = data_layer.add_chat_media(
        chat_id, user["id"], kind, mime,
        None if object_key else blob,
        w if kind == "image" else None,
        h if kind == "image" else None,
        max(0, int(body.duration_ms or 0)) if kind == "voice" else None,
        object_key=object_key,
        size_bytes=len(blob) if object_key else None,
    )
    if not row:
        if object_key:
            try:
                media_store.delete(object_key)
            except Exception:  # noqa: BLE001
                pass
        raise HTTPException(status_code=403, detail="你不在这个会话里")
    return {"ok": True, "media": row}


@app.get("/api/chat-media/{media_id}")
def api_chat_media(media_id: int, request: Request, t: str = ""):
    user = _user_soft(request, t)
    if not user:
        raise HTTPException(status_code=401, detail="先登录")
    if not (data_layer and data_layer.enabled()):
        raise HTTPException(status_code=503, detail="数据库没连上")
    row = data_layer.get_chat_media(media_id, user["id"])
    if not row:
        raise HTTPException(status_code=404, detail="没有这张图，或者你不在这个会话里")
    data = None
    if row.get("object_key") and media_store.enabled():
        data = media_store.get(row["object_key"])
    if data is None:
        data = row.get("bytes")
    if isinstance(data, memoryview):
        data = data.tobytes()
    if not data:
        raise HTTPException(status_code=404, detail="这个文件已删除")
    return Response(content=data, media_type=row.get("mime") or "application/octet-stream",
                    headers={"Cache-Control": "private, max-age=86400",
                             "Content-Disposition": "inline",
                             "Content-Length": str(len(data))})


# ---------------- 系统通知 ----------------
@app.get("/api/notifications")
def notifications_list(request: Request, after_id: int = 0, limit: int = 50):
    user = _require_user(request)
    if not (data_layer and data_layer.enabled()):
        return {"ok": True, "items": [], "fallback": True}
    return {"ok": True, "items": data_layer.list_notifications(user["id"], after_id=after_id, limit=limit)}


@app.post("/api/notifications/read")
def notifications_read(request: Request):
    user = _require_user(request)
    _need_db()
    data_layer.mark_notifications_read(user["id"])
    return {"ok": True}


# =====================================================================
# V12.0 房源检索（筛选下推）
# ---------------------------------------------------------------------
# 为什么改：V11 前端一次拉 500 套再本地筛，房源到 5000 套就撑不住，
# 而且"第 3 页"根本不存在。现在条件交给服务端，返回 items + total + facets。
# 纪律：只查 status='active'；单价异常的沉底但仍返回；没有坐标如实标 district。
# =====================================================================
@app.get("/api/listings/search")
def api_listings_search(
    city_code: str = "450100",
    districts: str = "",
    blocks: str = "",
    min_price_wan: Optional[float] = None,
    max_price_wan: Optional[float] = None,
    min_unit_price: Optional[float] = None,
    max_unit_price: Optional[float] = None,
    min_area: Optional[float] = None,
    max_area: Optional[float] = None,
    rooms: str = "",
    rooms_gte: Optional[int] = None,
    house_type: str = "used",
    q: str = "",
    sort: str = "default",
    offset: int = 0,
    limit: int = 20,
    with_facets: bool = True,
    work_lat: Optional[float] = None,
    work_lng: Optional[float] = None,
    budget_wan: float = 0,
):
    """筛选下推：区域/板块/价格/单价/面积/居室/关键词 + 排序 + 分页 + 聚合。

    sort=recommend 时用工作点算通勤 + 离线 POI + 预算匹配，按推荐分排序。
    """
    if ls is None or not (data_layer and data_layer.enabled()):
        return {"ok": False, "reason": "no_db", "items": [], "total": 0,
                "message": "数据库没连上，房源列表暂时不可用（这不是没有房子）。"}
    has_work = work_lat is not None and work_lng is not None
    # 推荐排序没给工作点时，用城市中心兜底，保证 Top 分层一定出得来
    if sort == "recommend" and not has_work:
        work_lat, work_lng = (25.274, 110.290) if city_code == "450300" else (22.817, 108.366)
        has_work = True
    sort_key = sort if (sort in ls.SORTABLE and (sort != "recommend" or has_work)) else "default"
    offset = max(0, int(offset or 0))
    limit = max(1, min(int(limit or 20), ls.MAX_LIMIT))
    cache_key = "search|" + json.dumps({
        "city": city_code, "d": districts, "b": blocks,
        "p": [min_price_wan, max_price_wan], "u": [min_unit_price, max_unit_price],
        "a": [min_area, max_area], "r": rooms, "rg": rooms_gte,
        "h": house_type, "q": q, "s": sort_key, "o": offset, "l": limit,
        "f": bool(with_facets), "w": [work_lat, work_lng], "b": budget_wan,
    }, ensure_ascii=False, sort_keys=True)
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached
    base_kwargs = dict(city_code=city_code or "450100", min_price_wan=min_price_wan,
                       max_price_wan=max_price_wan, min_unit_price=min_unit_price,
                       max_unit_price=max_unit_price, min_area=min_area, max_area=max_area,
                       rooms=[r for r in str(rooms or "").split(",") if r.strip()],
                       rooms_gte=rooms_gte,
                       house_type=house_type, q=q)
    where, params = ls.build_where(districts=districts, blocks=blocks, **base_kwargs)
    try:
        rows = data_layer.search_listings(
            where, params, sort_key, limit, offset,
            work=(work_lat, work_lng) if has_work else None,
            budget_wan=budget_wan,
        )
        if sort_key == "recommend":
            for r in rows:
                sc = r.get("rec_index")
                if sc is None:
                    continue
                sc = float(sc)
                r["rec_index"] = round(sc, 1)
                r["rec_score"] = r["rec_index"]  # 兼容旧字段
                r["rec_stars"] = round(max(0.0, min(5.0, sc / 20.0)), 1)
                total = int(r.get("rec_count") or 0)
                rank = int(r.get("rec_rank") or 0)
                pct = ((rank - 1) / total) if total > 0 else 0.0
                # 金字塔六档：越往下人越多
                tier = 5
                for i, edge in enumerate((0.02, 0.07, 0.17, 0.35, 0.60)):
                    if pct < edge:
                        tier = i
                        break
                r["rec_tier"] = "Top" + str(tier)
        # 列表 SQL 自带 count(*) OVER()，不用第二条查询；空结果时才补一次 count
        total = int(rows[0]["total_count"]) if rows else data_layer.count_listings(where, params)
        facets = {"districts": [], "blocks": []}
        if with_facets and offset == 0:
            # 聚合时故意不吃区域/板块条件：否则用户选了青秀，左栏就只剩青秀
            scope_where, scope_params = ls.build_where(**base_kwargs)
            facets = data_layer.listing_facets(scope_where, scope_params)
    except Exception as e:  # noqa: BLE001
        logging.warning("房源检索失败：%s", e)
        return {"ok": False, "reason": "error", "items": [], "total": 0, "message": str(e)}
    items = [ls.normalize_row(r) for r in rows]
    result = {
        "ok": True,
        "items": items, "total": total, "offset": offset, "limit": limit,
        "has_more": offset + len(items) < total,
        "sort": sort_key,
        "facets": facets,
        "applied": {"districts": [x for x in str(districts or "").split(",") if x],
                    "blocks": [x for x in str(blocks or "").split(",") if x],
                    "house_type": house_type},
        "note": "价格是挂牌价（不是成交价）；坐标只到区/板块的会标区位中心近似。",
    }
    return _cache_set(cache_key, result, ttl=25)


@app.get("/api/listings/facets")
def api_listings_facets(
    city_code: str = "450100",
    districts: str = "",
    blocks: str = "",
    min_price_wan: Optional[float] = None,
    max_price_wan: Optional[float] = None,
    min_unit_price: Optional[float] = None,
    max_unit_price: Optional[float] = None,
    min_area: Optional[float] = None,
    max_area: Optional[float] = None,
    rooms: str = "",
    rooms_gte: Optional[int] = None,
    house_type: str = "used",
    q: str = "",
):
    """区域/板块聚合单独一条：首屏列表不再等它，打开筛选面板前再取。

    聚合故意不吃 districts/blocks —— 否则选了青秀，左栏只剩青秀。
    """
    if ls is None or not (data_layer and data_layer.enabled()):
        return {"ok": False, "reason": "no_db", "facets": {"districts": [], "blocks": []}}
    fkey = "facets|" + json.dumps({
        "city": city_code, "p": [min_price_wan, max_price_wan],
        "u": [min_unit_price, max_unit_price], "a": [min_area, max_area],
        "r": rooms, "rg": rooms_gte, "h": house_type, "q": q,
    }, ensure_ascii=False, sort_keys=True)
    cached = _cache_get(fkey)
    if cached is not None:
        return cached
    where, params = ls.build_where(
        city_code=city_code or "450100",
        districts=None, blocks=None,
        min_price_wan=min_price_wan, max_price_wan=max_price_wan,
        min_unit_price=min_unit_price, max_unit_price=max_unit_price,
        min_area=min_area, max_area=max_area,
        rooms=[r for r in str(rooms or "").split(",") if r.strip()],
        rooms_gte=rooms_gte, house_type=house_type, q=q,
    )
    try:
        return _cache_set(fkey, {"ok": True, "facets": data_layer.listing_facets(where, params)}, ttl=60)
    except Exception as e:  # noqa: BLE001
        logging.warning("房源聚合失败：%s", e)
        return {"ok": False, "reason": "error", "message": str(e),
                "facets": {"districts": [], "blocks": []}}


@app.get("/api/listings/{listing_id}")
def api_listing_detail(listing_id: int):
    """房源详情：单套字段 + 照片 + 周边（预采的 8 类）+ 经纪人。"""
    if not (data_layer and data_layer.enabled()):
        return {"ok": False, "reason": "no_db", "message": "数据库没连上"}
    try:
        row = data_layer.listing_detail(listing_id)
    except Exception as e:  # noqa: BLE001
        logging.warning("房源详情读取失败：%s", e)
        return {"ok": False, "reason": "error", "message": str(e)}
    if not row or row.get("status") != "active":
        raise HTTPException(status_code=404, detail="这套房不在了（可能已下架或已售）")
    item = ls.normalize_row(row)
    item["photos"] = data_layer.listing_photos(listing_id)
    item["amenities"] = {"scores": row.get("amenity_scores") or {}, "data": None}
    item["agent"] = None
    if row.get("agent_id"):
        try:
            agent = sales_db.get_agent(int(row["agent_id"])) if sales_db else None
            item["agent"] = sales_db.public_agent(agent) if agent else None
        except Exception:  # noqa: BLE001
            item["agent"] = None
    return {"ok": True, "item": item,
            "note": "面积是建筑面积；价格是挂牌价；周边是直线距离，不是步行时间。"}


@app.get("/api/photos/{photo_id}")
def api_photo(photo_id: int):
    """照片直接从库里吐，带长缓存（照片不可变）。"""
    if not (data_layer and data_layer.enabled()):
        raise HTTPException(status_code=503, detail="数据库没连上")
    row = data_layer.photo_blob(photo_id)
    if not row:
        raise HTTPException(status_code=404, detail="照片不存在")
    data = row.get("data")
    if isinstance(data, memoryview):
        data = data.tobytes()
    return Response(content=data, media_type=row.get("mime") or "image/jpeg",
                    headers={"Cache-Control": "public, max-age=31536000, immutable",
                             "Content-Disposition": "inline"})


@app.post("/api/listings/{listing_id}/contact")
def api_listing_contact(listing_id: int, request: Request):
    """从房源详情联系经纪人：开一个真实的一对一会话，不做假客服。"""
    user = _require_user(request)
    _need_db()
    row = data_layer.listing_detail(listing_id)
    if not row or row.get("status") != "active":
        raise HTTPException(status_code=404, detail="这套房不在了")
    agent_id = row.get("agent_id")
    peer_name = row.get("agent_name") or "经纪人"
    peer_company = row.get("agent_company") or ""
    if not agent_id:
        platform = data_layer.platform_contact_user()
        if not platform:
            raise HTTPException(status_code=503, detail="平台客服还没配置")
        agent_id = platform["id"]
        peer_name = platform.get("nickname") or "平台顾问"
        peer_company = "经纬置业 · 平台顾问"
    if int(agent_id) == int(user["id"]):
        raise HTTPException(status_code=400, detail="这是你自己发布的房源")
    conv = data_layer.open_conversation(user["id"], int(agent_id))
    if not conv:
        raise HTTPException(status_code=500, detail="会话创建失败")
    # 让经纪人收到一条系统通知：聊天不点开也能知道有人来问
    try:
        data_layer.add_notification(
            int(agent_id), "有人咨询房源",
            "用户对「" + str(row.get("community") or "这套房") + "」发起了咨询，去「消息」里回复。")
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "chat_id": conv["id"],
            "peer": {"id": int(agent_id), "nickname": peer_name,
                     "company": peer_company},
            "hint": "发第一条消息时把小区和总价写上，经纪人回得更快。"}


# =====================================================================
# V12.0 销售入口（谁想在这里卖房，谁自己上传；平台只审核）
# ---------------------------------------------------------------------
class AgentApplyBody(BaseModel):
    display_name: str = Field(min_length=1, max_length=20)
    real_name: str = Field(default="", max_length=20)
    company: str = Field(default="", max_length=60)
    license_no: str = Field(default="", max_length=40)
    city_code: str = Field(default="450100", min_length=6, max_length=6)
    service_areas: List[str] = Field(default_factory=list)
    bio: str = Field(default="", max_length=300)
    contact_phone: str = Field(default="", max_length=20)


class AgentReviewBody(BaseModel):
    action: str = Field(pattern="^(approve|reject|suspend)$")
    note: str = Field(default="", max_length=200)


class ListingReviewBody(BaseModel):
    action: str = Field(pattern="^(approve|reject|hide)$")
    note: str = Field(default="", max_length=200)


class ListingFormBody(BaseModel):
    community: str = Field(min_length=1, max_length=40)
    title: str = Field(default="", max_length=80)
    description: str = Field(default="", max_length=1000)
    district_text: str = Field(default="", max_length=12)
    block: str = Field(default="", max_length=20)
    total_price_wan: float = Field(gt=3, le=5000)
    area_sqm: float = Field(gt=8, le=2000)
    bedrooms: Optional[int] = Field(default=None, ge=0, le=9)
    living_rooms: Optional[int] = Field(default=None, ge=0, le=5)
    bathrooms: Optional[int] = Field(default=None, ge=0, le=5)
    orientation: str = Field(default="", max_length=10)
    floor: str = Field(default="", max_length=12)
    total_floors: Optional[int] = Field(default=None, ge=1, le=120)
    built_year: Optional[int] = Field(default=None, ge=1900, le=2035)
    elevator: Optional[bool] = None
    tags: List[str] = Field(default_factory=list, max_length=8)
    lat: Optional[float] = Field(default=None, ge=-90, le=90)
    lng: Optional[float] = Field(default=None, ge=-180, le=180)


class PhotoUploadBody(BaseModel):
    image: str = Field(min_length=32, description="data:image/jpeg;base64,... 或纯 base64")


class OpenChatWithBody(BaseModel):
    listing_id: int


def _is_admin(user: dict) -> bool:
    if (user.get("role") or "") == "admin":
        return True
    phones = {p.strip() for p in (os.getenv("ADMIN_PHONES") or "").split(",") if p.strip()}
    return bool(user.get("phone") and user["phone"] in phones)


def _require_admin(request: Request) -> dict:
    user = _require_user(request)
    if not _is_admin(user):
        raise HTTPException(status_code=403, detail="需要平台管理员权限")
    return user


def _require_active_agent(request: Request) -> dict:
    user = _require_user(request)
    if sales_db is None:
        raise HTTPException(status_code=503, detail="销售模块未加载")
    agent = sales_db.get_agent(user["id"])
    if not agent:
        raise HTTPException(status_code=403, detail="先申请成为销售（我的 → 销售中心）")
    if agent.get("status") != "active":
        raise HTTPException(status_code=403, detail="销售资料还在审核中（或已被停用）")
    return user


DISTRICT_IDS = {"青秀区": 70, "西乡塘区": 71, "江南区": 72, "兴宁区": 73,
                "良庆区": 74, "邕宁区": 75, "武鸣区": 76}


def _listing_form_to_row(d: ListingFormBody) -> dict:
    return {
        "city_code": "450100",
        "district_id": DISTRICT_IDS.get(d.district_text),
        "district_text": d.district_text or None,
        "block": d.block or None,
        "community": d.community.strip(),
        "title": d.title.strip() or (d.community.strip() + " " + str(int(d.area_sqm)) + "㎡"),
        "description": d.description.strip(),
        "total_price": round(d.total_price_wan * 10000.0, 2),
        "area_sqm": round(d.area_sqm, 2),
        "bedrooms": d.bedrooms, "living_rooms": d.living_rooms, "bathrooms": d.bathrooms,
        "orientation": d.orientation or None,
        "floor": d.floor or None, "total_floors": d.total_floors,
        "built_year": d.built_year, "elevator": d.elevator,
        "tags": [t.strip()[:10] for t in (d.tags or []) if t.strip()][:8],
        "lat": d.lat, "lng": d.lng,
    }


@app.get("/api/agents/me")
def agent_me(request: Request):
    user = _require_user(request)
    if sales_db is None:
        return {"ok": False, "reason": "module_missing"}
    agent = sales_db.get_agent(user["id"])
    return {"ok": True, "agent": agent, "public": sales_db.public_agent(agent),
            "role": user.get("role") or "user",
            "is_admin": _is_admin(user)}


@app.post("/api/agents/apply")
def agent_apply(body: AgentApplyBody, request: Request):
    user = _require_user(request)
    _need_db()
    if sales_db is None:
        raise HTTPException(status_code=503, detail="销售模块未加载")
    row = sales_db.apply_agent(user["id"], body.model_dump())
    return {"ok": True, "agent": row,
            "message": "申请已提交。审核通过后就能上传房源；在那之前可以先写好资料。"}


@app.get("/api/sales/listings")
def sales_listings(request: Request):
    agent = _require_active_agent(request)
    items = sales_db.my_listings(agent["id"])
    quota = 30
    try:
        a = sales_db.get_agent(agent["id"])
        quota = int((a or {}).get("listings_quota") or 30)
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "items": items, "quota": quota,
            "active": sum(1 for x in items if x.get("status") == "active")}


@app.get("/api/sales/listings/{listing_id}")
def sales_get_listing(listing_id: int, request: Request):
    """销售编辑页用：本人房源 + 照片（待审状态也能看，公开详情接口不会给）。"""
    agent = _require_active_agent(request)
    item = sales_db.get_listing_full(listing_id)
    if not item or int(item.get("agent_id") or 0) != int(agent["id"]):
        raise HTTPException(status_code=404, detail="找不到这套房，或者不是你发布的")
    item["photos"] = sales_db.photos_of(listing_id)
    return {"ok": True, "item": item}


@app.post("/api/sales/listings")
def sales_create_listing(body: ListingFormBody, request: Request):
    agent = _require_active_agent(request)
    row = _listing_form_to_row(body)
    if sales_db.active_listing_count(agent["id"]) >= 30:
        raise HTTPException(status_code=400, detail="在售房源到 30 套了，先下架几套再传")
    if row["lat"] is not None and row["lng"] is None or row["lat"] is None and row["lng"] is not None:
        raise HTTPException(status_code=400, detail="经纬度要成对填，或者都不填（按板块近似）")
    if row["lat"] is not None and not (21.5 <= row["lat"] <= 24.5 and 106.5 <= row["lng"] <= 110.5):
        raise HTTPException(status_code=400, detail="坐标不在南宁范围内，检查一下是不是粘贴错了")
    item = sales_db.create_listing(agent["id"], row)
    if not item:
        raise HTTPException(status_code=500, detail="保存失败，稍后再试")
    return {"ok": True, "item": item,
            "next": "上传照片后点「提交审核」；审核通过才会出现在买家列表里。"}


@app.patch("/api/sales/listings/{listing_id}")
def sales_update_listing(listing_id: int, body: ListingFormBody, request: Request):
    agent = _require_active_agent(request)
    row = _listing_form_to_row(body)
    item = sales_db.update_listing(listing_id, agent["id"], row)
    if not item:
        raise HTTPException(status_code=404, detail="找不到这套房，或者不是你发布的")
    return {"ok": True, "item": item, "message": "已保存，状态回到待审核。"}


@app.delete("/api/sales/listings/{listing_id}")
def sales_delete_listing(listing_id: int, request: Request):
    agent = _require_active_agent(request)
    if not sales_db.delete_listing(listing_id, agent["id"]):
        raise HTTPException(status_code=404, detail="找不到这套房")
    return {"ok": True}


@app.post("/api/sales/listings/{listing_id}/submit")
def sales_submit_listing(listing_id: int, request: Request):
    agent = _require_active_agent(request)
    status = sales_db.submit_listing(listing_id, agent["id"])
    if status == "not_found":
        raise HTTPException(status_code=404, detail="找不到这套房")
    if status == "empty":
        raise HTTPException(status_code=400, detail="至少传一张照片再提交——买家点进来不能只有文字")
    return {"ok": True, "message": "已提交审核，一般当天处理。"}


def _decode_photo(data_url: str, max_side: int = 1280) -> tuple[bytes, int, int]:
    """把 dataURL / base64 解成统一 JPEG：去 EXIF、限宽 1280、压到 800KB 以内。

    为什么在服务端做：客户端可以伪造任何尺寸；照片里也可能带手机定位 EXIF。
    不重新编码就等于把用户的隐私原样发出去。
    """
    raw = data_url.strip()
    if raw.startswith("data:"):
        try:
            raw = raw.split(",", 1)[1]
        except IndexError:
            raise HTTPException(status_code=400, detail="图片格式不对")
    try:
        blob = base64.b64decode(raw, validate=True)
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="图片解码失败")
    if len(blob) > 8 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="图片太大（>8MB），先在手机相册里压一下")
    try:
        from PIL import Image, ImageOps
    except ImportError:
        raise HTTPException(status_code=503, detail="服务端缺少 Pillow，暂时不能收图")
    try:
        im = Image.open(io.BytesIO(blob))
        im = ImageOps.exif_transpose(im)
        im = im.convert("RGB")
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="这不是一张能打开的图片")
    if max(im.size) > max_side:
        im.thumbnail((max_side, max_side), Image.LANCZOS)
    out = io.BytesIO()
    quality = 82
    while True:
        out.seek(0)
        out.truncate()
        im.save(out, format="JPEG", quality=quality, optimize=True)
        if out.tell() <= 800 * 1024 or quality <= 50:
            break
        quality -= 8
    return out.getvalue(), im.width, im.height

_ALLOWED_AUDIO = ("audio/webm", "audio/mp4", "audio/ogg", "audio/mpeg", "audio/wav", "audio/x-wav")


def _decode_voice(data_url: str, mime_hint: str = "") -> tuple[bytes, str]:
    """语音：只收浏览器能录的几种格式，单条上限 2MB（约 2 分钟）。"""
    raw = (data_url or "").strip()
    mime = (mime_hint or "").strip().lower().split(";")[0].strip()
    if raw.startswith("data:"):
        head, _, raw = raw.partition(",")
        if not mime:
            mime = head[5:].split(";")[0].strip().lower()
    if mime not in _ALLOWED_AUDIO:
        mime = "audio/webm"
    try:
        blob = base64.b64decode(raw, validate=True)
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="语音解码失败")
    if len(blob) > 2 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="语音太长了，控制在 2 分钟以内")
    if len(blob) < 100:
        raise HTTPException(status_code=400, detail="这段语音是空的")
    return blob, mime



@app.post("/api/sales/listings/{listing_id}/photos")
def sales_upload_photo(listing_id: int, body: PhotoUploadBody, request: Request):
    agent = _require_active_agent(request)
    photos = sales_db.photos_of(listing_id)
    if len(photos) >= 8:
        raise HTTPException(status_code=400, detail="一套房最多 8 张照片，先删一张")
    jpeg, w, h = _decode_photo(body.image)
    item = sales_db.add_photo(listing_id, agent["id"], jpeg, w, h)
    if not item:
        raise HTTPException(status_code=404, detail="找不到这套房，或者不是你发布的")
    return {"ok": True, "photo": item, "count": len(photos) + 1}


@app.delete("/api/sales/photos/{photo_id}")
def sales_delete_photo(photo_id: int, request: Request):
    agent = _require_active_agent(request)
    if not sales_db.delete_photo(photo_id, agent["id"]):
        raise HTTPException(status_code=404, detail="找不到这张照片")
    return {"ok": True}


@app.get("/api/admin/summary")
def admin_summary(request: Request):
    _require_admin(request)
    if sales_db is None:
        return {"ok": False, "reason": "module_missing"}
    return {"ok": True, **sales_db.admin_summary()}


@app.get("/api/admin/listings")
def admin_listings(request: Request, status: str = "pending", limit: int = 50):
    _require_admin(request)
    if sales_db is None:
        raise HTTPException(status_code=503, detail="销售模块未加载")
    if status == "pending":
        return {"ok": True, "items": sales_db.pending_listings(limit)}
    if status == "active":
        rows = data_layer.search_listings("l.status = 'active' AND l.source_kind = 'agent'", {},
                                          "newest", int(limit), 0)
        return {"ok": True, "items": rows}
    return {"ok": True, "items": []}


@app.post("/api/admin/listings/{listing_id}/review")
def admin_review_listing(listing_id: int, body: ListingReviewBody, request: Request):
    admin = _require_admin(request)
    if not sales_db.review_listing(listing_id, body.action, body.note, admin["id"]):
        raise HTTPException(status_code=404, detail="找不到这套房")
    try:
        row = sales_db.get_listing_full(listing_id) or {}
        if row.get("agent_id"):
            name = row.get("community") or "这套房"
            if body.action == "approve":
                title, body_text = "房源审核通过", "「%s」已经上架，买家可以搜到、可以联系你。" % name
            else:
                title = "房源审核未通过"
                body_text = "「%s」被驳回：%s。改完可以重新提交。" % (name, body.note or "资料不完整")
            data_layer.add_notification(int(row["agent_id"]), title, body_text)
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True}


@app.get("/api/admin/agents")
def admin_agents(request: Request, status: str = "pending", limit: int = 50):
    _require_admin(request)
    if sales_db is None:
        raise HTTPException(status_code=503, detail="销售模块未加载")
    rows = sales_db.list_agents(status, limit)
    for r in rows:
        r["phone_masked"] = sms.mask_phone(r.get("phone") or "")
        r.pop("phone", None)
    return {"ok": True, "items": rows}


@app.post("/api/admin/agents/{user_id}/review")
def admin_review_agent(user_id: int, body: AgentReviewBody, request: Request):
    admin = _require_admin(request)
    if not sales_db.review_agent(user_id, body.action, body.note, admin["id"]):
        raise HTTPException(status_code=404, detail="找不到这个销售申请")
    try:
        if body.action == "approve":
            data_layer.add_notification(
                int(user_id), "销售资料已通过",
                "你现在可以上传房源了：我的 → 销售中心 → 上传房源。照片至少一张，提交后等平台审核。")
        else:
            data_layer.add_notification(
                int(user_id), "销售资料未通过",
                "平台备注：" + (body.note or "资料无法核实") + "。可以在销售中心修改后重新提交。")
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True}


@app.get("/api/auth/sms/status")
def auth_sms_status():
    """给前端/运维看的短信通道状态：配了没有、走哪条路、还缺什么。"""
    p = sms.provider()
    tips = {
        "none": "未配置。个人可先走阿里云「短信认证」（免资质、免签名模板）："
                "设置 SMS_PROVIDER=aliyun_pnvs + ALIYUN_PNVS_* 四个环境变量。",
        "dev": "开发模式：不真发短信。上线前必须换成真实通道。",
        "aliyun_pnvs": "阿里云短信认证（个人可用，预置签名模板）。",
        "smsbao": "短信宝（公共签名，个人可开）。",
        "webhook": "自建中转：任何服务商都能接进来。",
    }
    return {"ok": True, "provider": p, "configured": sms.configured(),
            "dev_code_allowed": sms.allow_dev_code(), "tip": tips.get(p, "未知通道")}


if __name__ == "__main__":

    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8000)


















"""野人规则选股 + 模拟盘（页面 /yeren-sim 的数据与执行层）。

规则唯一来源：
  - openspec/quanneng-yeren-trading-notes.md（野人原话，B1-B9 / S1-S7）
  - openspec/yeren-sim-rules.md（本页落地口径与变更登记表）

铁律（用户 2026-12-17 确认）：本页任何一条规则都必须能追溯到野人原话；
禁止自造指标、禁止自造阈值。只允许两类量化：
  1) 野人自己说过的数字：「晋级率低至个位数」「常备仓位 20%~30%」；
  2) 客观市场事实与相对比较：涨停/炸板/回封/封单、今日量 vs 昨日量、增/减。

硬约束（AGENTS §1/§5/§7）：
- 盘中判断只用「现价 / 当前涨跌幅」（热榜与腾讯实时值），绝不用未收盘的当日收盘价；
- 历史日线只用已收盘交易日；「近 5 日涨停」等只用已收盘数据；
- 不复权日线，与 server/stock_daily.py 同口径；
- 模拟盘（虚拟 10 万），真实下单无授权、不可行；
- 数据不入库（data/yeren-sim.json 活数据），不参与任何既有信号计算。
"""
from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from typing import Any

from . import paths
from .realtime import CN, trading_session

# ---------------- 配置（每条都标注出处，见 openspec/yeren-sim-rules.md）----------------
INITIAL_CASH = 100_000.0
# 同时持仓上限：野人未给数量；此为用户 2026-12-17 确认的仓位口径（聚焦核心，不铺票）。
MAX_POSITIONS = 5
# B-IN1 试仓：野人「常备仓位 20%~30%」，取区间上限。
TRY_POS_PCT = 0.30
# S6 退潮空仓：野人「晋级率低至个位数」——个位数即 <10%，为原话给定的数字。
RETREAT_PROMOTE_PCT = 10.0
FEE_RATE = 0.0003            # 万三手续费（模拟）
STATE_FILE = paths.DATA / "yeren-sim.json"
LIMIT_CYCLE_FILE = paths.DATA / "limit-cycle.json"
CALENDAR_FILE = paths.DATA / "raw" / "trade-calendar.json"

_lock = threading.RLock()
_daily_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_DAILY_TTL = 300  # 日线缓存 5 分钟
_hot_cache: tuple[float, list[dict[str, Any]]] | None = None
_HOT_TTL = 45  # 热榜缓存 45 秒（刷新间隔 2 分钟）
_pool_cache: tuple[float, dict[str, Any]] | None = None
_POOL_TTL = 60  # 股池缓存 60 秒


# ---------------- 工具 ----------------
def _now_iso() -> str:
    return datetime.now(CN).isoformat(timespec="seconds")


def _load_state() -> dict[str, Any]:
    default = {
        "data_state": "ready",
        "as_of": None,
        "updated_at": None,
        "cash": INITIAL_CASH,
        "initial_cash": INITIAL_CASH,
        "positions": {},       # code -> {name, qty, cost, last, entry_rule, entry_low, last_seal}
        "trades": [],          # 每笔买卖
        "realized_pnl": 0.0,
        "session_date": None,
    }
    if not STATE_FILE.exists():
        return default
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return default
        for key, val in default.items():
            data.setdefault(key, val)
        return data
    except (OSError, ValueError):
        return default


def _save_state(state: dict[str, Any]) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)


def _is_gem(code: str) -> bool:
    """创业板(30/31) / 科创板(68) / 北交所(4/8)：交易所异常波动口径 30%。"""
    return code.startswith(("30", "31", "68", "4", "8"))


def _code6(raw: str) -> str:
    """把 SZ002467 / 002467 统一成 6 位代码。"""
    digits = "".join(ch for ch in str(raw) if ch.isdigit())
    return digits[-6:] if len(digits) >= 6 else digits


def _to_float(raw: Any) -> float | None:
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _prev_trading_day(today: str) -> str | None:
    """交易日历里今天之前最近的一个交易日。"""
    try:
        payload = json.loads(CALENDAR_FILE.read_text(encoding="utf-8"))
        dates = payload.get("dates") or []
    except (OSError, ValueError):
        return None
    eligible = [str(d)[:10] for d in dates if str(d)[:10] < today]
    return eligible[-1] if eligible else None


# ---------------- 数据抓取：热榜 ----------------
# 同花顺 App「热榜 → 热股 → 大家都在看」前100（用户 2026-12-17 指定口径，
# 与 App 内榜单逐名一致：order=名次、rate=热度值、tag.concept_tag=概念标签）。
THS_HOT_URL = "https://dq.10jqka.com.cn/fuyao/hot_list_data/out/hot_list/v1/stock"
THS_HOT_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/120.0 Mobile Safari/537.36"),
    "Referer": "https://eq.10jqka.com.cn/",
}
TENCENT_QUOTE_URL = "https://qt.gtimg.cn/q="


def _tencent_symbol(code: str) -> str:
    """6 位代码 → 腾讯行情前缀代码（沪 sh / 深 sz / 北 bj）。"""
    if code.startswith(("6", "9", "5")):
        return "sh" + code
    if code.startswith(("4", "8")):
        return "bj" + code
    return "sz" + code


def _fill_realtime(rows: list[dict[str, Any]]) -> None:
    """用腾讯实时行情补现价/涨跌幅/昨收/最高价/成交量。

    同花顺热股榜只给热度值与涨跌幅，没有价格字段，故补这一层：
    现价 → 成交价与 B3「0 轴」判断；昨收 → 0 轴；最高价 → S1「冲高回落」；
    成交量 → B5「增量资金」（今日量 vs 昨日量）。逐批 50 只请求。
    补齐失败的股票 price=0：不参与涨停判据与买入，保留热榜涨跌幅不影响排名口径。
    """
    import requests

    codes = [r["code"] for r in rows]
    by_code = {r["code"]: r for r in rows}
    for i in range(0, len(codes), 50):
        chunk = codes[i:i + 50]
        try:
            resp = requests.get(
                TENCENT_QUOTE_URL + ",".join(_tencent_symbol(c) for c in chunk), timeout=10)
            resp.raise_for_status()
            resp.encoding = "gbk"
        except Exception:  # noqa: BLE001  现价补齐失败不影响热榜排名口径
            continue
        for line in resp.text.strip().split(";"):
            fields = line.strip().split("~")
            if len(fields) < 38:
                continue
            target = by_code.get(_code6(fields[2]))
            if target is None:
                continue
            try:
                price = float(fields[3] or 0)
                pct = float(fields[32] or 0)
            except ValueError:
                continue
            if price <= 0:
                continue
            target["price"] = price
            target["pct"] = pct
            target["change"] = round(price - price / (1 + pct / 100), 3)
            target["prev_close"] = float(fields[4] or 0)      # 0 轴
            target["high"] = float(fields[33] or 0)           # 当日最高（S1 冲高回落）
            target["low"] = float(fields[34] or 0)            # 当日最低（S7 模式止损位）
            target["volume"] = float(fields[36] or 0)         # 当日成交量（手）


def _fetch_ths_hot() -> list[dict[str, Any]]:
    """同花顺「大家都在看」热股榜前100（App 默认 1 小时榜，YEREN_HOT_TYPE=day 可切 24 小时榜）。"""
    import os
    import requests

    hot_type = os.environ.get("YEREN_HOT_TYPE", "hour").strip().lower()
    resp = requests.get(
        THS_HOT_URL,
        params={"stock_type": "a", "type": hot_type, "list_type": "normal"},
        headers=THS_HOT_HEADERS, timeout=10,
    )
    resp.raise_for_status()
    data = resp.json().get("data") or {}
    items = data.get("stock_list") or []
    rows: list[dict[str, Any]] = []
    for idx, it in enumerate(items, 1):
        code = _code6(it.get("code"))
        if not code:
            continue
        tag = it.get("tag") or {}
        concepts = [str(c) for c in (tag.get("concept_tag") or []) if c]
        rows.append({
            "rank": int(it.get("order") or idx),
            "code": code,
            "name": str(it.get("name") or ""),
            "price": 0.0,
            "change": 0.0,
            "pct": _to_float(it.get("rise_and_fall")) or 0.0,
            "prev_close": 0.0,
            "high": 0.0,
            "low": 0.0,
            "volume": 0.0,
            "heat": _to_float(it.get("rate")),
            "industry": " · ".join(concepts[:2]),
            "source": "ths-hot",
        })
    rows.sort(key=lambda r: r["rank"])
    _fill_realtime(rows)
    return rows


def _fetch_em_hot() -> list[dict[str, Any]]:
    """东财人气榜（降级源；本机 push2 常限流）。"""
    import akshare as ak

    df = ak.stock_hot_rank_em()
    rows: list[dict[str, Any]] = []
    for _, r in df.iterrows():
        try:
            rows.append({
                "rank": int(r["当前排名"]),
                "code": _code6(str(r["代码"])),
                "name": str(r["股票名称"]),
                "price": float(r["最新价"]),
                "change": float(r["涨跌额"]),
                "pct": float(r["涨跌幅"]),
                "prev_close": 0.0,
                "high": 0.0,
                "low": 0.0,
                "volume": 0.0,
                "heat": None,
                "industry": "",
                "source": "em",
            })
        except (TypeError, ValueError):
            continue
    return rows


def _fetch_hot_rank() -> list[dict[str, Any]]:
    """热榜前100。

    主源：同花顺「热榜 → 热股 → 大家都在看」前100（与 App 榜单逐名一致），
          现价等价格字段用腾讯实时行情补齐。
    降级：东财人气榜 stock_hot_rank_em（同为人气排名语义，本机 push2 常限流）；
          设环境变量 YEREN_HOT_SOURCE=em 可强制走东财。
    两源都失败才抛异常。榜单排名只做展示，不作任何买入判据。
    45 秒短缓存，避免手动+自动刷新重叠时重复请求。
    """
    global _hot_cache
    now = time.time()
    if _hot_cache and now - _hot_cache[0] < _HOT_TTL:
        return _hot_cache[1]
    import os

    source = os.environ.get("YEREN_HOT_SOURCE", "ths").strip().lower()
    order = ("em", "ths") if source == "em" else ("ths", "em")
    last_err: Exception | None = None

    for src in order:
        try:
            rows = _fetch_ths_hot() if src == "ths" else _fetch_em_hot()
        except Exception as exc:  # noqa: BLE001  换源继续
            last_err = exc
            continue
        if rows:
            _hot_cache = (now, rows[:100])
            return rows[:100]
    raise RuntimeError(f"热榜所有数据源均失败：{type(last_err).__name__}: {last_err}")


# ---------------- 数据抓取：股池（涨停 / 炸板 / 跌停）----------------
def _seal_time(raw: Any) -> str | None:
    """封板时间 093215 → 09:32。"""
    text = str(raw).strip()
    if len(text) == 6 and text.isdigit():
        return f"{text[:2]}:{text[2:4]}"
    return text[:5] if text and text.lower() != "nan" else None


def _pool_frame(fn, day: str | None):
    """东财股池单日拉取；失败/空返回 None（不补 0、不插值）。"""
    if not day:
        return None
    try:
        df = fn(date=day.replace("-", ""))
    except Exception:  # noqa: BLE001  股池失败交由调用方按缺失处理
        return None
    if df is None or getattr(df, "empty", True):
        return None
    return df


def _pools_snapshot() -> dict[str, Any]:
    """当日股池快照（野人「四问」与 B2/B3 的原料，全部为收盘封板口径的客观事实）。

    今日：涨停池 / 炸板池 / 跌停池；昨日：涨停池（含昨日连板数）/ 炸板池 / 跌停池。
    晋级率（当日口径）= 昨日 2 板个股中今日仍在涨停池的家数 / 昨日至 2 板总家数，
    与野人 3.3 实例（11-20 涨停 28、跌停 58、连板 2、晋级率 8.7%）同口径。
    任一接口失败即对应池为空、计数为 None，绝不补 0 或插值。
    60 秒缓存（刷新间隔 2 分钟）。
    """
    global _pool_cache
    now = time.time()
    if _pool_cache and now - _pool_cache[0] < _POOL_TTL:
        return _pool_cache[1]
    import akshare as ak

    today = datetime.now(CN).date().isoformat()
    prev = _prev_trading_day(today)
    snap: dict[str, Any] = {
        "data_state": "ready", "as_of": _now_iso(), "today": today, "prev": prev,
        "zt": {},          # code -> {boards, name, seal, open_times, first_seal, sector, price}
        "zb": set(),       # 今日炸板
        "zb_prev": set(),  # 昨日炸板
        "zt_prev": {},     # code -> 昨日连板数
        "dt": set(),       # 今日跌停
        "dt_prev": set(),  # 昨日跌停
        "zt_count": None, "lb_count": None, "max_board": None,
        "zt_prev_count": None, "lb_prev_count": None, "dt_prev_count": None,
        "promote_rate": None, "promote_sample": None,
        "missing": [],
    }

    zt_df = _pool_frame(ak.stock_zt_pool_em, today)
    if zt_df is None:
        snap["missing"].append("今日涨停池")
    else:
        for _, r in zt_df.iterrows():
            code = _code6(str(r["代码"]))
            if not code:
                continue
            boards = int(r["连板数"]) if _to_float(r.get("连板数")) else 1
            snap["zt"][code] = {
                "name": str(r.get("名称") or ""),
                "boards": boards,
                "seal": _to_float(r.get("封板资金")) or 0.0,
                "open_times": int(_to_float(r.get("炸板次数")) or 0),
                "first_seal": _seal_time(r.get("首次封板时间")),
                "sector": str(r.get("所属行业") or ""),
                "price": _to_float(r.get("最新价")) or 0.0,
            }
        snap["zt_count"] = len(snap["zt"])
        snap["lb_count"] = sum(1 for v in snap["zt"].values() if v["boards"] >= 2)
        snap["max_board"] = max((v["boards"] for v in snap["zt"].values()), default=0)

    zb_df = _pool_frame(ak.stock_zt_pool_zbgc_em, today)
    if zb_df is None:
        snap["missing"].append("今日炸板池")
    else:
        snap["zb"] = {_code6(str(c)) for c in zb_df["代码"]}

    dt_df = _pool_frame(ak.stock_zt_pool_dtgc_em, today)
    if dt_df is None:
        snap["missing"].append("今日跌停池")
    else:
        snap["dt"] = {_code6(str(c)) for c in dt_df["代码"]}

    prev_zt_df = _pool_frame(ak.stock_zt_pool_previous_em, today)
    if prev_zt_df is None:
        snap["missing"].append("昨日涨停池")
    else:
        for _, r in prev_zt_df.iterrows():
            code = _code6(str(r["代码"]))
            if not code:
                continue
            snap["zt_prev"][code] = int(_to_float(r.get("昨日连板数")) or 1)
        snap["zt_prev_count"] = len(snap["zt_prev"])
        snap["lb_prev_count"] = sum(1 for v in snap["zt_prev"].values() if v >= 2)
        two_plus = [c for c, v in snap["zt_prev"].items() if v == 2]
        if two_plus:
            hit = sum(1 for c in two_plus if c in snap["zt"])
            snap["promote_rate"] = round(hit / len(two_plus) * 100, 1)
            snap["promote_sample"] = len(two_plus)

    zb_prev_df = _pool_frame(ak.stock_zt_pool_zbgc_em, prev)
    if zb_prev_df is None:
        snap["missing"].append("昨日炸板池")
    else:
        snap["zb_prev"] = {_code6(str(c)) for c in zb_prev_df["代码"]}

    dt_prev_df = _pool_frame(ak.stock_zt_pool_dtgc_em, prev)
    if dt_prev_df is None:
        snap["missing"].append("昨日跌停池")
    else:
        snap["dt_prev"] = {_code6(str(c)) for c in dt_prev_df["代码"]}
        snap["dt_prev_count"] = len(snap["dt_prev"])

    _pool_cache = (now, snap)
    return snap


def _fetch_daily(code: str) -> list[dict[str, Any]]:
    """不复权日线（新浪源），只返回已收盘交易日，最近 60 根。失败返回 []。
    进程内 5 分钟 TTL 缓存，避免同一轮/相邻刷新重复请求。"""
    now = time.time()
    cached = _daily_cache.get(code)
    if cached and now - cached[0] < _DAILY_TTL:
        return cached[1]
    from .stock_daily import load_daily

    payload = load_daily(code)
    points = payload.get("points") or []
    # 只保留已收盘日：stock_daily 截止今日，但盘中当日那根未收盘，需剔除
    today = datetime.now(CN).date().isoformat()
    closed = [p for p in points if str(p.get("date", ""))[:10] < today]
    if closed:  # 失败空结果不缓存，便于重试
        _daily_cache[code] = (now, closed)
    return closed


# ---------------- 规则引擎（每条判据注明野人原话出处）----------------
def _is_retreat(pools: dict[str, Any]) -> tuple[bool, list[str]]:
    """S6 退潮期空仓 —— 野人 3.2 四问第 4 问 / 3.3 分歧 vs 弱势 / 3.4 铁律。

    原话：「晋级率低至个位数」「退潮期管住手管住脚，光看不做」「涨停锐减、跌停激增、
    连板数量大减」（3.3 表）。判据只用原话给的数字（个位数 = <10%）与相对方向：
      - 晋级率 < 10%（野人原话「低至个位数」）
      - 或 涨停家数较昨日减少 + 跌停家数较昨日增加 + 连板家数较昨日减少（三项同向）
    "锐减/激增/大减"的口径按方向（增/减）执行，不引入自造百分比。
    数据缺失的项目不参与判定，也不当作 0。
    """
    reasons: list[str] = []
    rate = pools.get("promote_rate")
    if rate is not None and rate < RETREAT_PROMOTE_PCT:
        reasons.append(f"晋级率个位数 {rate}%（<{RETREAT_PROMOTE_PCT:g}%，样本 {pools.get('promote_sample')}）")

    zt_now, zt_prev = pools.get("zt_count"), pools.get("zt_prev_count")
    dt_now, dt_prev = len(pools.get("dt") or ()), pools.get("dt_prev_count")
    lb_now, lb_prev = pools.get("lb_count"), pools.get("lb_prev_count")
    trio = (
        zt_now is not None and zt_prev is not None and zt_now < zt_prev,
        dt_now is not None and dt_prev is not None and dt_now > dt_prev,
        lb_now is not None and lb_prev is not None and lb_now < lb_prev,
    )
    if all(trio):
        reasons.append(
            f"涨停 {zt_prev}→{zt_now} 家减少 + 跌停 {dt_prev}→{dt_now} 家增加 + 连板 {lb_prev}→{lb_now} 家减少")
    return (bool(reasons), reasons)


def _near_anomaly(row: dict[str, Any], daily: list[dict[str, Any]], code: str) -> bool:
    """B4/S2 卡异动 —— 交易所「异常波动」客观口径（监管规则，非自造）。

    野人原话：「进了异动就是三个地板，考虑一下再买」「一分钱卡异动」。
    「异动」= 交易所异常波动认定，客观标准：
      - 连续 3 个交易日累计涨跌幅达 ±20%（主板）/ ±30%（创业板、科创板、北交所）；
      - 10 个交易日累计涨幅 ≥100%（严重异常波动）。
    用「昨收及更早的已收盘价 + 当前现价」计算，不引用任何未来数据。
    """
    closes = [float(p["close"]) for p in daily if p.get("close") is not None]
    price = float(row.get("price") or 0)
    if price <= 0 or len(closes) < 4:
        return False
    limit = 0.30 if _is_gem(code) else 0.20
    if abs(price / closes[-3] - 1) >= limit:
        return True
    if len(closes) >= 10 and price / closes[-10] - 1 >= 1.0:
        return True
    return False


def _classify(row: dict[str, Any], pools: dict[str, Any], daily: list[dict[str, Any]]) -> dict[str, Any]:
    """按野人买点给单只热榜股归类（不评分、不设人为阈值）。

    B6 聚焦核心：只认「当期最强的一批」——今日涨停池内的票；
       非涨停的热榜股按野人「后排不给溢价」视为跟风，不入选。
    B4 卡异动：触及交易所异动红线 → 回避（不是排除性自造规则，是监管红线）。
    B1 首板试错：涨停池 连板数 == 1。
    B2 分歧转一致/弱转强：昨日炸板（昨日分歧）今日回封涨停；或今日盘中炸板后回封。
    B3 地板/水下低吸：昨日涨停/炸板（核心票）且今日现价回到 0 轴及水下。
    B5 增量资金：今日成交量 > 昨日成交量（增量有就拿，没有就减）。
    """
    code = row["code"]
    zt = pools["zt"].get(code)
    in_zt = zt is not None
    prev_zt = code in pools["zt_prev"]
    prev_zb = code in pools["zb_prev"]
    is_core = in_zt or prev_zt

    item: dict[str, Any] = {
        **row,
        "boards": zt["boards"] if in_zt else (pools["zt_prev"].get(code) or 0),
        "sector": zt["sector"] if in_zt else "",
        "seal": zt["seal"] if in_zt else 0.0,
        "in_zt": in_zt,
        "core": is_core,
        "anomaly": False,
        "incremental": False,
        "signals": [],     # [{"rule": "...", "evidence": "野人原话依据"}]
    }
    if not is_core:
        return item

    # B5 增量资金：「看增量资金，增量有就拿，没有就减」
    if daily and row.get("volume") and len(daily) >= 2:
        prev_vol = _to_float(daily[-1].get("volume")) or 0.0
        if prev_vol > 0 and row["volume"] * 100 > prev_vol:  # 腾讯量单位=手
            item["incremental"] = True

    # B4 卡异动：「进了异动就是三个地板，考虑一下再买」
    if _near_anomaly(row, daily, code):
        item["anomaly"] = True
        return item

    price = float(row.get("price") or 0)
    zero_axis = float(row.get("prev_close") or 0) or (price / (1 + row["pct"] / 100) if row["pct"] != -100 else 0)

    # B2 分歧转一致/弱转强：「一致转分歧再转一致，明天才能走加速，高开秒板」
    if in_zt and (prev_zb or zt["open_times"] > 0):
        evidence = "昨日炸板→今日回封涨停" if prev_zb and zt["open_times"] == 0 else "盘中炸板后回封"
        item["signals"].append({"rule": "B2", "evidence": evidence})

    # B1 首板试错：「首板试错的时候我就说的」
    if in_zt and zt["boards"] == 1:
        item["signals"].append({"rule": "B1", "evidence": "首板"})

    # B3 地板/水下低吸：「回 0 轴附近我就扶老太太反复薅羊毛」「地板上抢到龙头」
    if (prev_zt or prev_zb) and zero_axis > 0 and price <= zero_axis:
        item["signals"].append({"rule": "B3", "evidence": "回落至 0 轴及水下"})

    return item


def screen_candidates() -> dict[str, Any]:
    """热榜前100 → 按野人买点归类 → 候选池（不落盘，纯计算）。"""
    hot = _fetch_hot_rank()
    pools = _pools_snapshot()
    retreat, retreat_reasons = _is_retreat(pools)

    # 只给可能入选的股票拉日K：涨停池内 / 昨日涨停或炸板（B3 候选） / 持仓
    state = _load_state()
    need = {code for code in pools["zt"]}
    need |= {code for code in pools["zt_prev"]}
    need |= set(pools["zb_prev"])
    need |= set(state["positions"])
    need &= {row["code"] for row in hot} | set(state["positions"])
    daily_map: dict[str, list[dict[str, Any]]] = {}

    def _warm(code: str) -> None:
        # 预热：新浪日线解密用 py_mini_racer，多线程同时首次初始化 V8 会 FATAL 崩溃
        try:
            daily_map[code] = _fetch_daily(code)
        except Exception:  # noqa: BLE001
            daily_map[code] = []

    codes = sorted(need)
    if codes:
        _warm(codes[0])
        if len(codes) > 1:
            with ThreadPoolExecutor(max_workers=8) as pool:
                futures = {pool.submit(_fetch_daily, c): c for c in codes[1:]}
                for fut in as_completed(futures):
                    code = futures[fut]
                    try:
                        daily_map[code] = fut.result()
                    except Exception:  # noqa: BLE001
                        daily_map[code] = []

    scored = [_classify(row, pools, daily_map.get(row["code"], [])) for row in hot]

    # 野人优先级：分歧切核心（B2）> 首板试错（B1）> 地板低吸（B3）；同级按连板数、热榜排名
    priority = {"B2": 0, "B1": 1, "B3": 2}

    def _key(item: dict[str, Any]) -> tuple:
        rules = [s["rule"] for s in item["signals"]]
        best = min((priority.get(r, 9) for r in rules), default=9)
        return (best, -item["boards"], item["rank"])

    selected = [s for s in scored if s["signals"]]
    selected.sort(key=_key)
    return {
        "as_of": _now_iso(),
        "hot_total": len(hot),
        "selected": selected,
        "all_scored": scored,
        "pools": pools,
        "retreat": retreat,
        "retreat_reasons": retreat_reasons,
    }


# ---------------- 模拟盘执行 ----------------
def _total_assets(state: dict[str, Any], prices: dict[str, float]) -> float:
    val = float(state["cash"])
    for code, pos in state["positions"].items():
        price = prices.get(code, pos.get("last") or pos["cost"])
        val += price * pos["qty"]
    return val


def _record_trade(state: dict[str, Any], *, side: str, code: str, name: str,
                  price: float, qty: int, rule: str, reason: str = "", pnl: float = 0.0) -> None:
    state["trades"].append({
        "time": _now_iso(), "side": side, "code": code, "name": name,
        "price": round(price, 3), "qty": qty,
        "amount": round(price * qty, 2), "rule": rule, "reason": reason,
        "pnl": round(pnl, 2),
    })


def execute_trades(selected: list[dict[str, Any]], ctx: dict[str, dict[str, Any]],
                   pools: dict[str, Any], retreat: bool, retreat_reasons: list[str]) -> list[dict[str, Any]]:
    """按野人卖点/买点执行模拟买卖；返回本轮成交列表。

    ctx: code -> 当日实时快照（price/high/low/volume/prev_close），用于持仓与候选的现价判断。
    卖出优先级（野人原话）：
      S6 退潮空仓 > S2 异动离场 > S3 利润装口袋 > S1 冲高降成本 > S5 体面离场 > S7 模式止损
    买入：B-IN1 试仓「常备仓位 20%~30%」→ 仍在涨停池则 B-IN2 用剩余现金加仓（可满仓单吊）
    """
    state = _load_state()
    actions: list[dict[str, Any]] = []
    zt = pools["zt"]
    zb = pools["zb"]
    sold: set[str] = set()  # 本轮卖出的票不再买回：「卖飞也认」S4，不追高接回
    prices = {code: float(row.get("price") or 0) for code, row in ctx.items()}

    def sell(pos: dict[str, Any], code: str, qty: int, price: float, rule: str, reason: str) -> None:
        qty = min(qty, pos["qty"]) // 100 * 100
        if qty <= 0:
            return
        sold.add(code)
        proceeds = price * qty * (1 - FEE_RATE)
        pnl = proceeds - pos["cost"] * qty
        state["cash"] += proceeds
        state["realized_pnl"] += pnl
        pos["qty"] -= qty
        pos["last"] = price
        _record_trade(state, side="SELL", code=code, name=pos["name"],
                      price=price, qty=qty, rule=rule, reason=reason, pnl=pnl)
        actions.append({"side": "SELL", "code": code, "name": pos["name"], "qty": qty,
                        "price": round(price, 3), "rule": rule, "reason": reason,
                        "pnl": round(pnl, 2)})
        if pos["qty"] <= 0:
            state["positions"].pop(code, None)

    def _incremental(code: str, row: dict[str, Any]) -> bool:
        """B5 增量资金：今日成交量 > 昨日成交量（单位统一成股）。"""
        daily = _fetch_daily(code)
        prev_vol = _to_float(daily[-1].get("volume")) if daily else None
        today_vol = _to_float(row.get("volume"))
        return bool(prev_vol and today_vol and today_vol * 100 > prev_vol)

    for code, pos in list(state["positions"].items()):
        row = ctx.get(code) or {}
        price = float(row.get("price") or zt.get(code, {}).get("price") or pos.get("last") or pos["cost"])
        if price <= 0:
            continue
        entry = pos.get("entry_rule") or ""

        # S6 退潮期空仓：「退潮期管住手管住脚，光看不做，看空不做空」
        if retreat:
            sell(pos, code, pos["qty"], price, "S6", "退潮期空仓：" + "；".join(retreat_reasons))
            continue

        # S2 异动离场：「进了异动就是三个地板」
        if _near_anomaly({"price": price}, _fetch_daily(code), code):
            sell(pos, code, pos["qty"], price, "S2", "触及交易所异常波动红线")
            continue

        if code in zt:
            # S5 体面离场：「封单骤减……板在，钱在走」（任何缩水即走，不用自造倍数）
            seal_now = zt[code]["seal"]
            seal_prev = _to_float(pos.get("last_seal"))
            if seal_prev and seal_now < seal_prev:
                sell(pos, code, pos["qty"], price, "S5",
                     f"封单 {seal_prev / 1e8:.2f}亿→{seal_now / 1e8:.2f}亿 缩水")
                continue
            pos["last_seal"] = seal_now
            pos["last"] = price
            continue  # 仍封板：持有

        if code in zb:
            # S3 把利润装口袋：「高位放量滞涨、情绪转弱 → 减仓兑现」
            if _incremental(code, row):
                sell(pos, code, pos["qty"], price, "S3", "高位放量滞涨（炸板 + 量增）")
                continue
            # S1 冲高降成本：「冲高就要降低成本」→ 卖出金额 = 投入本金，剩余成本归零
            cost_total = pos["cost"] * pos["qty"]
            day_high = _to_float(row.get("high")) or 0
            if price > pos["cost"] and day_high > price:
                qty = int(cost_total / price / 100) * 100
                if qty >= 100:
                    sell(pos, code, qty, price, "S1", "冲高回落，卖出本金部分，剩余成本归零")
                    continue
            pos["last"] = price
            continue

        # S7 跌破模式止损位无条件走：买入依据失效即走
        if entry in ("B1", "B2"):
            sell(pos, code, pos["qty"], price, "S7", "买入依据失效：不再涨停")
            continue
        if entry == "B3":
            floor = _to_float(pos.get("entry_low")) or 0
            if floor and price < floor:
                sell(pos, code, pos["qty"], price, "S7", "买入依据失效：跌破买入日地板")
                continue
        pos["last"] = price

    # ---------------- 买入 ----------------
    if retreat:
        state["updated_at"] = _now_iso()
        _save_state(state)
        return actions

    for s in selected:
        code = s["code"]
        price = float(s["price"] or 0)
        if price <= 0:
            continue
        existing = state["positions"].get(code)
        if not existing:
            continue  # 新开仓统一在下面「只做一只核心」处理
        # B-IN2 加仓：「第二波才是资金真金白银投票」「增量有就拿」——仍在涨停池即加至满仓
        if code in zt and state["cash"] > price * 100:
            qty = int(state["cash"] / (price * (1 + FEE_RATE)) / 100) * 100
            if qty >= 100:
                cost_total = price * qty * (1 + FEE_RATE)
                old_cost = existing["cost"] * existing["qty"]
                state["cash"] -= cost_total
                existing["qty"] += qty
                existing["cost"] = (old_cost + cost_total) / existing["qty"]
                existing["last"] = price
                existing["last_seal"] = zt[code]["seal"]
                _record_trade(state, side="BUY", code=code, name=s["name"],
                              price=price, qty=qty, rule="B-IN2", reason="仍在涨停池，增量加仓")
                actions.append({"side": "BUY", "code": code, "name": s["name"], "qty": qty,
                                "price": round(price, 3), "rule": "B-IN2",
                                "reason": "仍在涨停池，增量加仓"})

    # B-IN1 新开仓：野人「聚焦核心不能玩杂毛」——一次只做候选排序第一的核心，不做分散买入；
    # 空仓时才开新仓，持仓期间只加仓/卖出（卖出后自然轮换到下一只核心）。
    # 试仓额取「常备仓位 20%~30%」的 30%，后续由 B-IN2 加至满仓。
    if not state["positions"]:
        pick = next((s for s in selected if s["code"] not in state["positions"] and s["code"] not in sold), None)
        if pick and float(pick["price"] or 0) > 0:
            code, price = pick["code"], float(pick["price"])
            total = _total_assets(state, prices)
            budget = min(state["cash"], total * TRY_POS_PCT)
            qty = int(budget / (price * (1 + FEE_RATE)) / 100) * 100
            if qty >= 100:
                cost_total = price * qty * (1 + FEE_RATE)
                if cost_total <= state["cash"]:
                    state["cash"] -= cost_total
                    rule = pick["signals"][0]["rule"]
                    state["positions"][code] = {
                        "name": pick["name"], "qty": qty,
                        "cost": price * (1 + FEE_RATE), "last": price,
                        "entry_rule": rule,
                        "entry_low": float(pick.get("low") or 0),
                        "last_seal": zt.get(code, {}).get("seal") or 0.0,
                    }
                    _record_trade(state, side="BUY", code=code, name=pick["name"],
                                  price=price, qty=qty, rule="B-IN1", reason=f"试仓（依据 {rule}，只做最强核心）")
                    actions.append({"side": "BUY", "code": code, "name": pick["name"], "qty": qty,
                                    "price": round(price, 3), "rule": "B-IN1",
                                    "reason": f"试仓（依据 {rule}，只做最强核心）"})

    state["updated_at"] = _now_iso()
    _save_state(state)
    return actions


def build_payload(*, refresh: bool = False) -> dict[str, Any]:
    """页面主数据源：筛选结果 + 模拟盘状态。refresh=True 时执行一轮买卖。"""
    with _lock:
        try:
            screen = screen_candidates()
        except Exception as exc:  # 数据源失败：返回明确错误，不编造
            return {
                "data_state": "error", "error": f"热榜/股池抓取失败：{type(exc).__name__}: {exc}",
                "as_of": _now_iso(), "selected": [], "account": None,
            }
        selected = screen["selected"]
        pools = screen["pools"]
        retreat = screen["retreat"]
        # 当日实时快照：候选 + 全部热榜股 + 持仓股（用于 S1 冲高回落的当日最高价等）
        ctx: dict[str, dict[str, Any]] = {row["code"]: row for row in screen["all_scored"]}
        for code in _load_state()["positions"]:
            if code not in ctx:
                price = (pools["zt"].get(code) or {}).get("price") or 0
                ctx[code] = {"price": price}
        actions: list[dict[str, Any]] = []
        # 只在交易时段执行买卖：盘后用定格数据下单等于用「未来时点」成交（AGENTS §1）。
        # 非交易时段 refresh 一律降级为只读。
        trading = trading_session()
        if refresh and trading:
            try:
                actions = execute_trades(selected, ctx, pools, retreat, screen["retreat_reasons"])
            except Exception as exc:  # noqa: BLE001
                return {
                    "data_state": "error", "error": f"模拟盘执行失败：{type(exc).__name__}: {exc}",
                    "as_of": _now_iso(), "selected": selected, "account": None,
                }
        state = _load_state()
        prices = {code: float(row.get("price") or 0) for code, row in ctx.items()}
        for code, info in pools["zt"].items():
            prices.setdefault(code, float(info.get("price") or 0))
        account = account_snapshot(state, prices)
        return {
            "data_state": "ready",
            "as_of": screen["as_of"],
            "hot_total": screen["hot_total"],
            "selected": selected,
            "actions": actions,
            "account": account,
            "trading": trading,
            "retreat": retreat,
            "retreat_reasons": screen["retreat_reasons"],
            "pools": {
                "zt_count": pools["zt_count"], "lb_count": pools["lb_count"],
                "max_board": pools["max_board"], "promote_rate": pools["promote_rate"],
                "promote_sample": pools["promote_sample"],
                "zt_prev_count": pools["zt_prev_count"], "lb_prev_count": pools["lb_prev_count"],
                "dt_count": len(pools["dt"]), "dt_prev_count": pools["dt_prev_count"],
                "broken_count": len(pools["zb"]), "missing": pools["missing"],
            },
            "rules_doc": "openspec/yeren-sim-rules.md",
        }


def stock_trades(code: str) -> dict[str, Any]:
    """单只个股的全部历史买卖记录（供K线 B/S 标注与弹窗列表）。

    只读，不触发买卖；含当前持仓信息（若有）。失败返回 error 结构，不编造。
    """
    code = _code6(code)
    if len(code) != 6 or not code.isdigit():
        return {"code": code, "data_state": "error", "error": "股票代码需为 6 位数字",
                "trades": [], "position": None}
    state = _load_state()
    trades = [t for t in state.get("trades", []) if t.get("code") == code]
    pos = state.get("positions", {}).get(code)
    return {
        "code": code,
        "data_state": "ready",
        "name": (trades[-1]["name"] if trades else (pos or {}).get("name")),
        "trades": trades,          # 时间正序，全部历史
        "position": ({
            "name": pos["name"], "qty": pos["qty"], "cost": round(pos["cost"], 3),
            "last": round(pos.get("last") or pos["cost"], 3),
            "entry_rule": pos.get("entry_rule"),
        } if pos else None),
    }


def account_snapshot(state: dict[str, Any], prices: dict[str, float]) -> dict[str, Any]:
    """把内部状态转成前端可读的持仓/仓位/盈亏快照。"""
    total_assets = _total_assets(state, prices)
    positions: list[dict[str, Any]] = []
    market_value = 0.0
    for code, pos in state["positions"].items():
        price = prices.get(code, pos.get("last") or pos["cost"])
        mv = price * pos["qty"]
        market_value += mv
        pnl = (price - pos["cost"]) * pos["qty"]
        positions.append({
            "code": code, "name": pos["name"], "qty": pos["qty"],
            "cost": round(pos["cost"], 3), "last": round(price, 3),
            "market_value": round(mv, 2),
            "pnl": round(pnl, 2),
            "pnl_pct": round((price / pos["cost"] - 1) * 100, 2),
            "entry_rule": pos.get("entry_rule"),
        })
    positions.sort(key=lambda p: -p["market_value"])
    position_pct = (market_value / total_assets * 100) if total_assets > 0 else 0.0
    trades = list(reversed(state["trades"][-500:]))  # 最近 500 笔，新的在前
    return {
        "initial_cash": state["initial_cash"],
        "cash": round(state["cash"], 2),
        "market_value": round(market_value, 2),
        "total_assets": round(total_assets, 2),
        "position_pct": round(position_pct, 2),
        "realized_pnl": round(state["realized_pnl"], 2),
        "unrealized_pnl": round(sum(p.get("pnl", 0) for p in positions), 2),
        "total_pnl": round(total_assets - state["initial_cash"], 2),
        "positions": positions,
        "trades": trades,
        "updated_at": state.get("updated_at"),
    }
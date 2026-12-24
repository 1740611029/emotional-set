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

# ---------------- 阶段状态机（2026-12-22，见 openspec/yeren-sim-rules.md 第 9 节）----------------
# 野人 2026-09-29 口播：「试错、加仓、推仓、锁仓……这种行为交易系统」。
STAGE_PROBE = "PROBE"   # 轻仓试错（不知是否一日游）
STAGE_PUSH = "PUSH"     # 确认后推仓
STAGE_LOCK = "LOCK"     # 锁仓：持有不动，锁仓期不做T、不因分歧断板止损
STAGE_SWING = "SWING"   # 波段/中军套利：吃一波套利再空仓，不格局
LEADER_MIN_BOARDS = 5   # 「龙头要走到五板之后，市场才承认」（野人原话数字，非自造阈值）
_index_cache: tuple[float, dict[str, float]] | None = None
_INDEX_TTL = 60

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
        # 2026-12-22 阶段状态机迁移：旧持仓无阶段字段，按「试错 + 短线核心账」补齐
        for pos in (data.get("positions") or {}).values():
            pos.setdefault("stage", STAGE_PROBE)
            pos.setdefault("sleeve", "core")
            pos.setdefault("lock_reason", None)
            pos.setdefault("lock_since", None)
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


def _index_snapshot() -> dict[str, float]:
    """大盘指数实时涨跌幅（腾讯简表行情，与既有腾讯个股行情同源）。

    用途（openspec/yeren-sim-rules.md 9.3/9.4）：
      L-B「大盘大跌时横盘不跌 = 高锁仓、多头维护」（12-14 原话）；
      S8「大盘大涨时标的不涨 = 筹码松散/主力压盘派发」（12-14 原话）。
    只取当日实时涨跌幅，不用未收盘收盘价；失败返回 {}，按缺失处理（不触发、不当作 0）。
    """
    global _index_cache
    now = time.time()
    if _index_cache and now - _index_cache[0] < _INDEX_TTL:
        return _index_cache[1]
    import requests

    out: dict[str, float] = {}
    try:
        resp = requests.get(TENCENT_QUOTE_URL + "s_sh000001,s_sz399001", timeout=8)
        resp.raise_for_status()
        resp.encoding = "gbk"
        for line in resp.text.strip().split(";"):
            if "~" not in line:
                continue
            head, _, body = line.partition("=")
            fields = body.strip().strip('"').split("~")
            if len(fields) < 6:
                continue
            code = "sh000001" if "sh000001" in head else ("sz399001" if "sz399001" in head else None)
            if code is None:
                continue
            try:
                out[code] = float(fields[5])  # 简表字段：市场~名称~代码~现价~涨跌~涨跌幅
            except ValueError:
                continue
    except Exception:  # noqa: BLE001  指数失败不影响个股规则，仅禁用 L-B/S8
        out = {}
    _index_cache = (now, out)
    return out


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


def _divergence_absorbed(code: str, pools: dict[str, Any]) -> str | None:
    """分歧承接（客观事实）：昨日炸板今日回封，或当日盘中炸板后回封。

    野人：「一致转分歧再转一致，明天才能走加速」「分歧转一致。昨天典型的洗盘动作」。
    仍在涨停池是前提；一字未开板不属于分歧承接。
    """
    zt = pools["zt"].get(code)
    if not zt:
        return None
    if zt["open_times"] > 0:
        return "盘中炸板后回封"
    if code in pools["zb_prev"]:
        return "昨日炸板→今日回封"
    return None


def _sector_support(code: str, pools: dict[str, Any]) -> int:
    """同题材助攻家数：东财涨停池内同 sector 的其他涨停股数量（「小弟中军助攻」客观事实）。"""
    sector = (pools["zt"].get(code) or {}).get("sector") or ""
    if not sector:
        return 0
    return sum(1 for c, v in pools["zt"].items() if c != code and (v.get("sector") or "") == sector)


def _leader_confirmed(code: str, pools: dict[str, Any]) -> str | None:
    """L-A 龙头承认：连板 ≥5（原话数字）+ 同题材助攻 ≥1 家 + 当日分歧承接。

    野人 9-29：「龙头要走到五板之后，市场才承认……五板后分歧转一致被市场承接、
    底下有小弟中军助攻」。返回证据串，未确认返回 None。
    """
    zt = pools["zt"].get(code)
    if not zt or zt["boards"] < LEADER_MIN_BOARDS:
        return None
    absorbed = _divergence_absorbed(code, pools)
    if not absorbed:
        return None
    support = _sector_support(code, pools)
    if support < 1:
        return None
    return f"{zt['boards']}板市场承认 + 同题材助攻{support}家 + {absorbed}"


def _one_word_accel(code: str, pools: dict[str, Any], row: dict[str, Any] | None = None) -> bool:
    """一字加速（目送，不开新仓）：≥2 板 + 首次封板 09:25 + 0 炸板 + 当日最低价=涨停价。

    野人 12-01：「全部都是一字，和场外的人有什么关系。加速我去接加速吗？」
    2026-12-24 收紧：最低价=现价（涨停价）= 全天未打开的真一字；「高开秒板」盘中
    有换手（low < 涨停价），是 B2「明天才能走加速，高开秒板」的买点，不再误判目送。
    缺少当日最低价时按「无法确认一字」处理，保守不目送。
    """
    zt = pools["zt"].get(code)
    if not zt or zt["boards"] < 2:
        return False
    if zt["open_times"] != 0 or (zt.get("first_seal") or "") != "09:25":
        return False
    if row is None:
        return False
    low = _to_float(row.get("low")) or 0
    price = _to_float(row.get("price")) or _to_float(zt.get("price")) or 0
    if low <= 0 or price <= 0 or abs(low - price) > 0.001:
        return False
    return True


def _market_leader(pools: dict[str, Any]) -> str | None:
    """当前市场满足 L-A 的最高板龙头（swing「龙头确认后才做波段」的前提）。"""
    best: str | None = None
    for code, info in pools["zt"].items():
        if not _leader_confirmed(code, pools):
            continue
        if best is None or info["boards"] > pools["zt"][best]["boards"]:
            best = code
    return best


def _lock_entry_reason(code: str, pools: dict[str, Any], row: dict[str, Any],
                       indices: dict[str, float]) -> str | None:
    """锁仓进入理由（L-A 或 L-B），非退潮非异动由调用方保证。"""
    leader = _leader_confirmed(code, pools)
    if leader:
        return "L-A 龙头承认：" + leader
    pct = _to_float(row.get("pct"))
    if pct is not None and indices:
        # L-B：大盘大跌时横盘不跌 = 半筹码高锁仓、存在多头维护（12-14 原话）
        down = {k: v for k, v in indices.items() if v < 0}
        if down and pct >= 0:
            idx_txt = "、".join(f"{k} {v:+.2f}%" for k, v in down.items())
            return f"L-B 相对强弱：大盘下跌（{idx_txt}）而该股 {pct:+.2f}% 不跌，存在多头维护"
    return None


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
        "watch": None,     # 目送原因（一字加速不接），非 None 时不开新仓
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

    # 目送：一字加速不接（野人 12-01「全部都是一字，和场外的人有什么关系。加速我去接加速吗」）
    if _one_word_accel(code, pools, row):
        item["watch"] = "一字加速不接（目送）"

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


def _unlock_sellable(state: dict[str, Any], today: str) -> None:
    """跨交易日解锁底仓（A股 T+1 制度，客观交易规则，非自造指标）。

    当日买入的股份当日不可卖，隔夜后才成为「底仓」可卖。用 session_date 判断是否跨日：
      - 同一交易日重复刷新：直接返回，当日买入/加仓保持锁仓；
      - 跨日（含首次运行存量数据）：按成交记录反推「昨日收盘持仓」作为可卖底仓。

    底仓 = 当前持仓 − 当日买入量。当日的卖出已从持仓中扣减、且按 T+1 只能卖底仓，
    故不再回加卖出量；剩余持仓里凡当日买入的部分一律锁仓。
    对隔夜持仓而言当日无买入，底仓即全部当前持仓，全部解锁；
    对存量错误数据（当日买当日卖）则当日买入部分继续锁仓，不可再卖。
    """
    if state.get("session_date") == today:
        return
    trades = state.get("trades", [])
    for code, pos in state["positions"].items():
        bought_today = sum(
            int(t.get("qty") or 0) for t in trades
            if t.get("code") == code and t.get("side") == "BUY"
            and str(t.get("time") or "")[:10] == today
        )
        pos["sellable"] = max(0, int(pos["qty"]) - bought_today)
    state["session_date"] = today


def execute_trades(selected: list[dict[str, Any]], ctx: dict[str, dict[str, Any]],
                   pools: dict[str, Any], retreat: bool, retreat_reasons: list[str]) -> list[dict[str, Any]]:
    """按野人卖点/买点执行模拟买卖；返回本轮成交列表。

    ctx: code -> 当日实时快照（price/high/low/volume/prev_close），用于持仓与候选的现价判断。
    卖出优先级（野人原话）：
      S6 退潮空仓 > S2 异动离场 > S3 利润装口袋 > S1 冲高降成本 > S5 体面离场 > S7 模式止损
    买入：B-IN1 试仓「常备仓位 20%~30%」→ 确认后 B-IN2 推仓（可满仓单吊）→ LOCK 锁仓不动。
    T+1（A股交易制度）：当日买入/加仓的部分锁仓不可卖，只有底仓可卖；跨日由 _unlock_sellable 解锁。
    阶段状态机（2026-12-22，openspec/yeren-sim-rules.md 第 9 节）：
      PROBE 试错 → PUSH 推仓（需「分歧承接或增量」确认）→ LOCK 锁仓（L-A/L-B 进入）；
      LOCK 期不做T、不因分歧断板止损，仅 S6/S2/S5(双条件)/S8 可解除；
      SWING 波段中军套利单独账本，吃套利再空仓，不进入 LOCK。
    """
    state = _load_state()
    indices = _index_snapshot()
    actions: list[dict[str, Any]] = []
    zt = pools["zt"]
    zb = pools["zb"]
    sold: set[str] = set()  # 本轮卖出的票不再买回：「卖飞也认」S4，不追高接回
    prices = {code: float(row.get("price") or 0) for code, row in ctx.items()}

    today = datetime.now(CN).date().isoformat()
    _unlock_sellable(state, today)

    def sell(pos: dict[str, Any], code: str, qty: int, price: float, rule: str, reason: str) -> int:
        # T+1：可卖量不得超过底仓（底仓解锁前为 0 → 当日买入当日卖不出）
        qty = min(qty, pos["qty"], int(pos.get("sellable", 0))) // 100 * 100
        if qty <= 0:
            return 0
        sold.add(code)
        proceeds = price * qty * (1 - FEE_RATE)
        pnl = proceeds - pos["cost"] * qty
        state["cash"] += proceeds
        state["realized_pnl"] += pnl
        pos["qty"] -= qty
        pos["sellable"] = max(0, int(pos.get("sellable", 0)) - qty)
        pos["last"] = price
        _record_trade(state, side="SELL", code=code, name=pos["name"],
                      price=price, qty=qty, rule=rule, reason=reason, pnl=pnl)
        actions.append({"side": "SELL", "code": code, "name": pos["name"], "qty": qty,
                        "price": round(price, 3), "rule": rule, "reason": reason,
                        "pnl": round(pnl, 2)})
        if pos["qty"] <= 0:
            state["positions"].pop(code, None)
        return qty

    def _incremental(code: str, row: dict[str, Any]) -> bool:
        """B5/S3「已确认放量」：今日当前累计量 > 昨日全天量（单位统一成股）。

        2026-12-24 明确语义：盘中只用严格大于作「放量已确认」，未超过表示「尚未确认」，
        不等于缩量；不引入时间进度折算等自造模型，避免早盘误判。
        """
        daily = _fetch_daily(code)
        prev_vol = _to_float(daily[-1].get("volume")) if daily else None
        today_vol = _to_float(row.get("volume"))
        return bool(prev_vol and today_vol and today_vol * 100 > prev_vol)

    def _snapshot(pos: dict[str, Any], price: float, seal: Any, vol: Any) -> None:
        """记录本轮行情快照，供下轮「封单缩水 + 成交放大」同口径比较。"""
        if seal is not None:
            pos["last_seal"] = seal
        if vol is not None:
            pos["last_volume"] = vol
        pos["last"] = price

    for code, pos in list(state["positions"].items()):
        row = ctx.get(code) or {}
        price = float(row.get("price") or zt.get(code, {}).get("price") or pos.get("last") or pos["cost"])
        if price <= 0:
            continue
        stage = pos.get("stage") or STAGE_PROBE
        sleeve = pos.get("sleeve") or "core"
        zt_info = zt.get(code)
        seal_now = (zt_info or {}).get("seal")
        seal_prev = _to_float(pos.get("last_seal"))
        vol_now = _to_float(row.get("volume"))
        vol_prev = _to_float(pos.get("last_volume"))
        vol_up = _incremental(code, row)  # 已确认放量（今日当前量 > 昨日全天量）
        # 「成交放大」与「封单缩水」同口径：相邻两次刷新快照的累计成交量增加，
        # 对应野人 3.2「封单 7.47亿→1.97亿、成交放大四倍多」的盘中同步观察，
        # 不再拿盘中未收盘量比昨日全天量（消除早盘不可比）。
        vol_expanding = bool(vol_now and vol_prev and vol_now > vol_prev)

        # S6 退潮期空仓：「退潮期管住手管住脚，光看不做，看空不做空」
        if retreat:
            sell(pos, code, pos["qty"], price, "S6", "退潮期空仓：" + "；".join(retreat_reasons))
            continue

        # S2 异动离场：「进了异动就是三个地板」「龙头不怕分歧也不怕加速，只怕天道」
        if _near_anomaly({"price": price}, _fetch_daily(code), code):
            sell(pos, code, pos["qty"], price, "S2", "触及交易所异常波动红线")
            continue

        # 锁仓进入（core 且仍在试错/推仓）：L-A 龙头承认 或 L-B 大盘大跌它不跌
        if sleeve == "core" and stage in (STAGE_PROBE, STAGE_PUSH):
            lock_reason = _lock_entry_reason(code, pools, row, indices)
            if lock_reason:
                pos["stage"] = STAGE_LOCK
                pos["lock_reason"] = lock_reason
                pos["lock_since"] = _now_iso()
                stage = STAGE_LOCK

        if stage == STAGE_LOCK:
            # S8 派发：「大盘大涨时标的不涨，说明筹码极其松散或主力正在压盘派发」（12-14）
            pct = _to_float(row.get("pct"))
            if pct is not None and pct <= 0 and any(v > 0 for v in indices.values()):
                sell(pos, code, pos["qty"], price, "S8",
                     f"解除锁仓：大盘上涨而该股 {pct:+.2f}% 不涨，主力压盘派发")
                continue
            # S5 双条件：封单缩水 且 成交放大 =「板在，钱在走」（同口径相邻快照）
            if zt_info and seal_prev and seal_now is not None and seal_now < seal_prev and vol_expanding:
                sell(pos, code, pos["qty"], price, "S5",
                     f"解除锁仓：封单 {seal_prev / 1e8:.2f}亿→{seal_now / 1e8:.2f}亿 缩水且成交放大")
                continue
            # 锁仓维持：不做T（11-27「t都不做」）、不因分歧断板止损（11-24 扛过天地/地天/-7%）
            _snapshot(pos, price, seal_now, vol_now)
            continue

        if zt_info:
            # S5 体面离场：封单缩水 + 成交放大（同口径相邻快照，原话双条件）
            if seal_prev and seal_now is not None and seal_now < seal_prev and vol_expanding:
                sell(pos, code, pos["qty"], price, "S5",
                     f"封单 {seal_prev / 1e8:.2f}亿→{seal_now / 1e8:.2f}亿 缩水且成交放大，板在钱在走")
                continue
            _snapshot(pos, price, seal_now, vol_now)
            continue  # 仍封板：持有

        if code in zb:
            # S3 把利润装口袋：「高位放量滞涨、情绪转弱 → 减仓兑现」（只卖浮盈部分，不清仓）
            # 「高位」客观化为有浮盈（price > cost）：无利润可装则不触发，交 S1/S7 处理。
            if vol_up and pos["cost"] > 0 and price > pos["cost"]:
                profit_qty = int((price - pos["cost"]) * pos["qty"] / price / 100) * 100
                if profit_qty >= 100:
                    sell(pos, code, profit_qty, price, "S3",
                         f"高位放量滞涨（炸板 + 已确认放量），卖出浮盈对应 {profit_qty} 股落袋")
                    _snapshot(pos, price, seal_now, vol_now)
                    continue
            _snapshot(pos, price, seal_now, vol_now)
            continue

        # S1 冲高降成本（原话「不是反转，是反弹，补了之后冲高就要降低成本」）
        # 2026-12-24：不再绑定「炸板池」，脱离涨停语境，适用 core 持仓「有浮盈 + 冲高回落」的
        # 客观反弹形态；卖出金额 = 投入本金，剩余成本归零（用户 2026-12-17 确认口径）。
        if sleeve == "core" and pos["cost"] > 0 and price > pos["cost"]:
            day_high = _to_float(row.get("high")) or 0
            if day_high > price:
                cost_total = pos["cost"] * pos["qty"]
                qty = int(cost_total / price / 100) * 100
                if qty >= 100:
                    done = sell(pos, code, qty, price, "S1", "反弹冲高回落，卖出投入本金部分，剩余成本归零")
                    if done > 0 and code in state["positions"]:
                        state["positions"][code]["cost"] = 0.0  # 剩余持仓成本归零
                    _snapshot(pos, price, seal_now, vol_now)
                    continue

        # S7 跌破模式止损位无条件走（仅 PROBE/PUSH/SWING；LOCK 已由「承接失效」接管）
        # 2026-12-24 口径：core 统一按「跌破买入日最低价」止损，不再用「当日不再涨停」代偿
        # （野人原话只说「跌破模式止损位」，没有「断板即卖」）。T+1 由 sell() 按 sellable 限制：
        # 当日买入/加仓部分卖不出，只有隔夜底仓会被止损卖出。
        if sleeve == "swing":
            sell(pos, code, pos["qty"], price, "S7", "波段套利：不再涨停，兑现后空仓（吃一波套利再空仓）")
            continue
        floor = _to_float(pos.get("entry_low")) or 0
        if floor and price < floor:
            sell(pos, code, pos["qty"], price, "S7", "跌破买入日最低价：模式止损位无条件走")
            continue
        _snapshot(pos, price, seal_now, vol_now)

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
        if (existing.get("sleeve") or "core") != "core":
            continue
        # B-IN2 推仓：「第二波才是资金真金白银投票」「增量有就拿」——确认才推，不是还在涨停就梭哈
        if (existing.get("stage") or STAGE_PROBE) not in (STAGE_PROBE, STAGE_PUSH):
            continue  # LOCK 锁仓期「不动」，不加仓
        if code not in zt or state["cash"] <= price * 100:
            continue
        absorbed = _divergence_absorbed(code, pools)
        vol_up = _incremental(code, s)
        if not (absorbed or vol_up):
            continue  # 无确认信号：持有不加（试错 → 确认 → 推仓）
        qty = int(state["cash"] / (price * (1 + FEE_RATE)) / 100) * 100
        if qty >= 100:
            cost_total = price * qty * (1 + FEE_RATE)
            old_cost = existing["cost"] * existing["qty"]
            state["cash"] -= cost_total
            existing["qty"] += qty
            existing["cost"] = (old_cost + cost_total) / existing["qty"]
            existing["last"] = price
            existing["last_seal"] = zt[code]["seal"]
            existing["last_volume"] = float(s.get("volume") or 0)
            existing["stage"] = STAGE_PUSH
            reason = f"推仓确认：{absorbed or '增量资金'}"
            _record_trade(state, side="BUY", code=code, name=s["name"],
                          price=price, qty=qty, rule="B-IN2", reason=reason)
            actions.append({"side": "BUY", "code": code, "name": s["name"], "qty": qty,
                            "price": round(price, 3), "rule": "B-IN2", "reason": reason})

    # B-IN1 新开仓：野人「聚焦核心不能玩杂毛」——一次只做候选排序第一的核心，不做分散买入；
    # 无 core 持仓时才开新仓；「目送」的一字加速不接（12-01「加速我去接加速吗」）。
    # 试仓额取「常备仓位 20%~30%」的 30%，确认后由 B-IN2 推仓，再进入 LOCK。
    has_core = any((p.get("sleeve") or "core") == "core" for p in state["positions"].values())
    if not has_core:
        pick = next((s for s in selected
                     if s["code"] not in state["positions"] and s["code"] not in sold
                     and not s.get("watch")), None)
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
                        "sellable": 0,  # T+1：当日买入全部锁仓，跨日后由 _unlock_sellable 解锁
                        "cost": price * (1 + FEE_RATE), "last": price,
                        "entry_rule": rule,
                        "entry_low": float(pick.get("low") or 0),
                        "last_seal": zt.get(code, {}).get("seal") or 0.0,
                        "last_volume": float(pick.get("volume") or 0),
                        "stage": STAGE_PROBE, "sleeve": "core",
                        "lock_reason": None, "lock_since": None,
                    }
                    _record_trade(state, side="BUY", code=code, name=pick["name"],
                                  price=price, qty=qty, rule="B-IN1", reason=f"试仓（依据 {rule}，只做最强核心）")
                    actions.append({"side": "BUY", "code": code, "name": pick["name"], "qty": qty,
                                    "price": round(price, 3), "rule": "B-IN1",
                                    "reason": f"试仓（依据 {rule}，只做最强核心）"})

    # SWING 波段/中军套利：龙头被市场承认后才做（9-29「这个时候你就可以做波段了……吃一波套利，再继续空仓」）
    # 中军客观化：同 sector 涨停梯队内、连板低于龙头、非一字加速；不进入 LOCK，与 core 分账。
    has_swing = any((p.get("sleeve") or "core") == "swing" for p in state["positions"].values())
    leader = _market_leader(pools)
    if leader and not has_swing and state["cash"] > 0:
        leader_sector = zt[leader]["sector"]
        leader_boards = zt[leader]["boards"]
        swings: list[tuple[int, int, str, float]] = []
        for code, row in ctx.items():
            info = zt.get(code)
            if not info or code == leader or (info.get("sector") or "") != leader_sector:
                continue
            if info["boards"] >= leader_boards or _one_word_accel(code, pools, ctx[code]):
                continue
            if code in state["positions"] or code in sold:
                continue
            price = float(row.get("price") or info.get("price") or 0)
            if price <= 0:
                continue
            swings.append((info["boards"], int(row.get("rank") or 999), code, price))
        if swings:
            swings.sort(key=lambda x: (-x[0], x[1]))
            boards, _, code, price = swings[0]
            total = _total_assets(state, prices)
            budget = min(state["cash"], total * TRY_POS_PCT)
            qty = int(budget / (price * (1 + FEE_RATE)) / 100) * 100
            if qty >= 100:
                cost_total = price * qty * (1 + FEE_RATE)
                if cost_total <= state["cash"]:
                    state["cash"] -= cost_total
                    name = str(ctx[code].get("name") or zt[code]["name"])
                    state["positions"][code] = {
                        "name": name, "qty": qty,
                        "sellable": 0,  # T+1：当日买入锁仓，跨日解锁
                        "cost": price * (1 + FEE_RATE), "last": price,
                        "entry_rule": "SWING",
                        "entry_low": float(ctx[code].get("low") or 0),
                        "last_seal": zt[code]["seal"],
                        "last_volume": float(ctx[code].get("volume") or 0),
                        "stage": STAGE_SWING, "sleeve": "swing",
                        "lock_reason": None, "lock_since": None,
                    }
                    reason = f"波段中军套利：龙头 {leader} {leader_boards}板确认，同题材 {boards}板（吃一波套利再空仓）"
                    _record_trade(state, side="BUY", code=code, name=name,
                                  price=price, qty=qty, rule="B-SWING", reason=reason)
                    actions.append({"side": "BUY", "code": code, "name": name, "qty": qty,
                                    "price": round(price, 3), "rule": "B-SWING", "reason": reason})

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
            "indices": _index_snapshot(),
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
            "stage": pos.get("stage") or STAGE_PROBE,
            "sleeve": pos.get("sleeve") or "core",
            "sellable": int(pos.get("sellable", 0)),
            "locked_qty": max(0, int(pos["qty"]) - int(pos.get("sellable", 0))),
            "lock_reason": pos.get("lock_reason"),
            "lock_since": pos.get("lock_since"),
        })
    positions.sort(key=lambda p: -p["market_value"])
    position_pct = (market_value / total_assets * 100) if total_assets > 0 else 0.0
    trades = list(reversed(state["trades"][-500:]))  # 最近 500 笔，新的在前
    sleeves: dict[str, dict[str, float]] = {}
    for p in positions:
        name = p["sleeve"]
        agg = sleeves.setdefault(name, {"market_value": 0.0, "pnl": 0.0, "count": 0})
        agg["market_value"] = round(agg["market_value"] + p["market_value"], 2)
        agg["pnl"] = round(agg["pnl"] + p["pnl"], 2)
        agg["count"] += 1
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
        "sleeves": sleeves,
        "trades": trades,
        "updated_at": state.get("updated_at"),
    }
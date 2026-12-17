"""野人规则选股 + 模拟盘（页面 /yeren-sim 的数据与执行层）。

规则见 openspec/yeren-sim-rules.md；每条买卖都记录触发的规则编号，便于复盘。

口径与硬约束（AGENTS §1/§5/§7）：
- 盘中判断只用「现价 / 当前涨跌幅」（热榜接口实时值），绝不用未收盘的当日收盘价；
- MA5/MA10 用最近 N 个【已收盘】交易日收盘价，现价单独比较；
- 「近5日涨停次数」只统计已收盘交易日；
- 不复权日线，与 server/stock_daily.py 同口径；
- 模拟盘（虚拟 10 万），真实下单无授权、不可行；
- 数据不入库（data/yeren-sim.json 活数据），不参与任何既有信号计算，只写自身状态文件。
"""
from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from typing import Any

from . import paths
from .realtime import CN

# ---------------- 配置（规则参数，见 openspec/yeren-sim-rules.md 变更登记表）----------------
INITIAL_CASH = 100_000.0
MAX_POSITIONS = 5            # 最多持有 5 只（聚焦核心）
# 单笔买入不再限制比例 / 总仓位不再设上限：每笔用满可用现金（可单吊个股满仓），
# 仅保留「最多 5 只」数量上限（用户 2026-12-17 确认）。
CANDIDATE_TOP_N = 30         # F1：热榜排名 ≤ 30
STRONG_PCT = 3.0             # F2：涨跌幅 ≥ 3%
LIMIT_UP_MAIN = 9.8          # F3 主板涨停
LIMIT_UP_GEM = 19.8          # F3 创业板/科创板涨停
VOL_RATIO = 1.3              # F4：当日量 ≥ 近5日均量 × 1.3
MIN_HITS = 2                 # 入选：至少命中 2 条
MIN_SCORE_TO_BUY = 3         # 开仓：评分 ≥ 3
FEE_RATE = 0.0003            # 万三手续费（模拟）
STATE_FILE = paths.DATA / "yeren-sim.json"

_lock = threading.RLock()
_daily_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_DAILY_TTL = 300  # 日线缓存 5 分钟（盘中当日未收盘数据不缓存过久）
_hot_cache: tuple[float, list[dict[str, Any]]] | None = None
_HOT_TTL = 45  # 热榜缓存 45 秒（刷新间隔 2 分钟，避免重叠刷新重复请求）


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
        "positions": {},       # code -> {name, qty, cost, last, ...}
        "trades": [],          # 每笔买卖
        "realized_pnl": 0.0,
        "session_date": None,  # 最近一次刷新的交易日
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
    """创业板(30) / 科创板(68) 涨停幅度 20%。"""
    return code.startswith(("30", "68"))


def _code6(raw: str) -> str:
    """把 SZ002467 / 002467 统一成 6 位代码。"""
    digits = "".join(ch for ch in str(raw) if ch.isdigit())
    return digits[-6:] if len(digits) >= 6 else digits


# ---------------- 数据抓取 ----------------
# 同花顺 App「热榜 → 热股 → 大家都在看」前100（用户 2026-12-17 指定口径，
# 与 App 内榜单逐名一致：order=名次、rate=热度值、tag.concept_tag=概念标签）。
THS_HOT_URL = "https://dq.10jqka.com.cn/fuyao/hot_list_data/out/hot_list/v1/stock"
THS_HOT_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/120.0 Mobile Safari/537.36"),
    "Referer": "https://eq.10jqka.com.cn/",
}
TENCENT_QUOTE_URL = "https://qt.gtimg.cn/q="


def _to_float(raw: Any) -> float | None:
    """宽松转 float：None/空串/非法 → None（热度值个别行可能缺失）。"""
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _tencent_symbol(code: str) -> str:
    """6 位代码 → 腾讯行情前缀代码（沪 sh / 深 sz / 北 bj）。"""
    if code.startswith(("6", "9", "5")):
        return "sh" + code
    if code.startswith(("4", "8")):
        return "bj" + code
    return "sz" + code


def _fill_realtime(rows: list[dict[str, Any]]) -> None:
    """用腾讯实时行情补现价/涨跌幅。

    同花顺热股榜只给热度值与涨跌幅，没有现价，故补这一层（现价只用于 F5 与成交价，
    涨跌幅以腾讯为准并覆盖热榜值，避免两个来源盘中时点差）。逐批 50 只请求；
    补齐失败的股票 price=0：F5 不命中、不参与买入，但保留热榜涨跌幅不影响排名口径。
    """
    import requests

    codes = [r["code"] for r in rows]
    for i in range(0, len(codes), 50):
        chunk = codes[i:i + 50]
        try:
            resp = requests.get(
                TENCENT_QUOTE_URL + ",".join(_tencent_symbol(c) for c in chunk), timeout=10)
            resp.raise_for_status()
            resp.encoding = "gbk"
        except Exception:  # noqa: BLE001  现价补齐失败不影响热榜排名口径
            continue
        by_code = {r["code"]: r for r in rows}
        for line in resp.text.strip().split(";"):
            fields = line.strip().split("~")
            if len(fields) < 33:
                continue
            target = by_code.get(_code6(fields[2]))
            if target is None:
                continue
            try:
                price = float(fields[3] or 0)
                pct = float(fields[32] or 0)
            except ValueError:
                continue
            if price > 0:
                target["price"] = price
                target["pct"] = pct
                target["change"] = round(price - price / (1 + pct / 100), 3)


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
            "heat": _to_float(it.get("rate")),   # 热度值（同花顺 App 展示的「万热度」原值）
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
                "heat": None,
                "industry": "",
                "source": "em",
            })
        except (TypeError, ValueError):
            continue
    return rows


def _fetch_hot_rank() -> list[dict[str, Any]]:
    """热榜前100。

    主源：同花顺「热榜 → 热股 → 大家都在看」前100（dq.10jqka.com.cn，与 App 榜单逐名一致），
          现价用腾讯实时行情补齐。
    降级：东财人气榜 stock_hot_rank_em（同为"人气排名"语义，但本机 push2 常限流）；
          设环境变量 YEREN_HOT_SOURCE=em 可强制走东财。
    两源都失败才抛异常。榜单排名即 F1「聚焦核心」用的 rank。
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


# ---------------- 规则引擎 ----------------
def _score_stock(row: dict[str, Any], daily: list[dict[str, Any]]) -> dict[str, Any]:
    """对单只热榜股计算命中规则与评分。盘中指标只用现价/当前涨跌幅。"""
    hits: list[str] = []
    code, rank, pct = row["code"], row["rank"], row["pct"]

    # F1 聚焦核心
    if rank <= CANDIDATE_TOP_N:
        hits.append("F1")
    # F2 强势动能
    if pct >= STRONG_PCT:
        hits.append("F2")
    # F3 涨停/连板（现价涨跌幅判定）
    limit_up = LIMIT_UP_GEM if _is_gem(code) else LIMIT_UP_MAIN
    if pct >= limit_up:
        hits.append("F3")
    # F4 量能配合：用最近一根【已收盘】日的量 vs 前5日均量（当日未收盘不计入）
    if len(daily) >= 6:
        closes_vol = [float(p.get("volume") or 0) for p in daily[-6:]]
        latest_vol, base = closes_vol[-1], sum(closes_vol[:-1]) / 5
        if base > 0 and latest_vol >= base * VOL_RATIO:
            hits.append("F4")
    # F5 均线多头：MA 用已收盘日，现价单独比较
    if len(daily) >= 10:
        closes = [float(p["close"]) for p in daily if p.get("close") is not None]
        if len(closes) >= 10:
            ma5 = sum(closes[-5:]) / 5
            ma10 = sum(closes[-10:]) / 10
            if row["price"] > ma5 > ma10:
                hits.append("F5")

    # F6 卡异动回避：已收盘日近5日涨停次数 ≥ 2 → 排除
    recent = daily[-5:]
    lu = LIMIT_UP_GEM if _is_gem(code) else LIMIT_UP_MAIN
    limit_days = 0
    for i, p in enumerate(recent):
        if i == 0 or i - 1 < 0:
            prev = None
        else:
            prev = recent[i - 1]
        if prev and prev.get("close") is not None:
            try:
                chg = (float(p["close"]) / float(prev["close"]) - 1) * 100
                if chg >= lu:
                    limit_days += 1
            except (TypeError, ValueError, ZeroDivisionError):
                pass
    excluded = limit_days >= 2

    score = len(hits)
    selected = (not excluded) and score >= MIN_HITS
    return {
        **row,
        "hits": hits,
        "score": score,
        "excluded": excluded,
        "limit_days": limit_days,
        "selected": selected,
    }


def screen_candidates() -> dict[str, Any]:
    """抓热榜 → 并发抓日K → 逐股打分 → 返回候选池（不落盘，纯计算）。"""
    hot = _fetch_hot_rank()
    # 只给可能入选的股票拉日K（强势 或 热榜核心），并发抓取缩短耗时
    need_daily = [row for row in hot if row["pct"] >= STRONG_PCT or row["rank"] <= CANDIDATE_TOP_N]
    daily_map: dict[str, list[dict[str, Any]]] = {}
    if need_daily:
        # 预热：新浪日线解密用 py_mini_racer，8 线程同时首次初始化 V8 会 FATAL 崩溃
        # （process abort，非可捕获异常）。先串行抓一只完成初始化，再并发（2026-12-17 实测稳定）。
        first = need_daily[0]["code"]
        try:
            daily_map[first] = _fetch_daily(first)
        except Exception:
            daily_map[first] = []
        rest = need_daily[1:]
        if rest:
            with ThreadPoolExecutor(max_workers=8) as pool:
                futures = {pool.submit(_fetch_daily, row["code"]): row["code"] for row in rest}
                for fut in as_completed(futures):
                    code = futures[fut]
                    try:
                        daily_map[code] = fut.result()
                    except Exception:
                        daily_map[code] = []
    scored: list[dict[str, Any]] = []
    for row in hot:
        daily = daily_map.get(row["code"], [])
        scored.append(_score_stock(row, daily))
    selected = [s for s in scored if s["selected"]]
    selected.sort(key=lambda s: (-s["score"], s["rank"]))
    return {
        "as_of": _now_iso(),
        "hot_total": len(hot),
        "selected": selected,
        "all_scored": scored,
    }


# ---------------- 模拟盘执行 ----------------
def _total_assets(state: dict[str, Any], prices: dict[str, float]) -> float:
    val = float(state["cash"])
    for code, pos in state["positions"].items():
        price = prices.get(code, pos.get("last") or pos["cost"])
        val += price * pos["qty"]
    return val


def _record_trade(state: dict[str, Any], *, side: str, code: str, name: str,
                  price: float, qty: int, rule: str, pnl: float = 0.0) -> None:
    state["trades"].append({
        "time": _now_iso(), "side": side, "code": code, "name": name,
        "price": round(price, 3), "qty": qty,
        "amount": round(price * qty, 2), "rule": rule,
        "pnl": round(pnl, 2),
    })


def execute_trades(selected: list[dict[str, Any]], prices: dict[str, float]) -> list[dict[str, Any]]:
    """按规则对候选池执行模拟买卖；返回本轮成交列表。"""
    state = _load_state()
    actions: list[dict[str, Any]] = []

    # ---- 先处理卖出（持仓中不在候选池 或 触发卖出规则）----
    sel_codes = {s["code"] for s in selected} if selected else set()
    for code, pos in list(state["positions"].items()):
        price = prices.get(code, pos.get("last") or pos["cost"])
        pct = (price / pos["cost"] - 1) * 100
        sell_qty, rule, reason = 0, "", ""
        # S-OUT2 止盈
        if pct >= 15:
            sell_qty, rule = pos["qty"], "S-OUT2"
        # S-OUT1 冲高降成本（卖一半）
        elif pct >= 8:
            sell_qty, rule = (pos["qty"] // 2 // 100) * 100, "S-OUT1"
        # S-OUT3 止损
        elif pct <= -5:
            sell_qty, rule = pos["qty"], "S-OUT3"
        # S-OUT4 走弱离场：不在候选池视为走弱（退潮/失去核心地位）
        elif code not in sel_codes:
            sell_qty, rule = pos["qty"], "S-OUT4"
        if sell_qty > 0:
            proceeds = price * sell_qty * (1 - FEE_RATE)
            cost_basis = pos["cost"] * sell_qty
            pnl = proceeds - cost_basis
            state["cash"] += proceeds
            state["realized_pnl"] += pnl
            pos["qty"] -= sell_qty
            pos["last"] = price
            _record_trade(state, side="SELL", code=code, name=pos["name"],
                          price=price, qty=sell_qty, rule=rule, pnl=pnl)
            actions.append({"side": "SELL", "code": code, "name": pos["name"],
                            "qty": sell_qty, "price": round(price, 3), "rule": rule,
                            "pnl": round(pnl, 2)})
            if pos["qty"] <= 0:
                del state["positions"][code]

    # ---- 再处理买入 ----
    for s in selected:
        code = s["code"]
        if code in state["positions"]:
            continue  # 加仓 B-IN2 暂不启用
        if len(state["positions"]) >= MAX_POSITIONS:
            break
        if s["score"] < MIN_SCORE_TO_BUY:
            continue
        # 不设单笔比例/总仓位上限：用满当前可用现金（可单吊个股满仓）
        price = s["price"]
        if price <= 0:
            continue
        cash = state["cash"]
        qty = int(cash / (price * (1 + FEE_RATE)) / 100) * 100
        if qty < 100:
            continue
        cost_total = price * qty * (1 + FEE_RATE)
        if cost_total > cash:
            continue
        state["cash"] -= cost_total
        state["positions"][code] = {
            "name": s["name"], "qty": qty,
            "cost": price * (1 + FEE_RATE), "last": price,
            "entry_rule": "B-IN1", "entry_score": s["score"],
        }
        _record_trade(state, side="BUY", code=code, name=s["name"],
                      price=price, qty=qty, rule="B-IN1")
        actions.append({"side": "BUY", "code": code, "name": s["name"],
                        "qty": qty, "price": round(price, 3), "rule": "B-IN1"})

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
                "data_state": "error", "error": f"热榜抓取失败：{type(exc).__name__}: {exc}",
                "as_of": _now_iso(), "selected": [], "account": None,
            }
        selected = screen["selected"]
        prices = {s["code"]: s["price"] for s in selected}
        actions: list[dict[str, Any]] = []
        if refresh:
            try:
                actions = execute_trades(selected, prices)
            except Exception as exc:
                return {
                    "data_state": "error", "error": f"模拟盘执行失败：{type(exc).__name__}: {exc}",
                    "as_of": _now_iso(), "selected": selected, "account": None,
                }
        state = _load_state()
        account = account_snapshot(state, prices)
        return {
            "data_state": "ready",
            "as_of": screen["as_of"],
            "hot_total": screen["hot_total"],
            "selected": selected,
            "actions": actions,
            "account": account,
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
    trades = list(reversed(state["trades"][-500:]))  # 最近 500 笔（全部历史），新的在前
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

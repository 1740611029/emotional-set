"""支撑压力方法有效性回测（研究脚本；不改生产逻辑、不调参）。

口径（2026-12-16 与用户确认）：
- 评价区间：近 3 年。点位登记日 ∈ [2023-12-15, 数据末端]；上证指数/科创50/创业板50 日线。
- 点位生成复用 support_resistance 生产函数：逐日截面只取当日及以前数据
  （波段点右 3 根确认、缺口回补判定等都只看截面内数据），无未来函数。
- 判定（收盘确认制）：价格首次触及点位边沿（±0.5×容差）后 10 根 K 线内，
  收盘价穿越区域外沿 0.5×容差 = 破；期满未破 = 守住；盘中影线穿越不算。支撑/压力镜像。
- 去重：同一结构（同方法同侧、中心价差 ≤ 容差）存活期间只登记 1 次；
  守住后价格离开 1×容差再触及记新样本；跌破即失效不再跟踪
  （守住后未离开又跌破的不重复计数，守住率因此略偏乐观，如实披露）。
  从未触及的结构不进分母；末端观察窗不足 10 根的样本记 censored 不进分母。
- 动态线（MA/BOLL/唐奇安）按触及事件采样：前收明确在线另一侧、当根触及线位 = 一次触及；
  判定一律用前一日线位（昨日收盘已知），消除唐奇安通道含当根 bar 的自指
  （含当日最高价的 20 日最高在数学上不可能被当日收盘突破，会虚假得出 100% 守住率）。
- 通道/趋势线按登记时斜率投影、最多跟踪 120 根；跌破即失效。
- 枢轴点为单日点位：用 T-1 的 H/L/C 计算，评价 T 日当根表现（触及且收住 = 守住）。
- 所有比率带样本量 n 与 Wilson 95% 置信区间；本次只评价、不调参。
"""
from __future__ import annotations

import json
import math
import time
from collections import defaultdict
from pathlib import Path

import numpy as np
import pandas as pd

from fetch_market import INDEX_RAW, SUPPORT_RESISTANCE_INDEXES
from support_resistance import (
    MIN_ZONE_RATIO,
    ZONE_ATR_MULTIPLIER,
    _level,
    active_box,
    add_indicators,
    confirmed_pivots,
    confluence_zones,
    fibonacci_levels,
    indicator_levels,
    pivot_levels,
    prepare_daily,
    round_levels,
    swing_zones,
    trend_channels,
    unfilled_gaps,
    volume_profile_levels,
)

EVAL_START = pd.Timestamp("2023-12-15")  # 近 3 年：数据末端 2026-12-15 回推
HOLD_WINDOW = 10      # 触及后判定窗口（根 K 线）
EDGE_TOL = 0.5        # 触及/突破判定的边沿容差倍数
REARM_TOL = 1.0       # 守住后重新计样所需的价格离开幅度（容差倍数）
CHANNEL_MAX_TRACK = 120

METHOD_CN = {
    "confluence": "重点共振区", "swing": "前高前低", "channel": "通道/趋势线",
    "box": "震荡箱体", "gap": "未回补缺口", "fib": "斐波那契回撤",
    "round": "整数关口", "ma": "移动平均线", "boll": "布林带",
    "donchian": "唐奇安通道", "pivot": "经典枢轴点", "volume": "量能分布",
}
METHOD_ORDER = list(METHOD_CN)
ROLE_CN = {"support": "支撑", "resistance": "压力"}

INDICATOR_LINES = [
    ("ma20", "ma", "MA20"), ("ma60", "ma", "MA60"),
    ("ma120", "ma", "MA120"), ("ma250", "ma", "MA250"),
    ("boll_upper", "boll", "上轨"), ("boll_mid", "boll", "中轨"), ("boll_lower", "boll", "下轨"),
    ("donchian_upper", "donchian", "上轨"), ("donchian_lower", "donchian", "下轨"),
]


def section_levels(sub: pd.DataFrame, pivots: list[dict]):
    """复刻 analyze_timeframe 的点位装配顺序（含通道/箱体扁平化与共振输入），保证口径一致。"""
    close = float(sub["close"].iloc[-1])
    atr_raw = float(sub["atr14"].iloc[-1])
    atr = atr_raw if math.isfinite(atr_raw) and atr_raw > 0 else close * 0.01
    tol = max(atr * ZONE_ATR_MULTIPLIER, close * MIN_ZONE_RATIO)

    levels = indicator_levels(sub, tol)
    levels.extend(swing_zones(sub, pivots, "daily", tol))
    channels = trend_channels(sub, pivots, "daily", tol)
    box = active_box(sub, "daily", tol)
    levels.extend(unfilled_gaps(sub, "daily", tol))
    levels.extend(fibonacci_levels(sub, pivots, "daily", tol))
    levels.extend(pivot_levels(sub, tol))  # 枢轴参与共振计算（与生产一致），但不作静态登记
    volume_levels, _profile = volume_profile_levels(sub, "daily", tol)
    levels.extend(volume_levels)
    levels.extend(round_levels(sub, tol))

    for channel in channels:
        for side in ("upper", "lower"):
            line = channel[side]
            if line is None:
                continue
            levels.append(_level(
                f"{channel['id']}-{side}", "channel",
                f"{channel['label']}{'上轨' if side == 'upper' else '下轨'}",
                "channel", line["end_value"], close, tol, role=line["role"],
                start_date=channel["start_date"], end_date=channel["end_date"],
                valid_from=channel["valid_from"], touch_count=channel["touch_count"],
                channel_id=channel["id"], anchors=channel["anchors"],
                description=channel["description"],
            ))
    if box:
        for side in ("upper", "lower"):
            levels.append(_level(
                f"{box['id']}-{side}", "box", f"箱体{'上沿' if side == 'upper' else '下沿'}",
                "box_boundary", float(box[side]), close, tol,
                start_date=box["start_date"], end_date=box["end_date"],
                touch_count=box[f"{side}_touches"], description=box["description"],
            ))
    confluences = confluence_zones(levels, close, tol, "daily")
    return levels, channels, confluences, tol


def static_sub_label(level: dict) -> str:
    method = level["method"]
    if method == "fib":
        return f"fib:{level.get('ratio')}"
    if method == "volume":
        return f"volume:{level['id'].split('-')[1]}"
    if method == "box":
        return "box:上沿" if level["id"].endswith("-upper") else "box:下沿"
    return method


def register_static(registry: dict, method: str, sub: str, role: str,
                    lower: float, upper: float, tol: float, t0: int) -> None:
    """同方法同侧且中心价差 ≤ 容差的存活结构视为同一物理结构，不重复登记。"""
    center = (lower + upper) / 2
    for item in registry[(method, role)]:
        if item["alive"] and abs(item["center"] - center) <= max(item["tol"], tol):
            return
    registry[(method, role)].append({
        "method": method, "sub": sub, "role": role, "kind": "static",
        "L": lower, "U": upper, "center": center, "tol": tol, "t0": t0, "alive": True,
    })


def eval_structure(struct: dict, low: np.ndarray, high: np.ndarray, close: np.ndarray,
                   t_end: int) -> list[tuple[int, str]]:
    """静态区域/斜率投影的状态机：armed → touched → held/broken → cooldown/dead。"""
    samples: list[tuple[int, str]] = []
    role = struct["role"]
    tol = struct["tol"]
    state, s = "armed", None
    t = struct["t0"] + 1
    while t <= t_end:
        if struct["kind"] == "proj":
            if t > struct["deadline"]:
                break
            edge = struct["base"] + struct["slope"] * (t - struct["t0"])
            lower = upper = edge
        else:
            lower, upper = struct["L"], struct["U"]
        if state == "armed":
            if role == "support":
                if low[t] <= upper + EDGE_TOL * tol:
                    if close[t] < lower - EDGE_TOL * tol:
                        samples.append((t, "broken"))
                        struct["alive"] = False
                        return samples
                    s, state = t, "touched"
            else:
                if high[t] >= lower - EDGE_TOL * tol:
                    if close[t] > upper + EDGE_TOL * tol:
                        samples.append((t, "broken"))
                        struct["alive"] = False
                        return samples
                    s, state = t, "touched"
        elif state == "touched":
            broken = close[t] < lower - EDGE_TOL * tol if role == "support" else close[t] > upper + EDGE_TOL * tol
            if broken:
                samples.append((s, "broken"))
                struct["alive"] = False
                return samples
            if t - s + 1 >= HOLD_WINDOW:
                samples.append((s, "held"))
                s, state = None, "cooldown"
        else:  # cooldown：等价格离开 1×容差再武装；期间直接穿越不重复计数，结构失效
            if role == "support":
                if close[t] > upper + REARM_TOL * tol:
                    state = "armed"
                elif close[t] < lower - EDGE_TOL * tol:
                    struct["alive"] = False
                    return samples
            else:
                if close[t] < lower - REARM_TOL * tol:
                    state = "armed"
                elif close[t] > upper + EDGE_TOL * tol:
                    struct["alive"] = False
                    return samples
        t += 1
    if s is not None:
        samples.append((s, "censored"))
    return samples


def eval_dynamic_line(values: np.ndarray, low: np.ndarray, high: np.ndarray,
                      close: np.ndarray, tols: np.ndarray,
                      t_start: int, t_end: int) -> list[tuple[str, int, str]]:
    """动态线（MA/BOLL/唐奇安）按触及事件采样；判定用前一日线位，支撑/压力角色由当时价格位置决定。"""
    samples: list[tuple[str, int, str]] = []
    state, role, s = "flat", None, None
    for t in range(t_start, t_end + 1):
        value = values[t - 1]  # 前一日线位：昨日收盘后已知，避免含当根 bar 的自指
        if not math.isfinite(value):
            continue
        tol = tols[t - 1]
        if state == "flat":
            if close[t - 1] > value + EDGE_TOL * tol and low[t] <= value + EDGE_TOL * tol:
                if close[t] < value - EDGE_TOL * tol:
                    samples.append(("support", t, "broken"))
                else:
                    state, role, s = "touched", "support", t
            elif close[t - 1] < value - EDGE_TOL * tol and high[t] >= value - EDGE_TOL * tol:
                if close[t] > value + EDGE_TOL * tol:
                    samples.append(("resistance", t, "broken"))
                else:
                    state, role, s = "touched", "resistance", t
        elif state == "touched":
            broken = close[t] < value - EDGE_TOL * tol if role == "support" else close[t] > value + EDGE_TOL * tol
            if broken:
                samples.append((role, s, "broken"))
                state, s = "reset", None
            elif t - s + 1 >= HOLD_WINDOW:
                samples.append((role, s, "held"))
                state, s = "reset", None
        else:  # reset：价格离开线位 1×容差（含反向穿越）后才允许下一次触及样本
            if close[t] > value + REARM_TOL * tol or close[t] < value - REARM_TOL * tol:
                state = "flat"
    if state == "touched":
        samples.append((role, s, "censored"))
    return samples


def eval_pivots(low: np.ndarray, high: np.ndarray, close: np.ndarray, tols: np.ndarray,
                t_start: int, t_end: int) -> list[tuple[str, str, int, str]]:
    """经典五点枢轴：T-1 的 H/L/C 出点位，T 日当根判定；角色按 T-1 收盘相对位置。"""
    samples: list[tuple[str, str, int, str]] = []
    for t in range(t_start, t_end + 1):
        basis_h, basis_l, basis_c = high[t - 1], low[t - 1], close[t - 1]
        pivot = (basis_h + basis_l + basis_c) / 3
        values = {
            "R2": pivot + (basis_h - basis_l), "R1": 2 * pivot - basis_l, "P": pivot,
            "S1": 2 * pivot - basis_h, "S2": pivot - (basis_h - basis_l),
        }
        tol = tols[t - 1]
        for name, value in values.items():
            if basis_c > value:
                role = "support"
            elif basis_c < value:
                role = "resistance"
            else:
                continue
            if role == "support":
                if low[t] <= value + EDGE_TOL * tol:
                    samples.append((name, role, t, "broken" if close[t] < value - EDGE_TOL * tol else "held"))
            else:
                if high[t] >= value - EDGE_TOL * tol:
                    samples.append((name, role, t, "broken" if close[t] > value + EDGE_TOL * tol else "held"))
    return samples


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    denom = 1 + z * z / n
    center = p + z * z / (2 * n)
    margin = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return ((center - margin) / denom * 100, (center + margin) / denom * 100)


def run() -> dict:
    started = time.time()
    # stats[(method, role)] / detail[(sub, role)]：触及样本计数；never[(method, role)]：从未触及结构数
    stats = defaultdict(lambda: {"held": 0, "broken": 0, "censored": 0})
    detail = defaultdict(lambda: {"held": 0, "broken": 0, "censored": 0})
    never = defaultdict(int)
    registered = defaultdict(int)
    per_index = defaultdict(lambda: defaultdict(int))  # per_index[code][(method,role)] = 触及数

    for code, name in SUPPORT_RESISTANCE_INDEXES.items():
        frame = add_indicators(prepare_daily(pd.read_csv(INDEX_RAW / f"{code}.csv")))
        n = len(frame)
        dates = frame["date"]
        t_start = int(frame.index[dates >= EVAL_START][0])
        t_end = n - 1
        pivots_all = confirmed_pivots(frame)
        confirmed_at = np.array([p["confirmed_index"] for p in pivots_all])

        low = frame["low"].to_numpy(dtype=float)
        high = frame["high"].to_numpy(dtype=float)
        close = frame["close"].to_numpy(dtype=float)
        atr = frame["atr14"].to_numpy(dtype=float)
        atr_safe = np.where(np.isfinite(atr) & (atr > 0), atr, close * 0.01)
        tols = np.maximum(atr_safe * ZONE_ATR_MULTIPLIER, close * MIN_ZONE_RATIO)

        registry: dict = defaultdict(list)
        channel_registry: dict[str, dict] = {}

        for t in range(t_start, t_end + 1):
            sub = frame.iloc[: t + 1]
            usable = [p for p, ci in zip(pivots_all, confirmed_at, strict=True) if ci <= t]
            levels, channels, confluences, tol = section_levels(sub, usable)

            for level in levels:
                method = level["method"]
                if method not in {"swing", "gap", "fib", "volume", "round", "box"}:
                    continue
                if level["role"] not in ("support", "resistance") or level["value"] is None:
                    continue
                lower = level["lower"] if level["lower"] is not None else level["value"]
                upper = level["upper"] if level["upper"] is not None else level["value"]
                before = len(registry[(method, level["role"])])
                register_static(registry, method, static_sub_label(level), level["role"],
                                float(lower), float(upper), tol, t)
                if len(registry[(method, level["role"])]) > before:
                    registered[(method, level["role"])] += 1

            for level in confluences:
                if level["role"] not in ("support", "resistance") or level["value"] is None:
                    continue
                lower = level["lower"] if level["lower"] is not None else level["value"]
                upper = level["upper"] if level["upper"] is not None else level["value"]
                before = len(registry[("confluence", level["role"])])
                register_static(registry, "confluence", "confluence", level["role"],
                                float(lower), float(upper), tol, t)
                if len(registry[("confluence", level["role"])]) > before:
                    registered[("confluence", level["role"])] += 1

            for channel in channels:
                for side in ("upper", "lower"):
                    line = channel[side]
                    if line is None:
                        continue
                    key = f"{channel['id']}-{side}"
                    existing = channel_registry.get(key)
                    if existing is not None and existing["alive"]:
                        continue
                    channel_registry[key] = {
                        "method": "channel",
                        "sub": "channel:通道" if channel["kind"] == "channel" else "channel:趋势线",
                        "role": line["role"], "kind": "proj",
                        "base": float(line["end_value"]),
                        "slope": float(channel["slope_per_bar"]),
                        "tol": tol, "t0": t, "alive": True,
                        "deadline": min(t + CHANNEL_MAX_TRACK, t_end),
                    }
                    registered[("channel", line["role"])] += 1
        print(f"[{code} {name}] 截面完成：登记结构 {sum(len(v) for v in registry.values()) + len(channel_registry)} 个", flush=True)

        structures = [item for items in registry.values() for item in items]
        structures.extend(channel_registry.values())
        for struct in structures:
            samples = eval_structure(struct, low, high, close, t_end)
            if not samples:
                never[(struct["method"], struct["role"])] += 1
            for t_touch, outcome in samples:
                stats[(struct["method"], struct["role"])][outcome] += 1
                detail[(struct["sub"], struct["role"])][outcome] += 1
                if outcome in ("held", "broken"):
                    per_index[code][(struct["method"], struct["role"])] += 1

        for field, method, sub_label in INDICATOR_LINES:
            values = frame[field].to_numpy(dtype=float)
            for role, _t, outcome in eval_dynamic_line(values, low, high, close, tols, t_start, t_end):
                stats[(method, role)][outcome] += 1
                detail[(f"{method}:{sub_label}", role)][outcome] += 1
                if outcome in ("held", "broken"):
                    per_index[code][(method, role)] += 1

        for name, role, _t, outcome in eval_pivots(low, high, close, tols, t_start, t_end):
            stats[("pivot", role)][outcome] += 1
            detail[(f"pivot:{name}", role)][outcome] += 1
            if outcome in ("held", "broken"):
                per_index[code][("pivot", role)] += 1
        print(f"[{code} {name}] 评估完成", flush=True)

    return {
        "config": {
            "eval_start": str(EVAL_START.date()), "hold_window": HOLD_WINDOW,
            "edge_tol": EDGE_TOL, "rearm_tol": REARM_TOL, "channel_max_track": CHANNEL_MAX_TRACK,
            "indices": dict(SUPPORT_RESISTANCE_INDEXES),
        },
        "stats": {f"{m}|{r}": v for (m, r), v in stats.items()},
        "detail": {f"{s}|{r}": v for (s, r), v in detail.items()},
        "registered": {f"{m}|{r}": v for (m, r), v in registered.items()},
        "never_touched": {f"{m}|{r}": v for (m, r), v in never.items()},
        "per_index": {code: {f"{m}|{r}": v for (m, r), v in items.items()}
                      for code, items in per_index.items()},
        "elapsed_sec": round(time.time() - started, 1),
    }


def print_report(result: dict) -> None:
    stats = {tuple(key.split("|")): val for key, val in result["stats"].items()}
    detail = {tuple(key.split("|")): val for key, val in result["detail"].items()}
    registered = {tuple(key.split("|")): val for key, val in result["registered"].items()}
    never = {tuple(key.split("|")): val for key, val in result["never_touched"].items()}

    print("\n========== 方法 × 角色 汇总（3 只指数合计） ==========")
    header = f"{'方法':<8}{'角色':<5}{'登记结构':>6}{'触及n':>7}{'守住':>6}{'守住率%':>8}{'Wilson95%':>16}{'窗不足':>6}{'未触及':>6}"
    print(header)
    for method in METHOD_ORDER:
        for role in ("resistance", "support"):
            cell = stats.get((method, role))
            if cell is None:
                continue
            n = cell["held"] + cell["broken"]
            rate = cell["held"] / n * 100 if n else float("nan")
            lo, hi = wilson(cell["held"], n)
            reg = registered.get((method, role), 0)
            reg_text = str(reg) if method not in ("ma", "boll", "donchian", "pivot") else "动态"
            print(f"{METHOD_CN[method]:<8}{ROLE_CN[role]:<5}{reg_text:>6}{n:>7}{cell['held']:>6}"
                  f"{rate:>8.1f}{f'[{lo:.0f},{hi:.0f}]':>16}{cell['censored']:>6}{never.get((method, role), 0):>6}")

    print("\n========== 细分（子方法 × 角色） ==========")
    for sub in sorted({key[0] for key in detail}):
        for role in ("resistance", "support"):
            cell = detail.get((sub, role))
            if cell is None:
                continue
            n = cell["held"] + cell["broken"]
            rate = cell["held"] / n * 100 if n else float("nan")
            lo, hi = wilson(cell["held"], n)
            print(f"{sub:<18}{ROLE_CN[role]:<5}{n:>7}{cell['held']:>6}{rate:>8.1f}{f'[{lo:.0f},{hi:.0f}]':>16}{cell['censored']:>6}")

    print("\n========== 分指数触及样本数（held+broken） ==========")
    for code, items in result["per_index"].items():
        line = " ".join(f"{key}={val}" for key, val in sorted(items.items()))
        print(f"{code}: {line}")


if __name__ == "__main__":
    result = run()
    print_report(result)
    out = Path(__file__).resolve().parents[1] / "data" / "research" / "sr-method-evaluation-2026-12-16.json"
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n留痕：{out}（耗时 {result['elapsed_sec']}s）")

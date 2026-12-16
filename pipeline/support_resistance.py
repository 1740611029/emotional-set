"""指数支撑位/压力位自动识别（独立展示层，不参与既有顶底信号）。

固定口径：
- 输入为新浪公开指数不复权日线；周线由同一批日线聚合，最新周是否完整由交易日历判定。
- 波段点必须等待右侧 3 根同周期 K 线后才能确认；同时保留转折点与确认日期。
- 水平位置优先输出区域并保留中心参考点；斜率通道只使用已确认波段点。
- 成交量分布是按收盘价把整根 K 线成交量归入 24 个价格格的近似，不是真实筹码分布。
- 所有结果只描述截至数据尾日已经可见的结构，不生成买卖信号或收益预测。
"""
from __future__ import annotations

import math
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from itertools import combinations
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from fetch_market import INDEX_RAW, INDEX_SOURCE, SUPPORT_RESISTANCE_INDEXES
from trading_calendar import trading_days

ALGORITHM_VERSION = "index-support-resistance-auto-v1.0"
CN = ZoneInfo("Asia/Shanghai")
MA_WINDOWS = (20, 60, 120, 250)
PIVOT_LEFT = 3
PIVOT_RIGHT = 3
BOLL_WINDOW = 20
BOLL_STD = 2.0
DONCHIAN_WINDOW = 20
ATR_PERIOD = 14
ZONE_ATR_MULTIPLIER = 0.45
MIN_ZONE_RATIO = 0.003
FIB_RATIOS = (0.236, 0.382, 0.5, 0.618, 0.786)
PROFILE_BINS = 24
VALUE_AREA_RATIO = 0.70
BAR_LIMITS = {"daily": 260, "weekly": 180}
LOOKBACKS = {
    "daily": {"swing": 250, "channel": 180, "fib": 180, "gap": 250, "profile": 120},
    "weekly": {"swing": 156, "channel": 104, "fib": 104, "gap": 156, "profile": 104},
}

METHODOLOGY = [
    {
        "name": "趋势线与价格通道",
        "source": "StockCharts ChartSchool",
        "url": "https://chartschool.stockcharts.com/table-of-contents/chart-analysis/chart-patterns/price-channel",
        "note": "至少两个反应高/低点确定主趋势线，另一侧以平行线构成通道；自动规则额外记录确认日期和触及次数。",
    },
    {
        "name": "经典五点枢轴点",
        "source": "盈透证券 TWS 用户指南",
        "url": "https://www.ibtws.com/cn/software/tws/usersguidebook/technicalanalytics/pivot_points.htm",
        "note": "P=(H+L+C)/3，R1=2P-L，S1=2P-H，R2=P+(H-L)，S2=P-(H-L)；使用上一根同周期 K 线。",
    },
    {
        "name": "前高前低、缺口、整数关口与共振",
        "source": "东方财富财富号交易博主方法（非一手研究）",
        "url": "https://caifuhao.eastmoney.com/news/20261208113314846367840",
        "note": "采用区域而非绝对精确点，关注角色互换与多方法重合；博主经验仅作方法参考，不代表有效性保证。",
    },
    {
        "name": "成交量价格分布",
        "source": "StockCharts ChartSchool 方法索引",
        "url": "https://chartschool.stockcharts.com/table-of-contents/technical-indicators-and-overlays",
        "note": "按价格区间汇总历史成交量，POC/VAH/VAL 与高量节点只代表历史成交密集，不等于当前真实持仓或套牢盘。",
    },
]


def _number(value: Any) -> float | None:
    """统一转为两位小数；NaN/inf 不进入 JSON，显示采用常见四舍五入而非银行家舍入。"""
    if value is None:
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(result):
        return None
    return float(Decimal(str(result)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _date(value: Any) -> str:
    return pd.Timestamp(value).strftime("%Y-%m-%d")


def _role(close: float, value: float, lower: float | None = None,
          upper: float | None = None, tolerance: float = 0.0) -> str:
    """按最新收盘价划分当前角色；价格落在区域内时标为 near，不强行归为支撑或压力。"""
    low = value if lower is None else lower
    high = value if upper is None else upper
    margin = tolerance * 0.15
    if high < close - margin:
        return "support"
    if low > close + margin:
        return "resistance"
    return "near"


def _level(level_id: str, method: str, label: str, kind: str, value: float,
           close: float, tolerance: float, **extra: Any) -> dict[str, Any]:
    lower = extra.get("lower")
    upper = extra.get("upper")
    role = extra.pop("role", None) or _role(close, value, lower, upper, tolerance)
    return {
        "id": level_id,
        "method": method,
        "label": label,
        "kind": kind,
        "value": _number(value),
        "lower": _number(lower),
        "upper": _number(upper),
        "role": role,
        **extra,
    }


def prepare_daily(frame: pd.DataFrame) -> pd.DataFrame:
    """标准化 OHLCV，仅保留真实记录；不插值、不前向填充。"""
    required = ["date", "open", "high", "low", "close", "volume"]
    missing = [column for column in required if column not in frame.columns]
    if missing:
        raise ValueError(f"指数日线缺少字段：{missing}")
    columns = required + (["partial"] if "partial" in frame.columns else [])
    result = frame[columns].copy()
    result["date"] = pd.to_datetime(result["date"], errors="raise")
    for column in required[1:]:
        result[column] = pd.to_numeric(result[column], errors="coerce")
    result = (
        result.dropna(subset=["date", "open", "high", "low", "close"])
        .sort_values("date")
        .drop_duplicates("date", keep="last")
        .reset_index(drop=True)
    )
    result["volume"] = result["volume"].fillna(0.0)
    if result.empty:
        raise ValueError("指数无有效 OHLC 日线")
    invalid = (result["high"] < result["low"]) | (result[["open", "close", "high", "low"]] <= 0).any(axis=1)
    if invalid.any():
        raise ValueError(f"指数日线存在 {int(invalid.sum())} 条非法 OHLC 记录")
    return result


def resample_weekly(frame: pd.DataFrame) -> pd.DataFrame:
    """聚合为周五口径周线；date 使用该周真实最后交易日，最新周单独给 partial 标记。"""
    work = frame.copy()
    periods = work["date"].dt.to_period("W-FRI")
    rows: list[dict[str, Any]] = []
    for _, group in work.groupby(periods, sort=True):
        rows.append({
            "date": group["date"].iloc[-1],
            "open": group["open"].iloc[0],
            "high": group["high"].max(),
            "low": group["low"].min(),
            "close": group["close"].iloc[-1],
            "volume": group["volume"].sum(),
            "partial": False,
        })
    result = pd.DataFrame(rows)
    if result.empty:
        return result

    latest = result["date"].iloc[-1]
    latest_period = latest.to_period("W-FRI")
    days = trading_days() or []
    week_days = [
        day for day in days
        if latest_period.start_time.date() <= day <= latest_period.end_time.date()
    ]
    if week_days:
        partial = latest.date() < max(week_days)
    else:
        # 无交易日历时保守按周五判断，并在 payload 暴露 partial，绝不冒充完整周线。
        partial = latest.weekday() != 4
    result.loc[result.index[-1], "partial"] = bool(partial)
    return result


def add_indicators(frame: pd.DataFrame) -> pd.DataFrame:
    """均线、布林带与唐奇安通道；布林带使用样本标准差（ddof=1）。"""
    result = frame.copy()
    close = result["close"]
    for window in MA_WINDOWS:
        result[f"ma{window}"] = close.rolling(window, min_periods=window).mean()
    mid = close.rolling(BOLL_WINDOW, min_periods=BOLL_WINDOW).mean()
    std = close.rolling(BOLL_WINDOW, min_periods=BOLL_WINDOW).std(ddof=1)
    result["boll_mid"] = mid
    result["boll_upper"] = mid + BOLL_STD * std
    result["boll_lower"] = mid - BOLL_STD * std
    result["donchian_upper"] = result["high"].rolling(
        DONCHIAN_WINDOW, min_periods=DONCHIAN_WINDOW
    ).max()
    result["donchian_lower"] = result["low"].rolling(
        DONCHIAN_WINDOW, min_periods=DONCHIAN_WINDOW
    ).min()

    previous_close = close.shift(1)
    true_range = pd.concat([
        result["high"] - result["low"],
        (result["high"] - previous_close).abs(),
        (result["low"] - previous_close).abs(),
    ], axis=1).max(axis=1)
    result["atr14"] = true_range.ewm(
        alpha=1 / ATR_PERIOD, adjust=False, min_periods=ATR_PERIOD
    ).mean()
    return result


def confirmed_pivots(frame: pd.DataFrame, left: int = PIVOT_LEFT,
                     right: int = PIVOT_RIGHT) -> list[dict[str, Any]]:
    """唯一局部高/低点；只有右侧 right 根已发生后才进入结果。"""
    highs = frame["high"].to_numpy(dtype=float)
    lows = frame["low"].to_numpy(dtype=float)
    dates = frame["date"]
    pivots: list[dict[str, Any]] = []
    for index in range(left, len(frame) - right):
        high_window = highs[index - left:index + right + 1]
        low_window = lows[index - left:index + right + 1]
        is_high = highs[index] == high_window.max() and np.count_nonzero(high_window == highs[index]) == 1
        is_low = lows[index] == low_window.min() and np.count_nonzero(low_window == lows[index]) == 1
        for kind, price, active in (("high", highs[index], is_high), ("low", lows[index], is_low)):
            if active:
                pivots.append({
                    "index": index,
                    "date": _date(dates.iloc[index]),
                    "price": float(price),
                    "kind": kind,
                    "confirmed_index": index + right,
                    "confirmed_date": _date(dates.iloc[index + right]),
                })
    return sorted(pivots, key=lambda item: (item["index"], item["kind"]))


def _recent_pivots(pivots: list[dict[str, Any]], frame: pd.DataFrame,
                   lookback: int) -> list[dict[str, Any]]:
    cutoff = max(0, len(frame) - lookback)
    return [item for item in pivots if item["index"] >= cutoff]


def swing_zones(frame: pd.DataFrame, pivots: list[dict[str, Any]], timeframe: str,
                tolerance: float) -> list[dict[str, Any]]:
    close = float(frame["close"].iloc[-1])
    recent = _recent_pivots(pivots, frame, LOOKBACKS[timeframe]["swing"])
    clusters: list[list[dict[str, Any]]] = []
    for pivot in sorted(recent, key=lambda item: item["price"]):
        if not clusters:
            clusters.append([pivot])
            continue
        center = float(np.mean([item["price"] for item in clusters[-1]]))
        if abs(pivot["price"] - center) <= tolerance:
            clusters[-1].append(pivot)
        else:
            clusters.append([pivot])

    candidates: list[dict[str, Any]] = []
    for cluster in clusters:
        prices = [float(item["price"]) for item in cluster]
        center = float(np.mean(prices))
        lower = min(prices) - tolerance * 0.20
        upper = max(prices) + tolerance * 0.20
        high_count = sum(item["kind"] == "high" for item in cluster)
        low_count = sum(item["kind"] == "low" for item in cluster)
        last = max(cluster, key=lambda item: item["index"])
        candidates.append({
            "center": center,
            "lower": lower,
            "upper": upper,
            "cluster": cluster,
            "high_count": high_count,
            "low_count": low_count,
            "last": last,
            "role": _role(close, center, lower, upper, tolerance),
            "distance": abs(center - close),
        })

    selected: list[dict[str, Any]] = []
    for role, limit in (("support", 4), ("resistance", 4), ("near", 2)):
        group = [item for item in candidates if item["role"] == role]
        group.sort(key=lambda item: (item["distance"], -len(item["cluster"])))
        selected.extend(group[:limit])

    levels: list[dict[str, Any]] = []
    for item in selected:
        cluster = sorted(item["cluster"], key=lambda pivot: pivot["index"])
        touches = len(cluster)
        anchors = [{
            "date": pivot["date"], "price": _number(pivot["price"]),
            "kind": pivot["kind"], "confirmed_date": pivot["confirmed_date"],
        } for pivot in cluster]
        levels.append(_level(
            f"swing-{timeframe}-{cluster[0]['date']}-{round(item['center'], 2)}",
            "swing", f"前高前低·{touches} 次", "zone", item["center"], close, tolerance,
            lower=item["lower"], upper=item["upper"],
            start_date=cluster[0]["date"], end_date=_date(frame["date"].iloc[-1]),
            valid_from=max(pivot["confirmed_date"] for pivot in cluster),
            touch_count=touches, high_count=item["high_count"], low_count=item["low_count"],
            anchors=anchors,
            description="3+3 根 K 线确认波段点，按 0.45×ATR14（且不低于点位 0.3%）聚类；支撑压力可角色互换。",
        ))
    return levels


def trend_channels(frame: pd.DataFrame, pivots: list[dict[str, Any]], timeframe: str,
                   tolerance: float) -> list[dict[str, Any]]:
    """寻找当前有效的上升/下降通道或趋势线。

    质量约束（比"能连上"更严格，避免画出误导性的远古/超宽通道）：
    - 主线只由已确认低/高点连接，至少两个锚点，后一锚点必须足够新；
    - 通道宽度（主线到平行线的距离）必须在 [1, 5]×ATR14 之间：
      过宽说明另一侧极值远离主线，退化为单条趋势线（只保留主线一侧）；
    - 现价必须落在通道两轨 ±2×容差 内；趋势线则要求价格在主线正确一侧 ±2×容差 内。
    """
    recent = _recent_pivots(pivots, frame, LOOKBACKS[timeframe]["channel"])
    n = len(frame)
    close = float(frame["close"].iloc[-1])
    atr_value = float(frame["atr14"].iloc[-1])
    if not math.isfinite(atr_value) or atr_value <= 0:
        atr_value = close * 0.01
    max_width = 5 * atr_value
    fresh_bars = 90 if timeframe == "daily" else 52
    min_span = 10 if timeframe == "daily" else 4
    channels: list[dict[str, Any]] = []

    for direction, pivot_kind in (("rising", "low"), ("falling", "high")):
        candidates = [item for item in recent if item["kind"] == pivot_kind][-10:]
        best_channel: dict[str, Any] | None = None
        best_line: dict[str, Any] | None = None
        for first, second in combinations(candidates, 2):
            span = second["index"] - first["index"]
            if span < min_span:
                continue
            slope = (second["price"] - first["price"]) / span
            if (direction == "rising" and slope <= 0) or (direction == "falling" and slope >= 0):
                continue
            # 后一锚点必须足够新：远古锚点连出的线对当前结构没有参考价值。
            if second["index"] < n - fresh_bars:
                continue

            def main_at(index: int) -> float:
                return first["price"] + slope * (index - first["index"])

            if direction == "rising" and close < main_at(n - 1) - 2 * tolerance:
                continue
            if direction == "falling" and close > main_at(n - 1) + 2 * tolerance:
                continue

            segment = frame.iloc[first["index"]:]
            projected = np.array([main_at(int(i)) for i in segment.index])
            if direction == "rising":
                offsets = segment["high"].to_numpy(dtype=float) - projected
                channel_offset = float(offsets.max())
                violations = segment["low"].to_numpy(dtype=float) < projected - tolerance
            else:
                offsets = segment["low"].to_numpy(dtype=float) - projected
                channel_offset = float(offsets.min())
                violations = segment["high"].to_numpy(dtype=float) > projected + tolerance
            if channel_offset == 0 or int(violations.sum()) > 2:
                continue

            touches = [
                pivot for pivot in candidates
                if first["index"] <= pivot["index"] <= n - 1
                and abs(pivot["price"] - main_at(pivot["index"])) <= tolerance
            ]
            score = len(touches) * 20 + min(span, 100) / 5 + second["index"] / max(n, 1) - int(violations.sum()) * 3
            candidate = {
                "direction": direction, "first": first, "second": second,
                "slope": slope, "offset": channel_offset, "touches": touches, "score": score,
                "main_end": main_at(n - 1),
            }
            # 宽度合格 → 通道候选（现价还必须在两轨 ±2×容差 内）；过宽 → 趋势线候选。
            if tolerance <= abs(channel_offset) <= max_width:
                lower_end = candidate["main_end"] + min(0.0, channel_offset)
                upper_end = candidate["main_end"] + max(0.0, channel_offset)
                if close < lower_end - 2 * tolerance or close > upper_end + 2 * tolerance:
                    continue
                if best_channel is None or candidate["score"] > best_channel["score"]:
                    best_channel = candidate
            else:
                if best_line is None or candidate["score"] > best_line["score"]:
                    best_line = candidate

        chosen = best_channel if best_channel is not None else best_line
        if chosen is None:
            continue
        trendline_only = best_channel is None
        first, second = chosen["first"], chosen["second"]
        slope = chosen["slope"]
        start_index = first["index"]
        end_index = n - 1
        main_start = first["price"]
        main_end = chosen["main_end"]
        direction_name = "上升" if direction == "rising" else "下降"
        anchors = []
        for pivot in chosen["touches"]:
            anchors.append({
                "date": pivot["date"], "price": _number(pivot["price"]),
                "kind": pivot["kind"], "confirmed_date": pivot["confirmed_date"],
            })
        base = {
            "id": f"channel-{timeframe}-{direction}-{first['date']}-{second['date']}",
            "method": "channel",
            "direction": direction,
            "label": f"{direction_name}趋势线" if trendline_only else f"{direction_name}通道",
            "kind": "trendline" if trendline_only else "channel",
            "start_date": first["date"], "end_date": _date(frame["date"].iloc[-1]),
            "valid_from": second["confirmed_date"],
            "slope_per_bar": _number(slope),
            "touch_count": len(chosen["touches"]), "anchors": anchors,
        }
        if trendline_only:
            # 只保留主线一侧：上升为主线支撑，下降为主线压力。
            rail_role = "support" if direction == "rising" else "resistance"
            base["upper"] = None if direction == "rising" else {
                "start_value": _number(main_start), "end_value": _number(main_end), "role": rail_role,
            }
            base["lower"] = {
                "start_value": _number(main_start), "end_value": _number(main_end), "role": rail_role,
            } if direction == "rising" else None
            base["description"] = (
                "平行通道宽度超过 5×ATR14，另一侧极值不代表有效边界；"
                "仅保留主线作为趋势参考，价格在主线正确一侧 ±2×容差 内。"
            )
        else:
            offset = chosen["offset"]
            if direction == "rising":
                lower_values = (main_start, main_end)
                upper_values = (main_start + offset, main_end + offset)
            else:
                upper_values = (main_start, main_end)
                lower_values = (main_start + offset, main_end + offset)
            base["upper"] = {
                "start_value": _number(upper_values[0]), "end_value": _number(upper_values[1]),
                "role": "resistance",
            }
            base["lower"] = {
                "start_value": _number(lower_values[0]), "end_value": _number(lower_values[1]),
                "role": "support",
            }
            base["description"] = (
                f"以两个以上已确认波段{'低点' if direction == 'rising' else '高点'}确定主线，"
                f"平行线由另一侧极值确定（宽度 {abs(offset):.0f} 点，≤5×ATR14）；最多容忍 2 次 ATR 容差内影线穿越。"
            )
        channels.append(base)
    return channels


def active_box(frame: pd.DataFrame, timeframe: str, tolerance: float) -> dict[str, Any] | None:
    """识别截至最新 bar 仍在持续的箱体；突破后不拿旧箱体伪装成当前箱体。"""
    lengths = (20, 30, 45, 60, 90, 120) if timeframe == "daily" else (12, 16, 20, 26, 36, 52)
    max_range = 0.12 if timeframe == "daily" else 0.25
    close = float(frame["close"].iloc[-1])
    matches: list[dict[str, Any]] = []
    for length in lengths:
        if len(frame) < length:
            continue
        window = frame.iloc[-length:]
        upper = float(window["high"].max())
        lower = float(window["low"].min())
        range_pct = (upper - lower) / close
        if range_pct <= 0 or range_pct > max_range:
            continue
        upper_touches = int((window["high"] >= upper - tolerance).sum())
        lower_touches = int((window["low"] <= lower + tolerance).sum())
        midpoint = (upper + lower) / 2
        signs = np.sign(window["close"].to_numpy(dtype=float) - midpoint)
        signs = signs[signs != 0]
        crosses = int(np.sum(signs[1:] * signs[:-1] < 0)) if len(signs) > 1 else 0
        if upper_touches < 2 or lower_touches < 2 or crosses < 2:
            continue
        matches.append({
            "length": length, "window": window, "upper": upper, "lower": lower,
            "midpoint": midpoint, "range_pct": range_pct, "upper_touches": upper_touches,
            "lower_touches": lower_touches, "crosses": crosses,
        })
    if not matches:
        return None
    matches.sort(key=lambda item: (item["length"], item["upper_touches"] + item["lower_touches"]), reverse=True)
    best = matches[0]
    window = best["window"]
    return {
        "id": f"box-{timeframe}-{_date(window['date'].iloc[0])}",
        "method": "box", "label": f"震荡箱体·{best['length']} {'日' if timeframe == 'daily' else '周'}",
        "start_date": _date(window["date"].iloc[0]), "end_date": _date(window["date"].iloc[-1]),
        "upper": _number(best["upper"]), "lower": _number(best["lower"]),
        "midpoint": _number(best["midpoint"]), "range_pct": _number(best["range_pct"] * 100),
        "upper_touches": best["upper_touches"], "lower_touches": best["lower_touches"],
        "mid_crosses": best["crosses"],
        "description": "在固定窗口中取最长合格者：上下沿各至少 2 次触及、收盘穿越中轨至少 2 次；日线振幅≤12%，周线≤25%。",
    }


def unfilled_gaps(frame: pd.DataFrame, timeframe: str, tolerance: float) -> list[dict[str, Any]]:
    """仅保留截至尾日尚未完全回补的缺口，取距现价最近的四类位置。"""
    close = float(frame["close"].iloc[-1])
    lookback = LOOKBACKS[timeframe]["gap"]
    candidates: list[dict[str, Any]] = []
    for index in range(max(1, len(frame) - lookback), len(frame)):
        previous = frame.iloc[index - 1]
        current = frame.iloc[index]
        direction = None
        lower = upper = 0.0
        if float(current["low"]) > float(previous["high"]):
            direction = "up"
            lower, upper = float(previous["high"]), float(current["low"])
            filled = bool((frame["low"].iloc[index + 1:] <= lower).any())
        elif float(current["high"]) < float(previous["low"]):
            direction = "down"
            lower, upper = float(current["high"]), float(previous["low"])
            filled = bool((frame["high"].iloc[index + 1:] >= upper).any())
        else:
            continue
        width = upper - lower
        if filled or width / float(previous["close"]) < 0.0005:
            continue
        center = (lower + upper) / 2
        candidates.append({
            "index": index, "direction": direction, "lower": lower, "upper": upper,
            "center": center, "previous": previous, "current": current,
            "role": _role(close, center, lower, upper, tolerance),
            "distance": abs(center - close),
        })
    selected: list[dict[str, Any]] = []
    for role, limit in (("support", 2), ("resistance", 2), ("near", 1)):
        group = sorted((item for item in candidates if item["role"] == role), key=lambda item: item["distance"])
        selected.extend(group[:limit])
    result = []
    for item in selected:
        gap_date = _date(item["current"]["date"])
        direction_name = "向上" if item["direction"] == "up" else "向下"
        result.append(_level(
            f"gap-{timeframe}-{gap_date}", "gap", f"{direction_name}未回补缺口", "zone",
            item["center"], close, tolerance, lower=item["lower"], upper=item["upper"],
            start_date=_date(item["previous"]["date"]), end_date=_date(frame["date"].iloc[-1]),
            gap_date=gap_date, direction=item["direction"],
            anchors=[
                {"date": _date(item["previous"]["date"]), "price": _number(item["lower"] if item["direction"] == "up" else item["upper"])},
                {"date": gap_date, "price": _number(item["upper"] if item["direction"] == "up" else item["lower"])},
            ],
            description="缺口两侧真实最高/最低价构成区域；后续价格触及另一侧边沿即视为完全回补，未回补才显示。",
        ))
    return result


def fibonacci_levels(frame: pd.DataFrame, pivots: list[dict[str, Any]], timeframe: str,
                     tolerance: float) -> list[dict[str, Any]]:
    """以最近一个已确认波段点为终点，向前找反向极值作为固定波段锚点。"""
    recent = _recent_pivots(pivots, frame, LOOKBACKS[timeframe]["fib"])
    if len(recent) < 2:
        return []
    end = recent[-1]
    prior = [item for item in recent[:-1] if item["kind"] != end["kind"] and item["index"] < end["index"]]
    if not prior:
        return []
    start = (min(prior, key=lambda item: item["price"]) if end["kind"] == "high"
             else max(prior, key=lambda item: item["price"]))
    min_span = 10 if timeframe == "daily" else 4
    min_range = 0.05 if timeframe == "daily" else 0.08
    price_range = abs(end["price"] - start["price"])
    if end["index"] - start["index"] < min_span or price_range / float(frame["close"].iloc[-1]) < min_range:
        return []
    close = float(frame["close"].iloc[-1])
    direction = "up" if end["kind"] == "high" else "down"
    levels = []
    for ratio in FIB_RATIOS:
        value = (end["price"] - price_range * ratio if direction == "up"
                 else end["price"] + price_range * ratio)
        ratio_name = f"{ratio * 100:.1f}%"
        levels.append(_level(
            f"fib-{timeframe}-{start['date']}-{end['date']}-{ratio}", "fib",
            f"{'上涨' if direction == 'up' else '下跌'}回撤 {ratio_name}", "line", value, close, tolerance,
            start_date=end["date"], end_date=_date(frame["date"].iloc[-1]),
            valid_from=end["confirmed_date"], ratio=ratio,
            anchors=[
                {"date": start["date"], "price": _number(start["price"]), "kind": start["kind"], "confirmed_date": start["confirmed_date"]},
                {"date": end["date"], "price": _number(end["price"]), "kind": end["kind"], "confirmed_date": end["confirmed_date"]},
            ],
            description="最近确认波段点作为终点，向前取反向极值；0.236/0.382/0.5/0.618/0.786 仅作警戒位置。",
        ))
    return levels


def indicator_levels(frame: pd.DataFrame, tolerance: float) -> list[dict[str, Any]]:
    row = frame.iloc[-1]
    close = float(row["close"])
    as_of = _date(row["date"])
    levels = []
    for window in MA_WINDOWS:
        value = _number(row[f"ma{window}"])
        if value is not None:
            levels.append(_level(
                f"ma-{window}", "ma", f"MA{window}", "indicator", value, close, tolerance,
                field=f"ma{window}", date=as_of,
                description=f"{window} 周期收盘价简单算术平均；当前动态参考点。",
            ))
    for field, label in (("boll_upper", "BOLL 上轨"), ("boll_mid", "BOLL 中轨"), ("boll_lower", "BOLL 下轨")):
        value = _number(row[field])
        if value is not None:
            levels.append(_level(
                field, "boll", label, "indicator", value, close, tolerance,
                field=field, date=as_of, description="20 周期中轨 ± 2 倍样本标准差。",
            ))
    for field, label in (("donchian_upper", "唐奇安上轨"), ("donchian_lower", "唐奇安下轨")):
        value = _number(row[field])
        if value is not None:
            levels.append(_level(
                field, "donchian", label, "indicator", value, close, tolerance,
                field=field, date=as_of, description="最近 20 根 K 线真实最高/最低价，含当前已发生 bar。",
            ))
    return levels


def pivot_levels(frame: pd.DataFrame, tolerance: float) -> list[dict[str, Any]]:
    if len(frame) < 2:
        return []
    previous = frame.iloc[-2]
    current = frame.iloc[-1]
    high, low, close = (float(previous[key]) for key in ("high", "low", "close"))
    current_close = float(current["close"])
    pivot = (high + low + close) / 3
    values = {
        "R2": pivot + (high - low), "R1": 2 * pivot - low, "P": pivot,
        "S1": 2 * pivot - high, "S2": pivot - (high - low),
    }
    result = []
    for name, value in values.items():
        result.append(_level(
            f"pivot-{name}", "pivot", f"枢轴 {name}", "line", value, current_close, tolerance,
            start_date=_date(current["date"]), end_date=_date(current["date"]),
            basis_date=_date(previous["date"]),
            basis={"high": _number(high), "low": _number(low), "close": _number(close)},
            formula=name,
            description="经典五点枢轴：使用上一根同周期 K 线 H/L/C；R/S 名称是公式角色，页面颜色按最新价相对位置重判。",
        ))
    return result


def volume_profile_levels(frame: pd.DataFrame, timeframe: str,
                          tolerance: float) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    window = frame.iloc[-LOOKBACKS[timeframe]["profile"]:].copy()
    if len(window) < 20 or window["volume"].sum() <= 0:
        return [], None
    low = float(window["close"].min())
    high = float(window["close"].max())
    close = float(frame["close"].iloc[-1])
    if high <= low:
        return [], None
    width = (high - low) / PROFILE_BINS
    indices = np.minimum(((window["close"] - low) / width).astype(int), PROFILE_BINS - 1)
    volumes = np.zeros(PROFILE_BINS, dtype=float)
    for index, volume in zip(indices, window["volume"], strict=True):
        volumes[int(index)] += float(volume)
    total = float(volumes.sum())
    if total <= 0:
        return [], None
    poc_index = int(volumes.argmax())

    # 从 POC 向两侧逐格扩展，优先纳入下一格成交量较大的一侧，直至覆盖 70%。
    left = right = poc_index
    covered = volumes[poc_index]
    while covered < total * VALUE_AREA_RATIO and (left > 0 or right < PROFILE_BINS - 1):
        next_left = volumes[left - 1] if left > 0 else -1.0
        next_right = volumes[right + 1] if right < PROFILE_BINS - 1 else -1.0
        if next_right > next_left:
            right += 1
            covered += volumes[right]
        elif left > 0:
            left -= 1
            covered += volumes[left]
        else:
            break

    centers = [low + (index + 0.5) * width for index in range(PROFILE_BINS)]
    start_date = _date(window["date"].iloc[0])
    end_date = _date(window["date"].iloc[-1])
    common = {"start_date": start_date, "end_date": end_date}
    levels = [
        _level("volume-poc", "volume", "成交 POC", "line", centers[poc_index], close, tolerance,
               **common, description="24 格收盘价成交量分布中成交最多格的中心价。"),
        _level("volume-vah", "volume", "价值区上沿 VAH", "line", low + (right + 1) * width,
               close, tolerance, **common, description="从 POC 向两侧扩展至约 70% 成交量的价值区上沿。"),
        _level("volume-val", "volume", "价值区下沿 VAL", "line", low + left * width,
               close, tolerance, **common, description="从 POC 向两侧扩展至约 70% 成交量的价值区下沿。"),
    ]
    local_maxima = []
    for index in range(PROFILE_BINS):
        left_volume = volumes[index - 1] if index > 0 else -1.0
        right_volume = volumes[index + 1] if index < PROFILE_BINS - 1 else -1.0
        if volumes[index] >= left_volume and volumes[index] > right_volume and volumes[index] >= volumes[poc_index] * 0.55:
            local_maxima.append(index)
    local_maxima.sort(key=lambda index: volumes[index], reverse=True)
    for rank, index in enumerate(local_maxima[:3], start=1):
        lower = low + index * width
        upper = lower + width
        levels.append(_level(
            f"volume-hvn-{rank}", "volume", f"成交密集区 HVN{rank}", "zone", centers[index],
            close, tolerance, lower=lower, upper=upper, **common,
            volume_share=_number(volumes[index] / total * 100),
            description="局部高量节点；由日线收盘价和成交量近似，不是真实账户筹码或套牢盘。",
        ))
    profile = {
        "lookback": len(window), "bins": PROFILE_BINS, "value_area_ratio": VALUE_AREA_RATIO,
        "poc": _number(centers[poc_index]),
        "vah": _number(low + (right + 1) * width), "val": _number(low + left * width),
        "note": "近似成交量分布：每根 K 线全部成交量按收盘价归入一个价格格，不拆分到日内逐笔成交。",
    }
    return levels, profile


def round_levels(frame: pd.DataFrame, tolerance: float) -> list[dict[str, Any]]:
    close = float(frame["close"].iloc[-1])
    below = math.floor(close / 100) * 100
    above = math.ceil(close / 100) * 100
    if below == close:
        below -= 100
    if above == close:
        above += 100
    return [
        _level(f"round-{int(value)}", "round", f"整数关口 {int(value)}", "line", float(value),
               close, tolerance, description="每 100 指数点的心理关口，仅作市场注意力参考。")
        for value in (below, above)
    ]


def confluence_zones(levels: list[dict[str, Any]], close: float,
                     tolerance: float, timeframe: str) -> list[dict[str, Any]]:
    """按点值聚类不同方法；至少两类方法且至少一项来自价格/量能结构。"""
    candidates = []
    for level in levels:
        value = level.get("value")
        if value is None or level["method"] == "confluence":
            continue
        candidates.append({
            "value": float(value),
            "lower": float(level.get("lower") if level.get("lower") is not None else value),
            "upper": float(level.get("upper") if level.get("upper") is not None else value),
            "method": level["method"], "label": level["label"],
            "touch_count": level.get("touch_count") or 0,
        })
    clusters: list[list[dict[str, Any]]] = []
    for candidate in sorted(candidates, key=lambda item: item["value"]):
        if not clusters:
            clusters.append([candidate])
            continue
        center = float(np.mean([item["value"] for item in clusters[-1]]))
        if abs(candidate["value"] - center) <= tolerance:
            clusters[-1].append(candidate)
        else:
            clusters.append([candidate])

    structure_methods = {"swing", "channel", "box", "gap", "fib", "volume"}
    possible = []
    for cluster in clusters:
        methods = sorted({item["method"] for item in cluster})
        if len(methods) < 2 or not structure_methods.intersection(methods):
            continue
        center = float(np.mean([item["value"] for item in cluster]))
        lower = max(min(item["lower"] for item in cluster), center - tolerance)
        upper = min(max(item["upper"] for item in cluster), center + tolerance)
        if upper < lower:
            lower, upper = center - tolerance / 2, center + tolerance / 2
        role = _role(close, center, lower, upper, tolerance)
        touches = sum(int(item["touch_count"]) for item in cluster)
        possible.append({
            "cluster": cluster, "methods": methods, "center": center,
            "lower": lower, "upper": upper, "role": role, "touches": touches,
            "distance": abs(center - close),
            "score": len(methods) * 20 + min(touches, 10),
        })
    selected = []
    for role, limit in (("support", 3), ("resistance", 3), ("near", 2)):
        group = [item for item in possible if item["role"] == role]
        group.sort(key=lambda item: (-item["score"], item["distance"]))
        selected.extend(group[:limit])

    result = []
    for item in selected:
        role_name = {"support": "支撑", "resistance": "压力", "near": "当前"}[item["role"]]
        evidence = sorted(
            ({"method": entry["method"], "label": entry["label"], "value": _number(entry["value"])}
             for entry in item["cluster"]),
            key=lambda entry: entry["value"] or 0,
        )
        result.append(_level(
            f"confluence-{timeframe}-{round(item['center'], 2)}-{item['role']}", "confluence",
            f"{len(item['methods'])} 重{role_name}共振", "confluence", item["center"], close, tolerance,
            lower=item["lower"], upper=item["upper"], role=item["role"],
            methods=item["methods"], method_count=len(item["methods"]),
            touch_count=item["touches"], evidence=evidence,
            description="不同方法参考点落在同一 ATR 容差内；只表示位置重合，不代表胜率或反转保证。",
        ))
    return result


def analyze_timeframe(source: pd.DataFrame, timeframe: str) -> dict[str, Any]:
    frame = add_indicators(source)
    if len(frame) < 30:
        raise ValueError(f"{timeframe} 有效 K 线不足 30 根")
    close = float(frame["close"].iloc[-1])
    atr = _number(frame["atr14"].iloc[-1]) or close * 0.01
    tolerance = max(float(atr) * ZONE_ATR_MULTIPLIER, close * MIN_ZONE_RATIO)
    as_of = _date(frame["date"].iloc[-1])
    pivots = confirmed_pivots(frame)

    levels = indicator_levels(frame, tolerance)
    levels.extend(swing_zones(frame, pivots, timeframe, tolerance))
    channels = trend_channels(frame, pivots, timeframe, tolerance)
    box = active_box(frame, timeframe, tolerance)
    levels.extend(unfilled_gaps(frame, timeframe, tolerance))
    levels.extend(fibonacci_levels(frame, pivots, timeframe, tolerance))
    levels.extend(pivot_levels(frame, tolerance))
    volume_levels, profile = volume_profile_levels(frame, timeframe, tolerance)
    levels.extend(volume_levels)
    levels.extend(round_levels(frame, tolerance))

    for channel in channels:
        for side in ("upper", "lower"):
            line = channel[side]
            if line is None:
                continue  # 趋势线只有主线一侧
            levels.append(_level(
                f"{channel['id']}-{side}", "channel", f"{channel['label']}{'上轨' if side == 'upper' else '下轨'}",
                "channel", line["end_value"], close, tolerance, role=line["role"],
                start_date=channel["start_date"], end_date=channel["end_date"],
                valid_from=channel["valid_from"], touch_count=channel["touch_count"],
                channel_id=channel["id"], anchors=channel["anchors"], description=channel["description"],
            ))
    if box:
        for side in ("upper", "lower"):
            levels.append(_level(
                f"{box['id']}-{side}", "box", f"箱体{'上沿' if side == 'upper' else '下沿'}",
                "box_boundary", float(box[side]), close, tolerance,
                start_date=box["start_date"], end_date=box["end_date"],
                touch_count=box[f"{side}_touches"], description=box["description"],
            ))

    confluences = confluence_zones(levels, close, tolerance, timeframe)
    limit = BAR_LIMITS[timeframe]
    visible = frame.iloc[-limit:]
    bars = []
    fields = [
        *(f"ma{window}" for window in MA_WINDOWS),
        "boll_upper", "boll_mid", "boll_lower", "donchian_upper", "donchian_lower",
    ]
    for _, row in visible.iterrows():
        bar = {
            "date": _date(row["date"]), "open": _number(row["open"]),
            "high": _number(row["high"]), "low": _number(row["low"]),
            "close": _number(row["close"]), "volume": int(float(row["volume"])),
            "partial": bool(row.get("partial", False)),
        }
        bar.update({field: _number(row[field]) for field in fields})
        bars.append(bar)

    previous_close = float(frame["close"].iloc[-2]) if len(frame) > 1 else close
    levels.sort(key=lambda item: item["value"] if item["value"] is not None else -math.inf, reverse=True)
    confluences.sort(key=lambda item: item["value"] or 0, reverse=True)
    return {
        "as_of": as_of,
        "partial": bool(frame.iloc[-1].get("partial", False)),
        "latest": {
            "close": _number(close),
            "change_pct": _number((close - previous_close) / previous_close * 100) if previous_close else None,
        },
        "bars": bars, "levels": levels, "channels": channels,
        "boxes": [box] if box else [], "confluences": confluences,
        "volume_profile": profile,
        "parameters": {
            "ma_windows": list(MA_WINDOWS), "boll": [BOLL_WINDOW, BOLL_STD],
            "donchian": DONCHIAN_WINDOW, "atr": ATR_PERIOD,
            "pivot_left": PIVOT_LEFT, "pivot_right": PIVOT_RIGHT,
            "zone_atr_multiplier": ZONE_ATR_MULTIPLIER,
            "min_zone_ratio": MIN_ZONE_RATIO, "zone_tolerance": _number(tolerance),
            "lookbacks": LOOKBACKS[timeframe], "profile_bins": PROFILE_BINS,
            "value_area_ratio": VALUE_AREA_RATIO,
        },
        "data_range": {"start": _date(frame["date"].iloc[0]), "end": as_of, "rows": len(frame)},
    }


def build_support_resistance() -> dict[str, Any]:
    """读取本地原始日线并实时组装；某只失败只降级该只，不伪造点位。"""
    indices = []
    for code, name in SUPPORT_RESISTANCE_INDEXES.items():
        path = INDEX_RAW / f"{code}.csv"
        item: dict[str, Any] = {
            "code": code, "symbol": code[2:], "name": name,
            "source": INDEX_SOURCE, "adjust": "不复权",
        }
        try:
            if not path.exists():
                raise FileNotFoundError(f"缺少 {code} 原始日线")
            daily = prepare_daily(pd.read_csv(path))
            weekly = prepare_daily(resample_weekly(daily))
            item.update({
                "data_state": "ready", "error": None,
                "as_of": _date(daily["date"].iloc[-1]),
                "timeframes": {
                    "daily": analyze_timeframe(daily, "daily"),
                    "weekly": analyze_timeframe(weekly, "weekly"),
                },
            })
        except Exception as exc:
            item.update({
                "data_state": "error", "error": str(exc), "as_of": None,
                "timeframes": {"daily": None, "weekly": None},
            })
        indices.append(item)

    ready_dates = [item["as_of"] for item in indices if item["data_state"] == "ready"]
    state = "ready" if len(ready_dates) == len(indices) else ("degraded" if ready_dates else "preparing")
    return {
        "data_state": state,
        "algorithm_version": ALGORITHM_VERSION,
        "source": INDEX_SOURCE,
        "as_of": min(ready_dates) if ready_dates else None,
        "generated_at": datetime.now(CN).isoformat(timespec="seconds"),
        "indices": indices,
        "methodology": METHODOLOGY,
        "notes": [
            "日线与周线独立识别，不混用点位；最新周若未结束会标记 partial。",
            "波段高低点采用左 3、右 3 根 K 线确认；确认日期之前的回看不作为当时已知道信号。",
            "所有支撑压力都是观察位置，不是必然反转点；页面不提供买卖或仓位建议。",
        ],
    }

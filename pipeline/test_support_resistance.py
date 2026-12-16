"""指数支撑压力自动画线：数据口径、公式与未来函数回归测试。"""
from __future__ import annotations

import json
import unittest
from unittest import mock

import numpy as np
import pandas as pd

from fetch_market import INDEXES, SUPPORT_RESISTANCE_INDEXES
from support_resistance import (
    _level,
    _number,
    active_box,
    add_indicators,
    analyze_timeframe,
    confirmed_pivots,
    confluence_zones,
    pivot_levels,
    prepare_daily,
    resample_weekly,
    trend_channels,
    unfilled_gaps,
    volume_profile_levels,
)


def make_frame(closes, highs=None, lows=None, volumes=None, start="2026-01-01"):
    closes = np.asarray(closes, dtype=float)
    count = len(closes)
    return pd.DataFrame({
        "date": pd.bdate_range(start, periods=count),
        "open": closes - 0.5,
        "high": np.asarray(highs, dtype=float) if highs is not None else closes + 2,
        "low": np.asarray(lows, dtype=float) if lows is not None else closes - 2,
        "close": closes,
        "volume": np.asarray(volumes, dtype=float) if volumes is not None else np.full(count, 1000),
    })


class SupportResistanceTest(unittest.TestCase):
    def test_new_index_does_not_expand_existing_signal_universe(self):
        self.assertEqual(SUPPORT_RESISTANCE_INDEXES["sz399673"], "创业板50")
        self.assertNotIn("sz399673", INDEXES)
        self.assertEqual(set(INDEXES), {"sh000001", "sh000688", "sz399006"})

    def test_display_rounding_is_half_up(self):
        self.assertEqual(_number(2285.575), 2285.58)
        self.assertIsNone(_number(float("nan")))

    def test_pivot_is_invisible_before_right_side_confirmation(self):
        frame = make_frame(
            [3, 4, 5, 4, 3, 3, 4, 3],
            highs=[4, 5, 8, 5, 4, 4, 5, 4],
            lows=[2, 3, 4, 3, 2, 2, 3, 2],
        )
        pivot = confirmed_pivots(frame, left=1, right=2)[0]
        self.assertEqual(pivot["index"], 2)
        self.assertEqual(pivot["confirmed_index"], 4)
        before = confirmed_pivots(frame.iloc[:4].copy(), left=1, right=2)
        at_confirmation = confirmed_pivots(frame.iloc[:5].copy(), left=1, right=2)
        self.assertEqual(before, [])
        self.assertEqual(len(at_confirmation), 1)
        self.assertEqual(at_confirmation[0]["confirmed_date"], frame["date"].iloc[4].strftime("%Y-%m-%d"))

    def test_weekly_aggregation_preserves_partial_status(self):
        days = pd.bdate_range("2026-12-07", "2026-12-14").tolist()
        frame = make_frame(
            list(range(100, 106)),
            start="2026-12-07",
        )
        # 12/07~12/11 为完整周，12/14 为下一周已发生的第一天。
        calendar = [timestamp.date() for timestamp in pd.bdate_range("2026-12-07", "2026-12-18")]
        with mock.patch("support_resistance.trading_days", return_value=calendar):
            weekly = resample_weekly(frame)
        self.assertEqual(len(weekly), 2)
        self.assertEqual(weekly.iloc[0]["open"], 99.5)
        self.assertEqual(weekly.iloc[0]["close"], 104)
        self.assertFalse(bool(weekly.iloc[0]["partial"]))
        self.assertTrue(bool(weekly.iloc[-1]["partial"]))
        prepared = prepare_daily(weekly)
        self.assertTrue(bool(prepared.iloc[-1]["partial"]))
        self.assertEqual(days[-1].strftime("%Y-%m-%d"), prepared["date"].iloc[-1].strftime("%Y-%m-%d"))

    def test_classic_pivot_formulas_match_reference(self):
        frame = make_frame([100, 105], highs=[110, 108], lows=[90, 100])
        levels = {item["label"]: item["value"] for item in pivot_levels(frame, 1.0)}
        self.assertEqual(levels, {
            "枢轴 R2": 120.0, "枢轴 R1": 110.0, "枢轴 P": 100.0,
            "枢轴 S1": 90.0, "枢轴 S2": 80.0,
        })

    def test_bollinger_uses_sample_standard_deviation(self):
        frame = make_frame(list(range(1, 31)))
        result = add_indicators(frame)
        expected_mid = frame["close"].iloc[-20:].mean()
        expected_std = frame["close"].iloc[-20:].std(ddof=1)
        self.assertAlmostEqual(result["boll_mid"].iloc[-1], expected_mid)
        self.assertAlmostEqual(result["boll_upper"].iloc[-1], expected_mid + 2 * expected_std)
        self.assertAlmostEqual(result["boll_lower"].iloc[-1], expected_mid - 2 * expected_std)

    def test_gap_disappears_after_full_fill(self):
        frame = make_frame(
            [95, 106, 108, 98],
            highs=[100, 110, 112, 104],
            lows=[90, 102, 103, 99],
        )
        self.assertEqual(len(unfilled_gaps(frame.iloc[:3].copy(), "daily", 1.0)), 1)
        self.assertEqual(unfilled_gaps(frame, "daily", 1.0), [])

    def test_active_box_requires_repeated_two_sided_tests(self):
        closes = [99 if index % 2 else 101 for index in range(40)]
        frame = make_frame(closes, highs=[102] * 40, lows=[98] * 40)
        box = active_box(frame, "daily", 0.5)
        self.assertIsNotNone(box)
        self.assertEqual(box["upper"], 102)
        self.assertEqual(box["lower"], 98)
        self.assertGreaterEqual(box["upper_touches"], 2)
        self.assertGreaterEqual(box["lower_touches"], 2)

    def test_channel_uses_confirmed_anchors_and_current_projection(self):
        indices = np.arange(70, dtype=float)
        # 振幅必须足以形成真实局部低点，否则单调上升样本不会产生任何波段锚点。
        wave = np.sin(indices / 3.2) * 4
        lows = 100 + indices * 0.8 + wave
        closes = lows + 4
        frame = make_frame(closes, highs=lows + 8, lows=lows)
        pivots = confirmed_pivots(frame)
        channels = trend_channels(add_indicators(frame), pivots, "daily", 3.6)
        self.assertTrue(any(item["direction"] == "rising" for item in channels))
        for channel in channels:
            self.assertGreaterEqual(channel["touch_count"], 2)
            for anchor in channel["anchors"]:
                self.assertLessEqual(anchor["confirmed_date"], channel["end_date"])

    def test_wide_channel_degrades_to_single_trendline(self):
        # 主线为平缓下降的高点连线，近期内有一个极端低点使平行线远超 5×ATR：
        # 不画双轨通道，只保留压力趋势线（仅 upper 一侧）。
        indices = np.arange(80, dtype=float)
        highs = 200 - indices * 0.4 + np.sin(indices / 3.0) * 3
        lows = highs - 6
        lows[62] -= 220
        frame = make_frame(highs - 3, highs=highs, lows=lows)
        pivots = confirmed_pivots(frame)
        channels = trend_channels(add_indicators(frame), pivots, "daily", 3.6)
        trendlines = [item for item in channels if item["kind"] == "trendline"]
        self.assertTrue(any(item["direction"] == "falling" for item in trendlines))
        for item in trendlines:
            if item["direction"] == "falling":
                self.assertIsNone(item["lower"])
                self.assertIsNotNone(item["upper"])
                self.assertEqual(item["upper"]["role"], "resistance")

    def test_stale_anchor_is_not_drawn(self):
        # 全部波段锚点出现在窗口早期、最近 90 根无任何确认锚点 → 不画通道/趋势线。
        indices = np.arange(120, dtype=float)
        wave = np.where(indices < 30, np.sin(indices / 2.5) * 5, 0)
        lows = 100 + wave + np.clip(indices - 30, 0, None) * 0.9
        highs = lows + 6
        frame = make_frame((highs + lows) / 2, highs=highs, lows=lows)
        pivots = confirmed_pivots(frame)
        self.assertTrue(pivots)  # 早期震荡段确实有锚点
        self.assertEqual(trend_channels(add_indicators(frame), pivots, "daily", 3.6), [])

    def test_price_far_above_rails_rejects_channel_and_line(self):
        # 通道宽度合格，但期末收盘价突破上轨超过 2×容差：通道与趋势线都不输出。
        indices = np.arange(80, dtype=float)
        lows = 100 + indices * 0.2 + np.sin(indices / 3.2) * 4
        highs = lows + 40
        closes = lows + 4
        highs[-5:] = lows[-5:] + 44
        closes[-5:] = lows[-5:] + 58
        frame = make_frame(closes, highs=highs, lows=lows)
        pivots = confirmed_pivots(frame)
        self.assertEqual(trend_channels(add_indicators(frame), pivots, "daily", 3.6), [])

    def test_volume_profile_and_confluence_are_traceable(self):
        closes = [100] * 60 + [110] * 60
        volumes = [1000] * 60 + [500] * 60
        frame = make_frame(closes, volumes=volumes)
        levels, profile = volume_profile_levels(frame, "daily", 1.0)
        self.assertEqual(profile["bins"], 24)
        self.assertEqual(profile["value_area_ratio"], 0.7)
        self.assertTrue(any(item["label"] == "成交 POC" for item in levels))

        synthetic = [
            _level("s1", "swing", "前高", "zone", 100, 105, 1, lower=99.8, upper=100.2),
            _level("m1", "ma", "MA20", "indicator", 100.4, 105, 1),
        ]
        zones = confluence_zones(synthetic, 105, 1, "daily")
        self.assertEqual(len(zones), 1)
        self.assertEqual(zones[0]["method_count"], 2)
        self.assertEqual(len(zones[0]["evidence"]), 2)

    def test_analysis_is_json_safe_and_has_no_unconfirmed_anchor(self):
        indices = np.arange(320, dtype=float)
        wave = np.sin(indices / 5) * 12
        closes = 1000 + indices * 0.6 + wave
        frame = make_frame(closes, volumes=1000 + indices)
        result = analyze_timeframe(frame, "daily")
        json.dumps(result, allow_nan=False)
        self.assertEqual(len(result["bars"]), 260)
        for level in result["levels"]:
            for anchor in level.get("anchors", []):
                if anchor.get("confirmed_date"):
                    self.assertLessEqual(anchor["confirmed_date"], result["as_of"])


if __name__ == "__main__":
    unittest.main()

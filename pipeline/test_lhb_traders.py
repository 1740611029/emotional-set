"""龙虎榜日更调度测试：只请求已完成交易日、跳过非交易日（全部离线）。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import trading_calendar

import lhb_traders


class FetchRangeTradingDayTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        patch = mock.patch.object(lhb_traders, "RAW", Path(self._tmp.name))
        patch.start()
        self.addCleanup(patch.stop)

    def test_non_trading_days_are_not_requested(self):
        """日历命中时只请求交易日；周末与节假日直接跳过。"""
        day_set = {"20261204", "20261207"}
        with (mock.patch.object(lhb_traders, "_trading_day_set", return_value=day_set),
              mock.patch.object(lhb_traders, "fetch_day", return_value=True) as fetch):
            fetched = lhb_traders.fetch_range("20261204", "20261207")
        self.assertEqual(fetched, ["20261204", "20261207"])
        self.assertEqual([call.args[0] for call in fetch.call_args_list],
                         ["20261204", "20261207"])

    def test_workday_fallback_when_calendar_missing(self):
        """无日历缓存时退回工作日近似，仍不请求周末。"""
        with (mock.patch.object(lhb_traders, "_trading_day_set", return_value=None),
              mock.patch.object(lhb_traders, "fetch_day", return_value=True) as fetch):
            lhb_traders.fetch_range("20261205", "20261207")  # 周六、周日、周一
        self.assertEqual([call.args[0] for call in fetch.call_args_list], ["20261207"])


class DailyUpdateEndDateTest(unittest.TestCase):
    def test_today_is_not_requested_when_last_day_is_complete(self):
        """本地已到最近已完成交易日 12-02 时，12-03（今天）不应被请求。"""
        with (mock.patch.object(lhb_traders, "latest_raw_date", return_value="20261202"),
              mock.patch.object(trading_calendar, "last_completed_trading_day",
                                return_value=("2026-12-02", "calendar")),
              mock.patch.object(lhb_traders, "fetch_range") as fetch_range):
            result = lhb_traders.run_daily_update()
        self.assertEqual(result["status"], "up_to_date")
        fetch_range.assert_not_called()

    def test_end_date_is_last_completed_trading_day(self):
        """本地落后一天时，拉取区间终点是最近已完成交易日而非今天。"""
        with (mock.patch.object(lhb_traders, "latest_raw_date", return_value="20261201"),
              mock.patch.object(trading_calendar, "last_completed_trading_day",
                                return_value=("2026-12-02", "calendar")),
              mock.patch.object(lhb_traders, "fetch_range", return_value=[]) as fetch_range,
              mock.patch.object(lhb_traders, "ensure_board_map"),
              mock.patch.object(lhb_traders, "rebuild_output",
                                return_value={"as_of": "2026-12-02"})):
            result = lhb_traders.run_daily_update()
        fetch_range.assert_called_once_with("20261202", "20261202")
        self.assertEqual(result["status"], "ok")


if __name__ == "__main__":
    unittest.main()

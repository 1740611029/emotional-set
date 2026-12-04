"""收盘快照组装：ETF 放量事件产物合成 + health 状态字段。

**2026-11-20 起：指数总览/板块趋势页与盘中实时快照已下线**；
2026-12-03 起：index-signals.json / sector-trends.json 产物停止生成，
本模块不再依赖它们的存在，缺失时按空结构降级而非抛异常。

为保持 test_server.py 等历史单元测试可运行，本模块仍导出
PayloadStore.indices() / .sectors() / .version() 以及 build_close_snapshot
的旧位置参数签名（首两参数 indices_payload / sectors_payload 可选传入，
新代码应使用仅 keyword 的干净签名）。
"""

from __future__ import annotations

import json
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

CN = ZoneInfo("Asia/Shanghai")


def now_iso() -> str:
    return datetime.now(CN).isoformat(timespec="seconds")


class PayloadStore:
    """落盘 JSON 读取缓存，按 mtime 失效。

    只维护 ETF 放量事件产物的缓存——该产物仍被【ETF 放量】页消费。
    index-signals / sector-trends 已于 2026-12-03 停止生成。
    indices() / sectors() / version() 保留供历史测试 import。
    """

    def __init__(self) -> None:
        self._cache: dict[str, tuple[float, dict]] = {}
        self._lock = threading.Lock()

    def load(self, name: str, path) -> dict | None:
        if not path.exists():
            return None
        mtime = path.stat().st_mtime
        with self._lock:
            cached = self._cache.get(name)
        if cached and cached[0] == mtime:
            return cached[1]
        payload = json.loads(path.read_text(encoding="utf-8"))
        with self._lock:
            self._cache[name] = (mtime, payload)
        return payload

    def indices(self) -> dict | None:
        """历史兼容：读取 index-signals.json。2026-12-03 起产物停止生成，
        读不到时返回 None，由上层调用方降级处理。"""
        from . import paths  # noqa: PLC0415

        return self.load("index-signals.json", paths.INDEX_SIGNALS)

    def sectors(self) -> dict | None:
        """历史兼容：读取 sector-trends.json。2026-12-03 起产物停止生成，
        读不到时返回 None。"""
        from . import paths  # noqa: PLC0415

        return self.load("sector-trends.json", paths.SECTOR_TRENDS)

    def etf_volume_events(self, path) -> list[dict]:
        """ETF 放量事件日（按日期升序）；产物缺失、解析失败一律降级为空数组。"""
        try:
            payload = self.load("etf-volume-events.json", path)
        except Exception as exc:  # 展示用产物损坏不得把整个快照打成 500
            print(f"[snapshot] ETF 放量事件读取失败（已降级为空）：{exc}", flush=True)
            return []
        if not payload:
            return []
        rows = [
            {
                "date": str(row["date"]),
                "level": row["level"],
                "etf_codes": list(row.get("etf_codes") or []),
                "total_amount": float(row["total_amount"]),
            }
            for row in payload.get("days") or []
        ]
        return sorted(rows, key=lambda row: row["date"])

    def invalidate(self) -> None:
        with self._lock:
            self._cache.clear()

    def version(self, *args, **kwargs) -> float | tuple[float, float, float]:
        """产物 mtime 版本标记。

        调用方式一（调度器新代码）：version(etf_path) → 返回 ETF 放量事件的 mtime。
        调用方式二（历史测试/旧代码）：version() → 返回 (index_signals_mtime, sector_trends_mtime, etf_mtime)。
        两种都兼容，缺文件时对应分量为 0.0。
        """
        from . import paths  # noqa: PLC0415

        if args and len(args) == 1 and not kwargs:
            # 新签名：version(etf_path)
            path = args[0]
            return path.stat().st_mtime if path.exists() else 0.0
        # 历史三元素元组
        def mtime(path) -> float:
            return path.stat().st_mtime if path.exists() else 0.0

        return (
            mtime(paths.INDEX_SIGNALS),
            mtime(paths.SECTOR_TRENDS),
            mtime(paths.ETF_VOLUME_EVENTS),
        )


def _load_algorithm_version() -> str | None:
    """尝试读取确认型信号的算法版本号。

    返回 None 时 health 里的 algorithm_version 字段也为 None，由上层调用方决定是否展示。
    """
    try:
        from confirmed_index_signals import ALGORITHM_VERSION  # noqa: PLC0415

        return ALGORITHM_VERSION
    except Exception:
        return None


# ---------- 历史辅助函数（供 test_server.py 等旧调用方；2026-12-03 起产物下线后保留签名） ----------

_SECTOR_SUMMARY_KEYS = (
    "code", "name", "date", "state", "strength", "strength_parts",
    "strength_basis", "days", "data_anomaly", "data_lag", "spark",
)


def _sector_block(payload: dict | None) -> dict:
    """板块摘要块组装。

    2026-12-03 起 sector-trends.json 停止生成，payload 传入 None 时
    返回 is_mock=True 的空结构，由消费方识别并降级展示。
    """
    from trading_calendar import lag_trading_days, last_completed_trading_day  # noqa: PLC0415

    expected, basis = last_completed_trading_day()
    if not payload:
        return {
            "as_of": None,
            "is_mock": True,
            "groups": {},
            "evaluation": None,
            "algorithm_version": None,
            "expected_as_of": expected,
            "expected_basis": basis,
            "lag_days": None,
        }
    as_of = payload.get("as_of")
    return {
        "as_of": as_of,
        "expected_as_of": expected,
        "expected_basis": basis,
        "lag_days": lag_trading_days(as_of, expected),
        "is_mock": payload.get("is_mock", False),
        "algorithm_version": payload.get("algorithm_version"),
        "groups": {
            group: [
                {key: item.get(key) for key in _SECTOR_SUMMARY_KEYS}
                for item in rows
            ]
            for group, rows in payload.get("groups", {}).items()
        },
        "evaluation": payload.get("evaluation"),
    }


def build_close_snapshot(
    indices_payload: dict | None = None,
    sectors_payload: dict | None = None,
    *,
    stale: bool = False,
    stale_since: str | None = None,
    stale_reason: str | None = None,
    etf_volume_events: list[dict] | None = None,
) -> dict:
    """收盘快照组装。

    2026-12-03 起 index-signals.json / sector-trends.json 停止生成，
    生产调用不再传入 indices_payload / sectors_payload；两者可选传入，
    缺省时 indices/sectors/recent_signals/candidates/precision 全部留空。

    保留位置参数签名是为了兼容 test_server.py 中 CloseSnapshotTest 等历史测试。
    """
    indices = []
    recent_signals: list[dict] = []
    candidates: list[dict] = []
    precision = None
    index_tails: dict[str, str] = {}
    lagging_indexes: list[str] = []
    as_of: str | None = None

    if indices_payload:
        for item in indices_payload.get("indices", []):
            indices.append({**item, "provisional": False})
        recent_signals = indices_payload.get("recent_signals", []) or []
        candidates = indices_payload.get("candidates", []) or []
        precision = indices_payload.get("precision")
        index_tails = indices_payload.get("index_tails") or {}
        as_of = indices_payload.get("as_of")
        latest_tail = max(index_tails.values()) if index_tails else None
        lagging_indexes = [
            code for code, tail in index_tails.items()
            if latest_tail and tail < latest_tail
        ]

    return {
        "mode": "close",
        "as_of": as_of,
        "index_tails": index_tails,
        "lagging_indexes": lagging_indexes,
        "as_of_rule": (indices_payload or {}).get("as_of_rule") or "min(index_tails)",
        "generated_at": now_iso(),
        "stale": stale,
        "stale_since": stale_since,
        "stale_reason": stale_reason,
        "provisional": False,
        "data_state": "degraded" if stale else "ready",
        "algorithm_version": _load_algorithm_version(),
        "indices": indices,
        "sectors": _sector_block(sectors_payload),
        "recent_signals": recent_signals,
        "candidates": candidates,
        "precision": precision,
        "etf_volume_events": etf_volume_events or [],
    }


class SnapshotStore:
    """线程安全的当前快照容器。"""

    def __init__(self) -> None:
        self._snapshot: dict | None = None
        self._lock = threading.Lock()

    def set(self, snapshot: dict) -> None:
        with self._lock:
            self._snapshot = snapshot

    def get(self) -> dict | None:
        with self._lock:
            return self._snapshot

    @property
    def mode(self) -> str | None:
        snapshot = self.get()
        return snapshot.get("mode") if snapshot else None

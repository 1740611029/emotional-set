"""【指数支撑压力】只读 API：从既有原始指数 CSV 计算，不写信号产物、不联网。"""
from __future__ import annotations

import threading
import time
from typing import Any

from . import paths
from support_resistance import SUPPORT_RESISTANCE_INDEXES, build_support_resistance

CACHE_TTL_SECONDS = 30
_cache: dict[str, Any] = {"stored_at": 0.0, "signature": None, "payload": None}
_lock = threading.Lock()


def _signature() -> tuple[tuple[str, int, int], ...]:
    """文件尾日与内容变化都会改变 mtime；缺失文件用 0 表示，补齐后自动失效缓存。"""
    result = []
    for code in SUPPORT_RESISTANCE_INDEXES:
        path = paths.INDEX_THS_RAW / f"{code}.csv"
        try:
            stat = path.stat()
            result.append((code, stat.st_mtime_ns, stat.st_size))
        except FileNotFoundError:
            result.append((code, 0, 0))
    return tuple(result)


def load_support_resistance() -> dict[str, Any]:
    """30 秒短缓存避免日/周切换重复计算；原始文件变化时立即重建。"""
    now = time.monotonic()
    signature = _signature()
    with _lock:
        if (
            _cache["payload"] is not None
            and _cache["signature"] == signature
            and now - _cache["stored_at"] < CACHE_TTL_SECONDS
        ):
            return _cache["payload"]
        payload = build_support_resistance()
        _cache.update({"stored_at": now, "signature": signature, "payload": payload})
        return payload

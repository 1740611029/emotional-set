"""国内外「会影响股市」的消息：产物只读接口。

只读 data/news-radar.json，不抓取、不落盘、不参与任何信号计算。
产物未生成时返回 status=preparing，不造假数据。
"""

from __future__ import annotations

import json
from typing import Any

from . import paths


def load(*, limit: int = 100, region: str | None = None, min_rank: int = 1) -> dict[str, Any]:
    """读取消息产物。

    region: overseas / domestic / None(全部)
    min_rank: 1=全部 2=去掉公告级 3=只看置顶级
    """
    path = paths.NEWS_RADAR
    if not path.exists():
        return {
            "status": "preparing",
            "message": "消息产物尚未生成：请先运行 python -m pipeline.news_radar（在项目根目录）。",
            "items": [],
            "sources": [],
        }
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {
            "status": "error",
            "message": f"消息产物读取失败：{exc}",
            "items": [],
            "sources": [],
        }

    items = payload.get("items") or []
    if region in ("overseas", "domestic"):
        items = [row for row in items if row.get("region") == region]
    if min_rank > 1:
        items = [row for row in items if int(row.get("rank") or 1) >= min_rank]
    limit = max(1, min(int(limit), 200))

    return {
        "status": "ok",
        "as_of": payload.get("as_of"),
        "proxy": payload.get("proxy") or {},
        # 海外源整体状态（含未启动代理导致的跳过原因），供页面提示而非报错
        "overseas": payload.get("overseas") or {},
        "stats": payload.get("stats") or {},
        "sources": payload.get("sources") or [],
        # 英文译文状态（route/translated/pending/error），供页面标注机器翻译与待译数量
        "translate": payload.get("translate") or {},
        "total": len(items),
        "items": items[:limit],
    }
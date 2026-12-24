"""野人交易心法（微博头条文章整理的连载书稿）展示层。

数据文件 `data/yeren-book.json` 为人工整理的静态书稿：按发布顺序收录「全能的野人」
微博头条文章正文，忠实原文仅做排版分段。图片已下载到 data/yeren-book/images/，由本模块
提供静态服务，避免新浪图床 Referer 防盗链导致页面显示不出来。

本模块只读取落盘 JSON、按 mtime 缓存，不发起任何网络请求，也不参与任何信号计算。
"""
from __future__ import annotations

import json
from pathlib import Path

from . import paths

_ALLOWED_BLOCKS = {"heading", "paragraph", "formula", "tip", "list", "table", "image"}
_CACHE: dict | None = None
_CACHE_MTIME: float | None = None


def load() -> dict:
    """读取书稿 JSON，按文件 mtime 缓存；文件缺失/损坏返回空结构，不伪造内容。"""
    global _CACHE, _CACHE_MTIME
    file: Path = paths.YEREN_BOOK
    if not file.exists():
        return {"title": "野人交易心法", "author": "全能的野人", "subtitle": "", "source_note": "",
                "updated_at": None, "chapters": []}
    try:
        mtime = file.stat().st_mtime
    except OSError:
        return {"title": "野人交易心法", "author": "全能的野人", "subtitle": "", "source_note": "",
                "updated_at": None, "chapters": []}
    if _CACHE is not None and _CACHE_MTIME == mtime:
        return _CACHE
    try:
        payload = json.loads(file.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return _CACHE or {"title": "野人交易心法", "author": "全能的野人", "subtitle": "",
                          "source_note": "", "updated_at": None, "chapters": []}
    if not isinstance(payload, dict) or not isinstance(payload.get("chapters"), list):
        return _CACHE or {"title": "野人交易心法", "author": "全能的野人", "subtitle": "",
                          "source_note": "", "updated_at": None, "chapters": []}
    # 过滤非法 block 类型，避免脏数据把前端渲染打崩
    chapters: list[dict] = []
    for chapter in payload["chapters"]:
        if not isinstance(chapter, dict):
            continue
        blocks = [b for b in chapter.get("blocks") or []
                  if isinstance(b, dict) and b.get("type") in _ALLOWED_BLOCKS]
        clean = dict(chapter)
        clean["blocks"] = blocks
        chapters.append(clean)
    payload = {**payload, "chapters": chapters}
    _CACHE = payload
    _CACHE_MTIME = mtime
    return payload


def image_path(name: str) -> Path | None:
    """解析图片文件名到绝对路径，仅允许书稿图片目录内的普通文件（防目录穿越）。"""
    if not name or "/" in name or "\\" in name or ".." in name:
        return None
    candidate = (paths.YEREN_BOOK_IMAGES / name).resolve()
    root = paths.YEREN_BOOK_IMAGES.resolve()
    if root not in candidate.parents or not candidate.is_file():
        return None
    return candidate

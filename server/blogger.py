"""博主发文（【全能的野人】）展示层。

两个数据源分开采集、各自落盘，本模块读取后合并为一条按时间排序的时间线：
- 同花顺本源：`同花顺博主追踪/collect.js` → `同花顺博主追踪/data/posts.json`（source=ths）
- 微博转录稿：`微博博主追踪/collect.js` → `微博博主追踪/data/posts.json`（source=weibo）
  微博账号把博主抖音口播转成文字发布，按项目约定视为本人原声来源。

两脚本分开写文件，避免不同频率下并发覆盖；合并只在读取时发生，为纯只读操作。
每条发文带 source 字段供前端标注来源。本模块不发起任何网络请求，也不参与信号计算。
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path

from . import paths

POSTS_FILE = paths.ROOT / "同花顺博主追踪" / "data" / "posts.json"
MD_FILE = paths.ROOT / "【全能的野人】同花顺发文.md"
# 微博转录稿数据源（独立落盘，与同花顺分开写，读取时合并）
WEIBO_POSTS_FILE = paths.ROOT / "微博博主追踪" / "data" / "posts.json"
WEIBO_MD_FILE = paths.ROOT / "【全能的野人】微博发文.md"
# 网页在线标记：采集脚本据此决定桌面通知由网页侧还是采集侧发出（避免同一条发文弹两次）
PRESENCE_FILE = paths.ROOT / "同花顺博主追踪" / "data" / "web-presence.json"

AUTHOR = "全能的野人"
USER_ID = 639669238
HOMEPAGE = "https://t.10jqka.com.cn/lgt/user_page/?fid=305529#/"
# 微博转录来源：同一转载博主的三个号，uid → 账号名（页面标记「哪个号捕捉的」）
WEIBO_ACCOUNTS = {
    "2789835703": "全能的野人_",
    "2994547984": "炒饭加火腿_",
    "2322703624": "全能的野人之天赋异禀·",
}
RETENTION_DAYS = 0  # 永久保存（2026-12-17 用户确认），0 表示不按天数清理


def _empty_payload() -> dict:
    return {
        "author": AUTHOR,
        "user_id": USER_ID,
        "homepage": HOMEPAGE,
        "retention_days": RETENTION_DAYS,
        "updated_at": None,
        "total": 0,
        "posts": [],
    }


def _read_source(file: Path, source: str) -> list[dict]:
    """读取单个数据源的落盘文件，归一化字段并打上 source 标记。文件缺失/损坏返回空列表。"""
    if not file.exists():
        return []
    try:
        data = json.loads(file.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return []

    items: list[dict] = []
    for item in data.get("posts") or []:
        if not isinstance(item, dict):
            continue
        date = item.get("date")
        time = item.get("time")
        if not date or not time:
            continue
        stocks = []
        for stock in item.get("stocks") or []:
            if isinstance(stock, dict) and stock.get("name"):
                stocks.append({"name": str(stock["name"]), "code": str(stock.get("code") or "")})
        # 配图直链（同花顺 u.thsi.cn CDN，浏览器直接热链加载；微博转录稿通常无配图）
        image_urls = [
            str(url)
            for url in item.get("image_urls") or []
            if isinstance(url, str) and url.startswith(("http://", "https://"))
        ]
        if source == "weibo":
            # 旧数据无 uid 字段，均为最早接入的主号
            uid = str(item.get("uid") or "2789835703")
            account = WEIBO_ACCOUNTS.get(uid, uid)
        else:
            account = "同花顺"
        items.append({
            "id": f"{source}:{item.get('id') or ''}",  # 加来源前缀，避免两源 ID 撞车
            "date": str(date),
            "time": str(time),
            "text": str(item.get("text") or ""),
            "stocks": stocks,
            "images": int(item.get("images") or 0),
            "image_urls": image_urls,
            "url": str(item.get("url") or ""),
            "source": source,
            "account": account,
        })
    return items


def _norm_text(text: str) -> str:
    """归一化正文用于同文比对：去所有空白与零宽字符（与采集脚本口径一致）。"""
    import re
    return re.sub(r"[\s\u200b]+", "", text or "")


def _post_minute(row: dict) -> int | None:
    """date+time → 分钟时间戳，解析失败返回 None。"""
    import re
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", row.get("date", ""))
    t = re.match(r"^(\d{2}):(\d{2})$", row.get("time", ""))
    if not m or not t:
        return None
    from datetime import datetime as _dt
    try:
        return int(_dt(int(m[1]), int(m[2]), int(m[3]), int(t[1]), int(t[2])).timestamp()) // 60
    except ValueError:
        return None


def _same_weibo_post(a: dict, b: dict) -> bool:
    """判断两条微博转录是否为同文（三个转载号转发同一条内容）。

    口径与采集脚本原 isSameContent 一致：
    1) 归一化后完全相同：正文 ≥8 字直接判同；极短同文（<8 字）需发布时间差 ≤60 分钟
    2) 较短一方（≥30 字）为较长一方前缀（列表摘要 vs 详情全文）也判同
    """
    na, nb = _norm_text(a.get("text", "")), _norm_text(b.get("text", ""))
    if not na or not nb:
        return False
    if na == nb:
        if len(na) >= 8:
            return True
        ma, mb = _post_minute(a), _post_minute(b)
        return ma is not None and mb is not None and abs(ma - mb) <= 60
    n = min(len(na), len(nb))
    if n < 30:
        return False
    return na[:n] == nb[:n]


def _merge_weibo_posts(items: list[dict]) -> list[dict]:
    """把三个转载号的同文微博合并为一条卡片：正文取最长、配图取并集、账号列全。

    采集脚本自 2026-12-18 起不再丢弃同文（各号全部入库），合并只在读取展示时发生，
    既能看到「哪些号都发了」，又不会在时间线上刷出多张相同卡片。
    输入须已按时间倒序、主号在前，保证主号账号排在最前、id 稳定。
    """
    merged: list[dict] = []
    for row in items:
        hit = next((g for g in merged if _same_weibo_post(g["row"], row)), None)
        if hit is None:
            merged.append({
                "row": dict(row),
                "accounts": [row.get("account") or "微博"],
            })
            continue
        rep = hit["row"]
        acc = row.get("account") or "微博"
        if acc not in hit["accounts"]:
            hit["accounts"].append(acc)
        # 正文取更长者（详情全文优先于列表摘要）
        if len(row.get("text") or "") > len(rep.get("text") or ""):
            rep["text"] = row["text"]
        # 配图并集，保持顺序稳定
        seen = set(rep.get("image_urls") or [])
        for url in row.get("image_urls") or []:
            if url not in seen:
                seen.add(url)
                rep["image_urls"].append(url)
        rep["images"] = len(rep["image_urls"])
        # URL 取主号（representative）的，保持不变
    # 来源账号按固定顺序输出（主号排最前），避免同组账号在不同卡片上出现两种先后顺序
    account_order = {name: i for i, name in enumerate(WEIBO_ACCOUNTS.values())}
    for h in merged:
        h["row"]["account"] = " + ".join(sorted(h["accounts"], key=lambda a: account_order.get(a, 99)))
    return [h["row"] for h in merged]


def load_posts() -> dict:
    """读取两个数据源并合并为一条按时间排序的时间线；文件缺失/损坏时跳过该源，不伪造内容。"""
    payload = _empty_payload()
    ths_items = _read_source(POSTS_FILE, "ths")
    weibo_items = _read_source(WEIBO_POSTS_FILE, "weibo")

    # 微博同文合并（三个转载号各发一条 → 一张卡片，来源账号列全）
    weibo_items = _merge_weibo_posts(weibo_items)
    items = ths_items + weibo_items

    # 展示口径：最新在前；同一分钟按 source 稳定排序（reverse=True 下 ths 给更大值以排在前）
    items.sort(key=lambda row: (row["date"], row["time"], 1 if row["source"] == "ths" else 0), reverse=True)

    payload["posts"] = items
    payload["total"] = len(items)
    payload["updated_at"] = _updated_at()
    return payload


def _updated_at() -> str | None:
    """取两个数据源里最近一次写入时间（以各自 Markdown 的 mtime 为准）。"""
    latest: float | None = None
    for candidate in (MD_FILE, POSTS_FILE, WEIBO_MD_FILE, WEIBO_POSTS_FILE):
        try:
            if candidate.exists():
                ts = candidate.stat().st_mtime
                if latest is None or ts > latest:
                    latest = ts
        except OSError:
            continue
    if latest is None:
        return None
    return datetime.fromtimestamp(latest).strftime("%Y-%m-%d %H:%M:%S")


def mark_presence(online: bool, notify: bool) -> dict:
    """记录网页在线状态，供采集脚本决定桌面通知由哪一侧发出。

    - online=True：网页心跳，at 为毫秒时间戳，notify 表示浏览器通知是否已授权。
    - online=False：页面卸载（sendBeacon），at=0 让采集脚本立即接管，不必等心跳过期。
    写标记失败时返回 at=0，采集脚本按「网页不在线」兜底发通知，不会漏提醒。
    """
    payload = {
        "at": int(time.time() * 1000) if online else 0,
        "notify": bool(notify) if online else False,
    }
    try:
        PRESENCE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = PRESENCE_FILE.with_name(PRESENCE_FILE.name + ".tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        tmp.replace(PRESENCE_FILE)
    except OSError:
        return {"at": 0, "notify": False, "written": False}
    return {**payload, "written": True}


# ---------- 手动触发采集 ----------
# 两个独立采集脚本：同花顺本源 + 微博转录稿（各自落盘，互不覆盖）
COLLECT_JS = paths.ROOT / "同花顺博主追踪" / "collect.js"
WEIBO_COLLECT_JS = paths.ROOT / "微博博主追踪" / "collect.js"
# 计划任务 vbs 所用 node 路径优先，找不到时回退 PATH 中的 node
NODE_CANDIDATES = (Path("E:/nvm/nodejs/node.exe"),)
# 单次采集等待上限：正常 2-5 秒；令牌失效起无头 Chrome 约 3-20 秒；抓取重试最多 3 次
COLLECT_TIMEOUT_SECONDS = 120.0

_collect_lock: asyncio.Lock | None = None


def _collect_lock_instance() -> asyncio.Lock:
    """懒初始化锁：须在事件循环内首次调用（FastAPI 请求处理内安全）。"""
    global _collect_lock
    if _collect_lock is None:
        _collect_lock = asyncio.Lock()
    return _collect_lock


def _find_node() -> Path | None:
    for candidate in NODE_CANDIDATES:
        if candidate.exists():
            return candidate
    found = shutil.which("node")
    return Path(found) if found else None


async def _run_collect(node: Path, script: Path) -> str:
    """跑一个采集脚本，返回状态串：ok / busy / timeout / error:<原因>。"""
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        proc = await asyncio.create_subprocess_exec(
            str(node), str(script),
            cwd=str(script.parent),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            creationflags=creationflags,
        )
    except OSError as exc:
        return f"error:启动失败 {exc}"

    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=COLLECT_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return "timeout:采集超时已终止"

    text = (out or b"").decode("utf-8", errors="replace")
    if proc.returncode == 0:
        if "本轮跳过" in text:
            return "busy:另有采集在跑"
        return "ok"
    lines = [line for line in text.strip().splitlines() if line.strip()]
    return f"error:{lines[-1] if lines else f'退出码 {proc.returncode}'}"


async def trigger_refresh() -> dict:
    """手动触发一轮采集：两个源并发跑，同步等待完成后返回合并状态。

    - 并发防护：进程内 asyncio.Lock 单飞；各 collect.js 自带 run.lock（3 分钟窗口）
      兜底计划任务与手动触发撞车，撞车方立即退出且退出码 0。
    - 数据口径不变：采集、去重、落盘、通知逻辑全部复用各 collect.js 现有实现。
    - 返回 status：ok=两源都完成；busy=已有采集在跑；timeout/error=至少一个源失败。
      detail 里分列两源结果，便于排查。
    """
    scripts = [("同花顺", COLLECT_JS), ("微博", WEIBO_COLLECT_JS)]
    missing = [name for name, s in scripts if not s.exists()]
    if missing:
        return {"status": "error", "detail": f"采集脚本不存在：{'、'.join(missing)}"}
    node = _find_node()
    if node is None:
        return {"status": "error", "detail": "未找到 node 可执行文件"}

    lock = _collect_lock_instance()
    if lock.locked():
        return {"status": "busy", "detail": "已有采集任务在执行"}

    async with lock:
        # 两个源互不依赖，并发跑；单个源失败不影响另一个
        results = await asyncio.gather(*(_run_collect(node, s) for _, s in scripts))

    detail_parts = [f"{name}={res}" for (name, _), res in zip(scripts, results)]
    detail = "；".join(detail_parts)
    if any(r.startswith("error:") for r in results):
        return {"status": "error", "detail": detail}
    if any(r.startswith("timeout") for r in results):
        return {"status": "timeout", "detail": detail}
    if all(r.startswith("busy") for r in results):
        return {"status": "busy", "detail": detail}
    # 部分源 busy 也按 ok 处理（另一个源确实跑了），提示里能看到
    return {"status": "ok", "detail": detail}

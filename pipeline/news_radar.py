"""国内外「会影响股市」的消息抓取与筛选（只读产物，不参与任何信号计算）。

设计口径（2026-12-07 与用户确认）：
- 筛选标准只有一个：这条消息**是否可能影响股市**。不做宏观/行业/个股分层，不打板块标签。
- 来源不限媒体或官方，但每条标注来源类型（官方 / 公司 / 媒体），可靠性自行权衡。
- 重要度只用于排序与置顶，不作为分类维度。
- 海外源默认走本机代理（127.0.0.1:7897），同时保留直连回退；两条路都不通时如实标注失败，
  绝不打「没抓到」伪装成「没有消息」。

产物：data/news-radar.json
前端：signal-hub-web/src/pages/NewsRadar.tsx（只读展示）
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import socket
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import requests

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
OUTPUT = DATA / "news-radar.json"
# 机器翻译缓存（纯文本 → 中文），只服务于「英文发文能不能看懂」，不参与筛选与分级
TRANSLATE_CACHE = DATA / "news-radar-translate-cache.json"

PROXY_HOST = "127.0.0.1"
PROXY_PORT = 7897
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)
BJ = timezone(timedelta(hours=8))
KEEP_HOURS = 48
MAX_ITEMS = 200

# 机器翻译：英文标题/摘要翻成中文，原文始终保留（页面不拿译文覆盖原文）
# 走 cn.bing.com 翻译器：国内直连可用、免 key，质量明显好于免费公共接口（实测 2026-12-08）
BING_PAGE = "https://cn.bing.com/translator"
BING_API = "https://cn.bing.com/ttranslatev3"
# Bing 网关按 UA 校验：缺完整版本号（如 Chrome/120.0）会直接 401，故翻译单独用这条实测可用的 UA
BING_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
TRANSLATE_BUDGET_SEC = 30  # 单轮翻译时间上限，超出的条目留到下一轮（缓存累积，不会重复翻）
TRANSLATE_WORKERS = 3  # 并发翻译数，太高会被限流


def _gnews(query: str, *, lang: str = "en-US", gl: str = "US", ceid: str = "US:en") -> str:
    return "https://news.google.com/rss/search?" + urlencode(
        {"q": query, "hl": lang, "gl": gl, "ceid": ceid}
    )


# ---- 消息源定义 -----------------------------------------------------------
# region: overseas / domestic；kind: official / company / media；parser: rss / eastmoney / sina / ths
RSS_SOURCES: list[dict[str, Any]] = [
    {
        "key": "gnews_nvidia",
        "name": "Google News · NVIDIA",
        "region": "overseas",
        "kind": "media",
        "parser": "rss",
        "need_proxy": True,
        "url": _gnews("NVIDIA when:1d"),
    },
    {
        "key": "gnews_openai",
        "name": "Google News · OpenAI",
        "region": "overseas",
        "kind": "media",
        "parser": "rss",
        "need_proxy": True,
        "url": _gnews("OpenAI when:1d"),
    },
    {
        "key": "gnews_ai_hardware",
        "name": "Google News · 半导体与算力",
        "region": "overseas",
        "kind": "media",
        "parser": "rss",
        "need_proxy": True,
        "url": _gnews('"AI chip" OR TSMC OR HBM OR "data center" when:2d'),
    },
    {
        "key": "gnews_policy",
        "name": "Google News · 管制与关税",
        "region": "overseas",
        "kind": "media",
        "parser": "rss",
        "need_proxy": True,
        "url": _gnews('"export controls" OR tariffs OR "entity list" when:2d'),
    },
    {
        "key": "gnews_macro",
        "name": "Google News · 美联储与宏观",
        "region": "overseas",
        "kind": "media",
        "parser": "rss",
        "need_proxy": True,
        "url": _gnews('Fed OR "rate cut" OR CPI when:1d'),
    },
    {
        "key": "gnews_cn_ai",
        "name": "Google News 中文 · 算力与光模块",
        "region": "domestic",
        "kind": "media",
        "parser": "rss",
        "need_proxy": True,
        "url": _gnews("英伟达 OR 光模块 OR CPO when:2d", lang="zh-CN", gl="CN", ceid="CN:zh-Hans"),
    },
    {
        # 中美元首/会晤/经贸：元首表态不落在公司词上，需独立主题（2026-12-16 补）
        "key": "gnews_cn_summit",
        "name": "Google News 中文 · 中美元首与会晤",
        "region": "domestic",
        "kind": "media",
        "parser": "rss",
        "need_proxy": True,
        "url": _gnews(
            "中美元首 OR 元首会晤 OR 中美会晤 OR 中美经贸 OR 中美会谈 when:2d",
            lang="zh-CN", gl="CN", ceid="CN:zh-Hans",
        ),
    },
    {
        "key": "gnews_summit",
        "name": "Google News · 中美元首与会晤",
        "region": "overseas",
        "kind": "media",
        "parser": "rss",
        "need_proxy": True,
        "url": _gnews('"Trump Xi" OR "US-China summit" OR "US China talks" when:2d'),
    },
    {
        "key": "nvidia_newsroom",
        "name": "NVIDIA 官方新闻",
        "region": "overseas",
        "kind": "company",
        "parser": "rss",
        "need_proxy": True,
        "url": "https://nvidianews.nvidia.com/releases.xml",
    },
    {
        "key": "openai_news",
        "name": "OpenAI 官方新闻",
        "region": "overseas",
        "kind": "company",
        "parser": "rss",
        "need_proxy": True,
        "url": "https://openai.com/news/rss.xml",
    },
    {
        "key": "cnbc_tech",
        "name": "CNBC 科技",
        "region": "overseas",
        "kind": "media",
        "parser": "rss",
        "need_proxy": True,
        "url": "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=100003114",
    },
    {
        "key": "marketwatch_top",
        "name": "MarketWatch 头条",
        "region": "overseas",
        "kind": "media",
        "parser": "rss",
        "need_proxy": True,
        "url": "https://feeds.content.dowjones.io/public/rss/mw_topstories",
    },
    {
        "key": "seekingalpha_breaking",
        "name": "Seeking Alpha 突发",
        "region": "overseas",
        "kind": "media",
        "parser": "rss",
        # 直连可用、经代理反而 TLS 失败，因此优先直连
        "need_proxy": False,
        "url": "https://seekingalpha.com/market_currents.xml",
    },
    {
        "key": "yahoo_megacap",
        "name": "Yahoo Finance · NVDA/TSM",
        "region": "overseas",
        "kind": "media",
        "parser": "rss",
        "need_proxy": False,
        "url": "https://feeds.finance.yahoo.com/rss/2.0/headline?s=NVDA,TSM,AMD,AVGO&region=US&lang=en-US",
    },
]

CN_SOURCES: list[dict[str, Any]] = [
    {
        "key": "eastmoney_fast",
        "name": "东财快讯",
        "region": "domestic",
        "kind": "media",
        "parser": "eastmoney",
        "need_proxy": False,
        "url": (
            "https://np-listapi.eastmoney.com/comm/web/getNewsByColumns?client=web&biz=web_news_col"
            "&column=344&order=1&needInteractData=0&page_index=1&page_size=50&req_trace=1"
        ),
    },
    {
        "key": "sina_7x24",
        "name": "新浪财经 7x24",
        "region": "domestic",
        "kind": "media",
        "parser": "sina",
        "need_proxy": False,
        "url": "https://zhibo.sina.com.cn/api/zhibo/feed?page=1&page_size=50&zhibo_id=152&tag_id=0&dire=f&dpc=1",
    },
    {
        "key": "ths_7x24",
        "name": "同花顺 7x24",
        "region": "domestic",
        "kind": "media",
        "parser": "ths",
        "need_proxy": False,
        "url": "https://news.10jqka.com.cn/tapp/news/push/stock/?page=1&tag=&track=website&pagesize=50",
    },
]

SOURCES = RSS_SOURCES + CN_SOURCES


# ---- 筛选词表 -------------------------------------------------------------
# 政策主体分两层（2026-12-16 用户确认）：
# - 机构类（本表）：机构发文默认改变规则预期，命中即收
# - 人名类（PERSON_ACTORS）：人名出现在新闻里不等于政策（可能是人文/丑闻），需叠加市场相关词
POLICY_ACTORS = (
    "政治局", "国常会", "国务院", "中央经济工作会议", "央行", "人民银行", "证监会", "金融监管总局",
    "发改委", "工信部", "财政部", "统计局", "商务部", "海关总署", "能源局", "网信办", "外汇局",
    "两部门", "三部门", "多部门", "四部门", "部委", "监管层", "交易所",
    "fomc", "fed", "federal reserve", "ecb", "boj", "pboc", "treasury", "white house", "congress",
    "白宫", "中美元首",
)

# 人名类政策主体：需叠加板块/龙头/硬事件/价格/业绩词才收
# （昨天补的「特朗普/总统」直接命中即收，导致「学者妻子希望特朗普助其回家」这类人文新闻混入）
PERSON_ACTORS = (
    "特朗普", "川普", "trump", "拜登", "biden", "总统", "president",
)

# 非主要经济体限定词：文本指向这些经济体时，「央行」这类通用政策词不再享受命中即收
# （2026-12-16 用户确认：只有美中韩俄欧日英等主要经济体的政策表态值得捕捉；
#  印尼央行常规表态曾被新浪 7x24 拆成 10+ 条快讯刷屏）
MINOR_ECONOMIES = (
    "印尼", "印度尼西亚", "印度", "土耳其", "泰国", "越南", "马来西亚", "菲律宾",
    "巴西", "墨西哥", "阿根廷", "南非", "沙特", "阿联酋", "埃及", "尼日利亚", "新西兰",
)
# MINOR 语境下被降级的通用政策词（机构专名如 fed/ecb 不受影响）
GENERIC_POLICY_TERMS = ("央行",)

# 全球产业链龙头：影响 A 股映射板块
GLOBAL_ACTORS = (
    "英伟达", "nvidia", "openai", "台积电", "tsmc", "amd", "博通", "broadcom", "美光", "micron",
    "海力士", "hynix", "三星电子", "samsung", "苹果", "apple", "特斯拉", "tesla", "微软",
    "microsoft", "谷歌", "google", "meta", "亚马逊", "amazon", "甲骨文", "oracle",
    "anthropic", "xai", "asml", "arm", "qualcomm", "高通", "英特尔", "intel",
    # 半导体设备/制造/国产链与美股 AI 链（2026-12-16 补，用户重点关注芯片半导体科技）
    "中芯国际", "smic", "华虹", "寒武纪", "海光", "中际旭创", "新易盛", "天孚通信",
    "应用材料", "applied materials", "泛林", "lam research", "科磊", "kla", "东京电子",
    "marvell", "迈威尔", "超微电脑", "supermicro", "coreweave",
)

# 板块与技术词：用于「价格/供需/硬事件」落地到具体环节
SECTOR_TERMS = (
    "光模块", "cpo", "pcb", "铜缆", "液冷", "算力", "hbm", "存储", "芯片", "半导体", "晶圆",
    "稀土", "光伏", "储能", "锂电", "固态电池", "军工", "创新药", "医药", "地产", "券商",
    "银行", "保险", "煤炭", "有色", "钢铁", "化工", "航运", "港口", "电力", "白酒", "消费",
    "汽车", "机器人", "低空", "卫星", "核电", "电网", "算力租赁", "服务器", "封装",
    # 芯片/半导体/科技细分（2026-12-16 补，用户重点关注方向；英文不单独收 chip 以免误伤 chipotle 等）
    "光刻机", "光刻", "刻蚀", "eda", "先进封装", "chiplet", "光通信", "硅光", "光芯片",
    "dram", "nand", "闪存", "gpu", "ai芯片", "大模型", "ai应用", "国产替代", "自主可控",
    "半导体设备", "半导体材料", "光刻胶", "电子特气", "硅片", "代工", "封测", "先进制程",
    "semiconductor", "chips", "wafer", "foundry", "lithography",
)

# 硬事件：规则改变 / 断供 / 事故 / 监管行动
HARD_EVENTS = (
    "关税", "出口管制", "实体清单", "制裁", "反倾销", "禁令", "断供", "停产", "事故", "调查",
    "立案", "处罚", "召回", "裁员", "破产", "违约", "退市", "停牌", "限电", "限产",
    "tariff", "export control", "entity list", "sanction", "ban", "halt", "recall",
    "investigation", "probe", "lawsuit", "layoff", "outage", "breach", "hack", "delisting",
    # 放松方向：管制/禁令的缓和同样是规则变化（2026-12-16 补；ease/lift 用带尾形态避免
    # 命中 decrease/release 等子串）
    "放宽", "松绑", "解除禁令", "解除制裁", "解除限制", "恢复供应", "恢复供货", "恢复出口",
    "扩大出口", "出口许可", "export license", "easing", "lifts", "lifted", "resume",
)

# 价格与供需：涨价降价、缺货、扩产
PRICE_SUPPLY = (
    "涨价", "提价", "降价", "价格战", "缺货", "短缺", "扩产", "扩产计划", "投产", "量产",
    "库存", "出货量", "产能利用率", "订单", "中标", "大单", "招标", "份额",
    "price hike", "price cut", "shortage", "supply", "capacity", "shipment", "backlog",
)

# 业绩与指引：直接改盈利预期
PERF_EVENTS = (
    "业绩预告", "业绩快报", "财报", "指引", "预告", "预增", "预减", "亏损", "扭亏",
    "不及预期", "超预期", "下修", "上修", "下调", "上调",
    "earnings", "guidance", "revenue", "margin", "misses", "beats", "cuts forecast", "raises",
)

# 与股市无关的内容直接丢弃
NOISE_TERMS = (
    "娱乐", "明星", "综艺", "电影", "票房", "电视剧", "演唱会", "球队", "足球", "篮球",
    "奥运", "赛事", "旅游攻略", "美食", "星座", "天气", "赛马", "彩票",
    "celebrity", "movie", "box office", "sports", "weather",
)

# 置顶级：规则变化与龙头预期突变
TOP_TERMS = HARD_EVENTS + PERF_EVENTS + (
    "政治局", "国常会", "中央经济工作会议", "降准", "降息", "专项债", "赤字率",
)

# 公司日常公告模板（"XX：拟回购…"）：命中即标 B 级公告，削弱置顶资格
ROUTINE_NOTICE = (
    "回购股份", "增持计划", "中标通知", "签订合同", "股东大会", "董事会决议",
    "股票交易异常波动", "权益变动", "聘任", "辞职",
    # 定增、可转债、问询、激励等高频日常公告
    "可转债", "定增", "向特定对象发行", "审核问询", "问询函", "募投项目",
    "股权激励", "限制性股票", "解除限售", "股份质押", "对外担保", "增资扩股",
    "重大合同", "框架协议", "关联交易", "业绩说明会", "投资者关系活动",
)


def proxy_available() -> bool:
    """只做 TCP 连接探测，不发起真实请求。"""
    try:
        with socket.create_connection((PROXY_HOST, PROXY_PORT), timeout=0.8):
            return True
    except OSError:
        return False


def _proxies(use_proxy: bool) -> dict[str, str] | None:
    if not use_proxy:
        return None
    endpoint = f"http://{PROXY_HOST}:{PROXY_PORT}"
    return {"http": endpoint, "https": endpoint}


def _now_text() -> str:
    return datetime.now(BJ).strftime("%Y-%m-%d %H:%M:%S")


def _clean(text: str) -> str:
    """去标签、解实体、压空白；不信任上游 HTML 片段。"""
    if not text:
        return ""
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _to_bj(value: str, *, naive_is_bj: bool = False) -> datetime | None:
    """统一转北京时间。

    RSS 的 GMT 串带时区，按 UTC 处理；国内接口返回的「YYYY-MM-DD HH:MM:SS」本身就是北京时间，
    必须显式声明 naive_is_bj=True，否则会被当成 UTC 再加 8 小时（出现过 8 小时偏移）。
    """
    if not value:
        return None
    try:
        dt = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=BJ if naive_is_bj else timezone.utc)
    return dt.astimezone(BJ)


# ---- 各源解析 -------------------------------------------------------------
def parse_rss(text: str, source: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return rows
    for node in root.iter("item"):
        title = _clean(node.findtext("title") or "")
        if not title:
            continue
        media = _clean(node.findtext("source") or "")
        rows.append(
            {
                "title": title,
                "summary": _clean(node.findtext("description") or "")[:220],
                "url": (node.findtext("link") or "").strip(),
                "source": media or source["name"],
                "source_key": source["key"],
                "source_name": source["name"],
                "source_kind": source["kind"],
                "region": source["region"],
                "published_at": _to_bj(node.findtext("pubDate") or ""),
            }
        )
    return rows


def parse_eastmoney(payload: dict, source: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for item in ((payload.get("data") or {}).get("list") or []):
        title = _clean(item.get("title") or item.get("summary") or "")
        if not title:
            continue
        rows.append(
            {
                "title": title,
                "summary": _clean(item.get("summary") or "")[:220],
                "url": item.get("url") or item.get("uniqueUrl") or "",
                "source": _clean(item.get("mediaName") or "") or source["name"],
                "source_key": source["key"],
                "source_name": source["name"],
                "source_kind": source["kind"],
                "region": source["region"],
                # showTime 形如 "2026-12-07 17:45"，本身就是北京时间
                "published_at": _to_bj(item.get("showTime") or "", naive_is_bj=True),
            }
        )
    return rows


def parse_sina(payload: dict, source: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    feed = ((payload.get("result") or {}).get("data") or {}).get("feed") or {}
    for item in feed.get("list") or []:
        title = _clean(item.get("rich_text") or "")
        if not title:
            continue
        rows.append(
            {
                "title": title,
                "summary": "",
                "url": item.get("docurl") or "",
                "source": source["name"],
                "source_key": source["key"],
                "source_name": source["name"],
                "source_kind": source["kind"],
                "region": source["region"],
                "published_at": _to_bj(item.get("create_time") or "", naive_is_bj=True),
            }
        )
    return rows


def parse_ths(payload: dict, source: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for item in ((payload.get("data") or {}).get("list") or []):
        title = _clean(item.get("title") or "")
        if not title:
            continue
        published = None
        ts = item.get("ctime")
        if ts:
            try:
                published = datetime.fromtimestamp(int(ts), BJ)
            except (TypeError, ValueError):
                published = None
        rows.append(
            {
                "title": title,
                "summary": _clean(item.get("digest") or "")[:220],
                "url": item.get("url") or "",
                "source": _clean(item.get("source") or "") or source["name"],
                "source_key": source["key"],
                "source_name": source["name"],
                "source_kind": source["kind"],
                "region": source["region"],
                "published_at": published,
            }
        )
    return rows


PARSERS = {"rss": parse_rss, "eastmoney": parse_eastmoney, "sina": parse_sina, "ths": parse_ths}


def _referer(source: dict[str, Any]) -> str:
    if source["parser"] == "ths":
        return "https://news.10jqka.com.cn/realtimenews.html"
    if source["parser"] == "sina":
        return "https://finance.sina.com.cn/"
    if source["parser"] == "eastmoney":
        return "https://finance.eastmoney.com/"
    return "https://www.google.com/"


def fetch_source(source: dict[str, Any], proxy_ok: bool) -> tuple[list[dict[str, Any]], str | None, str]:
    """抓单个源：优先尝试本源的常规通路，失败再换另一条（代理 / 直连）。

    返回 (rows, error, 实际通路)。任一通路成功即返回，不中断其他源。
    """
    if source["need_proxy"]:
        routes = ["proxy", "direct"] if proxy_ok else ["direct"]
    else:
        routes = ["direct", "proxy"] if proxy_ok else ["direct"]
    last_error = "未尝试"
    for route in routes:
        try:
            resp = requests.get(
                source["url"],
                headers={"User-Agent": UA, "Referer": _referer(source)},
                proxies=_proxies(route == "proxy"),
                timeout=15,
            )
            resp.raise_for_status()
        except Exception as exc:  # noqa: BLE001
            last_error = f"{route}:{type(exc).__name__}"
            continue
        parser = PARSERS.get(source["parser"])
        if parser is None:
            return [], f"未适配的解析器 {source['parser']}", route
        if source["parser"] == "rss":
            return parser(resp.text, source), None, route
        try:
            payload = resp.json()
        except ValueError:
            return [], f"{route}:非 JSON 响应", route
        return parser(payload, source), None, route
    return [], last_error, routes[-1]


# ---- 筛选与排序 -----------------------------------------------------------
# 噪音过滤（2026-12-18 用户确认四类消息不再出现）。这些消息能过既有筛选，
# 是因为字面撞上政策主体词（"日本央行"含"央行"、"美商务部长"含"商务部"、
# "federal funding"含"fed"），内容却与A股无关。按内容特征精确排除，先于放行判断。
# 每类都只用客观文本特征，不用自造评分/阈值；保留条件不变。
# 1) 纯涨跌行情播报：只有点位/涨跌幅，没有事件（页面口径本就"不含涨跌播报"）
_QUOTE_TERMS = (
    "指数", "股指", "期货", "国债收益率", "报", "点，", "涨幅", "跌幅", "上涨", "下跌",
    "index", "futures", "yields", "rise", "fall", "gain", "drop",
)
# 2) 非上市主体监管函：证监局对私募/基金/个人/新三板出具警示函（处罚对象非沪深A股）
_WARNING_LETTER = (
    "证监局", "警示函", "监管措施", "出具警示函",
)
# 3) 评论社论与回顾：观点/纪念文章，不是新发生的事件
_COMMENTARY_TERMS = (
    "锐评", "习言道", "社评", "社论", "评论员", "深刻启示", "带来启示", "一条主线",
    "五年后", "十年后", "周年", "回望", "observatory", "opinion", "editorial", "commentary",
)
# 4) 海外地方琐事与花边：地方民生/社会/体育/人事，与A股无关
_LOCAL_TRIVIA_TERMS = (
    "食物盒", "部落", "治安官", " treatment plant", "treatment plant", "food box",
    "tribal", "sheriff", "county", "纽北", "圈速", "lap record", "nürburgring",
    "退休规则", "retirement rule", "未来蒙上阴影", "clouds", "local 5", "本地5", "蒙特雷",
    # 海外地方基建/政府资金往来（他国给别国的项目拨款，与A股无关）
    "pipeline", "输油管道", "向美国汇款", "拨款", "fed funding", "feds approve",
)


# 7) 补充噪音（2026-12-18 用户第二批截图，44 条确认全部拦截）。
# 用精确短语而非宽泛单词，避免误伤同类硬消息（如"英伟达H200可对华出售"、
# "市场监管总局处罚快手"、"摩根大通下调美光目标价"均保留）。分组仅为审计可读。
_BORING_PHRASES: tuple[str, ...] = (
    # 价格走势预测研判（只有价格猜测，无事件）
    "价格预测", "银价预测", "预计连续第二周下跌", "难以获得认可", "从两周低点回升",
    "印尼卢比因美元下跌", "反弹消退", "xag/usd", "黄金预计",
    # 政治人物八卦与听证会（非政策动作）
    "泰勒·格林", "纳塔莉·哈普", "沃什", "听证会五大看点", "参议院银行委员会听证会",
    "议员被曝持有", "国会议员持有多少英伟达", "爱泼斯坦法案", "特朗普戏剧", "走私密控",
    "芯片丑闻", "作证时关于英伟达", "为自己对英伟达的做法辩护", "芯片卡车被偷",
    # 媒体简报/综述栏目（非单条事件）
    "财经早餐", "商务午餐", "正午商务午餐", "记者观察", "朝闻天下",
    # 海外社会/司法个案（与A股无关）
    "袭击移民与海关执法局", "南洛杉矶男子", "数据专利败诉", "版权诉讼中寻求集体认证",
    "hugging face 黑客事件", "干预选举尝试而被封禁", "安德鲁·杰克逊为什么",
    # 观点研判/无事件陈述
    "目标价下调36%", "期权出现了一些有趣的动向", "资产负债表规模的处理方式",
    "10%信用卡上限", "比特币将在2027年", "第十区制造业活动", "白手起家的女性",
    "增强版 venmo", "联邦人工智能监管机构", "是否过于关注联邦基金利率", "政策失误风险",
    # 公司产能/份额/订单陈述（无盈利事件）
    "有机硅业务总产能", "未来不会继续扩产", "装机量达", "智算液冷组件", "配套订单落地",
    "智驾芯片份额", "收入分成条款", "维持贷款利率不变", "不会继续扩产",
    # 用户本轮明确要求拦下的宏观硬消息
    "加息速度创1989年",
)


def _is_noise(title: str, summary: str) -> bool:
    """内容噪音：命中即丢弃。用精确短语/内容特征，不用宽泛关键词，避免误伤政策/业绩硬消息。"""
    text = f"{title} {summary}".lower()
    # 1) 纯涨跌播报：短句（<=60字）+ 行情词 + 数字涨跌 + 无硬事件/政策主体
    if (
        len(text) <= 120
        and any(t in text for t in _QUOTE_TERMS)
        and re.search(r"\d+(\.\d+)?\s*(点|%|％|个基点|bp)", text)
        and not any(t in text for t in HARD_EVENTS)
        and not any(t in text for t in PERF_EVENTS)
    ):
        return True
    # 2) 非上市主体监管函：证监局 + 警示函（沪深交易所/证监会的处罚是硬事件，不在排除范围）
    if any(t in text for t in _WARNING_LETTER) and ("警示函" in text or "证监局" in text):
        return True
    # 3) 评论社论与回顾
    if any(t in text for t in _COMMENTARY_TERMS):
        return True
    # 4) 海外地方琐事与花边
    if any(t in text for t in _LOCAL_TRIVIA_TERMS):
        return True
    # 5) 个人法律八卦（"预计某人因丑闻被起诉"）：非公司/政策事件，只是人物传闻
    if "丑闻" in text and any(t in text for t in ("起诉", "听证", "被曝")):
        return True
    # 6) 交易所行政通知（吸收会员、入会）：不影响A股交易的新闻价值
    if any(t in text for t in ("交易所", "上金所")) and any(t in text for t in ("入会", "国际会员", "吸收")):
        return True
    # 7) 用户第二批截图确认的补充噪音（精确短语）
    if any(p in text for p in _BORING_PHRASES):
        return True
    return False


def market_relevant(title: str, summary: str) -> bool:
    """唯一筛选标准：这条消息是否可能影响股市（命中任一保留条件即收）。"""
    text = f"{title} {summary}".lower()
    if any(term in text for term in NOISE_TERMS):
        return False
    if _is_noise(title, summary):
        return False
    has_sector = any(term in text for term in SECTOR_TERMS)
    has_global = any(term in text for term in GLOBAL_ACTORS)
    has_hard = any(term in text for term in HARD_EVENTS)
    has_price = any(term in text for term in PRICE_SUPPLY)
    has_perf = any(term in text for term in PERF_EVENTS)

    # 非主要经济体语境下，「央行」等通用政策词降级（机构专名不受影响）
    policy_terms = POLICY_ACTORS
    if any(term in text for term in MINOR_ECONOMIES):
        policy_terms = tuple(t for t in POLICY_ACTORS if t not in GENERIC_POLICY_TERMS)
    has_policy = any(term in text for term in policy_terms)
    has_person = any(term in text for term in PERSON_ACTORS)

    # 1) 机构类政策主体发文：直接收（这类主体发文默认改变规则预期）
    if has_policy:
        return True
    # 1b) 领导人个人表态：人名出现不等于政策，需叠加市场相关词
    if has_person and (has_sector or has_global or has_hard or has_price or has_perf):
        return True
    # 2) 全球龙头 + 硬事件/业绩/价格供需
    if has_global and (has_hard or has_perf or has_price):
        return True
    # 3) 硬事件落到具体板块
    if has_hard and has_sector:
        return True
    # 4) 价格供需落到具体板块
    if has_price and has_sector:
        return True
    return False


def classify_notice(title: str) -> str | None:
    """识别公司日常公告模板；返回命中的模板词，用于标记「公告」而非「大消息」。"""
    for term in ROUTINE_NOTICE:
        if term in title:
            return term
    return None


def rank_of(title: str, summary: str) -> int:
    text = f"{title} {summary}".lower()
    if any(term in text for term in TOP_TERMS):
        return 3
    # 元首级表态落到具体板块/硬事件上：方向性信号，置顶
    # （2026-12-16 用户确认：「特朗普愿向中国出口更多芯片」这类应为 S 级而非 A）
    if any(term in text for term in PERSON_ACTORS) and (
        any(term in text for term in HARD_EVENTS) or any(term in text for term in SECTOR_TERMS)
    ):
        return 3
    if classify_notice(title):
        return 1
    return 2


def _norm_key(title: str) -> str:
    """标题归一化用于去重：去来源后缀与标点，取前 24 字符。"""
    text = re.sub(r"\s*[-—|]\s*[^-—|]{1,20}$", "", title)
    text = re.sub(r"[^\w\u4e00-\u9fff]", "", text).lower()
    return text[:24]


# 相似度去重阈值：2026-12-16 用当日 148 条真实产物扫描定阈。
# 0.55 会把方向相反的报道误并（"sees longer inflation" vs "sees falling inflation"），0.6 只合并同一事件的高度近似写法。
DUP_SIM_THRESHOLD = 0.6


def _title_bigrams(title: str) -> set[str]:
    """标题字符二元组集合，用于「同一事件、不同媒体不同写法」的相似度判定。"""
    text = re.sub(r"[^\w\u4e00-\u9fff]", "", title).lower()
    if len(text) < 2:
        return {text} if text else set()
    return {text[i:i + 2] for i in range(len(text) - 1)}


def _title_similar(a: set[str], b: set[str]) -> float:
    """bigram 集合的 Jaccard 相似度。"""
    if not a or not b:
        return 0.0
    inter = len(a & b)
    return inter / (len(a) + len(b) - inter)


# ---- 英文机器翻译 ---------------------------------------------------------
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_LATIN_RE = re.compile(r"[A-Za-z]")


def needs_translation(text: str) -> bool:
    """只翻「纯英文」文本：已含中文的一律不动，避免把中英混排内容翻坏。"""
    if not text:
        return False
    if _CJK_RE.search(text):
        return False
    return len(_LATIN_RE.findall(text)) >= 8


def _load_translate_cache() -> dict[str, str]:
    try:
        payload = json.loads(TRANSLATE_CACHE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    entries = payload.get("entries") if isinstance(payload, dict) else None
    if not isinstance(entries, dict):
        return {}
    return {str(k): str(v) for k, v in entries.items() if isinstance(v, str) and v.strip()}


def _save_translate_cache(cache: dict[str, str]) -> None:
    _atomic_write({"as_of": _now_text(), "entries": cache}, TRANSLATE_CACHE)


_ABUSE_RE = re.compile(r"params_AbusePreventionHelper\s*=\s*\[([0-9]+),\s*\"([^\"]+)\",\s*([0-9]+)\]")
_IG_RE = re.compile(r'IG:"([0-9A-Fa-f]+)"')
_IID_RE = re.compile(r'data-iid="([^"]+)"')


class BingTranslator:
    """cn.bing.com 翻译器（国内直连、免 key）。

    页面里带一组防滥用参数（key/token/有效期），先握手拿到再逐条调用 ttranslatev3；
    token 过期返回 401 时刷新一次重试，仍失败就返回错误——绝不把失败当成译文。
    """

    def __init__(self) -> None:
        self.session = requests.Session()
        # cn.bing.com 国内直连可用；忽略 HTTP_PROXY/HTTPS_PROXY 环境变量，
        # 避免被其他程序临时设置的代理（如 127.0.0.1:61370）劫持导致 ProxyError。
        self.session.trust_env = False
        self.session.headers.update({"User-Agent": BING_UA})
        self._key = ""
        self._token = ""
        self._ig = ""
        self._iid = ""
        self._expire_at = 0.0
        self._lock = threading.Lock()

    def _handshake(self) -> bool:
        try:
            resp = self.session.get(BING_PAGE, timeout=15)
            resp.raise_for_status()
        except Exception:  # noqa: BLE001
            return False
        abuse = _ABUSE_RE.search(resp.text)
        ig = _IG_RE.search(resp.text)
        iid = _IID_RE.search(resp.text)
        if not (abuse and ig and iid):
            return False
        self._key, self._token = abuse.group(1), abuse.group(2)
        self._ig, self._iid = ig.group(1), iid.group(1)
        # 有效期按页面给的时间打八折，避免边界过期
        self._expire_at = time.monotonic() + max(30.0, int(abuse.group(3)) / 1000 * 0.8)
        return True

    def _ensure_token(self) -> bool:
        with self._lock:
            if self._token and time.monotonic() < self._expire_at:
                return True
            return self._handshake()

    def translate(self, text: str) -> tuple[str | None, str | None]:
        """返回 (中文译文, 错误)。"""
        if not self._ensure_token():
            return None, "握手失败（取不到翻译 token）"
        url = f"{BING_API}?isVertical=1&IG={self._ig}&IID={self._iid}"
        for attempt in (0, 1):
            payload = {
                "fromLang": "en",
                "to": "zh-Hans",
                "text": text,
                "token": self._token,
                "key": self._key,
            }
            try:
                resp = self.session.post(
                    url,
                    data=payload,
                    timeout=15,
                    headers={"Referer": BING_PAGE, "Origin": "https://cn.bing.com"},
                )
            except Exception as exc:  # noqa: BLE001 —— 单条失败不该拖垮整轮
                return None, f"{type(exc).__name__}"
            if resp.status_code == 200:
                try:
                    body = resp.json()
                    zh = _clean(body[0]["translations"][0]["text"])
                except (ValueError, KeyError, IndexError, TypeError):
                    return None, "响应结构异常"
                return (zh or None), (None if zh else "译文为空")
            if resp.status_code in (401, 403) and attempt == 0:
                with self._lock:
                    self._token = ""
                if not self._ensure_token():
                    return None, f"HTTP {resp.status_code}（token 刷新失败）"
                continue
            return None, f"HTTP {resp.status_code}"
        return None, "HTTP 401"


def translate_items(items: list[dict[str, Any]], *, budget_sec: int = TRANSLATE_BUDGET_SEC) -> dict[str, Any]:
    """给英文标题/摘要补中文译文（title_zh / summary_zh），原文原样保留。

    译文只做阅读辅助：翻不出来就留空（前端继续显示原文），绝不伪造译文。
    """
    cache = _load_translate_cache()
    deadline = time.monotonic() + max(0, budget_sec)

    # 标题优先于摘要；同一段文本只翻一次
    ordered: list[tuple[dict[str, Any], str, str]] = []
    for row in items:
        for field in ("title", "summary"):
            text = (row.get(field) or "").strip()
            if needs_translation(text):
                ordered.append((row, field, text))
    ordered.sort(key=lambda triple: 0 if triple[1] == "title" else 1)

    pending: list[str] = []
    seen: set[str] = set()
    for _row, _field, text in ordered:
        if text in cache or text in seen:
            continue
        seen.add(text)
        pending.append(text)

    error: str | None = None
    if pending:
        translator = BingTranslator()

        def work(text: str) -> tuple[str, str | None, str | None]:
            zh, err = translator.translate(text)
            return text, zh, err

        with ThreadPoolExecutor(max_workers=TRANSLATE_WORKERS) as pool:
            index = 0
            while index < len(pending) and time.monotonic() < deadline:
                batch = pending[index:index + TRANSLATE_WORKERS * 2]
                index += len(batch)
                for text, zh, err in pool.map(work, batch):
                    if zh:
                        cache[text] = zh
                    elif err:
                        error = err
    translated = 0
    still_pending = 0
    for row in items:
        for field in ("title", "summary"):
            text = (row.get(field) or "").strip()
            if not needs_translation(text):
                continue
            zh = cache.get(text)
            if zh:
                row[f"{field}_zh"] = zh
                if field == "title":
                    translated += 1
            else:
                row[f"{field}_zh"] = None
                if field == "title":
                    still_pending += 1

    # 缓存只保留当前产物用得到的文本，避免无限膨胀。
    # 关键：要按「本轮产物里所有需要翻译的文本」(ordered) 裁剪，而不是只看本轮
    # 新翻的 seen——否则上一轮翻好、本轮仍在产物里的译文会被误删，导致 pending
    # 越滚越多、预算永远不够（2026-12-18 部分英文无译文的根因）。
    used = {text for _row, _field, text in ordered if text in cache}
    if used != set(cache):
        cache = {text: zh for text, zh in cache.items() if text in used}
    _save_translate_cache(cache)

    return {
        "route": "bing",
        "translated": translated,
        "pending": still_pending,
        "error": error,
    }


# ---- 主流程 ---------------------------------------------------------------
def trading_window(now: datetime | None = None) -> bool:
    """盘中窗口（含集合竞价与盘后半小时）：决定抓取节奏，非交易时段自动降频。"""
    now = now or datetime.now(BJ)
    if now.weekday() >= 5:
        return False
    minutes = now.hour * 60 + now.minute
    return (9 * 60 + 15 <= minutes <= 11 * 60 + 35) or (12 * 60 + 55 <= minutes <= 15 * 60 + 10)


def build(use_proxy: bool | None = None, max_workers: int = 4) -> dict[str, Any]:
    proxy_ok = proxy_available() if use_proxy is None else use_proxy
    items: list[dict[str, Any]] = []
    source_status: list[dict[str, Any]] = []
    fetched = 0

    def run(source: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]], str | None, str, str | None]:
        # 代理未启动时需代理的源不抓：记为「跳过」并给出原因，不记为抓取失败（页面据此提示而非报错）
        if source["need_proxy"] and not proxy_ok:
            return source, [], None, "skip", f"本地未启动代理（{PROXY_HOST}:{PROXY_PORT}）"
        rows, error, route = fetch_source(source, proxy_ok)
        return source, rows, error, route, None

    # 并发抓取以缩短单轮耗时（2 分钟一轮必须跑得比周期快得多）
    with ThreadPoolExecutor(max_workers=max(1, max_workers)) as pool:
        results = list(pool.map(run, SOURCES))

    for source, rows, error, route, skip_reason in results:
        fetched += len(rows)
        # ok 只表示「抓取成功」；跳过的源 ok=False 但带 skip_reason，与真正失败的源区分开
        source_status.append(
            {
                "key": source["key"],
                "name": source["name"],
                "region": source["region"],
                "kind": source["kind"],
                "ok": error is None,
                "count": len(rows),
                "route": route,
                "error": error,
                "skip_reason": skip_reason,
            }
        )
        items.extend(rows)

    cutoff = datetime.now(BJ) - timedelta(hours=KEEP_HOURS)
    kept: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in items:
        published = row.get("published_at")
        if published is None or published < cutoff:
            continue
        if not market_relevant(row["title"], row.get("summary", "")):
            continue
        key = _norm_key(row["title"])
        if not key or key in seen:
            continue
        seen.add(key)
        row["rank"] = rank_of(row["title"], row.get("summary", ""))
        # 页面直接用的分级标签：S=置顶（规则变化/龙头预期突变） A=重要 B=公告级
        row["level"] = "S" if row["rank"] == 3 else ("A" if row["rank"] == 2 else "B")
        row["notice"] = classify_notice(row["title"])
        row["id"] = f"{row['source_key']}-{key}"
        kept.append(row)

    kept.sort(key=lambda row: (row["published_at"], row["rank"]), reverse=True)
    # 相似度去重：norm_key 只能挡「前 24 字全同」；同一事件被不同媒体用不同写法报道时
    # 靠 bigram 相似度合并，保留排序最靠前（更新 / 级别更高）的一条
    deduped: list[dict[str, Any]] = []
    deduped_sigs: list[set[str]] = []
    for row in kept:
        sig = _title_bigrams(row["title"])
        if any(_title_similar(sig, s) >= DUP_SIM_THRESHOLD for s in deduped_sigs):
            continue
        deduped.append(row)
        deduped_sigs.append(sig)
    kept = deduped[:MAX_ITEMS]
    for row in kept:
        row["published_at"] = row["published_at"].strftime("%Y-%m-%d %H:%M")

    # 英文条目补中文译文（只翻标题/摘要，原文保留；翻不出来就留空）
    translate_status = translate_items(kept)

    # 海外源整体状态：代理未启动导致跳过时给页面一个明确的「无法更新 + 原因」信号，
    # 与「抓取失败」区分。页面据此提示，而不是把每个源都标红报错。
    overseas_sources = [s for s in source_status if s["region"] == "overseas"]
    skipped_overseas = [s for s in overseas_sources if s["skip_reason"]]
    failed_overseas = [s for s in overseas_sources if s["error"] is not None]
    overseas_status = {
        "skipped": len(skipped_overseas),
        "failed": len(failed_overseas),
        "ok": sum(1 for s in overseas_sources if s["ok"]),
        "reason": ("本地未启动代理（127.0.0.1:7897），需代理的海外源本轮未抓取"
                   if skipped_overseas and not proxy_ok else None),
    }

    return {
        "as_of": _now_text(),
        "proxy": {"available": proxy_ok, "endpoint": f"{PROXY_HOST}:{PROXY_PORT}"},
        "overseas": overseas_status,
        "sources": source_status,
        "stats": {
            "fetched": fetched,
            "kept": len(kept),
            "dropped": fetched - len(kept),
            "keep_hours": KEEP_HOURS,
            "top": sum(1 for row in kept if row["rank"] == 3),
        },
        "translate": translate_status,
        "items": kept,
    }


def _atomic_write(payload: dict[str, Any], target: Path) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temp_name = tempfile.mkstemp(prefix=target.name + ".", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, target)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
    return target


def _summary_line(payload: dict[str, Any], path: Path) -> str:
    ok = sum(1 for s in payload["sources"] if s["ok"])
    return (
        f"已写入 {path}｜源 {ok}/{len(payload['sources'])} 可用"
        f"｜抓取 {payload['stats']['fetched']} 条 → 保留 {payload['stats']['kept']} 条"
        f"（置顶 {payload['stats']['top']}）"
        f"｜代理 {'可用' if payload['proxy']['available'] else '不可用'}"
    )


def _append_task_log(line: str) -> None:
    """计划任务静默运行时，把每轮摘要追加到 logs/news-radar-task.log。

    写日志失败不影响产物落盘；该日志只服务于排查，不是数据源。
    """
    target = ROOT / "logs" / "news-radar-task.log"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as handle:
            handle.write(f"[{_now_text()}] {line}\n")
    except OSError:
        pass


def main(argv: list[str] | None = None) -> Path:
    parser = argparse.ArgumentParser(description="国内外汇总「会影响股市」的消息并落盘")
    parser.add_argument("--watch", action="store_true", help="常驻循环抓取（盘中 2 分钟一轮，非交易时段自动降频）")
    parser.add_argument("--interval", type=int, default=120, help="盘中抓取间隔秒数，默认 120")
    parser.add_argument(
        "--translate-only",
        action="store_true",
        help="只给现有产物补中文译文，不重新抓取（代理不可用时也能刷新译文）",
    )
    args = parser.parse_args(argv)

    if args.translate_only:
        if not OUTPUT.exists():
            raise SystemExit(f"产物不存在：{OUTPUT}（先跑一次 python -m pipeline.news_radar）")
        payload = json.loads(OUTPUT.read_text(encoding="utf-8"))
        items = payload.get("items") or []
        status = translate_items(items)
        payload["translate"] = status
        path = _atomic_write(payload, OUTPUT)
        print(
            f"译文已补写 {path}｜标题已译 {status['translated']} 条"
            f"，待译 {status['pending']} 条"
            f"{'｜错误：' + status['error'] if status.get('error') else ''}"
        )
        return path

    if not args.watch:
        payload = build()
        path = _atomic_write(payload, OUTPUT)
        line = _summary_line(payload, path)
        print(line)
        _append_task_log(line)
        return path

    interval = max(30, args.interval)
    idle = max(600, interval * 5)
    print(f"常驻抓取启动：盘中每 {interval}s，非交易时段每 {idle}s；Ctrl+C 结束")
    while True:
        try:
            payload = build()
            if payload["stats"]["fetched"] == 0 and OUTPUT.exists():
                # 整轮全部失败时保留上一版，不用空列表覆盖可用产物
                print(f"[{_now_text()}] 本轮全部源失败，保留上一版产物，{interval}s 后重试")
            else:
                path = _atomic_write(payload, OUTPUT)
                print(f"[{_now_text()}] {_summary_line(payload, path)}")
        except KeyboardInterrupt:
            raise
        except Exception as exc:  # noqa: BLE001 —— 常驻进程不允许因单轮异常退出
            print(f"[{_now_text()}] 抓取异常：{type(exc).__name__}: {exc}（保留上一版产物，稍后重试）")
        wait = interval if trading_window() else idle
        time.sleep(wait)
    return OUTPUT


if __name__ == "__main__":
    main()
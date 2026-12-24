"""项目路径与 sys.path 配置。

流水线模块使用扁平 import（与原项目一致，避免改动算法文件），
因此这里在包导入时把 `pipeline/` 加入 sys.path。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PIPELINE = ROOT / "pipeline"
DATA = ROOT / "data"
WEB_DIST = ROOT / "signal-hub-web" / "dist"
# 2026-12-03：index-signals.json / sector-trends.json 已停止生成；
# 路径常量保留供 test_server.py 等历史单元测试 import（它们仍模拟产物存在场景）
INDEX_SIGNALS = DATA / "index-signals.json"
SECTOR_TRENDS = DATA / "sector-trends.json"
INSTITUTION_POSITIONS = DATA / "institution-positions.json"
# ETF 放量事件产物：只做展示标记，不参与任何信号计算
ETF_VOLUME_EVENTS = DATA / "etf-volume-events.json"
# 盘中横截面宽度的板块日线目录：必须与收盘重建（`fetch_market.THS_SECTOR_RAW`）读同一份
# 同花顺行业指数日线（2026-11-14 起由东财行业板块换源，90 个细分行业），由单测防路径漂移；
# 这里不直接 import fetch_market 是为了不把 akshare 拉进服务启动链路。
SECTOR_THS_RAW = DATA / "raw" / "sectors-ths-industry"
SECTOR_THS_MANIFEST = DATA / "raw" / "sectors-ths-industry-manifest.json"
# ETF 成交额序列（【ETF 放量】页）：只读原始日线，展示层专用，不参与任何信号与放量计算。
# 同样不 import fetch_etf，避免把 akshare 拉进服务启动链路；universe 只取自 manifest。
ETF_DAILY_RAW = DATA / "raw" / "etf-daily"
ETF_DAILY_MANIFEST = DATA / "raw" / "etf-daily-manifest.json"
# 龙虎榜知名游资聚合产物：只做事后统计与展示，不参与任何信号计算（AGENTS 第 1 条）
LHB_TRADERS = DATA / "lhb-traders.json"
# 板块成分股快照（【板块趋势】页个股排序，只读展示层，不参与信号计算）
SECTOR_STOCKS = DATA / "sector-stocks.json"
# 连板周期产物：只读展示层；产物未落地时接口返回 preparing，不生成演示数值
LIMIT_CYCLE = DATA / "limit-cycle.json"
# 国内外「会影响股市」的消息产物（pipeline/news_radar.py 生成）：只读展示层，不参与任何信号计算
NEWS_RADAR = DATA / "news-radar.json"
# 野人交易心法（微博头条文章整理的连载书稿）：只读展示层，不参与任何信号计算
YEREN_BOOK = DATA / "yeren-book.json"
YEREN_BOOK_IMAGES = DATA / "yeren-book" / "images"
INDEX_THS_RAW = DATA / "raw" / "indices-ths"
# 上证指数代码：与 ETF 日线同为 `date` 字符串升序，按日期查表对齐
SH_INDEX_CODE = "sh000001"

for _path in (str(ROOT), str(PIPELINE)):
    if _path not in sys.path:
        sys.path.insert(0, _path)


def ensure_dirs() -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    (DATA / "raw").mkdir(parents=True, exist_ok=True)

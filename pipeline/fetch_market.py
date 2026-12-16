"""按固定数据源拉取指数及行业板块原始日线，不做信号计算。

指数线 2026-11-14 起换源为新浪公开指数日线（可用性优先，经用户授权；
同花顺通道频繁 502 且近期数据实测有误）。板块线 2026-11-14 起换源为
同花顺行业指数日线：东财 push2 行业板块通道持续 IP 限流、多日无法补齐，
经用户 2026-11-14 授权改用同花顺 90 个细分行业（粒度由 31 个一级行业变化，
需全量重拉 2020-10-30 起历史）。东财 BK 通道（EM_* 常量与函数）保留为
回滚通道，旧数据留在 data/raw/sectors-em-industry 原位供对照。
"""

from __future__ import annotations

import argparse
import json
import time
from datetime import date, timedelta
from pathlib import Path

import akshare as ak
import pandas as pd
import requests
from akshare.exceptions import RateLimitError

from rate_limiter import (  # 跨数据线统一限速：批次参数与冷却在此声明
    BATCH_PAUSE,
    BATCH_SIZE,
    COOLDOWN_SECONDS,
    REQUEST_GAP,
    LIMITER,
)
from trading_calendar import last_completed_trading_day  # 全量拉取的收盘定稿口径

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "data" / "raw"
# 信号与【指数总览】展示清单（2026-11-18 用户决定收窄：只留 上证/科创50/创业板指，
# 深证成指、沪深300、中证500、中证1000 不再参与信号计算与页面展示）。
INDEXES = {
    "sh000001": "上证指数",
    "sz399006": "创业板指",
    "sh000688": "科创50",
}
# 【指数支撑压力】独立展示清单：只驱动新页面，不加入 INDEXES，避免改变既有
# 顶底信号的覆盖范围。创业板 50（399673）为 2026-12-15 用户明确确认的新增标的。
SUPPORT_RESISTANCE_INDEXES = {
    "sh000001": "上证指数",
    "sh000688": "科创50",
    "sz399673": "创业板50",
}
# 基准指数：不进信号与总览，仅供机构持仓页（大盘对照）、ETF 放量页（市场状态判定）
# 做基准；数据继续随全量/增量管线日更，防止下游断供。
BASELINE_INDEXES = {
    "sh000300": "沪深300",
}
# 实际需要拉取/落盘/写 manifest 的全集 = 信号清单 + 基准清单 + 支撑压力页清单。
# 重复代码由字典合并去重；既有 build_dashboard 仍只遍历 INDEXES。
ALL_FETCH_INDEXES = {**INDEXES, **BASELINE_INDEXES, **SUPPORT_RESISTANCE_INDEXES}
THS_CODES = {
    "sh000001": "zs_1A0001",
    "sz399001": "zs_399001",
    "sz399006": "zs_399006",
    "sh000688": "zs_1B0688",
    "sh000300": "zs_1B0300",
    "sh000905": "zs_1B0905",
    "sh000852": "zs_1B0852",
}
INDEX_RAW = (
    RAW / "indices-ths"
)  # 目录名沿用旧源留痕（引用面大），数据源以 manifest 为准
INDEX_SOURCE = "新浪公开指数日线（不复权）"  # 2026-11-14 起的指数生产源
# 板块线生产路径：同花顺行业指数（2026-11-14 起，90 个细分行业，动态清单）。
# 东财 BK 行业（EM_* 常量与函数）保留为回滚通道，旧数据留在原目录供对照。
THS_SECTOR_RAW = RAW / "sectors-ths-industry"
THS_SECTOR_MANIFEST = RAW / "sectors-ths-industry-manifest.json"
SECTOR_SOURCE = "同花顺行业指数（不复权）"  # 数据源标识（产物与 manifest 共用）
FIRST_FETCH_START = "20201030"  # 研究段起点 2020-10-30；换源需全量重拉该日起历史
MIN_SECTOR_ROWS = 60
SECTOR_COLUMNS = ["date", "open", "close", "high", "low", "volume", "amount"]
THS_MIN_UNIVERSE = 60  # 同花顺行业清单最少数量：低于此数视为接口异常，拒绝采集
THS_COLUMN_RENAME = {
    "日期": "date",
    "开盘价": "open",
    "收盘价": "close",
    "最高价": "high",
    "最低价": "low",
    "成交量": "volume",
    "成交额": "amount",
}
# 东财 BK 行业回滚通道：常量与 fetch_sector_hist_em 保留，旧数据留在原目录供对照。
EM_SECTOR_RAW = RAW / "sectors-em-industry"
EM_SECTOR_MANIFEST = RAW / "sectors-em-industry-manifest.json"
# push2 节奏控制：东财 push2 系服务器对连续请求极敏感（akshare 实测 clist 连续约 5 页即封）。
# 分批参数已收敛为 rate_limiter 的统一常量（BATCH_SIZE / BATCH_PAUSE / REQUEST_GAP），
# 这里保留旧名称作为兼容导出，供 bootstrap 等既有引用方继续使用（数值与统一常量一致）。
SECTOR_REQUEST_GAP = REQUEST_GAP  # 单板块请求间隔（秒）
SECTOR_BATCH_SIZE = BATCH_SIZE  # 每批板块数
SECTOR_BATCH_PAUSE = BATCH_PAUSE  # 批间休息（秒）
EM_COOLDOWN_SECONDS = COOLDOWN_SECONDS  # 触发限流后的全局冷却时长（统一限速器口径）
EM_COLUMN_RENAME = {
    "日期": "date",
    "开盘": "open",
    "收盘": "close",
    "最高": "high",
    "最低": "low",
    "成交量": "volume",
    "成交额": "amount",
}
# 生产板块清单：BK 代码为唯一主键，名称只用于每日校验。
# 2026-11-03 与旧申万一级 31 个名称 31/31 对齐后固化；东财接口不返回层级字段，故不能动态生成。
EM_SECTOR_UNIVERSE: tuple[tuple[str, str], ...] = (
    ("BK0433", "农林牧渔"),
    ("BK1206", "基础化工"),
    ("BK0479", "钢铁"),
    ("BK0478", "有色金属"),
    ("BK1201", "电子"),
    ("BK1211", "汽车"),
    ("BK0456", "家用电器"),
    ("BK0438", "食品饮料"),
    ("BK0436", "纺织服饰"),
    ("BK1212", "轻工制造"),
    ("BK1216", "医药生物"),
    ("BK0427", "公用事业"),
    ("BK1210", "交通运输"),
    ("BK1202", "房地产"),
    ("BK1213", "商贸零售"),
    ("BK1214", "社会服务"),
    ("BK1283", "银行"),
    ("BK1203", "非银金融"),
    ("BK1217", "综合"),
    ("BK1208", "建筑材料"),
    ("BK1209", "建筑装饰"),
    ("BK1200", "电力设备"),
    ("BK1205", "机械设备"),
    ("BK1204", "国防军工"),
    ("BK1207", "计算机"),
    ("BK0486", "传媒"),
    ("BK1215", "通信"),
    ("BK0437", "煤炭"),
    ("BK0464", "石油石化"),
    ("BK0728", "环保"),
    ("BK1035", "美容护理"),
)


def call_with_retry(func, *, attempts: int = 1, **kwargs) -> pd.DataFrame:
    """对外接口统一入口：限流识别即止损，普通错误退避重试。

    与旧实现的差异：默认 attempts=1，不再叠加 4 次自动重试——限流背景下反复
    重试只会延长封禁；单只指数的补偿重试改由 bootstrap.update_indices 独立执行
    （退避 2-3 次、走同一限速队列）。识别到 RateLimitError 立即进入全局冷却并抛出。
    """
    last_error = None
    for attempt in range(1, attempts + 1):
        try:
            frame = func(**kwargs)
            if frame is None or frame.empty:
                raise ValueError("接口返回空数据")
            return frame
        except RateLimitError as exc:
            # akshare 已识别 push2 限流并立即抛出（重试只会延长封禁），这里同步止损：
            # 不再重试，标记统一限速器冷却，让调度层在冷却期内跳过该发行方全部数据线
            state = LIMITER.mark_limited("eastmoney")
            raise EmRateLimitedError(
                f"东财 push2 限流，已停止重试并进入 {int(state['cooldown_seconds']) // 60} 分钟冷却：{exc}"
            ) from exc
        except Exception as exc:  # 普通网络错误保留最后一次错误并退避重试
            last_error = exc
            if attempts > 1:
                print(f"  第 {attempt}/{attempts} 次调用失败：{exc}")
            if attempt < attempts:
                time.sleep(attempt * 2)
    raise RuntimeError(f"数据接口重试后仍失败：{last_error}") from last_error


class EmRateLimitedError(RuntimeError):
    """东财 push2 限流（识别自 akshare RateLimitError）：不重试，触发全局冷却。"""


def em_cooldown_remaining() -> float:
    """东财限流冷却剩余秒数；0 表示不在冷却期，可正常请求。

    状态存于统一限速器（rate_limiter.LIMITER），冷却覆盖东财全部数据线
    （板块日线、板块清单校验、ETF 清单校验与 ETF 日线）。
    冷却期满后的第一次调用（通常是板块清单校验）天然充当解封探测：
    成功则按分批节奏恢复；再触发限流则重新计时。
    """
    return LIMITER.cooldown_remaining("eastmoney")


def save_csv(frame: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    frame.to_csv(path, index=False, encoding="utf-8-sig")


def fetch_ths_year(symbol: str, year: int) -> pd.DataFrame:
    """同花顺按年日线（弃用，仅留作回滚通道）。

    2026-11-14 起指数线换源为新浪公开指数日线：同花顺通道频繁 502/封禁，
    且实测近期数据存在错误（2026-11-12/13 收盘价与新浪、腾讯两侧互证值差约 10 点、
    成交量差约 19%）。本函数保留以备回滚，生产路径不再调用。
    """
    url = f"https://d.10jqka.com.cn/v6/line/{symbol}/01/{year}.js"
    response = requests.get(
        url,
        headers={
            "User-Agent": "Mozilla/5.0",
            "Referer": "https://q.10jqka.com.cn/",
        },
        timeout=30,
    )
    response.raise_for_status()
    text = response.text
    payload = json.loads(text[text.index("(") + 1 : text.rindex(")")])
    rows = []
    for record in payload["data"].split(";"):
        fields = record.split(",")
        if len(fields) >= 7 and len(fields[0]) == 8 and fields[0].isdigit():
            day = fields[0]
            rows.append([f"{day[:4]}-{day[4:6]}-{day[6:]}", *fields[1:7]])
    if not rows:
        raise ValueError(f"同花顺 {symbol} {year} 年返回空数据")
    frame = pd.DataFrame(
        rows, columns=["date", "open", "high", "low", "close", "volume", "amount"]
    )
    for column in ["open", "high", "low", "close", "volume", "amount"]:
        frame[column] = pd.to_numeric(frame[column], errors="raise")
    frame = frame.dropna(subset=["open", "high", "low", "close"])
    return frame[["date", "open", "close", "high", "low", "volume", "amount"]]


INDEX_COLUMNS = [
    "date",
    "open",
    "close",
    "high",
    "low",
    "volume",
]  # 新浪日线无成交额字段


def fetch_index_daily_sina(code: str) -> pd.DataFrame:
    """单只指数新浪公开日线（akshare 新浪指数日线接口）。

    2026-11-14 起的指数生产源：一次返回全历史，接口温和（实测 0.4s），无已知封禁。
    返回列对齐 INDEX_COLUMNS（date/open/close/high/low/volume，date 为字符串）；
    新浪不提供成交额字段，指数信号算法只用 OHLC 与成交量，不受影响。
    换源经用户 2026-11-14 授权：可用性优先于口径延续（算法后续另行重写）。
    2026-11-23 留痕：akshare 1.20.44 将 stock_zh_index_daily 更名为
    index_zh_daily_sina；实测同源新浪、参数 symbol 与返回列均未变，数据口径不变。
    此处按运行环境择优取名，兼容 requirements 的 akshare>=1.17 下限。
    """
    if not LIMITER.acquire("sina", line="index-daily"):
        raise RuntimeError("新浪限流冷却中，跳过指数日线请求（统一限速器）")
    # akshare >=1.20.44 移除了旧名；新旧接口同源同参同列，按可用者选择。
    fetcher = getattr(ak, "index_zh_daily_sina", None)
    if fetcher is None:  # akshare < 1.20.44 环境仍用旧接口名
        fetcher = ak.stock_zh_index_daily
    frame = call_with_retry(fetcher, symbol=code)
    if frame is None or frame.empty:
        raise ValueError(f"新浪 {code} 指数日线返回空数据")
    frame = frame.copy()
    frame["date"] = frame["date"].astype(str).str.slice(0, 10)
    missing = [column for column in INDEX_COLUMNS if column not in frame.columns]
    if missing:
        raise ValueError(f"新浪 {code} 指数日线缺少字段：{missing}")
    frame = frame[INDEX_COLUMNS].copy()
    for column in INDEX_COLUMNS[1:]:
        frame[column] = pd.to_numeric(frame[column], errors="raise")
    frame = (
        frame.dropna(subset=["open", "close", "high", "low"])
        .sort_values("date")
        .drop_duplicates("date", keep="last")
        .reset_index(drop=True)
    )
    return frame


def fetch_indexes() -> None:
    """全量拉取信号 3 指数 + 基准沪深300 的新浪日线并写 manifest；单只失败告警继续，最后汇总报错。

    起点固定为研究段起点 2020-10-30（不随运行日期滚动——滚动窗口会让研究段
    头部交易日随时间推移被悄悄砍掉）。清单为 ALL_FETCH_INDEXES（信号清单 +
    基准清单，2026-11-18 起）。
    """
    start = "2020-10-30"
    summary = []
    failures = []
    for code, name in ALL_FETCH_INDEXES.items():
        path = INDEX_RAW / f"{code}.csv"
        try:
            if path.exists():
                cached = (
                    pd.read_csv(path)
                    .dropna(subset=["open", "high", "low", "close"])
                    .reset_index(drop=True)
                )
                if len(cached) >= 1250:
                    frame = cached
                    save_csv(frame, path)
                    print(f"使用已拉取 {code} {name}（{len(frame)} 行）")
                else:
                    raise ValueError(
                        f"{code} 缓存仅 {len(cached)} 行，不足至少 5 年日线要求"
                    )
            else:
                print(f"拉取新浪 {code} {name} 全量日线")
                frame = fetch_index_daily_sina(code)
                frame = frame[frame["date"] >= start].reset_index(drop=True)
                if len(frame) < 1250:
                    raise ValueError(
                        f"{code} 仅 {len(frame)} 行，不足至少 5 年日线要求"
                    )
                save_csv(frame, path)
            row = {
                "code": code,
                "name": name,
                "source": INDEX_SOURCE,
                "rows": len(frame),
                "start": str(frame.iloc[0]["date"]),
                "end": str(frame.iloc[-1]["date"]),
                "path": str(path.relative_to(ROOT)),
            }
            summary.append(row)
            print(f"  {row['rows']} 行，{row['start']} ~ {row['end']}")
        except Exception as exc:
            failures.append(code)
            print(f"警告：{code} {name} 拉取失败，继续处理其余指数：{exc}", flush=True)
        time.sleep(0.3)
    RAW.mkdir(parents=True, exist_ok=True)
    (RAW / "indices-ths-manifest.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    if failures:
        raise RuntimeError(f"以下指数尚未拉取成功，请续跑：{', '.join(failures)}")


def sector_spot() -> dict[str, str]:
    """同花顺行业指数接口清单（板块代码 → 名称）。

    返回 90 个细分行业（881xxx），生产清单由该接口动态生成并固化进 manifest。
    请求前经统一限速器取令牌：同花顺冷却期内返回 None（调用方据此跳过整轮），
    绝不在冷却期内另起清单校验请求。
    东财版（stock_board_industry_name_em）仍保留在回滚通道 sector_spot_em 中。
    """
    if not LIMITER.acquire("ths", line="sector-spot"):
        print("[fetch] 同花顺限流冷却中，跳过板块清单校验（统一限速器）", flush=True)
        return None
    frame = call_with_retry(ak.stock_board_industry_name_ths)
    if frame is None or frame.empty:
        raise ValueError("同花顺行业指数清单返回空数据")
    if not {"name", "code"}.issubset(frame.columns):
        raise ValueError(
            f"同花顺行业指数清单缺少 name/code 字段：{frame.columns.tolist()}"
        )
    return {str(row["code"]): str(row["name"]) for _, row in frame.iterrows()}


def sector_spot_em() -> dict[str, str]:
    """东财行业板块接口清单（板块代码 → 名称）；仅作回滚通道供对比研究使用。"""
    frame = call_with_retry(ak.stock_board_industry_name_em)
    code_col = next((c for c in frame.columns if "代码" in c), None)
    name_col = next((c for c in frame.columns if "名称" in c), None)
    if not code_col or not name_col:
        raise ValueError(f"东财行业板块清单缺少代码/名称字段：{frame.columns.tolist()}")
    return {str(row[code_col]): str(row[name_col]) for _, row in frame.iterrows()}


def check_sector_universe(spot: dict[str, str]) -> tuple[list[dict], dict]:
    """校验同花顺行业指数清单并生成生产清单条目。

    清单由接口动态返回（90 个细分行业），不在代码里硬编码：少于 THS_MIN_UNIVERSE、
    出现非 6 位数字代码、空名/重名时直接报错——换板块等于换一套信号历史，不静默降级。
    返回（生产清单条目，接口侧差异留痕）。
    """
    if not spot:
        raise ValueError("同花顺行业指数清单为空，保留上一版数据")
    if len(spot) < THS_MIN_UNIVERSE:
        raise ValueError(
            f"同花顺行业指数清单仅 {len(spot)} 个，少于 {THS_MIN_UNIVERSE}，保留上一版数据"
        )
    errors = []
    for code, name in spot.items():
        if not (len(code) == 6 and code.isdigit()):
            errors.append(f"板块代码「{code}」不是 6 位数字")
        if not name or name.strip() != name:
            errors.append(f"板块名称「{name}」为空或含首尾空白")
    if len({name for name in spot.values()}) != len(spot):
        errors.append("板块名称存在重复")
    if errors:
        raise ValueError(f"板块清单校验失败，保留上一版数据：{'；'.join(errors[:5])}")
    boards = [{"code": code, "name": name} for code, name in spot.items()]
    snapshot = {
        "接口板块总数": len(spot),
        "生产清单板块数": len(boards),
        "未入列板块数": 0,
    }
    return boards, snapshot


def sector_request_start(tail: str | None) -> str:
    """增量起点：本地尾日当日（含）；无缓存时全量回溯。

    起点含尾日是自愈设计：每轮都重取最后一根 bar，配合 merge 的 `keep="last"`
    与逐值比对覆盖掉收盘瞬间可能未定稿的量额（东财当日日线在收盘刚过才陆续定稿）。
    """
    if not tail:
        return FIRST_FETCH_START
    return pd.Timestamp(tail).strftime("%Y%m%d")


def fetch_sector_hist_em(symbol: str, start_date: str, end_date: str) -> pd.DataFrame:
    """单个东财行业板块日线（不复权）；列名统一为既有价格口径。

    symbol 传 BK 代码：akshare 对 `^BK` 开头的入参直接用代码请求，不再按名称查表。
    """
    if not LIMITER.acquire("eastmoney", line="sector-daily"):
        raise EmRateLimitedError(
            f"东财限流冷却中，跳过板块 {symbol} 日线请求（统一限速器）"
        )
    frame = call_with_retry(
        ak.stock_board_industry_hist_em,
        symbol=symbol,
        start_date=start_date,
        end_date=end_date,
        period="日k",
        adjust="",
    )
    frame = frame.rename(columns=EM_COLUMN_RENAME)
    missing = [column for column in SECTOR_COLUMNS if column not in frame.columns]
    if missing:
        raise ValueError(f"{symbol} 日线缺少字段：{missing}")
    frame = frame[SECTOR_COLUMNS].copy()
    frame["date"] = frame["date"].astype(str).str.slice(0, 10)
    for column in SECTOR_COLUMNS[1:]:
        frame[column] = pd.to_numeric(frame[column], errors="raise")
    frame = (
        frame.dropna(subset=SECTOR_COLUMNS[1:])
        .sort_values("date")
        .drop_duplicates("date", keep="last")
        .reset_index(drop=True)
    )
    if frame.empty:
        raise ValueError(f"{symbol} 在 {start_date}~{end_date} 区间无日线")
    return frame


def fetch_sector_hist_ths(name: str, start_date: str, end_date: str) -> pd.DataFrame:
    """单个同花顺行业指数日线（不复权）；列名统一为既有价格口径。

    symbol 传行业名称（非代码）：akshare 的 stock_board_industry_index_ths 用名称
    查表取 881xxx 代码。end_date 必须传当年的年末（YYYY1231）：akshare 内部对
    start_date/end_date 做字符串切片，传当年年内会提前截断（实测 2026-11-12/13
    被截掉），只有传年末才能拿到当年全部已完成交易日，随后按业务需要过滤。
    """
    if not LIMITER.acquire("ths", line="sector-daily"):
        raise RuntimeError(f"同花顺限流冷却中，跳过行业 {name} 日线请求（统一限速器）")
    year_end = f"{int(end_date[:4])}1231"
    frame = call_with_retry(
        ak.stock_board_industry_index_ths,
        symbol=name,
        start_date=start_date,
        end_date=year_end,
    )
    frame = frame.rename(columns=THS_COLUMN_RENAME)
    missing = [column for column in SECTOR_COLUMNS if column not in frame.columns]
    if missing:
        raise ValueError(f"{name} 日线缺少字段：{missing}")
    frame = frame[SECTOR_COLUMNS].copy()
    # 同花顺接口日期列为 datetime.date 对象（object dtype），统一转字符串升序
    frame["date"] = pd.to_datetime(frame["date"]).dt.strftime("%Y-%m-%d")
    # 过滤比较统一为 YYYY-MM-DD 格式，避免 "2026-11-13" 与 "20261112" 混比误留尾部数据
    end_iso = f"{end_date[:4]}-{end_date[4:6]}-{end_date[6:8]}"
    frame = frame[frame["date"] <= end_iso]
    for column in SECTOR_COLUMNS[1:]:
        frame[column] = pd.to_numeric(frame[column], errors="raise")
    frame = (
        frame.dropna(subset=SECTOR_COLUMNS[1:])
        .sort_values("date")
        .drop_duplicates("date", keep="last")
        .reset_index(drop=True)
    )
    if frame.empty:
        raise ValueError(f"{name} 在 {start_date}~{end_date} 区间无日线")
    return frame


def fetch_sectors(end_date: str | None = None) -> None:
    """首次全量拉取 90 个同花顺行业指数日线并生成生产 manifest。

    默认终点取交易日历给出的最近已完成交易日（与 `update_sectors()` 同一口径），
    避免盘中初始化时把当日未完成 bar 写入缓存；回填演练可显式传 `end_date`。
    行业清单由接口动态返回（stock_board_industry_name_ths），固化进 manifest 的
    `universe` 字段，构建端以 manifest 数量校验，不依赖硬编码。
    """
    end = end_date or last_completed_trading_day()[0].replace("-", "")
    spot = sector_spot()
    boards, snapshot = check_sector_universe(spot)
    rows = []
    for batch_start in range(0, len(boards), SECTOR_BATCH_SIZE):
        if batch_start:
            print(
                f"板块全量进度 {batch_start}/{len(boards)}，批间休息 {SECTOR_BATCH_PAUSE:.0f}s",
                flush=True,
            )
            time.sleep(SECTOR_BATCH_PAUSE)
        for board in boards[batch_start : batch_start + SECTOR_BATCH_SIZE]:
            code, name = board["code"], board["name"]
            path = THS_SECTOR_RAW / f"{code}.csv"
            if path.exists():
                frame = pd.read_csv(path, dtype={"date": str})
                print(f"使用已拉取 {code} {name}（{len(frame)} 行）")
            else:
                print(f"拉取 {code} {name} 全量日线")
                frame = fetch_sector_hist_ths(name, FIRST_FETCH_START, end)
                save_csv(frame, path)
            rows.append(
                {
                    "code": code,
                    "name": name,
                    "source": SECTOR_SOURCE,
                    "rows": len(frame),
                    "start": str(frame["date"].iat[0]),
                    "end": str(frame["date"].iat[-1]),
                    "insufficient_history": len(frame) < MIN_SECTOR_ROWS,
                    "path": str(path.relative_to(ROOT)),
                }
            )
            if len(frame) < MIN_SECTOR_ROWS:
                print(
                    f"  警告：{code} {name} 历史不足 {MIN_SECTOR_ROWS} 个交易日，已标记"
                )
            time.sleep(SECTOR_REQUEST_GAP)
    THS_SECTOR_RAW.mkdir(parents=True, exist_ok=True)
    THS_SECTOR_MANIFEST.write_text(
        json.dumps(
            {
                "source": SECTOR_SOURCE,
                "universe": boards,
                "universe_snapshot": snapshot,
                "universe_changes": [],
                "boards": rows,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(
        f"完成：{len(rows)} 个同花顺行业指数，历史不足 {sum(r['insufficient_history'] for r in rows)} 个"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("target", choices=["indices", "sectors"])
    args = parser.parse_args()
    if args.target == "indices":
        fetch_indexes()
    else:
        fetch_sectors()

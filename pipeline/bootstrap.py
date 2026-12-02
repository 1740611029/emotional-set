"""原始行情补齐与增量刷新。

首次运行（`data/raw` 为空）时全量拉取；之后按交易日增量合并，避免重复下载历史。
本模块只负责原始日线，不参与信号计算。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
PIPELINE = ROOT / "pipeline"
if str(PIPELINE) not in sys.path:
    sys.path.insert(0, str(PIPELINE))

import pandas as pd  # noqa: E402

from fetch_etf import ETF_DAILY_RAW, ETF_UNIVERSE  # noqa: E402
from fetch_market import (  # noqa: E402
    THS_SECTOR_MANIFEST,
    THS_SECTOR_RAW,
    ALL_FETCH_INDEXES,
    INDEX_RAW,
    INDEX_SOURCE,
    MIN_SECTOR_ROWS,
    RAW,
    SECTOR_BATCH_PAUSE,
    SECTOR_BATCH_SIZE,
    SECTOR_COLUMNS,
    SECTOR_REQUEST_GAP,
    EmRateLimitedError,
    call_with_retry,
    check_sector_universe,
    fetch_index_daily_sina,
    fetch_sector_hist_ths,
    save_csv,
    sector_request_start,
    sector_spot,
)
from research_algorithms import read_index_csv  # noqa: E402
from trading_calendar import (  # noqa: E402
    lag_trading_days,
    last_completed_trading_day,
    refresh_calendar,
)

INDEX_MANIFEST = RAW / "indices-ths-manifest.json"
CFFEX_RAW = RAW / "cffex"
REFRESH_STATE = RAW / "refresh-state.json"
# 宽基 ETF 申购净流入：纯展示层产物，与 ETF 日线（6 只成交额）是两条独立数据线
ETF_SHARE_FLOW_OUTPUT = ROOT / "data" / "etf-share-flow.json"
# 宽基 ETF 申购净流入·近 6 年（逐日动态池）：独立产物，与上方柱状图口径不同、互不影响
BROAD_INFLOW_6Y_OUTPUT = ROOT / "data" / "broad-inflow-6y.json"
MIN_INDEX_ROWS = 1250
STALE_SECTOR_LAG_DAYS = 60  # 板块本地尾部落后超过该交易天数视为已停更，不再请求
CN = ZoneInfo("Asia/Shanghai")
# 补齐完成标记的语义：只有“确实覆盖到当时的最近交易日”才算完成。
# 失败（源尚未发布或拉取报错）不算完成，下一次启动仍会重新尝试补齐。

_index_attempt_day: str | None = (
    None  # 进程内当日降频标记：已覆盖最近交易日才算尝试完成
)


INDEX_COMPENSATION_ATTEMPTS = 3  # 单只指数失败的独立补偿重试次数（含首试，退避 2s/4s）


def _fetch_index_with_compensation(code: str, name: str) -> object:
    """单只指数的独立补偿重试：退避 2–3 次后仍失败则放弃该只，不伪造数据。

    2026-11-14 换源后调用新浪全量日线（一次请求返回全历史，比旧同花顺按年
    7 次请求更快更稳）。重试仍走统一限速队列，不并发、不叠加限流重试。
    """
    last_error: Exception | None = None
    for attempt in range(1, INDEX_COMPENSATION_ATTEMPTS + 1):
        try:
            return fetch_index_daily_sina(code)
        except Exception as exc:  # 单只失败不影响其余指数，先退避再补偿
            last_error = exc
            if attempt < INDEX_COMPENSATION_ATTEMPTS:
                print(
                    f"[bootstrap] {code} {name} 第 {attempt} 次失败，退避后补偿重试：{exc}",
                    flush=True,
                )
                time.sleep(attempt * 2)
    raise RuntimeError(f"补偿重试后仍失败：{last_error}") from last_error


def update_indices(
    progress: Progress | None = None, *, force: bool = False
) -> list[str]:
    """增量合并指数日线（新浪全量返回后本地合并）；返回更新后有变化的指数代码。

    当日降频：新浪日线收盘后陆续定稿，判重只看行数与尾日，因此"本地已覆盖最近
    交易日且当日已请求过"时后续轮次直接跳过，避免每次启动/补齐都无条件打请求。
    本地未覆盖（源未发布）时不受标记影响，继续请求。
    force=True（手动 --force）绕过标记强制重拉。
    单只指数失败走独立补偿重试；仍失败则打印落后标记并 continue，保留旧尾日不插值。
    """
    global _index_attempt_day
    progress = progress or Progress()
    today = date.today().isoformat()
    gap = data_gap()
    if not force and "indices" not in gap["stale"] and _index_attempt_day == today:
        progress.update("indices", f"指数已覆盖 {gap['expected']}，当日已更新过，跳过")
        return []
    changed: list[str] = []
    lagged: list[str] = []
    expected, _basis = last_completed_trading_day()
    # 增量日更走全集（信号 3 指数 + 基准沪深300），基准数据不断供
    for code, name in ALL_FETCH_INDEXES.items():
        path = INDEX_RAW / f"{code}.csv"
        try:
            fresh = _fetch_index_with_compensation(code, name)
        except Exception as exc:  # 补偿重试仍失败：标记落后，保留旧尾日不插值
            lagged.append(code)
            print(
                f"[bootstrap] {code} {name} 补偿重试后仍失败，保留旧尾日（落后标记）：{exc}",
                flush=True,
            )
            continue
        fresh["date"] = pd.to_datetime(fresh["date"])
        # 盘中/当日未收盘：接口可能带回当日未完成 K 线，裁到最近已完成交易日，
        # 避免半成品 bar 被当成收盘价落盘（口径与 ETF 增量一致）。
        fresh = fresh[fresh["date"] <= pd.Timestamp(expected)].reset_index(drop=True)
        if fresh.empty:
            lagged.append(code)
            print(
                f"[bootstrap] {code} {name} 无 {expected} 及以前日线，保留旧尾日",
                flush=True,
            )
            continue
        if path.exists():
            cached = read_index_csv(path)
            merged = (
                pd.concat([cached, fresh], ignore_index=True)
                .sort_values("date")
                .drop_duplicates("date", keep="last")
                .reset_index(drop=True)
            )
            if (
                len(merged) == len(cached)
                and merged["date"].iat[-1] == cached["date"].iat[-1]
            ):
                time.sleep(0.2)
                continue
        else:
            merged = fresh.sort_values("date").reset_index(drop=True)
        if len(merged) < MIN_INDEX_ROWS:
            print(f"[bootstrap] {code} 仅 {len(merged)} 行，跳过写入", flush=True)
            continue
        save_csv(merged, path)
        changed.append(code)
        progress.update("indices", f"{code} 更新至 {merged['date'].iat[-1]:%Y-%m-%d}")
        time.sleep(0.2)
    if changed:
        _write_index_manifest()
    if lagged:
        progress.update(
            "indices",
            f"{len(lagged)} 个指数落后（补偿重试失败，保留旧尾日）：{'、'.join(lagged)}",
        )
    # 只有真覆盖到最近交易日才标记当日已完成；未覆盖（源未发布）留给下轮再试
    if "indices" not in data_gap()["stale"]:
        _index_attempt_day = today
    return changed


class Progress:
    """极简进度记录，供 API 展示"数据准备中"的当前阶段。"""

    def __init__(self) -> None:
        self.stage = "idle"
        self.detail = ""
        self.started_at: str | None = None

    def update(self, stage: str, detail: str = "") -> None:
        self.stage = stage
        self.detail = detail
        if self.started_at is None:
            self.started_at = pd.Timestamp.now().isoformat(timespec="seconds")
        print(f"[bootstrap] {stage} {detail}", flush=True)

    def as_dict(self) -> dict:
        return {
            "stage": self.stage,
            "detail": self.detail,
            "started_at": self.started_at,
        }


def _index_files() -> dict[str, Path]:
    # 数据就绪/落后监控走全集：基准沪深300 缺失或落后同样触发补拉（机构持仓/ETF 放量依赖）
    return {code: INDEX_RAW / f"{code}.csv" for code in ALL_FETCH_INDEXES}


def raw_ready() -> bool:
    """原始数据是否足以构建信号（指数齐全 + 板块清单存在）。"""
    files = _index_files()
    if not all(path.exists() for path in files.values()):
        return False
    for path in files.values():
        try:
            if len(pd.read_csv(path)) < MIN_INDEX_ROWS:
                return False
        except Exception:
            return False
    return THS_SECTOR_MANIFEST.exists()


def _write_index_manifest() -> None:
    rows = []
    # manifest 走全集：基准沪深300 的行数/尾日一并留痕，便于监控其新鲜度
    for code, name in ALL_FETCH_INDEXES.items():
        path = INDEX_RAW / f"{code}.csv"
        if not path.exists():
            continue
        frame = read_index_csv(path)
        rows.append(
            {
                "code": code,
                "name": name,
                "source": INDEX_SOURCE,
                "rows": len(frame),
                "start": frame["date"].iat[0].strftime("%Y-%m-%d"),
                "end": frame["date"].iat[-1].strftime("%Y-%m-%d"),
                "path": str(path.relative_to(ROOT)),
            }
        )
    INDEX_RAW.mkdir(parents=True, exist_ok=True)
    INDEX_MANIFEST.write_text(
        json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def ensure_raw_data(progress: Progress | None = None) -> bool:
    """缺失时全量拉取。返回是否真正执行了拉取。"""
    progress = progress or Progress()
    if raw_ready():
        return False

    progress.update("indices", "全量拉取指数日线")
    from fetch_market import fetch_indexes

    fetch_indexes()

    progress.update("sectors", "全量拉取同花顺行业指数日线")
    from fetch_market import fetch_sectors

    fetch_sectors()

    progress.update("ready", "原始数据就绪")
    return True


def _sector_universe_check(manifest: dict) -> dict:
    """采集前校验同花顺行业清单，并把接口侧差异写入留痕；校验失败直接向上抛。

    生产清单动态取自接口并固化在 manifest 的 `universe`；因此变化只可能是
    同花顺新增/下架/改名行业，需人工评审，绝不允许静默换一个板块继续算。
    """
    spot = sector_spot()
    _boards, snapshot = check_sector_universe(spot)
    previous = manifest.get("universe_snapshot") or {}
    if previous and any(previous.get(key) != value for key, value in snapshot.items()):
        changes = list(manifest.get("universe_changes") or [])
        changes.append(
            {"date": date.today().isoformat(), "from": previous, "to": snapshot}
        )
        manifest["universe_changes"] = changes[-20:]
    manifest["universe_snapshot"] = snapshot
    return manifest


def _frame_values_equal(left: pd.DataFrame, right: pd.DataFrame) -> bool:
    """逐值比对两份日线：日期按字符串、价格量额按 float（统一 6 位）比对。"""
    if left["date"].tolist() != right["date"].tolist():
        return False
    for column in SECTOR_COLUMNS:
        if column == "date":
            continue
        fresh = pd.to_numeric(left[column], errors="coerce").astype("float64").round(6)
        cached = (
            pd.to_numeric(right[column], errors="coerce").astype("float64").round(6)
        )
        if not fresh.equals(cached):
            return False
    return True


def update_sectors(progress: Progress | None = None) -> int:
    """增量合并同花顺行业指数日线；返回有变化的板块数量。

    先读本地尾日：已覆盖最近已完成交易日的板块不请求；确实需要请求时才校验动态清单。
    拉取终点由交易日历给出（15:00 分界），因此盘中不会把未完成 bar 当收盘数据。
    起点含尾日（见 `sector_request_start`）且写入前逐值比对，因此尾日那根 bar 会在
    下一轮被重取并在数值确实发生修正时被覆写，不会把收盘瞬间未定稿的量额定格。

    请求节奏控制：按 SECTOR_BATCH_SIZE 分批、批间 SECTOR_BATCH_PAUSE，
    单板块间隔 SECTOR_REQUEST_GAP；同花顺实测不限流，但统一限速器内仍保留
    `ths` 通道的冷却治理，途中再触发限流则立即中止本轮（已落盘的板块保留，
    manifest 不写半截状态）。
    """
    progress = progress or Progress()
    if not THS_SECTOR_MANIFEST.exists():
        return 0

    manifest = json.loads(THS_SECTOR_MANIFEST.read_text(encoding="utf-8"))
    expected, _basis = last_completed_trading_day()
    pending = []
    skipped = 0
    for item in manifest["boards"]:
        path = THS_SECTOR_RAW / f"{item['code']}.csv"
        tail = _tail_date(path, 0) if path.exists() else None
        # 已覆盖最近交易日 → 跳过；落后超 60 个交易日 → 视为停更（下架行业不再发布），跳过
        if tail and (
            tail >= expected or lag_trading_days(tail, expected) > STALE_SECTOR_LAG_DAYS
        ):
            skipped += 1
            continue
        pending.append((item, path, tail))
    if not pending:
        if skipped:
            progress.update("sectors", f"板块已覆盖 {expected}，跳过 {skipped} 个")
        return 0

    try:
        manifest = _sector_universe_check(manifest)
    except EmRateLimitedError:
        # 冷却期满后的第一次请求即解封探测：仍限流则重新计时，本轮到此为止
        raise
    except Exception as exc:  # 口径异常不得继续采集，保留上一版产物
        raise RuntimeError(f"板块清单校验未通过，本轮跳过板块增量：{exc}") from exc

    changed = 0
    for batch_start in range(0, len(pending), SECTOR_BATCH_SIZE):
        if batch_start:
            progress.update(
                "sectors",
                f"已请求 {batch_start}/{len(pending)} 个板块，批间休息 {SECTOR_BATCH_PAUSE:.0f}s",
            )
            time.sleep(SECTOR_BATCH_PAUSE)
        for item, path, tail in pending[batch_start : batch_start + SECTOR_BATCH_SIZE]:
            code, name = item["code"], item["name"]
            try:
                # 同花顺接口按行业名称请求（非代码）；end_date 传最近已完成交易日
                fresh = fetch_sector_hist_ths(
                    name, sector_request_start(tail), expected.replace("-", "")
                )
            except EmRateLimitedError as exc:
                print(
                    f"[bootstrap] 板块限流，本轮在 {changed} 个板块更新后中止（冷却自动计时）：{exc}",
                    flush=True,
                )
                raise
            except Exception as exc:
                print(f"[bootstrap] 板块 {code} 拉取失败：{exc}", flush=True)
                continue
            if path.exists():
                cached = pd.read_csv(path, dtype={"date": str})
                merged = (
                    pd.concat([cached, fresh], ignore_index=True)
                    .sort_values("date")
                    .drop_duplicates("date", keep="last")
                    .reset_index(drop=True)
                )
                # 起点含尾日意味着每轮都会重取最后一根 bar，因此不能再用「行数与尾日未变」
                # 判定无变化：那会把未定稿的量额修正直接丢掉
                if len(merged) == len(cached) and _frame_values_equal(merged, cached):
                    time.sleep(SECTOR_REQUEST_GAP)
                    continue
            else:
                merged = fresh
            save_csv(merged, path)
            item["rows"] = len(merged)
            item["start"] = merged["date"].iat[0]
            item["end"] = merged["date"].iat[-1]
            item["insufficient_history"] = len(merged) < MIN_SECTOR_ROWS
            changed += 1
            if changed % 10 == 0:
                progress.update("sectors", f"已更新 {changed} 个板块")
            time.sleep(SECTOR_REQUEST_GAP)
    if skipped:
        progress.update("sectors", f"跳过已最新 {skipped} 个板块")
    THS_SECTOR_MANIFEST.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return changed


def update_institutions(
    progress: Progress | None = None, *, force: bool = False
) -> dict:
    """机构持仓增量更新：独立产物，失败只记录日志，不阻断指数与板块刷新。

    两段式：先只抓缓存缺的交易日（秒级），源尚未发布就如实返回 `pending_source`
    并在下一轮再试；真抓到新交易日才做整包重算（727 天约 4-6 分钟纯 CPU）。
    `force` 只跳过复用判决，不会重抓历史缓存。
    """
    progress = progress or Progress()
    try:
        from institution_positions import (  # noqa: PLC0415
            backfill_missing,
            build_payload,
            latest_cached_day,
            reusable_payload,
        )
        from io_utils import protected_write  # noqa: PLC0415

        expected, _basis = last_completed_trading_day()
        tail = latest_cached_day()
        # 复用前提：口径版本一致、缓存无新增日，且产物已覆盖最近已完成交易日
        cached = None if force else reusable_payload(expected)
        if cached is not None:
            progress.update(
                "institutions", f"机构持仓已覆盖 {cached['as_of']}，复用现有产物"
            )
            return {
                "status": "ok",
                "as_of": cached["as_of"],
                "missing": len(cached["quality"]["missing_dates"]),
                "reused": True,
            }

        # 缓存已覆盖最近已完成交易日时不必探源（省掉一次无意义请求）；否则只抓缺的
        # 那几天，抓不到就是源还没发布，如实返回 pending_source 供下一轮重试。
        covered = bool(tail and expected and tail >= expected)
        gained: list[str] = []
        if not covered:
            progress.update(
                "institutions", f"检查机构持仓：缓存到 {tail or '—'}，应为 {expected}"
            )
            gained = backfill_missing(expected)
            tail = latest_cached_day()
            if not gained:
                progress.update(
                    "institutions",
                    f"中金所 {expected} 持仓排名尚未发布（缓存仍到 {tail or '—'}），稍后重试",
                )
                return {
                    "status": "pending_source",
                    "as_of": tail,
                    "expected": expected,
                }

        progress.update(
            "institutions",
            "更新机构持仓"
            + (
                f"（新增 {len(gained)} 个交易日）"
                if gained
                else "（产物落后或口径版本变更，重算）"
            ),
        )
        payload = build_payload()
        protected_write("institution-positions.json", payload, compact_arrays=True)
        as_of = payload.get("as_of")
        if expected and (as_of or "") < expected:
            progress.update(
                "institutions", f"产物停在 {as_of}（基准日线未到 {expected}），稍后重试"
            )
            return {
                "status": "pending_benchmark",
                "as_of": as_of,
                "expected": expected,
                "missing": len(payload["quality"]["missing_dates"]),
            }
        return {
            "status": "ok",
            "as_of": as_of,
            "missing": len(payload["quality"]["missing_dates"]),
        }
    except Exception as exc:  # 机构数据缺失不应影响既有页面
        detail = f"{type(exc).__name__}: {exc}"
        print(f"机构持仓更新失败（已跳过）：{detail}")
        return {"status": "failed", "error": detail}


def update_display_snapshots(progress: Progress | None = None) -> dict:
    """盘后展示产物刷新：东财涨停池（个股弹窗数据）。

    只读展示层，不参与任何信号计算（AGENTS 第 1 条）；任一条失败只告警，
    不阻断指数/板块/机构/ETF 主线（与机构数据线同策略）。
    板块成分股快照（sector-stocks.json）的消费页面已于 2026-11-20 下线，
    不再随收盘链每日刷新；手动重建入口如需可单独执行 fetch_sector_stocks。
    """
    progress = progress or Progress()
    from io_utils import protected_write  # noqa: PLC0415

    results: dict[str, dict] = {}

    def refresh_one(name: str, module_name: str) -> None:
        try:
            module = __import__(module_name)
            payload = module.build_payload()
            protected_write(name, payload)
            results[module_name] = {"status": "ok", "as_of": payload["as_of"]}
            progress.update("display", f"{name} 已刷新（{payload['as_of']}）")
        except Exception as exc:  # 展示层失败只告警，不阻断收盘主链
            detail = f"{type(exc).__name__}: {exc}"
            print(f"[bootstrap] {name} 刷新失败（已跳过）：{detail}", flush=True)
            results[module_name] = {"status": "failed", "error": detail}

    refresh_one("limit-cycle.json", "limit_cycle")
    return results


def update_lhb_traders(progress: Progress | None = None) -> dict:
    """龙虎榜知名游资日更（只读展示层，不参与任何信号计算）。

    供「重建信号数据.bat」手动重建入口调用：从本地最新日期补到今天并重算
    lhb-traders.json，让点一个 bat 就能补齐全部展示数据。
    与服务端 lhb_daily 定时任务是同一入口、互不冲突；失败只告警，
    不阻断指数/板块/机构/ETF 主线。
    """
    progress = progress or Progress()
    try:
        from lhb_traders import run_daily_update  # noqa: PLC0415

        result = run_daily_update()
    except Exception as exc:  # noqa: BLE001  # 展示层失败不得阻断主链
        detail = f"{type(exc).__name__}: {exc}"
        print(f"[bootstrap] 龙虎榜游资更新失败（已跳过）：{detail}", flush=True)
        return {"status": "failed", "error": detail}
    if result.get("status") == "ok":
        progress.update("lhb", f"龙虎榜游资更新至 {result['last']}")
    elif result.get("error"):
        print(f"[bootstrap] 龙虎榜游资更新告警：{result['error']}", flush=True)
    return result


def refresh_daily(progress: Progress | None = None) -> dict:
    """收盘后刷新：先补原始日线，再由调用方重建 JSON。

    各数据线彼此解耦：板块（同花顺行业指数）失败只影响自身，ETF 失败只告警，
    均不中断其余线。ETF 也在 refreshed 中返回，供调度层判断是否需要
    重建 etf-volume-events.json（D4：ETF 数据线参与自动重建）。
    宽基 ETF 申购净流入是只读展示层，跟随同一条链刷新但不参与任何信号计算。
    收盘链每日一次顺带刷新两块侧展示产物（板块成分股 / 东财涨停池），
    失败只告警不阻塞主链。
    """
    progress = progress or Progress()
    ensure_raw_data(progress)
    indices = update_indices(progress)
    sectors = 0
    try:
        sectors = update_sectors(progress)
    except Exception as exc:  # 板块线失败不拖累机构数据线（二者数据源无关）
        print(f"[bootstrap] 板块增量失败（不影响指数与机构数据线）：{exc}", flush=True)
    institutions = update_institutions(progress)
    etf = update_etf(progress)
    share_flow = update_etf_share_flow(progress)
    broad_inflow = update_broad_inflow_6y(progress)
    display = update_display_snapshots(progress)
    progress.update("ready", f"指数 {len(indices)} 个、板块 {sectors} 个有更新")
    return {
        "indices": indices,
        "sectors": sectors,
        "institutions": institutions,
        "etf": etf,
        "etf_share_flow": share_flow,
        "etf_broad_inflow_6y": broad_inflow,
        "display": display,
    }


# ---------- 数据新鲜度判定（只影响调度，不参与任何信号计算） ----------


def _tail_date(path: Path, column: int) -> str | None:
    """廉价读文件尾部的日期：只取最后一行，完整文件按日期升序落盘。"""
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(handle.tell() - 256, 0))
            chunk = handle.read().decode("utf-8", "ignore")
    except OSError:
        return None
    lines = [line for line in chunk.splitlines() if line.strip()]
    if len(lines) < 2:  # 只剩被截断的半行时放弃，宁可判为未知触发刷新
        return None
    fields = lines[-1].split(",")
    if len(fields) <= column:
        return None
    value = fields[column].strip()[:10]
    if len(value) == 10 and value[4] == "-" and value[7] == "-":
        return value
    return None


def _etf_ready_date() -> str | None:
    """6 只 ETF 尾日的最小齐备日：与 build_etf_volume_events 的 as_of 口径一致。

    任一 CSV 缺失时返回 None（该 ETF 线未初始化，由补齐逻辑处理，不阻塞其余线）。
    """
    tails = []
    for item in ETF_UNIVERSE:
        tail = _tail_date(ETF_DAILY_RAW / f"{item['code']}.csv", 0)
        if tail is None:
            return None
        tails.append(tail)
    return min(tails) if tails else None


def _etf_share_flow_date() -> str | None:
    """宽基 ETF 净流入产物的 as_of；产物缺失或损坏返回 None 触发补齐。"""
    if not ETF_SHARE_FLOW_OUTPUT.exists():
        return None
    try:
        payload = json.loads(ETF_SHARE_FLOW_OUTPUT.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    value = payload.get("as_of")
    return str(value) if value else None


def _broad_inflow_6y_date() -> str | None:
    """6 年版宽基净流入产物的 as_of；产物缺失或损坏返回 None 触发补齐。"""
    if not BROAD_INFLOW_6Y_OUTPUT.exists():
        return None
    try:
        payload = json.loads(BROAD_INFLOW_6Y_OUTPUT.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    value = payload.get("as_of")
    return str(value) if value else None


def latest_local_dates() -> dict[str, str | None]:
    """各数据线本地最后日期：指数取最小（信号 3 指数 + 基准沪深300 全集口径；
    index-signals 的 as_of 仍只按信号 3 指数计算，不受基准影响）、板块取最大、
    ETF 取 6 只尾日的最小齐备日（与 etf-volume-events 口径一致）、
    净流入取展示产物的 as_of。"""
    index_ends = [_tail_date(path, 0) for path in _index_files().values()]
    sector_ends = [_tail_date(path, 0) for path in sorted(THS_SECTOR_RAW.glob("*.csv"))]
    cffex = sorted(CFFEX_RAW.glob("*.csv"))
    return {
        "indices": min(index_ends) if index_ends and all(index_ends) else None,
        "sectors": max(sector_ends) if sector_ends else None,
        "institutions": cffex[-1].stem if cffex else None,
        "etf": _etf_ready_date(),
        "etf_share_flow": _etf_share_flow_date(),
        "etf_broad_inflow_6y": _broad_inflow_6y_date(),
    }


def data_gap(now: datetime | None = None) -> dict:
    """本地数据与最近已完成交易日的差距；`lag` 为 None 表示本地无该数据线。"""
    expected, basis = last_completed_trading_day(now)
    local = latest_local_dates()
    lag = {
        key: (lag_trading_days(value, expected) if value else None)
        for key, value in local.items()
    }
    return {
        "expected": expected,
        "basis": basis,
        "local": local,
        "lag": lag,
        "stale": sorted(
            key for key, value in lag.items() if value is None or value > 0
        ),
    }


def _load_state() -> dict:
    if not REFRESH_STATE.exists():
        return {}
    try:
        payload = json.loads(REFRESH_STATE.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return payload if isinstance(payload, dict) else {}


def _save_state(state: dict) -> None:
    REFRESH_STATE.parent.mkdir(parents=True, exist_ok=True)
    REFRESH_STATE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _record_attempt(state: dict, day: str, key: str) -> None:
    """记录当日尝试次数（仅供日志）：只清除当日以外的记录。"""
    for other in [item for item in state if item != day]:
        state.pop(other)
    day_state = state.setdefault(day, {})
    tries = day_state.setdefault("tries", {})
    tries[key] = int(tries.get(key, 0)) + 1


def _mark_done(state: dict, day: str, key: str, expected: str) -> None:
    """记下“该类已补到 expected”；expected 变化（如跨过 15:00）时标记自动失效。"""
    day_state = state.setdefault(day, {})
    day_state.setdefault("done", {})[key] = expected


def _done_marks(state: dict, day: str) -> dict[str, str]:
    return state.get(day, {}).get("done", {}) or {}


def _attempt_count(state: dict, day: str, key: str) -> int:
    return int((state.get(day, {}).get("tries", {}) or {}).get(key, 0))


def update_etf(progress: Progress | None = None) -> dict:
    """ETF 日线增量补齐：独立数据线，失败只告警，且不参与新鲜度判定。

    首次全量由 `fetch_etf.fetch_etf_daily()` 显式执行；这里只做增量，
    未初始化时 fetch_etf 会直接返回，不会在启动阶段触发 6 只历史全量抓取。
    """
    progress = progress or Progress()
    try:
        from fetch_etf import update_etf_daily  # noqa: PLC0415

        result = update_etf_daily()
    except Exception as exc:  # ETF 失败不得阻断指数/板块/机构刷新
        detail = f"{type(exc).__name__}: {exc}"
        print(f"[bootstrap] ETF 日线更新失败（已跳过）：{detail}", flush=True)
        return {"status": "failed", "error": detail}
    if result.get("updated"):
        progress.update("etf", f"ETF {len(result['updated'])} 只有更新")
    return result


def update_etf_share_flow(progress: Progress | None = None) -> dict:
    """宽基 ETF 申购净流入增量刷新（只读展示层，不参与任何信号计算）。

    刷新入口只读已固化宽基池，不重建 universe；沪深份额未齐备时不推进 as_of，
    避免把份额缺口写成假的 0 净流入。失败只告警，不阻断其余数据线。
    """
    progress = progress or Progress()
    try:
        from fetch_etf_share_flow import update_share_flow  # noqa: PLC0415

        result = update_share_flow()
    except Exception as exc:  # noqa: BLE001  # 展示层失败不得阻断主链
        detail = f"{type(exc).__name__}: {exc}"
        print(f"[bootstrap] ETF 净流入更新失败（已跳过）：{detail}", flush=True)
        return {"status": "failed", "error": detail}
    if result.get("status") == "updated":
        progress.update("etf_share_flow", f"净流入更新至 {result['as_of']}")
    elif result.get("error"):
        print(f"[bootstrap] ETF 净流入更新告警：{result['error']}", flush=True)
    return result


def update_broad_inflow_6y(progress: Progress | None = None) -> dict:
    """宽基 ETF 申购净流入·近 6 年（逐日动态池）增量刷新（只读展示层）。

    与 `update_etf_share_flow` 相互独立：独立产物、独立缓存、独立失败边界。
    未建库时返回 uninitialized，不触发全量抓取；失败只告警，不阻断其余数据线。
    """
    progress = progress or Progress()
    try:
        from fetch_broad_inflow_6y import update_broad_inflow_6y as refresh  # noqa: PLC0415

        result = refresh()
    except Exception as exc:  # noqa: BLE001  # 展示层失败不得阻断主链
        detail = f"{type(exc).__name__}: {exc}"
        print(f"[bootstrap] 6 年宽基净流入更新失败（已跳过）：{detail}", flush=True)
        return {"status": "failed", "error": detail}
    if result.get("status") == "updated":
        progress.update("etf_broad_inflow_6y", f"6 年净流入更新至 {result['as_of']}")
    elif result.get("error"):
        print(f"[bootstrap] 6 年宽基净流入更新告警：{result['error']}", flush=True)
    return result


def ensure_fresh_data(
    progress: Progress | None = None,
    *,
    force: bool = False,
    lines: tuple[str, ...] | None = None,
) -> dict:
    """判定数据是否覆盖最近已完成交易日，落后就当场增量刷新。

    `lines` 限定参与判定的数据线（默认全部）。启动链只补页面消费的三条线，
    板块日线由后台补齐：90 个行业换源全量拉取要 10-30 分钟，不能拖住首屏。
    失败不计入当日次数：只要还没补到，下次调用（下次启动/下一轮调度）仍会再试。
    """
    result = _ensure_fresh_data_core(progress, force=force, lines=lines)
    if lines is not None and "etf" not in lines:
        return result
    etf = update_etf(progress)
    # 只在 ETF 真有更新/失败时并入，未初始化或全量跳过时不污染既有返回值
    if etf.get("updated") or etf.get("failed") or etf.get("status") == "failed":
        result.setdefault("refreshed", {})["etf"] = etf
    return result


def _ensure_fresh_data_core(
    progress: Progress | None = None,
    *,
    force: bool = False,
    lines: tuple[str, ...] | None = None,
) -> dict:
    """启动时判断数据是否覆盖最近已完成交易日，落后就当场增量刷新。

    失败不计入当日次数：只要还没补到，下次调用（下次启动）仍会再试。
    """
    progress = progress or Progress()
    refresh_calendar()
    if ensure_raw_data(progress):  # 首次全量拉取刚完成，不再重复判定
        return {"bootstrap": True, "gap": data_gap(), "refreshed": {}}
    gap = data_gap()
    stale = [key for key in gap["stale"] if lines is None or key in lines]
    if not stale:
        progress.update("ready", f"数据已覆盖最近交易日 {gap['expected']}")
        return {"bootstrap": False, "gap": gap, "refreshed": {}}

    day = datetime.now(CN).strftime("%Y-%m-%d")
    state = _load_state()
    done = _done_marks(state, day)
    targets = [key for key in stale if force or done.get(key) != gap["expected"]]
    if not targets:
        detail = "、".join(f"{key} 已补到 {gap['expected']}" for key in stale)
        progress.update("ready", f"{detail}，本地数据与源发布进度一致（{day}）")
        return {
            "bootstrap": False,
            "gap": gap,
            "refreshed": {},
            "skipped": stale,
        }

    detail = "、".join(
        f"{key}（本地 {gap['local'][key]}，应为 {gap['expected']}）" for key in targets
    )
    tries = "、".join(
        f"{key} 第 {_attempt_count(state, day, key) + 1} 次" for key in targets
    )
    progress.update("refresh", f"增量补齐：{detail}（{tries}）")
    refreshed: dict[str, object] = {}
    if "indices" in targets:
        refreshed["indices"] = update_indices(progress, force=force)
        _record_attempt(state, day, "indices")
    if "sectors" in targets:
        try:
            refreshed["sectors"] = update_sectors(progress)
        except Exception as exc:  # 板块线失败不拖累机构数据线，失败也计入当日尝试
            refreshed["sectors"] = 0
            print(
                f"[bootstrap] sectors 增量失败（不影响其余数据线）：{exc}", flush=True
            )
        _record_attempt(state, day, "sectors")
    if "institutions" in targets:
        refreshed["institutions"] = update_institutions(progress, force=force)
        _record_attempt(state, day, "institutions")
    if "etf" in targets:
        refreshed["etf"] = update_etf(progress)
        _record_attempt(state, day, "etf")
    if "etf_share_flow" in targets:
        refreshed["etf_share_flow"] = update_etf_share_flow(progress)
        _record_attempt(state, day, "etf_share_flow")
    if "etf_broad_inflow_6y" in targets:
        refreshed["etf_broad_inflow_6y"] = update_broad_inflow_6y(progress)
        _record_attempt(state, day, "etf_broad_inflow_6y")

    after = data_gap()
    still = [key for key in stale if key in after["stale"]]
    if not still:
        for key in targets:
            _mark_done(state, day, key, gap["expected"])
    _save_state({day: state.get(day, {})})
    for key in targets:
        if after["lag"].get(key):
            print(
                f"[freshness] {key} 刷新后仍停在 {after['local'][key]}"
                f"（应为 {after['expected']}，源尚未发布或拉取失败，下次启动会再试）",
                flush=True,
            )
    return {"bootstrap": False, "gap": gap, "refreshed": refreshed, "after": after}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--check",
        action="store_true",
        help="只做新鲜度判定：数据已覆盖最近交易日则不拉取",
    )
    parser.add_argument(
        "--force", action="store_true", help="忽略“当日已补齐”标记，再拉一次"
    )
    args = parser.parse_args()
    if args.check:
        print(
            json.dumps(
                ensure_fresh_data(force=args.force), ensure_ascii=False, default=str
            )
        )
    else:
        print(json.dumps(refresh_daily(), ensure_ascii=False, default=str))

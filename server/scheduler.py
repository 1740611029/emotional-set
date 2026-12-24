"""调度：启动/盘中/收盘都检查数据缺口并补齐，龙虎榜游资日更。

2026-11-20：指数总览/板块趋势页下线，盘中实时快照任务移除。
2026-11-24：启动即补齐（不再等 17:00）；盘中不再跳过调度；收盘任务按实际缺口判完成。
2026-11-24：宽基 ETF 申购净流入纳入四条数据线，与其他页面同机制刷新（只读展示层）。
2026-12-03：index-signals.json / sector-trends.json 顶底信号产物停止生成；
              snapshot.py 不再强依赖它们，缺失时降级为不含信号数据的空快照。
2026-12-18：新增 yeren_sim 服务端定时任务（盘中每 2 分钟执行一轮野人模拟盘买卖检查）；
             此前买卖由浏览器页面定时器触发，关掉网页即停止，改为服务进程常驻执行。
"""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import datetime, timedelta
from functools import partial

from . import paths  # noqa: F401  # 配置 sys.path
from .realtime import CN
from .snapshot import (
    PayloadStore,
    SnapshotStore,
    build_close_snapshot,
)

DEFAULT_INTERVAL = 30
# 调度版本：随调度逻辑/时刻口径变更而升版，供多机经 /api/health 比对是否同步
# sched-v4.0：2026-11-20 移除盘中快照/晚间补齐任务与快照接口，收盘任务不再重算信号产物
# sched-v4.1：2026-11-20 收盘任务补回指数日线增量与 ETF 放量事件重建（机构页/ETF 页依赖）
# sched-v5.0：2026-11-24 启动即补齐落后数据；盘中不再跳过调度；收盘任务按实际缺口判完成
# sched-v5.1：2026-11-24 宽基 ETF 申购净流入纳入与其他页面一致的数据线刷新（只读展示层）
# sched-v5.2：2026-11-27 启动补齐移出 startup（后台执行），服务立刻监听端口；
#             机构持仓无新增交易日时复用现有产物，不再每次重算 6 年窗口
# sched-v5.3：2026-12-02 新增【妖股】前100热度榜独立日更（17:15首试、18:15兜底），
#             使用独立锁，不参与既有收盘主链，不影响顶部/底部信号产物
# sched-v5.4：2026-12-03 移除【妖股】页及其独立日更任务（妖股产物与前端入口一并下线）
# sched-v5.5：2026-12-03 index-signals / sector-trends 顶底信号产物停止生成；
#              调度器不再检查它们的 mtime，snapshot 降级为空结构
# sched-v6.0：2026-12-18 新增 yeren_sim 盘中每 2 分钟模拟盘买卖检查（服务端常驻，不依赖网页打开）
SCHEDULER_VERSION = "sched-v6.0"
# 野人模拟盘买卖检查间隔（分钟）：盘中每轮只检查是否触发规则，不一定成交
YEREN_INTERVAL_MINUTES = 2
# 收盘重算时刻声明：指数/ETF 源为新浪（全量 1 请求，定稿较早）。
# 17:00 首试；未真的覆盖到最近已完成交易日（源未发布）不算完成，
# 按 CLOSE_RETRY_MINUTES 间隔持续重试，直到补齐或进入下一个交易日。
# 校准口径见 data/research/source-eval/source-migration-20261114.md。
CLOSE_HOUR_MINUTE = (
    17 * 60
)  # 收盘重算首试：17:00（板块/指数 15:30 后陆续定稿，避开收盘高峰）
MAX_CLOSE_ATTEMPTS = 3  # 保留供 health 观测/兼容，不再作为停止条件
CLOSE_RETRY_MINUTES = 10
# 数据缺口检查节流：盘中与盘后一致，落后时每 N 分钟重试一次，已覆盖时零请求
FRESH_CHECK_MINUTES = 10
# 页面消费的数据线：启动与盘中补齐跑这几条，单线失败不影响其余线
# etf_share_flow 为宽基 ETF 申购净流入（只读展示层），与 etf（6 只成交额日线）并列独立
# sectors（同花顺行业指数）2026-12-03 起彻底下线：无消费方、无产物、无后台补齐线程
CORE_LINES = ("indices", "institutions", "etf", "etf_share_flow", "etf_broad_inflow_6y")
# 龙虎榜知名游资日更时刻：东财龙虎榜约 17:00-19:00 逐步发布，20:00 首试、22:00 兜底补试
LHB_SLOTS = (("20:00", 20 * 60), ("22:00", 22 * 60))
# 可由页面单独启停的服务端调度分支；网页侧轮询开关由前端自行管理，不在此登记。
# 2026-11-20：指数总览/板块趋势页下线后，live_quote（盘中快照）与 evening_backfill
# （板块日线补齐→信号）已无消费页面，连同快照接口一并移除；仅保留收盘数据刷新与龙虎榜日更。
SERVER_TASKS = ("close_rebuild", "lhb_daily", "yeren_sim")


def _limiter_snapshot() -> dict:
    """统一限速器冷却快照：冷却中的发行方、剩余秒数与被跳过的数据线。"""
    try:
        from rate_limiter import LIMITER  # noqa: PLC0415  # pipeline 平级导入

        return LIMITER.snapshot()
    except Exception:
        return {}


class MarketScheduler:
    def __init__(self, store: SnapshotStore, interval: int = DEFAULT_INTERVAL) -> None:
        self.store = store
        self.interval = max(5, int(interval))
        self.payloads = PayloadStore()
        self.progress = _Progress()
        self._lock = asyncio.Lock()
        # 原始日线增量刷新单飞：启动补齐与收盘刷新共用，避免并发写同一批文件
        self._refresh_lock = asyncio.Lock()
        # 启动/盘中缺口检查节流：避免每 30 秒 tick 都打源站请求
        self._fresh_checked_at: datetime | None = None
        self._close_date: str | None = None
        self._close_day: str | None = None
        self._close_version: tuple[float, float, float] | None = None
        self._close_attempts = 0
        self._close_retry_at: datetime | None = None
        # 龙虎榜知名游资日更状态（展示层数据，失败不影响信号链路）
        self._lhb_day: str | None = None
        self._lhb_done_slots: set[str] = set()
        # 野人模拟盘：盘中每 YEREN_INTERVAL_MINUTES 分钟检查一轮；与页面是否打开无关
        self._yeren_last_at: datetime | None = None
        self._yeren_runs = 0
        self._task: asyncio.Task | None = None
        # 启动补齐在后台线程跑：服务先监听端口，补齐完成后失效缓存让页面换新数据
        self._bootstrap_task: asyncio.Task | None = None
        self._bootstrapping = False
        # 定时任务开关只在进程内生效：重启服务一律恢复全开，避免"忘了开过"导致数据长期不更新
        self.task_enabled = {name: True for name in SERVER_TASKS}
        self.last_error: str | None = None

    # ---------- 生命周期 ----------

    async def start(self) -> None:
        # 2026-11-27：启动不再阻塞在补齐上。
        # 旧实现把 ensure_fresh_data 直接放在 startup 里同步跑；源尚未定稿（盘后当天
        # 数据未发布）时机构持仓要把 6 年窗口（727 个交易日）重算一遍，其余四条线
        # 也在反复重试，十几分钟都走不完，uvicorn 迟迟不监听端口，start.py 等 60 秒
        # 后放弃打开浏览器，用户看到的就是“启动不起来”。
        # 现在服务立刻监听、页面先用上一版产物出图，补齐转后台，完成后再失效缓存。
        self._bootstrap_task = asyncio.create_task(
            self._bootstrap_async(), name="startup-bootstrap"
        )
        self._task = asyncio.create_task(self._loop(), name="market-refresh")

    async def _bootstrap_async(self) -> None:
        """后台补齐：bootstrapping 标记挡住 tick 并发补齐，避免同一批文件被两处写。"""
        self._bootstrapping = True
        try:
            await asyncio.to_thread(self._bootstrap)
        except Exception as exc:  # noqa: BLE001  # 后台补齐失败只留痕，服务继续可用
            self.last_error = f"启动补齐任务失败：{type(exc).__name__}: {exc}"
            print(f"[scheduler] {self.last_error}", flush=True)
        finally:
            self._bootstrapping = False

    async def stop(self) -> None:
        for task in (self._task, self._bootstrap_task):
            if task is None:
                continue
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._task = None
        self._bootstrap_task = None

    def _bootstrap(self) -> None:
        """启动即判定并补齐：每次启动都检查缺口，落后就补，不再等 17:00。

        2026-11-27：本方法由 start() 放到后台任务里跑，不再阻塞 startup——
        页面先用上一版产物出图，补齐完成后失效缓存换新数据。
        板块日线无页面消费且全量补齐要 10-30 分钟，仍交给独立后台线程。
        任一步失败都不阻断启动，用现有数据照常出图，失败原因留痕到 /api/health。
        """
        from bootstrap import data_gap, ensure_fresh_data  # noqa: PLC0415

        try:
            result = ensure_fresh_data(self.progress, lines=CORE_LINES)
            if result.get("refreshed"):
                self.payloads.invalidate()
        except Exception as exc:  # 启动补齐失败要可观测，不吞异常
            self.last_error = f"启动补齐失败：{type(exc).__name__}: {exc}"
            print(f"[scheduler] {self.last_error}", flush=True)
        self._fresh_checked_at = datetime.now(CN)
        try:
            self._rebuild_close()
        except Exception as exc:
            self.last_error = f"首屏数据构建失败：{type(exc).__name__}: {exc}"
            print(f"[scheduler] {self.last_error}", flush=True)

    def _backfill_sectors(self) -> None:
        """板块日线后台补齐——2026-12-03 起彻底移除（无消费方、无产物）。

        函数保留空壳以便历史测试脚本 import 不崩；不再有任何生产代码调用。
        """
        return

    # ---------- 收盘数据 ----------

    def _rebuild_etf_volume_events(self) -> None:
        """重建 ETF 放量事件产物（ETF 放量页 L3 标记的数据源，纯展示层）。

        依赖刚由 update_etf / update_indices 刷新的 ETF 日线与沪深300，
        失败（如个别 CSV 缺失）向上抛出，由调用方告警，不静默吞掉。
        """
        from build_dashboard import build_etf_volume_events  # noqa: PLC0415
        from io_utils import protected_write  # noqa: PLC0415

        protected_write(
            "etf-volume-events.json",
            build_etf_volume_events(),
            compact_arrays=True,
        )

    def _rebuild_close(self, *, stale: bool = False, reason: str | None = None) -> None:
        """收盘态快照：2026-12-03 起不含 index-signals / sector-trends 数据。

        但 payloads.invalidate() 仍需调用——ETF 放量事件、机构持仓等落盘文件变更
        后要让 PayloadStore 失效缓存，否则 health 里还是旧版本。
        """
        self.store.set(
            build_close_snapshot(
                stale=stale,
                stale_since=None
                if not stale
                else datetime.now(CN).isoformat(timespec="seconds"),
                stale_reason=reason,
                etf_volume_events=self.payloads.etf_volume_events(paths.ETF_VOLUME_EVENTS),
            )
        )

    # ---------- 定时任务开关 ----------

    def task_states(self) -> dict:
        """返回各调度分支的开关快照；调用方拿到的是副本，改它不影响调度器。"""
        return dict(self.task_enabled)

    def set_task_enabled(self, task: str, enabled: bool) -> dict:
        """启停单个分支或全部（task="all"）。只改开关，不触碰任何信号计算与已落盘数据。

        未知任务名抛 ValueError，由 HTTP 层转成 400，避免静默接受拼写错误。
        """
        if task != "all" and task not in SERVER_TASKS:
            raise ValueError(f"未知定时任务：{task}")
        targets = SERVER_TASKS if task == "all" else (task,)
        for name in targets:
            self.task_enabled[name] = bool(enabled)
        return self.task_states()

    # ---------- 主循环 ----------

    async def _loop(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.last_error = f"刷新失败：{type(exc).__name__}: {exc}"
                print(f"[scheduler] {self.last_error}", flush=True)
            await asyncio.sleep(self.interval)

    async def tick(self) -> None:
        now = datetime.now(CN)
        # 2026-11-24：盘中不再跳过——每个节流窗口都检查缺口，落后就补。
        # 已覆盖最近交易日时 ensure_fresh_data 直接返回，不产生任何远端请求。
        await self._tick_fresh(now)
        await self._tick_close(now)
        if self.task_enabled["lhb_daily"]:
            await self._tick_lhb(now)
        if self.task_enabled["yeren_sim"]:
            await self._tick_yeren(now)

    async def _tick_fresh(self, now: datetime) -> None:
        """盘中与盘后一律检查数据缺口，落后就增量补齐。

        收盘任务 17:00 触发时，新浪指数日线/中金所持仓往往尚未定稿；旧实现把
        「没抛异常」当成「已补到」，当日不再重试，数据会长期停在上一个交易日。
        这里按实际缺口判定：源未发布就留到下一轮（每 FRESH_CHECK_MINUTES 一次），
        补齐后收盘快照与 ETF 放量事件同步重建。
        """
        if not self.task_enabled["close_rebuild"]:
            return
        if self._bootstrapping:
            # 启动补齐仍在后台线程跑，等它收尾再判缺口，避免两条链路同时补同一批文件
            return
        if (
            self._fresh_checked_at is not None
            and now - self._fresh_checked_at < timedelta(minutes=FRESH_CHECK_MINUTES)
        ):
            return
        self._fresh_checked_at = now

        from bootstrap import data_gap, ensure_fresh_data  # noqa: PLC0415

        try:
            gap = await asyncio.to_thread(data_gap)
        except Exception as exc:
            self.last_error = f"数据缺口判定失败：{type(exc).__name__}: {exc}"
            print(f"[scheduler] {self.last_error}", flush=True)
            return
        lagging = [key for key in gap["stale"] if key in CORE_LINES]
        if not lagging:
            return
        detail = "、".join(
            f"{key} 停在 {gap['local'].get(key) or '—'}" for key in lagging
        )
        print(
            f"[scheduler] 数据落后（应为 {gap['expected']}）：{detail}，开始增量补齐",
            flush=True,
        )
        async with self._refresh_lock:
            try:
                result = await asyncio.to_thread(
                    partial(ensure_fresh_data, self.progress, lines=CORE_LINES)
                )
            except Exception as exc:
                self.last_error = f"增量补齐失败：{type(exc).__name__}: {exc}"
                print(f"[scheduler] {self.last_error}", flush=True)
                return
        if not (result.get("refreshed") or {}):
            return
        self.payloads.invalidate()
        # ETF 放量事件是展示层产物，失败只告警，不阻断补齐主链
        try:
            await asyncio.to_thread(self._rebuild_etf_volume_events)
        except Exception as exc:
            self.last_error = f"ETF 放量事件重建失败：{type(exc).__name__}: {exc}"
            print(f"[scheduler] {self.last_error}", flush=True)
        self._rebuild_close()
        after = result.get("after") or {}
        still = [key for key in (after.get("stale") or []) if key in CORE_LINES]
        if still:
            print(
                f"[scheduler] 补齐后仍落后：{'、'.join(still)}（源尚未发布，下一轮再试）",
                flush=True,
            )

    async def _tick_close(self, now: datetime) -> None:
        async with self._lock:
            # 只用 ETF 放量事件的 mtime 判是否需要重建快照；
            # index-signals / sector-trends 已于 2026-12-03 停止生成，不再检查
            etf_mtime = self.payloads.version(paths.ETF_VOLUME_EVENTS)
            if self.store.mode != "close" or etf_mtime != self._close_version:
                self._rebuild_close()
                self._close_version = etf_mtime

        # 开关只停 17:00 的日线重算/增量刷新；上面的快照重建是展示层同步，必须保留
        if not self.task_enabled["close_rebuild"]:
            return

        minutes = now.hour * 60 + now.minute
        today = now.strftime("%Y-%m-%d")
        if self._close_day != today:
            # 新交易日重新给足尝试次数，否则长期运行的服务超过 3 次后永不自动刷新
            self._close_day = today
            self._close_attempts = 0
            self._close_retry_at = None
        if minutes < CLOSE_HOUR_MINUTE or self._close_date == today:
            return
        # 周末不会有新的收盘数据，避免无谓的全量拉取
        if now.weekday() >= 5:
            return
        # 失败或源未发布都按间隔重试，直到真的覆盖最近交易日：
        # 不再用"当日尝试次数"兜底——17:00 一次假成功比多几次请求更糟。
        if self._close_retry_at is not None and now < self._close_retry_at:
            return

        # 2026-11-20：指数总览/板块趋势页下线，指数/板块信号产物
        # （index-signals / sector-trends）不再自动重算。
        # 收盘任务刷新仍在服役页面所需的数据：指数日线（机构页基准沪深300 与
        # ETF 页上证指数对照线依赖，单只失败自带补偿重试且不影响其余指数）、
        # 机构持仓、ETF 日线、宽基 ETF 申购净流入（只读展示层）、ETF 放量事件
        # （L3 标记）、连板/涨停池展示产物。
        # 信号产物如需重建，仍可用「更新数据.bat / pipeline 手动脚本」显式触发。
        from bootstrap import (
            data_gap,
            ensure_raw_data,
            update_display_snapshots,
            update_broad_inflow_6y,
            update_etf,
            update_etf_share_flow,
            update_institutions,
            update_indices,
        )  # noqa: PLC0415

        async with self._refresh_lock:
            self._close_attempts += 1
            try:
                await asyncio.to_thread(ensure_raw_data, self.progress)
                await asyncio.to_thread(update_indices, self.progress)
                await asyncio.to_thread(update_institutions, self.progress)
                await asyncio.to_thread(update_etf, self.progress)
                await asyncio.to_thread(update_etf_share_flow, self.progress)
                await asyncio.to_thread(update_broad_inflow_6y, self.progress)
                await asyncio.to_thread(update_display_snapshots, self.progress)
                self.payloads.invalidate()
            except Exception as exc:
                self._close_retry_at = now + timedelta(minutes=CLOSE_RETRY_MINUTES)
                self.last_error = f"收盘数据刷新失败：{type(exc).__name__}: {exc}"
                print(f"[scheduler] {self.last_error}", flush=True)
                return
            # 完成判定只认「真的覆盖到最近已完成交易日」：源未发布不算完成，
            # 否则 17:00 一次假成功就会让当天不再重试（2026-11-23 停更的根因）。
            try:
                gap = await asyncio.to_thread(data_gap)
            except Exception as exc:
                gap = {}
                print(
                    f"[scheduler] 收盘完成判定失败：{type(exc).__name__}: {exc}",
                    flush=True,
                )
            still = [key for key in (gap.get("stale") or []) if key != "sectors"]
            if still:
                self._close_retry_at = now + timedelta(minutes=CLOSE_RETRY_MINUTES)
                self.last_error = (
                    f"收盘数据未覆盖 {gap.get('expected')}：{'、'.join(still)} 仍落后"
                )
                print(f"[scheduler] {self.last_error}", flush=True)
                return
            self.last_error = None
            self._close_date = today
            # ETF 放量事件是展示层产物：失败只告警，不阻断收盘主链（次日收盘自动再试）
            try:
                await asyncio.to_thread(self._rebuild_etf_volume_events)
            except Exception as exc:
                self.last_error = f"ETF 放量事件重建失败：{type(exc).__name__}: {exc}"
                print(f"[scheduler] {self.last_error}", flush=True)

    async def _tick_lhb(self, now: datetime) -> None:
        """龙虎榜知名游资日更：只影响 lhb-traders.json 展示产物，失败不影响信号链路。

        每个时刻每日只试一次；20:00 首试，当日数据未发布则 22:00 兜底再试。
        """
        today = now.strftime("%Y-%m-%d")
        if self._lhb_day != today:
            self._lhb_day = today
            self._lhb_done_slots = set()
        minutes = now.hour * 60 + now.minute
        due = [slot for slot, at in LHB_SLOTS if minutes >= at]
        if not due:
            return
        slot = due[-1]
        if slot in self._lhb_done_slots:
            return
        self._lhb_done_slots.add(slot)
        if now.weekday() >= 5:
            return
        from lhb_traders import run_daily_update  # noqa: PLC0415  # pipeline 平级导入

        print(f"[scheduler] 龙虎榜游资日更 {slot} 开始", flush=True)
        try:
            result = await asyncio.to_thread(run_daily_update)
            print(f"[scheduler] 龙虎榜游资日更 {slot} 完成：{result}", flush=True)
        except Exception as exc:  # noqa: BLE001  # 展示层数据，失败留到下一时刻或下次启动
            self.last_error = f"龙虎榜游资日更失败：{type(exc).__name__}: {exc}"
            print(f"[scheduler] {self.last_error}", flush=True)

    async def _tick_yeren(self, now: datetime) -> None:
        """野人模拟盘盘中每 2 分钟检查一轮买卖规则（服务端常驻，不依赖网页打开）。

        每轮 = 抓热榜/股池/日K → 按野人买点筛候选 → 检查持仓卖点与空仓买点；
        只是"检查"，是否成交由规则命中、退潮开关、现金与 T+1 底仓共同决定，多数轮次无成交。
        build_payload(refresh=True) 内部已用 trading_session() 二次把关：
        非交易时段（含午休/盘后/节假日）只返回只读快照，不会下单，故这里也先用同一口径跳过，
        避免盘后每 2 分钟做无谓的重抓取。
        """
        from .realtime import trading_session  # noqa: PLC0415

        if not trading_session(now):
            return
        if (
            self._yeren_last_at is not None
            and now - self._yeren_last_at < timedelta(minutes=YEREN_INTERVAL_MINUTES)
        ):
            return
        self._yeren_last_at = now

        from .yeren_sim import build_payload  # noqa: PLC0415

        try:
            payload = await asyncio.to_thread(build_payload, refresh=True)
        except Exception as exc:  # noqa: BLE001  # 模拟盘独立，失败不影响其他数据链
            self.last_error = f"野人模拟盘检查失败：{type(exc).__name__}: {exc}"
            print(f"[scheduler] {self.last_error}", flush=True)
            return
        self._yeren_runs += 1
        if payload.get("data_state") == "error":
            self.last_error = f"野人模拟盘检查失败：{payload.get('error')}"
            print(f"[scheduler] {self.last_error}", flush=True)
            return
        actions = payload.get("actions") or []
        if actions:
            detail = "；".join(
                f"{a.get('side')} {a.get('name')} {a.get('qty')}股（{a.get('rule')}）" for a in actions
            )
            print(f"[scheduler] 野人模拟盘成交 {len(actions)} 笔：{detail}", flush=True)

    # ---------- 观测 ----------

    @staticmethod
    def _primary_source() -> dict:
        """在用主源标识：读各线 manifest 的 source 字段，缺失时按现值兜底声明。"""

        def manifest_source(name: str, fallback: str) -> str:
            try:
                payload = json.loads(
                    (paths.DATA / "raw" / name).read_text(encoding="utf-8")
                )
                return str(payload.get("source") or fallback)
            except Exception:
                return fallback

        return {
            "indices": manifest_source(
                "indices-ths-manifest.json", "新浪公开指数日线（不复权）"
            ),
            "sectors": manifest_source(
                "sectors-ths-industry-manifest.json", "同花顺行业指数（不复权）"
            ),
            "etf": manifest_source(
                "etf-daily-manifest.json", "东财 ETF 历史日线（不复权）"
            ),
            "etf_share_flow": manifest_source(
                "etf-share-flow/universe.json",
                "上交所/深交所 ETF 份额 + 同花顺单位净值",
            ),
        }

    def _freshness(self) -> dict:
        """各数据线新鲜度：as_of / 最近已完成交易日 / 落后交易日数，逐线给出。

        板块日线（sectors）2026-11-20 起无任何页面消费，不再纳入监控，
        以免 health 永远显示「落后」；其本地原始数据保留，仅供研究脚本使用。
        """
        from bootstrap import data_gap  # noqa: PLC0415

        gap = data_gap()
        lines = {}
        for key in (
            "indices",
            "institutions",
            "etf",
            "etf_share_flow",
            "etf_broad_inflow_6y",
        ):
            lag = gap["lag"].get(key)
            lines[key] = {
                "as_of": gap["local"].get(key),
                "expected": gap["expected"],
                "lag_days": lag,
                "covered": key not in gap["stale"],
            }
        return {
            "expected": gap["expected"],
            "basis": gap["basis"],
            "stale": [key for key in gap["stale"] if key != "sectors"],
            "lines": lines,
        }

    def status(self) -> dict:
        snapshot = self.store.get()
        # 2026-12-03：index-signals.json 已停止生成，index_tails / lagging_indexes
        # 从 snapshot（build_close_snapshot 里始终返回空 dict / 空 list）取。
        tails = snapshot.get("index_tails") if snapshot else {}
        as_of = snapshot.get("as_of") if snapshot else None
        freshness = self._freshness()
        return {
            "alive": True,
            "mode": snapshot.get("mode") if snapshot else None,
            "last_refresh_at": snapshot.get("generated_at") if snapshot else None,
            "data_state": snapshot.get("data_state") if snapshot else "preparing",
            "stale": snapshot.get("stale") if snapshot else True,
            "algorithm_version": snapshot.get("algorithm_version")
            if snapshot
            else None,
            "data_source": "盘后产物（新浪指数日线 / 东财机构持仓与 ETF 日线）",
            # 多机版本比对（D6）：调度版本与在用主源标识随 health 暴露
            "scheduler_version": SCHEDULER_VERSION,
            "primary_source": self._primary_source(),
            # 冷却状态可见：冷却中的发行方、剩余秒数与被跳过的数据线
            "rate_limiter": _limiter_snapshot(),
            # 各数据线新鲜度分别可见：不再用单一 stale 掩盖个别线落后
            "freshness": freshness,
            # 短板标的随日期一起返回（D5）：各指数尾日与落后标的代码
            "index_tails": tails,
            "lagging_indexes": [
                code for code, tail in tails.items() if as_of and tail > as_of
            ],
            # 「实时快照可用」与「日线已跟上」必须区分：仅有前者不代表数据新鲜
            "live_snapshot_available": snapshot is not None,
            "daily_up_to_date": not freshness["stale"],
            "progress": self.progress.as_dict(),
            # 缺口检查节流与覆盖范围：盘中也会检查，便于判断"没更新"是源未发布还是调度没跑
            "fresh_check": {
                "interval_minutes": FRESH_CHECK_MINUTES,
                "checked_at": self._fresh_checked_at.isoformat(timespec="seconds")
                if self._fresh_checked_at
                else None,
                "lines": list(CORE_LINES),
            },
            "backfill": {
                "close_attempts": self._close_attempts,
                "close_done_on": self._close_date,
                "close_time_declared": "17:00",
            },
            # 野人模拟盘：服务端定时检查的可观测状态
            "yeren_sim": {
                "interval_minutes": YEREN_INTERVAL_MINUTES,
                "last_run_at": self._yeren_last_at.isoformat(timespec="seconds")
                if self._yeren_last_at
                else None,
                "runs": self._yeren_runs,
            },
            "last_error": self.last_error,
            "interval_seconds": self.interval,
            "tasks": self.task_states(),
        }


class _Progress:
    def __init__(self) -> None:
        self.stage = "idle"
        self.detail = ""
        self.started_at: str | None = None

    def update(self, stage: str, detail: str = "") -> None:
        self.stage = stage
        self.detail = detail
        if self.started_at is None:
            self.started_at = datetime.now(CN).isoformat(timespec="seconds")
        print(f"[progress] {stage} {detail}", flush=True)

    def as_dict(self) -> dict:
        return {
            "stage": self.stage,
            "detail": self.detail,
            "started_at": self.started_at,
        }


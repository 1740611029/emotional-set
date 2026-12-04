"""先补原始日线，再重建前端 JSON；供「更新数据.bat」的补数据开关调用。

判定口径与服务启动时完全一致：只有本地日线落后于最近已完成交易日才做增量拉取。
没补到（源尚未发布或拉取失败）不会记为完成，下次运行还会再拉（`--force` 可强制）。

**2026-12-03 起**：build_dashboard.main() 只生成 etf-volume-events.json。
index-signals.json / sector-trends.json 已停止生成（对应页面已于 2026-11-20 下线），
如需手动生成信号产物（研究/回归用），可直接调 build_dashboard.build_indices()
或 build_dashboard.build_sectors() 后用 io_utils.protected_write 落盘。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

PIPELINE = Path(__file__).resolve().parent
if str(PIPELINE) not in sys.path:
    sys.path.insert(0, str(PIPELINE))

import build_dashboard  # noqa: E402
from bootstrap import (  # noqa: E402
    Progress,
    data_gap,
    ensure_fresh_data,
    update_display_snapshots,
    update_etf,
    update_etf_share_flow,
    update_lhb_traders,
)

LABELS = {
    "indices": "指数",
    "institutions": "机构",
    "etf": "ETF",
    "etf_share_flow": "ETF净流入",
}


def describe(gap: dict) -> str:
    local = gap["local"]
    detail = "、".join(f"{LABELS[key]} {local.get(key) or '—'}" for key in LABELS)
    return f"最近已完成交易日 {gap['expected']}（口径 {gap['basis']}），本地 {detail}"


def report_after(gap: dict) -> None:
    """重建前明确说明是否仍落后，便于区分"源没发布"和"接口失败"。"""
    if not gap["stale"]:
        print(f"[rebuild] 数据已覆盖最近交易日 {gap['expected']}，重建完成")
        return
    for key in gap["stale"]:
        if key not in LABELS:  # 已下线的数据线（sectors 等）不再告警
            continue
        lag = gap["lag"].get(key)
        print(
            f"[rebuild] WARNING：{LABELS.get(key, key)} 仍停在 {gap['local'].get(key) or '—'}，"
            f"落后 {lag if lag is not None else '未知'} 个交易日（源尚未发布或拉取失败，"
            f"下次运行会自动再试）"
        )


def describe_etf(etf: dict) -> str:
    """ETF 日线是并列的第四条线：单独一行描述有更新/跳过/失败。"""
    status = etf.get("status")
    if status == "failed":
        return f"失败（{etf.get('error') or '未知错误'}，已跳过）"
    if status == "uninitialized":
        return "尚未初始化，跳过"
    if status == "check_failed":
        return f"清单校验未通过，跳过（{(etf.get('failed') or [''])[0]}）"
    updated = len(etf.get("updated") or [])
    failed = len(etf.get("failed") or [])
    skipped = etf.get("skipped") or 0
    parts = [f"{updated} 只有更新", f"跳过 {skipped} 只"]
    if failed:
        parts.append(f"{failed} 只失败")
    return "、".join(parts)


def describe_share_flow(flow: dict) -> str:
    """净流入是只读展示层，单行说明状态；不伪造数值，源未发布如实标注。"""
    status = flow.get("status")
    if status == "updated":
        return f"更新至 {flow.get('as_of')}（昨日 {flow.get('last_day_yi')} 亿元）"
    if status == "skipped":
        return f"已覆盖 {flow.get('as_of')}，跳过"
    if status == "waiting_source":
        return f"份额仅齐备至 {flow.get('as_of')}，源尚未发布，下次再试"
    if status == "uninitialized":
        return "尚未初始化，需先显式建库"
    if status == "rate_limited":
        return f"限流跳过（{flow.get('error') or '未知'}）"
    if status == "failed":
        return f"失败（{flow.get('error') or '未知错误'})"
    return f"无新数据（{status or 'unknown'}）"


def main(*, force: bool = False) -> int:
    progress = Progress()
    print(f"[rebuild] {describe(data_gap())}")
    # 2026-12-03：sector-trends.json 停止生成，板块日线不再由手动补齐入口拉取
    # （90 个同花顺板块 × 每批 5s 休息 ≈ 10-15 分钟，且无消费方）。
    # 需要手动补板块日线时直接调 `python -m pipeline.bootstrap`。
    LINES = ("indices", "institutions", "etf", "etf_share_flow", "etf_broad_inflow_6y")
    result = ensure_fresh_data(progress, force=force, lines=LINES)
    refreshed = result.get("refreshed") or {}
    # ETF 单独一行，三条主线的文案与分支保持原样
    etf = refreshed.get("etf") or update_etf(progress)
    share_flow = refreshed.get("etf_share_flow") or update_etf_share_flow(progress)
    core = {
        key: value
        for key, value in refreshed.items()
        if key not in ("etf", "etf_share_flow")
    }
    if core:
        parts = []
        if "indices" in core:
            parts.append(f"指数 {len(core['indices'] or [])} 个有更新")
        if "institutions" in core:
            parts.append(f"机构 {(core['institutions'] or {}).get('status', '-')}")
        print(f"[rebuild] 增量拉取：{'、'.join(parts)}")
    elif result.get("skipped"):
        detail = "、".join(
            f"{LABELS.get(key, key)} {result['gap']['local'].get(key) or '—'}"
            for key in result["skipped"]
        )
        print(f"[rebuild] 当日已标记补齐，跳过拉取：{detail}（加 --force 可强制再拉）")
    elif result.get("bootstrap"):
        print("[rebuild] 原始数据缺失，已完成首次全量拉取")
    else:
        print("[rebuild] 无落后数据，跳过拉取")
    # ensure_fresh_data 只在 ETF 真有更新/失败时并入 refreshed（保证其返回值语义不变），
    # 其余情况这里补一次台账核对（无待更新标的时不会触网），日志始终有 ETF 一行
    print(f"[rebuild] ETF 日线：{describe_etf(etf)}")
    print(f"[rebuild] ETF 净流入：{describe_share_flow(share_flow)}")

    # 无论是否拉取到新行情都重建：本开关的语义是"补数据 + 重建"
    build_dashboard.main()
    # 手动重建入口顺带刷新展示产物（东财涨停池），失败只告警不阻断重建主流程
    #（update_display_snapshots 内部已兜底；板块成分股快照的消费页面已下线，不再刷新）
    display = update_display_snapshots()
    for name, item in display.items():
        state = "成功" if item.get("status") == "ok" else "失败"
        as_of = item.get("as_of") or "—"
        detail = f"（{item.get('error')}）" if state == "失败" else ""
        print(f"[rebuild] 展示产物 {name}：{state}（as_of={as_of}）{detail}")
    # 龙虎榜游资独立展示线：手动重建一并补齐，免得单点 bat 后还停在旧交易日。
    # 失败只告警不阻断主链；与服务端 lhb_daily 定时任务共用同一入口、互不冲突。
    lhb = update_lhb_traders(progress)
    lhb_state = lhb.get("status")
    if lhb_state == "ok":
        print(f"[rebuild] 龙虎榜游资：更新至 {lhb.get('last')}（新拉 {len(lhb.get('fetched') or [])} 个交易日）")
    elif lhb_state == "up_to_date":
        print(f"[rebuild] 龙虎榜游资：已覆盖 {lhb.get('last')}，跳过")
    else:
        print(f"[rebuild] 龙虎榜游资：失败/跳过（{lhb.get('error') or lhb_state}）")
    report_after(result.get("after") or data_gap())
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="先补原始日线，再重建信号 JSON")
    parser.add_argument(
        "--force", action="store_true", help="忽略“当日已补齐”标记，强制增量拉取"
    )
    args = parser.parse_args()
    sys.exit(main(force=args.force))


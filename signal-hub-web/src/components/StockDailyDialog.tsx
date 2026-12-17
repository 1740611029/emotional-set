/** 连板个股日线弹窗：日 K 线（红涨绿跌）+ 成交量，数据来自 /api/stock/daily/{code}。 */
import { useEffect, useMemo, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import * as echarts from 'echarts/core';
import type { EChartsCoreOption, EChartsType } from 'echarts/core';
import { BarChart, CandlestickChart, ScatterChart } from 'echarts/charts';
import {
  DataZoomComponent, GridComponent, TooltipComponent,
} from 'echarts/components';
import { CanvasRenderer } from 'echarts/renderers';
import { Notice } from './ui';
import { fetchStockDaily, type StockDailyPayload, type StockDailyPoint } from '../data/stockDaily';

echarts.use([
  BarChart, CandlestickChart, ScatterChart, GridComponent, TooltipComponent,
  DataZoomComponent, CanvasRenderer,
]);

const UP = '#c0392b';   // A 股习惯：涨红
const DOWN = '#3a9a6a'; // 跌绿，与项目品牌绿一致
const T_COLOR = '#d97706'; // 做T 点橙色（同花顺口径：红B / 绿S / 橙T）
const CHART_HEIGHT = 'min(440px, 55vh)'; // 小窗口下收缩，避免弹窗超出视口被裁

/** 模拟盘买卖点标注（野人模拟盘页传入；其他页面不传则完全不展示） */
export interface BsMarker {
  date: string;    // YYYY-MM-DD（交易日）
  time: string;    // 完整时间
  side: 'BUY' | 'SELL';
  price: number;
  qty: number;
  rule: string;
  pnl?: number;
}

function escapeHtml(value: string): string {
  return value.replace(/[&<>"']/g, (char) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  })[char] ?? char);
}

/** 同一日同向多笔的成交均价（按股数加权，对齐同花顺「均价标记」口径） */
function vwap(list: BsMarker[]): number {
  const qty = list.reduce((sum, m) => sum + m.qty, 0);
  if (qty <= 0) return list.length > 0 ? list[0].price : 0;
  return list.reduce((sum, m) => sum + m.price * m.qty, 0) / qty;
}

function buildOption(points: StockDailyPoint[], bsMarkers?: BsMarker[]): EChartsCoreOption {
  const dates = points.map((point) => point.date);
  const candles = points.map((point) => [point.open, point.close, point.low, point.high]);
  const volumes = points.map((point) => ({
    value: point.volume ?? 0,
    itemStyle: { color: point.close >= point.open ? UP : DOWN },
  }));

  // ---- B/S/T 点散点：对齐同花顺口径（B=当日买入、S=当日卖出、T=当日既有买入又有卖出）----
  // 同一交易日同时有买有卖时只标一个 T（同花顺不拆 B/S），买卖明细进 tooltip 与下方列表。
  // 买入标在当日 low 下方（红B），卖出标在 high 上方（绿S），做T 标在 low 下方（橙T）。
  const dateIndex = new Map(points.map((p, i) => [p.date, i]));
  const markers = (bsMarkers ?? []).filter((m) => dateIndex.has(m.date));
  const hiAll = points.reduce((acc, p) => Math.max(acc, p.high), -Infinity);
  const loAll = points.reduce((acc, p) => Math.min(acc, p.low), Infinity);
  const offset = hiAll > loAll ? (hiAll - loAll) * 0.045 : hiAll * 0.02;

  const markersByDate = new Map<string, BsMarker[]>();
  for (const m of markers) {
    const list = markersByDate.get(m.date) ?? [];
    list.push(m);
    markersByDate.set(m.date, list);
  }

  const perDayCount = new Map<string, number>(); // 同日同类点堆叠，避免叠字
  const scatterData: Array<Record<string, unknown>> = [];
  for (const point of points) {
    const dayMarkers = markersByDate.get(point.date);
    if (!dayMarkers) continue;
    const dayBuys = dayMarkers.filter((m) => m.side === 'BUY');
    const daySells = dayMarkers.filter((m) => m.side !== 'BUY');
    if (dayBuys.length > 0 && daySells.length > 0) {
      const dup = perDayCount.get(`${point.date}:T`) ?? 0;
      perDayCount.set(`${point.date}:T`, dup + 1);
      scatterData.push({
        value: [point.date, point.low - offset * (1 + dup * 0.8)],
        name: 'T',
        symbol: 'diamond',
        symbolSize: 11,
        itemStyle: { color: T_COLOR },
        label: {
          show: true, position: 'bottom', formatter: 'T',
          color: T_COLOR, fontSize: 11, fontWeight: 700,
        },
        // 自定义字段仅供 tooltip 读取（ECharts 原样保留在 data 上）
        marker: dayMarkers[0],
      });
      continue;
    }
    for (const m of dayMarkers) {
      const buy = m.side === 'BUY';
      const key = `${m.date}:${m.side}`;
      const dup = perDayCount.get(key) ?? 0;
      perDayCount.set(key, dup + 1);
      const y = buy
        ? point.low - offset * (1 + dup * 0.8)
        : point.high + offset * (1 + dup * 0.8);
      scatterData.push({
        value: [m.date, y],
        name: buy ? 'B' : 'S',
        symbol: 'triangle',
        symbolSize: 11,
        symbolRotate: buy ? 0 : 180,
        itemStyle: { color: buy ? UP : DOWN },
        label: {
          show: true,
          position: buy ? 'bottom' : 'top',
          formatter: buy ? 'B' : 'S',
          color: buy ? UP : DOWN,
          fontSize: 11,
          fontWeight: 700,
        },
        marker: m,
      });
    }
  }

  const series: unknown[] = [
    {
      name: '日K', type: 'candlestick', data: candles,
      xAxisIndex: 0, yAxisIndex: 0,
      itemStyle: {
        color: UP, color0: DOWN, borderColor: UP, borderColor0: DOWN,
      },
    },
    {
      name: '成交量', type: 'bar', data: volumes,
      xAxisIndex: 1, yAxisIndex: 1, barWidth: '60%',
    },
  ];
  if (scatterData.length > 0) {
    series.push({
      name: '买卖点', type: 'scatter', data: scatterData,
      xAxisIndex: 0, yAxisIndex: 0,
      symbol: 'triangle', symbolSize: 11,
      z: 5,
    });
  }

  return {
    animation: false,
    backgroundColor: 'transparent',
    tooltip: {
      trigger: 'axis',
      axisPointer: { type: 'cross', label: { backgroundColor: '#64748b' } },
      backgroundColor: 'rgba(255,255,255,0.97)',
      borderColor: '#e2e8f0',
      borderWidth: 1,
      textStyle: { color: '#334155', fontSize: 12 },
      formatter: (raw: unknown) => {
        const list = Array.isArray(raw) ? raw : [raw];
        const first = list[0] as { dataIndex?: number } | undefined;
        const point = points[first?.dataIndex ?? 0];
        if (!point) return '';
        const up = point.close >= point.open;
        const pct = point.change_pct;
        const lines = [
          `<div style="color:#64748b;margin-bottom:4px">${escapeHtml(point.date)}</div>`,
          `<div>开盘 <b>${point.open}</b>　收盘 <b style="color:${up ? UP : DOWN}">${point.close}</b></div>`,
          `<div>最高 <b>${point.high}</b>　最低 <b>${point.low}</b></div>`,
          `<div>涨跌幅 <b style="color:${pct != null && pct >= 0 ? UP : DOWN}">${pct != null ? `${pct.toFixed(2)}%` : '—'}</b></div>`,
          `<div>成交量（股） <b>${point.volume != null ? point.volume.toLocaleString('zh-CN') : '—'}</b></div>`,
        ];
        const dayMarkers = markersByDate.get(point.date);
        if (dayMarkers) {
          const dayBuys = dayMarkers.filter((m) => m.side === 'BUY');
          const daySells = dayMarkers.filter((m) => m.side !== 'BUY');
          if (dayBuys.length > 0 && daySells.length > 0) {
            const buyAvg = vwap(dayBuys);
            const sellAvg = vwap(daySells);
            const buyQty = dayBuys.reduce((sum, m) => sum + m.qty, 0);
            const sellQty = daySells.reduce((sum, m) => sum + m.qty, 0);
            const spread = sellAvg - buyAvg;
            lines.push(
              `<div style="margin-top:4px;padding-top:4px;border-top:1px dashed #e2e8f0">` +
              `<b style="color:${T_COLOR}">T 做T</b>　买均价 <b>${buyAvg.toFixed(3)}</b>×${buyQty}　卖均价 <b>${sellAvg.toFixed(3)}</b>×${sellQty}` +
              `<br/>做T价差 <b style="color:${spread >= 0 ? UP : DOWN}">${spread >= 0 ? '+' : ''}${spread.toFixed(3)}</b> 元/股（卖-买）` +
              `</div>`,
            );
          }
          for (const m of dayMarkers) {
            const buy = m.side === 'BUY';
            lines.push(
              `<div style="margin-top:3px;padding-top:3px;border-top:1px dashed #e2e8f0">` +
              `<b style="color:${buy ? UP : DOWN}">${buy ? 'B 买入' : 'S 卖出'}</b> ` +
              `@${m.price} ×${m.qty}（${escapeHtml(m.rule)}）` +
              `</div>`,
            );
          }
        }
        return lines.join('');
      },
    },
    grid: [
      { left: 56, right: 20, top: 16, height: '56%' },
      { left: 56, right: 20, top: '78%', height: '12%' },
    ],
    xAxis: [
      {
        type: 'category', data: dates, gridIndex: 0, boundaryGap: true,
        axisTick: { show: false }, axisLabel: { show: false },
        axisLine: { lineStyle: { color: '#e2e8f0' } },
        splitLine: { show: false },
      },
      {
        type: 'category', data: dates, gridIndex: 1, boundaryGap: true,
        axisTick: { show: false },
        axisLabel: { color: '#94a3b8', fontSize: 10, hideOverlap: true },
        axisLine: { lineStyle: { color: '#e2e8f0' } },
        splitLine: { show: false },
      },
    ],
    yAxis: [
      {
        scale: true, gridIndex: 0, position: 'left',
        axisLabel: { color: '#94a3b8', fontSize: 10 },
        splitLine: { lineStyle: { color: '#f1f5f9' } },
      },
      {
        scale: true, gridIndex: 1, position: 'left', splitNumber: 2,
        axisLabel: { show: false }, splitLine: { show: false },
      },
    ],
    dataZoom: [
      { type: 'inside', xAxisIndex: [0, 1], start: 50, end: 100 },
      {
        type: 'slider', xAxisIndex: [0, 1], bottom: 4, height: 14,
        borderColor: '#e2e8f0', fillerColor: 'rgba(58,154,106,0.12)',
        handleStyle: { color: '#3a9a6a' },
        textStyle: { color: '#94a3b8', fontSize: 10 },
      },
    ],
    series,
  } as unknown as EChartsCoreOption;
}

function StockKlineChart({ points, bsMarkers }: { points: StockDailyPoint[]; bsMarkers?: BsMarker[] }) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const chartRef = useRef<EChartsType | null>(null);
  const option = useMemo(() => buildOption(points, bsMarkers), [points, bsMarkers]);

  useEffect(() => {
    const element = containerRef.current;
    if (!element) return undefined;
    const chart = echarts.init(element, undefined, { renderer: 'canvas' });
    chartRef.current = chart;
    const observer = new ResizeObserver(() => chart.resize());
    observer.observe(element);
    return () => {
      observer.disconnect();
      chart.dispose();
      chartRef.current = null;
    };
  }, []);

  useEffect(() => {
    chartRef.current?.setOption(option, { notMerge: true });
  }, [option]);

  return <div ref={containerRef} className="w-full" style={{ height: CHART_HEIGHT }} />;
}

export function StockDailyDialog({ code, name, boards, bsMarkers, onClose }: {
  code: string;
  name: string;
  boards: number;
  bsMarkers?: BsMarker[];
  onClose: () => void;
}) {
  const [data, setData] = useState<StockDailyPayload | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  // 同日既有买入又有卖出的交易日 → 同花顺口径标 T（做T）
  const tDates = useMemo(() => {
    const daySides = new Map<string, Set<string>>();
    for (const m of bsMarkers ?? []) {
      const sides = daySides.get(m.date) ?? new Set<string>();
      sides.add(m.side);
      daySides.set(m.date, sides);
    }
    return new Set([...daySides].filter(([, sides]) => sides.size > 1).map(([date]) => date));
  }, [bsMarkers]);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError(null);
    setData(null);
    fetchStockDaily(code, controller.signal)
      .then((payload) => {
        if (controller.signal.aborted) return;
        setData(payload);
        if (payload.data_state === 'error') setError(payload.error ?? '日线数据不可用');
      })
      .catch((cause: unknown) => {
        if (controller.signal.aborted) return;
        setError(cause instanceof Error ? cause.message : '个股日线加载失败');
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [code]);

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [onClose]);

  // 用 Portal 挂到 document.body：脱离 .fade-in（含 transform）等祖先的 containing block，
  // 使 fixed 相对浏览器视口定位；否则页面滚动时弹窗会跟着内容容器一起移动、被裁掉一半。
  return createPortal(
    <div
      className="fixed inset-0 z-50 overflow-y-auto bg-slate-900/40"
      onClick={onClose}
      role="presentation"
    >
      <div className="flex min-h-full items-center justify-center p-4">
        <div
          className="w-full max-w-4xl rounded-2xl bg-white shadow-xl overflow-hidden max-h-[calc(100vh-2rem)] overflow-y-auto"
          onClick={(event) => event.stopPropagation()}
          role="dialog"
          aria-modal="true"
          aria-label={`${name} 日线走势`}
        >
          <header className="flex items-start justify-between gap-4 border-b border-slate-100 px-6 py-4">
            <div>
              <h3 className="text-base font-bold text-slate-800">
                {name} <span className="ml-1 text-sm font-normal text-slate-400 tabular-nums">{code}</span>
              </h3>
              <p className="mt-1 text-xs text-slate-400">
                {boards === 1 ? '首板' : `${boards} 板`} · 日 K 线 + 成交量 · 新浪财经不复权 · 近 60 个交易日
                {bsMarkers && bsMarkers.length > 0 ? ' · 含模拟盘 B/S/T 点标注' : ''}
              </p>
            </div>
            <button
              type="button"
              onClick={onClose}
              className="shrink-0 rounded-lg px-3 py-1.5 text-xs text-slate-500 hover:bg-slate-100 hover:text-slate-700"
              aria-label="关闭弹窗"
            >
              关闭
            </button>
          </header>

          <div className="px-3 py-3">
            {loading && (
              <div className="flex items-center justify-center text-sm text-slate-500" style={{ height: CHART_HEIGHT }}>
                正在加载日线数据…
              </div>
            )}
            {!loading && error && (
              <div className="flex items-center justify-center px-8" style={{ height: CHART_HEIGHT }}>
                <div className="w-full max-w-lg">
                  <Notice tone="warn">{error}</Notice>
                  <p className="mt-3 text-center text-xs text-slate-400">
                    数据拉取失败时不展示任何演示数值，可关闭后重试。
                  </p>
                </div>
              </div>
            )}
            {!loading && !error && data?.data_state === 'ready' && (
              <StockKlineChart points={data.points} bsMarkers={bsMarkers} />
            )}
            {bsMarkers && bsMarkers.length > 0 && (
              <div className="mt-1 flex flex-wrap items-center gap-x-4 gap-y-1 px-2 text-[11px] text-slate-400">
                <span><b style={{ color: UP }}>B</b> 买入</span>
                <span><b style={{ color: DOWN }}>S</b> 卖出</span>
                <span><b style={{ color: T_COLOR }}>T</b> 做T（同日既有买入又有卖出）</span>
                <span>图上只标注近 60 个交易日内能对上日期的点，全部成交见下方列表</span>
              </div>
            )}
            {/* 该股模拟盘买卖点列表（含当天；图上仅标注 60 日内能对上日期的点） */}
            {bsMarkers && bsMarkers.length > 0 && (
              <div className="mt-1 rounded-xl border border-slate-100 bg-slate-50/60 px-4 py-3">
                <div className="text-xs font-semibold text-slate-600">
                  模拟盘买卖点（全部 {bsMarkers.length} 笔，时间倒序）
                </div>
                <div className="mt-2 max-h-36 space-y-1.5 overflow-y-auto">
                  {[...bsMarkers].reverse().map((m, i) => {
                    const buy = m.side === 'BUY';
                    const today = m.time.slice(0, 10) === new Date(Date.now() + 8 * 3600_000).toISOString().slice(0, 10);
                    const isTDay = tDates.has(m.date);
                    return (
                      <div
                        key={i}
                        className={`flex flex-wrap items-center gap-x-2 gap-y-0.5 rounded-md px-2 py-1 text-xs tabular-nums ${
                          today ? 'bg-amber-50 ring-1 ring-amber-200' : ''
                        }`}
                      >
                        <span className={`font-bold ${buy ? 'text-rose-600' : 'text-emerald-600'}`}>
                          {buy ? 'B 买入' : 'S 卖出'}
                        </span>
                        {isTDay && (
                          <span className="rounded px-1 py-0.5 text-[10px] font-bold" style={{ backgroundColor: '#fef3c7', color: T_COLOR }}>
                            T 做T
                          </span>
                        )}
                        <span className="text-slate-500">
                          {m.time.slice(5, 16).replace('T', ' ')}
                        </span>
                        <span className="text-slate-700">@{m.price} × {m.qty}</span>
                        <span className="text-slate-400">{m.rule}</span>
                        {m.pnl != null && (
                          <span style={{ color: m.pnl >= 0 ? UP : DOWN }}>
                            {m.pnl >= 0 ? '+' : ''}{m.pnl}
                          </span>
                        )}
                        {today && <span className="rounded bg-amber-100 px-1.5 py-0.5 text-[10px] text-amber-700">今日</span>}
                      </div>
                    );
                  })}
                </div>
              </div>
            )}
          </div>

          <footer className="border-t border-slate-100 px-6 py-3 text-xs text-slate-400">
            {data?.as_of ? `截至 ${data.as_of} · ` : ''}
            仅含已发生交易日，不做预测；本图仅供展示，不参与任何信号计算。
          </footer>
        </div>
      </div>
    </div>,
    document.body,
  );
}

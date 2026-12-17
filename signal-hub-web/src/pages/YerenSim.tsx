/**
 * 野人规则选股 · 模拟盘页（/yeren-sim）。
 *
 * 数据全部来自 /api/yeren-sim（后端按 openspec/yeren-sim-rules.md 执行）：
 * - 同花顺热股榜前100 → 按野人买点（B1/B2/B3）归类为候选池；
 * - 模拟盘（虚拟10万）按规则自动买卖，记录触发规则编号；
 * - 点击候选股弹日 K 线（复用 StockDailyDialog）。
 *
 * 约束：页面不生成/不推算任何行情或交易数据；盘中判断用现价、不用未收盘收盘价（禁未来函数）。
 * 定时刷新默认 2 分钟（可切 5 分钟），仅在交易时段自动执行买卖；刷新按钮可手动触发一轮。
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { EmptyState, Notice } from '../components/ui';
import { StockDailyDialog, type BsMarker } from '../components/StockDailyDialog';
import { usePageMeta } from '../data/PageMetaProvider';

interface SignalTag { rule: string; evidence: string }
interface Candidate {
  rank: number;
  code: string;
  name: string;
  price: number;
  change: number;
  pct: number;
  prev_close?: number;
  high?: number;
  low?: number;
  volume?: number;
  industry?: string;
  source?: string;
  boards: number;
  sector?: string;
  seal?: number;
  in_zt: boolean;
  core: boolean;
  anomaly: boolean;
  incremental: boolean;
  signals: SignalTag[];
}
interface Position {
  code: string; name: string; qty: number; cost: number; last: number;
  market_value: number; pnl: number; pnl_pct: number; entry_rule?: string;
}
interface Trade {
  time: string; side: string; code: string; name: string; price: number;
  qty: number; amount: number; rule: string; pnl: number;
}
interface Account {
  initial_cash: number; cash: number; market_value: number; total_assets: number;
  position_pct: number; realized_pnl: number; unrealized_pnl: number; total_pnl: number;
  positions: Position[]; trades: Trade[]; updated_at: string | null;
}
interface Pools {
  zt_count: number | null; lb_count: number | null; max_board: number | null;
  promote_rate: number | null; promote_sample: number | null;
  zt_prev_count: number | null; lb_prev_count: number | null;
  dt_count: number; dt_prev_count: number | null;
  broken_count: number; missing: string[];
}
interface Payload {
  data_state: 'ready' | 'error' | string;
  error?: string;
  as_of: string | null;
  hot_total: number;
  selected: Candidate[];
  actions?: Array<{ side: string; name: string; qty: number; price: number; rule: string; reason?: string; pnl?: number }>;
  account: Account | null;
  trading?: boolean;
  retreat?: boolean;
  retreat_reasons?: string[];
  pools?: Pools;
  rules_doc?: string;
}

const UP = '#c0392b';    // 涨红
const DOWN = '#3a9a6a';  // 跌绿（与品牌绿一致）
// 规则编号 → 展示名；每条编号都对应野人原话，详见 openspec/yeren-sim-rules.md
const RULE_LABELS: Record<string, string> = {
  B1: 'B1 首板试错', B2: 'B2 分歧转一致', B3: 'B3 0轴低吸', B4: 'B4 卡异动', B5: 'B5 增量资金',
  'B-IN1': 'B-IN1 试仓', 'B-IN2': 'B-IN2 加仓',
  S1: 'S1 冲高降成本', S2: 'S2 异动离场', S3: 'S3 利润装口袋', S5: 'S5 体面离场',
  S6: 'S6 退潮空仓', S7: 'S7 模式止损',
};

function fmtMoney(n: number | undefined): string {
  if (n == null || Number.isNaN(n)) return '—';
  return n.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}
function fmtTime(iso: string | null | undefined): string {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return new Date(d.getTime() + 8 * 3600_000).toISOString().slice(5, 16).replace('T', ' ');
}
function pnlColor(n: number): string {
  return n > 0 ? UP : n < 0 ? DOWN : '#64748b';
}

/** 今天（北京时间）YYYY-MM-DD */
function todayStr(): string {
  return new Date(Date.now() + 8 * 3600_000).toISOString().slice(0, 10);
}

/** 拉取单只个股的全部模拟盘买卖记录，转成 K 线 B/S 标注 */
async function fetchBsMarkers(code: string): Promise<BsMarker[]> {
  try {
    const res = await fetch(`/api/yeren-sim/trades/${encodeURIComponent(code)}`, { cache: 'no-store' });
    if (!res.ok) return [];
    const d = await res.json();
    if (d?.data_state !== 'ready' || !Array.isArray(d.trades)) return [];
    return d.trades.map((t: Record<string, unknown>) => ({
      date: String(t.time ?? '').slice(0, 10),
      time: String(t.time ?? ''),
      side: t.side === 'BUY' ? 'BUY' as const : 'SELL' as const,
      price: Number(t.price),
      qty: Number(t.qty),
      rule: String(t.rule ?? ''),
      pnl: t.pnl != null ? Number(t.pnl) : undefined,
    }));
  } catch {
    return [];
  }
}

function StatCard({ label, value, sub, color }: { label: string; value: string; sub?: string; color?: string }) {
  return (
    <div className="rounded-xl border border-slate-100 bg-white px-4 py-3 shadow-sm">
      <div className="text-xs text-slate-400">{label}</div>
      <div className="mt-1 text-xl font-semibold tabular-nums" style={{ color: color ?? '#1e293b' }}>{value}</div>
      {sub && <div className="mt-0.5 text-[11px] text-slate-400">{sub}</div>}
    </div>
  );
}

export function YerenSim() {
  usePageMeta({ subtitle: '同花顺热股榜前100 · 野人买卖点（B/S）筛选 · 虚拟10万模拟盘' });
  const [data, setData] = useState<Payload | null>(null);
  const [loading, setLoading] = useState(false);
  const [intervalMin, setIntervalMin] = useState(2);
  const [dialog, setDialog] = useState<{ code: string; name: string } | null>(null);
  const [bsMarkers, setBsMarkers] = useState<BsMarker[]>([]);
  const [autoTrade, setAutoTrade] = useState(true);
  const timerRef = useRef<number | null>(null);
  const dialogCodeRef = useRef<string | null>(null);

  /** 打开个股日 K 弹窗，并异步加载该股历史 B/S 点标注 */
  const openDialog = useCallback(async (code: string, name: string) => {
    dialogCodeRef.current = code;
    setBsMarkers([]);
    setDialog({ code, name });
    const markers = await fetchBsMarkers(code);
    if (dialogCodeRef.current === code) setBsMarkers(markers);
  }, []);

  const load = useCallback(async (refresh: boolean) => {
    setLoading(true);
    try {
      const res = await fetch(`/api/yeren-sim?refresh=${refresh ? 1 : 0}`, { cache: 'no-store' });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      setData(await res.json() as Payload);
    } catch (err) {
      setData({ data_state: 'error', error: String(err), as_of: null, hot_total: 0, selected: [], account: null });
    } finally {
      setLoading(false);
    }
  }, []);

  // 首屏只读加载（不触发买卖）
  useEffect(() => { load(false); }, [load]);

  // 盘中定时刷新 + 执行买卖
  useEffect(() => {
    if (timerRef.current) window.clearInterval(timerRef.current);
    timerRef.current = window.setInterval(() => { if (autoTrade) load(true); }, intervalMin * 60 * 1000);
    return () => { if (timerRef.current) window.clearInterval(timerRef.current); };
  }, [intervalMin, autoTrade, load]);

  const account = data?.account ?? null;
  const candidates = data?.selected ?? [];

  return (
    <div className="flex h-full min-h-0 flex-col p-6 mx-auto w-full max-w-[1400px]">
      {/* 标题与控制区 */}
      <div className="flex shrink-0 flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-2xl font-semibold text-slate-800">野人规则选股 · 模拟盘</h1>
          <p className="mt-1 text-sm text-slate-500">
            同花顺热股榜前100 → 按野人买卖点（B1-B6 / S1-S7）筛选与自动买卖 · 虚拟10万模拟盘 · 仅用已发生数据
          </p>
        </div>
        <div className="flex items-center gap-2">
          <select
            value={intervalMin}
            onChange={(e) => setIntervalMin(Number(e.target.value))}
            className="rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm text-slate-600"
            title="定时刷新间隔"
          >
            <option value={2}>每 2 分钟</option>
            <option value={5}>每 5 分钟</option>
          </select>
          <label className="flex items-center gap-1.5 text-sm text-slate-600 cursor-pointer">
            <input type="checkbox" checked={autoTrade} onChange={(e) => setAutoTrade(e.target.checked)} className="accent-emerald-600" />
            自动买卖
          </label>
          <button
            onClick={() => load(true)}
            disabled={loading}
            className="rounded-lg bg-[#3a9a6a] px-4 py-2 text-sm font-medium text-white shadow-sm hover:bg-[#2f8359] disabled:opacity-50"
          >
            {loading ? '刷新中…' : '立即刷新并执行'}
          </button>
        </div>
      </div>

      {data?.data_state === 'error' && (
        <div className="mt-4 shrink-0"><Notice tone="warn">{data.error}</Notice></div>
      )}

      {/* 账户概览 */}
      {account && (
        <>
          <div className="mt-5 shrink-0 grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-6">
            <StatCard label="总资产" value={`¥${fmtMoney(account.total_assets)}`} sub={`初始 ¥${fmtMoney(account.initial_cash)}`} />
            <StatCard label="可用现金" value={`¥${fmtMoney(account.cash)}`} />
            <StatCard label="持仓市值" value={`¥${fmtMoney(account.market_value)}`} />
            <StatCard label="总仓位" value={`${account.position_pct.toFixed(1)}%`} color="#3a9a6a" sub="试仓30%→加满（野人常备20~30%）" />
            <StatCard label="累计盈亏" value={`${account.total_pnl >= 0 ? '+' : ''}¥${fmtMoney(account.total_pnl)}`} color={pnlColor(account.total_pnl)} sub={`已实现 ${fmtMoney(account.realized_pnl)}`} />
            <StatCard label="持仓浮盈" value={`${account.unrealized_pnl >= 0 ? '+' : ''}¥${fmtMoney(account.unrealized_pnl)}`} color={pnlColor(account.unrealized_pnl)} />
          </div>
          <div className="mt-2 shrink-0 text-xs text-slate-400">
            账户更新：{fmtTime(account.updated_at)} · 数据源：同花顺热榜·热股·大家都在看 前100（限流时降级东财人气榜）· 规则全部来自野人原话（见 openspec/yeren-sim-rules.md）
          </div>
        </>
      )}

      {/* 四问 / 退潮开关：野人 3.2「四问」与 3.3「分歧 vs 弱势」的客观读数 */}
      {data?.pools && (
        <div className={`mt-3 shrink-0 rounded-xl border px-4 py-3 ${data.retreat ? 'border-rose-100 bg-rose-50/60' : 'border-slate-100 bg-slate-50/60'}`}>
          <div className="flex flex-wrap items-center gap-x-5 gap-y-1 text-xs">
            <span className={`font-medium ${data.retreat ? 'text-rose-700' : 'text-slate-600'}`}>
              {data.retreat ? '退潮期：只卖不买（S6 退潮空仓）' : '非退潮期：可开仓'}
            </span>
            {data.trading === false && (
              <span className="rounded bg-slate-200/70 px-1.5 py-0.5 font-medium text-slate-600">非交易时段：只读不成交</span>
            )}
            <span className="text-slate-500">涨停 {data.pools.zt_count ?? '—'} 家（昨日 {data.pools.zt_prev_count ?? '—'}）</span>
            <span className="text-slate-500">连板 {data.pools.lb_count ?? '—'} 家（昨日 {data.pools.lb_prev_count ?? '—'}）</span>
            <span className="text-slate-500">最高板 {data.pools.max_board ?? '—'}</span>
            <span className="text-slate-500">炸板 {data.pools.broken_count} 家</span>
            <span className="text-slate-500">跌停 {data.pools.dt_count} 家（昨日 {data.pools.dt_prev_count ?? '—'}）</span>
            <span className="text-slate-500">
              晋级率 {data.pools.promote_rate ?? '—'}%（样本 {data.pools.promote_sample ?? '—'}，野人「个位数即退潮」）
            </span>
          </div>
          {data.retreat && data.retreat_reasons && data.retreat_reasons.length > 0 && (
            <div className="mt-1 text-[11px] text-rose-700">{data.retreat_reasons.join('；')}</div>
          )}
          {data.pools.missing.length > 0 && (
            <div className="mt-1 text-[11px] text-amber-700">股池缺失：{data.pools.missing.join('、')}（不补 0、不插值）</div>
          )}
        </div>
      )}

      {/* 本轮成交提示 */}
      {data?.actions && data.actions.length > 0 && (
        <div className="mt-4 shrink-0 rounded-xl border border-emerald-100 bg-emerald-50/60 px-4 py-3">
          <div className="text-sm font-medium text-emerald-800">本轮成交 {data.actions.length} 笔</div>
          <div className="mt-1.5 flex flex-wrap gap-2">
            {data.actions.map((a, i) => (
              <span key={i} className={`rounded-md px-2 py-1 text-xs ${a.side === 'BUY' ? 'bg-rose-100 text-rose-700' : 'bg-emerald-100 text-emerald-700'}`}>
                {a.side === 'BUY' ? '买入' : '卖出'} {a.name} {a.qty}股 @{a.price}（{RULE_LABELS[a.rule] ?? a.rule}）
              </span>
            ))}
          </div>
        </div>
      )}

      <div className="mt-5 flex min-h-0 flex-1 flex-col gap-5 lg:flex-row">
        {/* 候选股列表 */}
        <section className="flex min-h-0 flex-1 flex-col rounded-2xl border border-slate-100 bg-white p-4 shadow-sm">
          <div className="flex items-baseline justify-between">
            <h2 className="text-base font-semibold text-slate-800">规则筛选候选</h2>
            <span className="text-xs text-slate-400">
              {data ? `${candidates.length} / ${data.hot_total} 只 · ${fmtTime(data.as_of)}` : '加载中…'}
            </span>
          </div>
          <p className="mt-1 shrink-0 text-xs text-slate-400">
            候选 = 野人买点命中（B2 分歧转一致 / B1 首板 / B3 0轴低吸）· 已按野人优先级排序 · 点击看日K与 B/S/T 点
          </p>
          <div className="mt-3 min-h-0 flex-1 overflow-y-auto">
            {candidates.length === 0 ? (
              <EmptyState text="暂无命中野人买点的个股" />
            ) : (
              <table className="w-full text-sm">
                <thead className="sticky top-0 bg-white text-xs text-slate-400">
                  <tr className="border-b border-slate-100">
                    <th className="py-2 text-left font-medium">排名/名称</th>
                    <th className="py-2 text-right font-medium">连板</th>
                    <th className="py-2 text-right font-medium">现价</th>
                    <th className="py-2 text-right font-medium">涨跌幅</th>
                    <th className="py-2 text-left font-medium">命中买点</th>
                  </tr>
                </thead>
                <tbody>
                  {candidates.map((s) => (
                    <tr
                      key={s.code}
                      onClick={() => openDialog(s.code, s.name)}
                      className="cursor-pointer border-b border-slate-50 hover:bg-emerald-50/40"
                    >
                      <td className="py-2">
                        <div className="font-medium text-slate-700">#{s.rank} {s.name}</div>
                        <div className="text-[11px] text-slate-400 tabular-nums">{s.code}{s.sector ? ` · ${s.sector}` : (s.industry ? ` · ${s.industry}` : '')}</div>
                      </td>
                      <td className="py-2 text-right tabular-nums text-slate-600">{s.boards || '—'}</td>
                      <td className="py-2 text-right tabular-nums text-slate-600">{s.price.toFixed(2)}</td>
                      <td className="py-2 text-right tabular-nums font-medium" style={{ color: pnlColor(s.pct) }}>
                        {s.pct >= 0 ? '+' : ''}{s.pct.toFixed(2)}%
                      </td>
                      <td className="py-2">
                        <div className="flex flex-wrap gap-1">
                          {s.signals.map((sg, i) => (
                            <span
                              key={`${sg.rule}-${i}`}
                              title={sg.evidence}
                              className="rounded bg-emerald-50 px-1.5 py-0.5 text-[10px] text-emerald-700"
                            >
                              {RULE_LABELS[sg.rule] ?? sg.rule} · {sg.evidence}
                            </span>
                          ))}
                          {s.incremental && (
                            <span className="rounded bg-sky-50 px-1.5 py-0.5 text-[10px] text-sky-700">B5 增量</span>
                          )}
                        </div>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
        </section>

        {/* 持仓 + 交易记录 */}
        <div className="flex min-h-0 flex-1 flex-col gap-5">
          <section className="flex min-h-0 flex-1 flex-col rounded-2xl border border-slate-100 bg-white p-4 shadow-sm">
            <h2 className="shrink-0 text-base font-semibold text-slate-800">当前持仓</h2>
            <div className="mt-3 min-h-0 flex-1 overflow-y-auto">
              {!account || account.positions.length === 0 ? (
                <EmptyState text="当前空仓" />
              ) : (
                <table className="w-full text-sm">
                  <thead className="text-xs text-slate-400">
                    <tr className="border-b border-slate-100">
                      <th className="py-2 text-left font-medium">标的</th>
                      <th className="py-2 text-right font-medium">数量</th>
                      <th className="py-2 text-right font-medium">成本/现价</th>
                      <th className="py-2 text-right font-medium">浮盈</th>
                    </tr>
                  </thead>
                  <tbody>
                    {account.positions.map((p) => (
                      <tr
                        key={p.code}
                        onClick={() => openDialog(p.code, p.name)}
                        className="cursor-pointer border-b border-slate-50 hover:bg-emerald-50/40"
                        title="点击查看日 K 线与 B/S/T 点"
                      >
                        <td className="py-2">
                          <div className="font-medium text-slate-700">{p.name}</div>
                          <div className="text-[11px] text-slate-400 tabular-nums">{p.code} · {RULE_LABELS[p.entry_rule ?? ''] ?? p.entry_rule}</div>
                        </td>
                        <td className="py-2 text-right tabular-nums text-slate-600">{p.qty}</td>
                        <td className="py-2 text-right tabular-nums text-slate-500">{p.cost.toFixed(2)}/{p.last.toFixed(2)}</td>
                        <td className="py-2 text-right tabular-nums font-medium" style={{ color: pnlColor(p.pnl) }}>
                          {p.pnl >= 0 ? '+' : ''}{fmtMoney(p.pnl)}<span className="block text-[11px]">{p.pnl_pct >= 0 ? '+' : ''}{p.pnl_pct.toFixed(2)}%</span>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </div>
          </section>

          <section className="flex min-h-0 flex-1 flex-col rounded-2xl border border-slate-100 bg-white p-4 shadow-sm">
            <div className="flex shrink-0 items-baseline justify-between">
              <h2 className="text-base font-semibold text-slate-800">买卖记录</h2>
              <span className="text-xs text-slate-400">点击行看个股 K 线与 B/S/T 点 · 今日高亮</span>
            </div>
            <div className="mt-3 min-h-0 flex-1 overflow-y-auto">
              {!account || account.trades.length === 0 ? (
                <EmptyState text="暂无交易" />
              ) : (
                <table className="w-full text-sm">
                  <thead className="sticky top-0 bg-white text-xs text-slate-400">
                    <tr className="border-b border-slate-100">
                      <th className="py-2 text-left font-medium">时间/规则</th>
                      <th className="py-2 text-left font-medium">标的</th>
                      <th className="py-2 text-right font-medium">价格×数量</th>
                      <th className="py-2 text-right font-medium">金额/盈亏</th>
                    </tr>
                  </thead>
                  <tbody>
                    {account.trades.map((t, i) => {
                      const today = t.time.slice(0, 10) === todayStr();
                      return (
                        <tr
                          key={i}
                          onClick={() => openDialog(t.code, t.name)}
                          className={`cursor-pointer border-b border-slate-50 hover:bg-emerald-50/40 ${today ? 'bg-amber-50/70' : ''}`}
                          title="点击查看日 K 线与 B/S/T 点"
                        >
                          <td className="py-2">
                            <div className={`text-xs font-medium ${t.side === 'BUY' ? 'text-rose-600' : 'text-emerald-600'}`}>
                              {t.side === 'BUY' ? '买入' : '卖出'}{today && <span className="ml-1 rounded bg-amber-100 px-1 py-0.5 text-[10px] text-amber-700">今日</span>}
                            </div>
                            <div className="text-[11px] text-slate-400 tabular-nums">{fmtTime(t.time)}</div>
                            <div className="text-[10px] text-slate-400">{RULE_LABELS[t.rule] ?? t.rule}</div>
                          </td>
                          <td className="py-2 text-slate-700">{t.name}<div className="text-[11px] text-slate-400 tabular-nums">{t.code}</div></td>
                          <td className="py-2 text-right tabular-nums text-slate-500">{t.price.toFixed(2)}×{t.qty}</td>
                          <td className="py-2 text-right tabular-nums text-slate-600">
                            ¥{fmtMoney(t.amount)}
                            {t.side === 'SELL' && <div className="text-[11px]" style={{ color: pnlColor(t.pnl) }}>{t.pnl >= 0 ? '+' : ''}{fmtMoney(t.pnl)}</div>}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              )}
            </div>
          </section>
        </div>
      </div>

      <div className="mt-4 shrink-0 rounded-xl border border-amber-100 bg-amber-50/50 px-4 py-3 text-xs text-amber-800">
        模拟盘仅为规则学习演示，不构成投资建议；真实下单无授权、不可行。所有买卖按现价模拟、忽略滑点，手续费按万三计。
        盘中判断使用现价而非未收盘收盘价，规避未来函数；所有规则均取自野人原话（B1-B9/S1-S7），未做自造指标或阈值。
      </div>

      {dialog && (
        <StockDailyDialog
          code={dialog.code}
          name={dialog.name}
          boards={0}
          bsMarkers={bsMarkers}
          onClose={() => { dialogCodeRef.current = null; setDialog(null); setBsMarkers([]); }}
        />
      )}
    </div>
  );
}

/** 【指数支撑压力】页：上证指数 / 科创50 / 创业板50 的日周 K 线自动画线与点位标注。 */
import { useMemo, useState } from 'react';
import { SupportResistanceChart } from '../components/SupportResistanceChart';
import { EmptyState, Notice } from '../components/ui';
import { LevelsIcon } from '../components/icons';
import { useSupportResistance } from '../hooks/useSupportResistance';
import { usePageMeta } from '../data/PageMetaProvider';
import type {
  LevelRole, MethodKey, SupportIndex, SupportTimeframe, TimeframeKey,
} from '../data/supportResistance';
import {
  DEFAULT_METHODS, METHOD_LABELS, buildLevelPanel, formatLevelRange, formatPoint,
} from '../lib/supportResistanceChart';
import type { PanelEntry } from '../lib/supportResistanceChart';

const TIMEFRAME_LABELS: Record<TimeframeKey, string> = { daily: '日线', weekly: '周线' };

const METHOD_GROUPS: Array<{ title: string; methods: MethodKey[] }> = [
  { title: '价格结构', methods: ['confluence', 'swing', 'channel', 'box', 'fib'] },
  
  { title: '量能分布', methods: ['volume'] },
];

const ROLE_META: Record<LevelRole, { label: string; dot: string; text: string }> = {
  support: { label: '支撑位', dot: 'bg-[#21836b]', text: 'text-[#21836b]' },
  resistance: { label: '压力位', dot: 'bg-[#d65f45]', text: 'text-[#d65f45]' },
  near: { label: '现价区域', dot: 'bg-[#a87518]', text: 'text-[#a87518]' },
};

/** 图表上方摘要条：截至数据尾日最近的压力、支撑各 1 档，口径与右侧栏一致（共振优先、按距现价排序）。 */
function KeyLevelsSummary({ data }: { data: SupportTimeframe }) {
  const panel = useMemo(() => buildLevelPanel(data), [data]);
  const groups: Array<{ role: 'resistance' | 'support'; label: string; sign: string }> = [
    { role: 'resistance', label: '压力', sign: '+' },
    { role: 'support', label: '支撑', sign: '-' },
  ];
  return (
    <div className="flex flex-wrap gap-x-5 gap-y-1.5 mb-3 rounded-xl border border-slate-100 bg-slate-50/70 px-3 py-2">
      {groups.map(({ role, label, sign }) => {
        const meta = ROLE_META[role];
        const entries = panel[role].slice(0, 1);
        return (
          <div key={role} className="flex flex-wrap items-center gap-1.5 min-w-0">
            <span className={`flex items-center gap-1 text-[11px] font-bold shrink-0 ${meta.text}`}>
              <span className={`w-1.5 h-1.5 rounded-full ${meta.dot}`} />
              {label}
            </span>
            {entries.length === 0 ? (
              <span className="text-[11px] text-slate-400">暂无</span>
            ) : (
              entries.map(({ level, distancePct }) => (
                <span
                  key={level.id}
                  title={level.description ? `${level.label}：${level.description}` : level.label}
                  className="inline-flex items-baseline gap-1 rounded-full border border-slate-200 bg-white px-2 py-0.5"
                >
                  <span className={`font-mono text-[11px] font-bold ${meta.text}`}>{formatLevelRange(level)}</span>
                  <span className="text-[10px] text-slate-400">
                    {sign}{distancePct.toFixed(1)}% · {level.method === 'confluence' && level.method_count
                      ? `${level.method_count} 重共振`
                      : level.label}
                  </span>
                </span>
              ))
            )}
          </div>
        );
      })}
    </div>
  );
}

/** 侧栏单条：标题 + 大字号点位 + 依据方法，避免图内小字遮挡 K 线。 */
function PanelRow({ entry, role }: { entry: PanelEntry; role: LevelRole }) {
  const { level, distancePct } = entry;
  const meta = ROLE_META[role];
  const basis = level.method === 'confluence' && level.evidence
    ? level.evidence.map((item) => item.label).join(' · ')
    : level.label;
  return (
    <li className="rounded-lg border border-slate-100 bg-white/70 px-3 py-2">
      <div className="flex items-center gap-1.5">
        <span className={`w-1.5 h-1.5 rounded-full shrink-0 ${meta.dot}`} />
        <span className="text-xs font-semibold text-slate-700 truncate">{level.label}</span>
        <span className="ml-auto text-[11px] text-slate-400 shrink-0">{distancePct.toFixed(1)}%</span>
      </div>
      <div className={`font-mono font-bold text-sm mt-0.5 ${meta.text}`}>{formatLevelRange(level)}</div>
      <div className="text-[11px] text-slate-400 mt-0.5 leading-snug">
        {basis}
        {level.touch_count != null && level.touch_count > 0 && <span className="ml-1">· {level.touch_count} 次触及</span>}
      </div>
    </li>
  );
}

function LevelPanel({ data }: { data: SupportTimeframe }) {
  const panel = useMemo(() => buildLevelPanel(data), [data]);
  return (
    <aside className="xl:w-80 shrink-0 max-h-[55vh] overflow-y-auto xl:max-h-none xl:h-[430px] xl:pr-1.5 sr-panel-scroll">
      <div className="space-y-3">
      {(Object.keys(ROLE_META) as LevelRole[]).map((role) => (
        <section key={role}>
          <h4 className={`text-xs font-bold mb-1.5 flex items-center gap-1.5 ${ROLE_META[role].text}`}>
            <span className={`w-1.5 h-1.5 rounded-full ${ROLE_META[role].dot}`} />
            {ROLE_META[role].label}
            <span className="text-[10px] font-normal text-slate-400">按距现价排序</span>
          </h4>
          {panel[role].length === 0 ? (
            <p className="text-xs text-slate-400 pl-3">暂无记录</p>
          ) : (
            <ul className="space-y-1.5">
              {panel[role].map((entry) => (
                <PanelRow key={entry.level.id} entry={entry} role={role} />
              ))}
            </ul>
          )}
        </section>
      ))}
      </div>
    </aside>
  );
}

function IndexCard({
  index, timeframe, enabled,
}: { index: SupportIndex; timeframe: TimeframeKey; enabled: Record<MethodKey, boolean> }) {
  const data = index.timeframes[timeframe];
  if (index.data_state === 'error') {
    return (
      <div className="glass-card rounded-2xl p-6 mb-6">
        <h3 className="text-base font-bold text-slate-800 mb-2">{index.name}（{index.symbol}）</h3>
        <Notice tone="warn">{index.name}数据不可用：{index.error ?? '未知原因'}。该指数降级为不可用，不影响其余指数展示。</Notice>
      </div>
    );
  }
  if (!data) return null;
  const change = data.latest.change_pct;
  return (
    <div className="glass-card rounded-2xl p-6 mb-6">
      <div className="flex flex-wrap items-end justify-between gap-3 mb-3">
        <div>
          <h3 className="text-lg font-bold text-slate-800">
            {index.name}
            <span className="ml-2 text-xs font-normal text-slate-400">{index.code} · {index.adjust} · {index.source}</span>
          </h3>
          <p className="text-xs text-slate-400 mt-0.5">
            {TIMEFRAME_LABELS[timeframe]}截至 {data.as_of}
            {data.partial && <span className="ml-1 text-[#a87518]">（本周期未收盘）</span>}
            {' '}· 样本 {data.data_range.rows} 根（{data.data_range.start} 起）
          </p>
        </div>
        <div className="text-right">
          <div className="text-xs text-slate-400">最新收盘</div>
          <div className={`text-lg font-bold font-mono ${(change ?? 0) >= 0 ? 'text-[#c7473a]' : 'text-[#2e8b67]'}`}>
            {formatPoint(data.latest.close)}
            {change != null && (
              <span className="ml-2 text-sm font-semibold">{change >= 0 ? '+' : ''}{change.toFixed(2)}%</span>
            )}
          </div>
        </div>
      </div>
      <KeyLevelsSummary data={data} />
      <div className="flex flex-col xl:flex-row gap-4">
        <div className="flex-1 min-w-0">
          <SupportResistanceChart data={data} enabled={enabled} chartKey={`${index.code}-${timeframe}`} />
        </div>
        <LevelPanel data={data} />
      </div>
    </div>
  );
}

export function SupportResistance() {
  const { data, error, isLoading, refresh } = useSupportResistance();
  const [timeframe, setTimeframe] = useState<TimeframeKey>('daily');
  const [enabled, setEnabled] = useState<Record<MethodKey, boolean>>(DEFAULT_METHODS);

  usePageMeta({
    icon: LevelsIcon,
    gradientClass: 'from-brand-400 to-mint-400',
    subtitle: '上证指数 / 科创50 / 创业板50 的支撑与压力位：多方法共振区 + 价格结构画线；单一指标默认关闭',
    asOf: { text: data?.as_of ?? '—' },
    stats: [
      { label: '算法版本', value: data?.algorithm_version ?? '—' },
      ...(data?.generated_at ? [{ label: '生成时间', value: data.generated_at.slice(0, 16).replace('T', ' ') }] : []),
    ],
    refresh: { label: '手动刷新', busyLabel: '刷新中', busy: isLoading, onRefresh: refresh },
  });

  const readyIndices = useMemo(
    () => (data ? data.indices.filter((item) => item.timeframes[timeframe]) : []),
    [data, timeframe],
  );

  const toggleMethod = (method: MethodKey) => {
    setEnabled((previous) => ({ ...previous, [method]: !previous[method] }));
  };

  return (
    <div className="p-6 flex-1 min-h-0 flex flex-col">
      {error && (
        <div className="mb-4 shrink-0">
          <Notice tone="warn">支撑压力数据刷新失败：{error}。{data ? '当前保留最近一次成功数据。' : '暂无可展示数据，请重试。'}</Notice>
        </div>
      )}
      {data?.data_state === 'degraded' && (
        <div className="mb-4 shrink-0">
          <Notice tone="warn">部分指数数据缺失，已降级展示；缺失指数卡片内有具体原因。</Notice>
        </div>
      )}
      {!data && isLoading && (
        <div className="glass-card rounded-2xl p-12 text-center text-sm text-slate-500 shrink-0">指数支撑压力数据加载中…</div>
      )}
      {!data && !isLoading && (
        <div className="glass-card rounded-2xl p-6 shrink-0">
          <EmptyState text="指数支撑压力数据暂不可用" hint="请检查数据服务与指数日线落盘；页面不会以 0 或空数组绘制占位图形" />
        </div>
      )}

      {data && (
        <>
          <div className="glass-card rounded-2xl p-4 shrink-0">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div className="flex items-center gap-2">
                {(Object.keys(TIMEFRAME_LABELS) as TimeframeKey[]).map((key) => (
                  <button
                    key={key}
                    type="button"
                    onClick={() => setTimeframe(key)}
                    className={`px-3 py-1.5 rounded-lg text-xs font-semibold transition-colors ${
                      timeframe === key
                        ? 'bg-brand-500 text-white shadow-sm'
                        : 'bg-slate-100 text-slate-600 hover:bg-slate-200'
                    }`}
                  >
                    {TIMEFRAME_LABELS[key]}
                  </button>
                ))}
                <span className="text-[11px] text-slate-400 ml-1">日线与周线独立计算，不混用点位</span>
              </div>
              <button
                type="button"
                onClick={() => setEnabled(DEFAULT_METHODS)}
                className="text-[11px] text-slate-400 hover:text-slate-600 underline underline-offset-2"
              >
                重置默认图层
              </button>
            </div>
            <div className="flex flex-wrap gap-x-6 gap-y-2 mt-3">
              {METHOD_GROUPS.map((group) => (
                <div key={group.title} className="flex items-center gap-2">
                  <span className="text-[11px] font-semibold text-slate-400">{group.title}</span>
                  {group.methods.map((method) => (
                    <button
                      key={method}
                      type="button"
                      onClick={() => toggleMethod(method)}
                      title={METHOD_LABELS[method]}
                      className={`px-2.5 py-1 rounded-full text-[11px] font-medium border transition-colors ${
                        enabled[method]
                          ? 'bg-brand-50 border-brand-200 text-brand-700'
                          : 'bg-white border-slate-200 text-slate-400 hover:text-slate-600'
                      }`}
                    >
                      {METHOD_LABELS[method]}
                    </button>
                  ))}
                </div>
              ))}
            </div>
          </div>

          {/* 三个指数共用一个大容器滚动，图层面板留在容器外常驻可见 */}
          <div className="mt-4 flex-1 min-h-0 overflow-y-auto sr-panel-scroll sr-index-scroll pr-1">
            {readyIndices.map((index) => (
              <IndexCard key={`${index.code}-${timeframe}`} index={index} timeframe={timeframe} enabled={enabled} />
            ))}
            {readyIndices.length === 0 && (
              <div className="glass-card rounded-2xl p-6">
                <EmptyState text={`当前无${TIMEFRAME_LABELS[timeframe]}可用数据`} hint="请检查三只指数的日线落盘是否完整" />
              </div>
            )}

            </div>
        </>
      )}
    </div>
  );
}

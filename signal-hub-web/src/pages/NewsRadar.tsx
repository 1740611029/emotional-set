/**
 * 消息雷达页（2026-12-07 新增）。
 *
 * 定位：只看「会影响股市」的国内外消息，不播报涨跌、不做层级分类、不打板块标签。
 * 数据来自 `data/news-radar.json`（由 pipeline/news_radar.py 抓取并筛选），
 * 页面只读 `/api/news-radar`，不生成、不补造任何消息。
 *
 * 约束：
 * - 抓不到就写抓不到：源状态区如实列出每个源的成败与通路（代理/直连）；
 * - 重要度只用于排序与置顶标记，不作为分类维度；
 * - 公司日常公告可一键隐藏（后端 rank 分级 + 前端开关双重控制）；
 * - 页面不抓取，只展示产物；产物由抓取任务更新（见页面底部说明）。
 */
import { useCallback, useEffect, useMemo, useState } from 'react';
import { usePageMeta } from '../data/PageMetaProvider';
import { RadarIcon } from '../components/icons';
import { CollapseChevron, EmptyState, Notice } from '../components/ui';

interface NewsItem {
  id: string;
  title: string;
  summary: string;
  url: string;
  source: string;
  source_key: string;
  source_name: string;
  source_kind: string;
  region: string;
  published_at: string;
  rank: number;
  /** S=置顶（规则变化/龙头预期突变） A=重要 B=公告级 */
  level: string;
  notice: string | null;
  /** 英文条目的机器译文（原文仍然保留在 title / summary，页面不拿译文覆盖原文） */
  title_zh?: string | null;
  summary_zh?: string | null;
}

interface SourceStatus {
  key: string;
  name: string;
  region: string;
  kind: string;
  ok: boolean;
  count: number;
  route: string;
  error: string | null;
  /** 代理未启动导致的跳过原因；有值时是「未抓取」而非「抓取失败」，不按报错展示 */
  skip_reason?: string | null;
}

interface Payload {
  status: string;
  message?: string;
  as_of?: string;
  proxy?: { available: boolean; endpoint: string };
  /** 海外源整体状态：skipped=因代理跳过数，failed=抓取失败数，reason=跳过原因 */
  overseas?: { skipped: number; failed: number; ok: number; reason: string | null };
  stats?: { fetched: number; kept: number; dropped: number; top: number; keep_hours: number };
  translate?: { route: string; translated: number; pending: number; error: string | null };
  sources?: SourceStatus[];
  total?: number;
  items?: NewsItem[];
}

type RegionKey = 'all' | 'overseas' | 'domestic';
type LevelKey = 'all' | 'top' | 'no-notice';

const REGION_OPTIONS: { key: RegionKey; label: string }[] = [
  { key: 'all', label: '全部' },
  { key: 'overseas', label: '海外' },
  { key: 'domestic', label: '国内' },
];

const LEVEL_OPTIONS: { key: LevelKey; label: string; hint: string }[] = [
  { key: 'all', label: '全部', hint: '含公司日常公告' },
  { key: 'top', label: '只看置顶', hint: '规则变化 / 龙头预期突变 / 硬事件' },
  { key: 'no-notice', label: '去掉公告', hint: '隐藏回购、增持、中标等日常公告' },
];

/** 分级标签：S 置顶 / A 重要 / B 公告级（只表态，不做过滤口径之外的解释） */
const LEVEL_META: Record<string, { tag: string; hint: string; cls: string }> = {
  S: { tag: 'S', hint: '置顶：规则变化、龙头预期突变、硬事件', cls: 'bg-coral-500 text-white' },
  A: { tag: 'A', hint: '重要：政策、监管、产业与价格供需事件', cls: 'bg-ocean-100 text-ocean-700' },
  B: { tag: 'B', hint: '公告级：公司日常公告（回购、增持、中标等）', cls: 'bg-slate-100 text-slate-500' },
};

const KIND_LABEL: Record<string, string> = { official: '官方', company: '公司', media: '媒体' };
const KIND_CLASS: Record<string, string> = {
  official: 'bg-ocean-50 text-ocean-700',
  company: 'bg-brand-50 text-brand-700',
  media: 'bg-slate-100 text-slate-600',
};

/** 只读产物接口；60 秒轮询（产物由抓取任务更新，页面不触发抓取）。 */
function useRadar() {
  const [data, setData] = useState<Payload | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [nonce, setNonce] = useState(0);
  const reload = useCallback(() => setNonce((n) => n + 1), []);

  useEffect(() => {
    let alive = true;
    let timer: number | undefined;
    const load = async () => {
      try {
        const res = await fetch('/api/news-radar?limit=200&min_rank=1', {
          cache: 'no-store',
          headers: { Accept: 'application/json' },
        });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const json = (await res.json()) as Payload;
        if (!alive) return;
        setData(json);
        setError(null);
      } catch (err) {
        if (alive) setError((err as Error).message || '请求失败');
      } finally {
        if (alive) {
          setLoading(false);
          timer = window.setTimeout(load, 60_000);
        }
      }
    };
    setLoading(true);
    void load();
    return () => {
      alive = false;
      if (timer) window.clearTimeout(timer);
    };
  }, [nonce]);

  return { data, error, loading, reload };
}

function Badge({ text, className }: { text: string; className: string }) {
  return (
    <span className={`inline-flex items-center rounded px-1.5 py-0.5 text-[10px] font-medium ${className}`}>
      {text}
    </span>
  );
}

export function NewsRadar() {
  const { data, error, loading, reload } = useRadar();
  const [region, setRegion] = useState<RegionKey>('all');
  const [level, setLevel] = useState<LevelKey>('no-notice');
  const [keyword, setKeyword] = useState('');
  const [sourcesOpen, setSourcesOpen] = useState(false);

  const items = useMemo(() => {
    const rows = data?.items ?? [];
    const word = keyword.trim().toLowerCase();
    return rows.filter((row) => {
      if (region !== 'all' && row.region !== region) return false;
      if (level === 'top' && row.rank !== 3) return false;
      if (level === 'no-notice' && row.notice) return false;
      if (word) {
        const text = `${row.title} ${row.summary} ${row.source}`.toLowerCase();
        if (!text.includes(word)) return false;
      }
      return true;
    });
  }, [data, region, level, keyword]);

  const okCount = data?.sources?.filter((s) => s.ok).length ?? 0;
  const sourceCount = data?.sources?.length ?? 0;
  const topCount = data?.items?.filter((row) => row.rank === 3).length ?? 0;
  const proxyOk = data?.proxy?.available ?? false;

  usePageMeta({
    icon: RadarIcon,
    gradientClass: 'from-ocean-300 to-brand-400',
    subtitle: '国内外会影响股市的消息（只读产物，不参与信号计算）',
    asOf: data?.as_of
      ? {
        text: `产物更新 ${data.as_of}${proxyOk ? '' : ' · 海外源未更新（见提示）'}`,
      }
      : { text: loading ? '加载中…' : '--' },
    stats: data?.stats
      ? [
        { label: '源', value: `${okCount}/${sourceCount}` },
        { label: '保留', value: `${data.stats.kept} 条` },
        { label: '置顶', value: `${data.stats.top} 条` },
      ]
      : undefined,
    refresh: { label: '刷新', busyLabel: '刷新中', busy: loading, onRefresh: reload },
  });

  return (
    <div className="p-8 space-y-5 w-full">
      {error && (
        <Notice tone="warn">
          读取产物失败：{error}。页面只读产物，不自行抓取；请确认服务运行且产物已生成。
        </Notice>
      )}

      {data?.status === 'preparing' && (
        <Notice tone="info">
          {data.message ?? '消息产物尚未生成。'}
          <br />
          在项目根目录执行：<code className="mx-1 rounded bg-white/70 px-1">python -m pipeline.news_radar</code>
          （需代理已开启）。
        </Notice>
      )}

      {!proxyOk && data?.status === 'ok' && (
        <Notice tone="info">
          <b>海外源无法更新</b>（国内源正常）。原因：{data.overseas?.reason ?? `本机代理（${data.proxy?.endpoint}）未启动，需代理的海外源本轮未抓取`}。
          本地启动代理后，下一轮抓取自动补齐，无需手动操作。此为正常提示，不代表抓取失败。
        </Notice>
      )}

      {/* 状态条 */}
      {data?.status === 'ok' && (
        <div className="glass-card rounded-2xl p-4 flex flex-wrap items-center gap-x-6 gap-y-2 text-xs text-slate-500">
          <span>
            抓取 <b className="text-slate-700 tabular-nums">{data.stats?.fetched ?? 0}</b> 条，保留{' '}
            <b className="text-slate-700 tabular-nums">{data.stats?.kept ?? 0}</b> 条（
            {data.stats?.keep_hours ?? 48} 小时窗口）
          </span>
          <span>
            置顶 <b className="text-coral-600 tabular-nums">{topCount}</b> 条
          </span>
          <span>
            源 <b className="text-slate-700 tabular-nums">{okCount}/{sourceCount}</b> 可用
          </span>
          <span className={proxyOk ? 'text-brand-600' : 'text-slate-400'}>
            {proxyOk ? `代理可用（${data.proxy?.endpoint}）` : '代理未启动 · 海外源未抓'}
          </span>
          {!!data?.translate?.translated && (
            <span>
              英文已译 <b className="text-slate-700 tabular-nums">{data.translate.translated}</b> 条
              {!!data.translate.pending && `（待译 ${data.translate.pending} 条）`}
            </span>
          )}
        </div>
      )}

      {/* 筛选 */}
      <div className="flex flex-wrap items-center gap-3">
        <div className="flex items-center gap-1 rounded-xl border border-slate-100 bg-white/70 p-1">
          {REGION_OPTIONS.map((option) => (
            <button
              key={option.key}
              type="button"
              onClick={() => setRegion(option.key)}
              className={`rounded-lg px-3 py-1 text-xs transition ${region === option.key
                ? 'bg-brand-500 text-white'
                : 'text-slate-500 hover:text-slate-700'}`}
            >
              {option.label}
            </button>
          ))}
        </div>
        <div className="flex items-center gap-1 rounded-xl border border-slate-100 bg-white/70 p-1">
          {LEVEL_OPTIONS.map((option) => (
            <button
              key={option.key}
              type="button"
              title={option.hint}
              onClick={() => setLevel(option.key)}
              className={`rounded-lg px-3 py-1 text-xs transition ${level === option.key
                ? 'bg-ocean-500 text-white'
                : 'text-slate-500 hover:text-slate-700'}`}
            >
              {option.label}
            </button>
          ))}
        </div>
        <input
          value={keyword}
          onChange={(event) => setKeyword(event.target.value)}
          placeholder="搜关键词：英伟达 / 出口管制 / 政治局"
          className="flex-1 min-w-[220px] rounded-xl border border-slate-100 bg-white/70 px-3 py-1.5 text-xs text-slate-600 outline-none focus:border-brand-300"
        />
        <span className="text-xs text-slate-400 tabular-nums">显示 {items.length} 条</span>
      </div>

      {/* 列表 */}
      <div className="glass-card rounded-2xl p-5">
        {items.length === 0 ? (
          <EmptyState
            text={loading ? '加载中…' : '当前筛选下没有消息'}
            hint={loading ? undefined : '可切换「全部」或放宽关键词'}
          />
        ) : (
          <ul className="divide-y divide-slate-50">
            {items.map((row) => {
              const zhTitle = row.title_zh?.trim() || '';
              const zhSummary = row.summary_zh?.trim() || '';
              const primary = zhTitle || row.title;
              const secondary = zhTitle ? row.title : '';
              const body = zhSummary || (!zhTitle ? row.summary : '');
              return (
              <li key={row.id} className="py-3 flex gap-3">
                <div
                  className={`mt-1 w-1 shrink-0 rounded-full ${row.rank === 3 ? 'bg-coral-400' : 'bg-slate-100'}`}
                />
                <span className="text-xs text-slate-400 tabular-nums shrink-0 w-[86px] pt-0.5">
                  {row.published_at}
                </span>
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-2 flex-wrap">
                    {(() => {
                      const meta = LEVEL_META[row.level] ?? LEVEL_META.B;
                      return (
                        <span
                          title={meta.hint}
                          className={`inline-flex h-4 w-4 items-center justify-center rounded text-[10px] font-bold ${meta.cls}`}
                        >
                          {meta.tag}
                        </span>
                      );
                    })()}
                    <Badge
                      text={KIND_LABEL[row.source_kind] ?? row.source_kind}
                      className={KIND_CLASS[row.source_kind] ?? 'bg-slate-100 text-slate-600'}
                    />
                    <span className="text-xs text-slate-400">{row.source}</span>
                    <span className="text-xs text-slate-300">
                      {row.region === 'overseas' ? '海外' : '国内'}
                    </span>
                  </div>
                  <a
                    href={row.url || undefined}
                    target="_blank"
                    rel="noreferrer"
                    className={`mt-1 block text-sm leading-relaxed ${row.url ? 'text-slate-700 hover:text-brand-600' : 'text-slate-700 cursor-default'}`}
                  >
                    {primary}
                  </a>
                  {secondary && (
                    <p className="mt-0.5 text-[11px] text-slate-300 leading-relaxed line-clamp-2">{secondary}</p>
                  )}
                  {body && body !== primary && (
                    <p className="mt-1 text-xs text-slate-400 leading-relaxed line-clamp-2">{body}</p>
                  )}
                </div>
              </li>
              );
            })}
          </ul>
        )}
      </div>

      {/* 源状态 */}
      <div className="glass-card rounded-2xl p-5">
        <button
          type="button"
          onClick={() => setSourcesOpen((open) => !open)}
          className="flex w-full items-center gap-2 text-sm font-semibold text-slate-700"
        >
          <CollapseChevron open={sourcesOpen} />
          消息源状态（{okCount}/{sourceCount} 可用）
        </button>
        {sourcesOpen && (
          <div className="mt-3 grid gap-1.5 sm:grid-cols-2">
            {(data?.sources ?? []).map((source) => (
              <div
                key={source.key}
                className="flex items-baseline justify-between gap-2 rounded-lg bg-slate-50/70 px-3 py-1.5 text-xs"
              >
                <span className="text-slate-600 truncate">{source.name}</span>
                <span className={`tabular-nums shrink-0 ${source.ok || source.skip_reason ? 'text-slate-500' : 'text-coral-600'}`}>
                  {source.ok
                    ? `${source.count} 条 · ${source.route}`
                    : source.skip_reason
                      ? `未抓取 · ${source.skip_reason}`
                      : (source.error ?? '失败')}
                </span>
              </div>
            ))}
          </div>
        )}
      </div>

      <p className="text-xs text-slate-400 leading-relaxed">
        口径：只收「可能影响股市」的消息（政策与规则变化、产业链关键公司的业绩与事件、价格与供需突变、
        跨境管制、宏观数据与货币动作），不含涨跌播报、盘面点评与娱乐社会新闻。
        海外源经本机代理抓取，代理不可用时只保留国内源并在上方标注，不会把「没抓到」当成「没消息」。
        英文条目的中文译文由机器翻译生成（Bing 翻译），只作快速浏览用，原文随条目保留、以链接原文为准。
        消息原文以链接为准，本页只做筛选与时间排序，不构成投资建议。
      </p>
    </div>
  );
}
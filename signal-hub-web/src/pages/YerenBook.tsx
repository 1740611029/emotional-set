/**
 * 野人交易心法（/yeren-book）：把「全能的野人」微博头条文章整理成一本书的阅读页。
 *
 * 数据来自 /api/yeren-book（data/yeren-book.json 人工整理书稿，按 mtime 缓存）：
 * - 左侧「章 → 小节」两级目录（如 第一章 → 1.1 / 1.2 / 1.3 / 1.4），点击小节平滑定位；
 * - 右侧正文按原文顺序连续呈现，按 block 类型排版（heading/paragraph/formula/tip/list/table/image），忠实原文不删减；
 * - 底部提供「上一节 / 下一节」跳转，滚动时目录高亮跟随当前小节。
 *
 * 纯展示页：不生成/不推算任何行情或交易数据，不参与任何信号计算。
 */
import { useEffect, useMemo, useState } from 'react';
import type { ReactNode } from 'react';
import { CollapseChevron, EmptyState, Notice } from '../components/ui';
import { BookIcon } from '../components/icons';
import { useYerenBook } from '../hooks/useYerenBook';
import { usePageMeta } from '../data/PageMetaProvider';
import type { BookBlock, BookChapter, BookSection } from '../data/types';

/** 把 marks 片段包成样式高亮：只套样式、不改文字；marks 不是原文子串时自动忽略 */
function renderMarked(text: string, marks?: string[]): ReactNode {
  const valid = (marks ?? [])
    .filter((mark) => mark && text.includes(mark))
    .sort((a, b) => b.length - a.length);
  if (valid.length === 0) return text;
  const pattern = new RegExp(valid.map((m) => m.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|'), 'g');
  const parts: ReactNode[] = [];
  let last = 0;
  let match: RegExpExecArray | null;
  let key = 0;
  while ((match = pattern.exec(text)) !== null) {
    if (match.index > last) parts.push(text.slice(last, match.index));
    parts.push(
      <mark
        key={key++}
        className="rounded bg-amber-100/80 px-0.5 font-medium text-slate-900 decoration-amber-300 decoration-2 underline-offset-2"
      >
        {match[0]}
      </mark>,
    );
    last = match.index + match[0].length;
  }
  if (last < text.length) parts.push(text.slice(last));
  return parts;
}

/** 单个正文块渲染：按类型走不同排版，忠实原文、不改写内容 */
function Block({ block }: { block: BookBlock }) {
  switch (block.type) {
    case 'heading': {
      const isSub = block.level === 4;
      return isSub
        ? <h4 className="mb-2 mt-5 border-l-2 border-brand-200 pl-2.5 text-[15px] font-semibold leading-snug text-slate-600 first:mt-0">{renderMarked(block.text, block.marks)}</h4>
        : <h3 className="mb-2.5 mt-6 border-l-[3px] border-brand-300 pl-3 text-base font-semibold leading-snug text-slate-700 first:mt-0">{renderMarked(block.text, block.marks)}</h3>;
    }
    case 'paragraph':
      return <p className="mb-4 text-[15px] leading-[1.9] tracking-wide text-slate-700">{renderMarked(block.text, block.marks)}</p>;
    case 'formula':
      return (
        <div className="my-5 rounded-xl border border-brand-100 bg-brand-50/70 px-5 py-4 text-center">
          <p className="text-[15px] font-semibold leading-relaxed tracking-wide text-brand-700">{renderMarked(block.text, block.marks)}</p>
        </div>
      );
    case 'tip':
      return (
        <div className="my-5 rounded-xl border border-mint-200 bg-mint-50/70 px-5 py-4">
          {block.label && (
            <div className="mb-1.5 flex items-center gap-1.5 text-xs font-semibold text-mint-700">
              <span className="inline-block h-1.5 w-1.5 rounded-full bg-mint-500" />
              {block.label}
            </div>
          )}
          <p className="text-[15px] leading-[1.85] text-slate-700">{renderMarked(block.text, block.marks)}</p>
        </div>
      );
    case 'list':
      return (
        <ul className="mb-4 space-y-2.5">
          {block.items.map((item, i) => (
            <li key={i} className="flex gap-2 text-[15px] leading-[1.85] text-slate-700">
              <span className="mt-2 h-1.5 w-1.5 shrink-0 rounded-full bg-brand-300" />
              <span>{renderMarked(item, block.marks)}</span>
            </li>
          ))}
        </ul>
      );
    case 'table':
      return (
        <figure className="my-5 overflow-hidden rounded-xl border border-slate-100">
          {block.caption && (
            <figcaption className="border-b border-slate-100 bg-brand-50/60 px-4 py-2.5 text-center text-sm font-semibold text-brand-700">
              {renderMarked(block.caption, block.marks)}
            </figcaption>
          )}
          <div className="overflow-x-auto">
            <table className="w-full border-collapse text-sm">
              {block.headers.length > 0 && (
                <thead>
                  <tr className="bg-slate-50">
                    {block.headers.map((cell, i) => (
                      <th key={i} className="border-b border-slate-100 px-4 py-2.5 text-left font-semibold text-slate-700">
                        {renderMarked(cell, block.marks)}
                      </th>
                    ))}
                  </tr>
                </thead>
              )}
              <tbody>
                {block.rows.map((row, ri) => (
                  <tr key={ri} className="border-b border-slate-50 last:border-0">
                    {row.map((cell, ci) => (
                      <td
                        key={ci}
                        className={`px-4 py-2.5 align-top leading-relaxed ${ci === 0 ? 'whitespace-nowrap font-medium text-slate-700' : 'text-slate-600'}`}
                      >
                        {renderMarked(cell, block.marks)}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </figure>
      );
    case 'image':
      return (
        <figure className="my-5">
          <img src={block.src} alt={block.caption || '正文配图'} className="mx-auto max-h-[520px] w-auto max-w-full rounded-xl border border-slate-100 shadow-sm" loading="lazy" />
          {block.caption && <figcaption className="mt-2 text-center text-xs text-slate-400">{block.caption}</figcaption>}
        </figure>
      );
    default:
      return null;
  }
}

interface SectionEntry {
  key: string;
  chapter: BookChapter;
  section: BookSection;
}

function SectionReader({ entry }: { entry: SectionEntry }) {
  const { section } = entry;
  // 每节首块即小节标题（如「1.2 悟道真谛…」），只提升其样式，文字与顺序均不动
  const [lead, ...rest] = section.blocks;
  const leadText = lead?.type === 'heading' ? lead.text : `${section.index} ${section.title}`;
  const leadMarks = lead?.type === 'heading' ? lead.marks : undefined;
  // 编号已单独放进左侧徽章，标题只去掉开头的编号前缀，其余文字一字不动
  const titleText = leadText.startsWith(`${section.index} `)
    ? leadText.slice(section.index.length + 1)
    : leadText;
  const body = lead?.type === 'heading' ? rest : section.blocks;

  return (
    <section id={entry.key} className="scroll-mt-4">
      <article className="glass-card overflow-hidden rounded-2xl">
        {/* 小节大标题头：与节内小标题形成明显层级与边界 */}
        <div className="border-b border-brand-100/80 bg-gradient-to-r from-brand-50/90 via-mint-50/60 to-ocean-50/40 px-7 py-4 md:px-9">
          <div className="flex items-center gap-3">
            <span className="shrink-0 rounded-lg bg-brand-500 px-2 py-1 text-sm font-bold text-white shadow-sm shadow-brand-200 tabular-nums">
              {section.index}
            </span>
            <h2 className="text-xl font-bold leading-snug text-slate-800">
              {renderMarked(titleText, leadMarks)}
            </h2>
          </div>
        </div>

        <div className="p-7 md:p-9">
          {section.cover && (
            <img
              src={section.cover}
              alt="原文头图"
              className="mb-6 max-h-[360px] w-full rounded-xl border border-slate-100 object-cover shadow-sm"
            />
          )}

          <div>
            {body.map((block, i) => <Block key={i} block={block} />)}
          </div>

          <div className="mt-6 flex flex-wrap items-center justify-between gap-2 border-t border-slate-100 pt-4 text-xs text-slate-400">
            <span>{section.published_at ? `原文发布于 ${section.published_at}` : ''}</span>
            {section.source_url && (
              <a
                href={section.source_url}
                target="_blank"
                rel="noreferrer"
                className="font-medium text-brand-600 hover:text-brand-700 hover:underline"
              >
                查看微博原文 ↗
              </a>
            )}
          </div>
        </div>
      </article>
    </section>
  );
}

export function YerenBook() {
  const { data, error, isLoading } = useYerenBook();
  const [activeKey, setActiveKey] = useState<string>('');
  /** 章节点折叠状态：key 为章序号，true=收起（默认全部展开） */
  const [collapsedChapters, setCollapsedChapters] = useState<Record<number, boolean>>({});

  const chapters: BookChapter[] = data?.chapters ?? [];
  const entries: SectionEntry[] = useMemo(
    () => chapters.flatMap((chapter) =>
      chapter.sections.map((section) => ({
        key: `sec-${chapter.index}-${section.index}`,
        chapter,
        section,
      })),
    ),
    [chapters],
  );
  const activePos = entries.findIndex((e) => e.key === activeKey);
  const currentPos = activePos >= 0 ? activePos : 0;
  const sectionCount = entries.length;

  usePageMeta({
    icon: BookIcon,
    gradientClass: 'from-brand-400 to-mint-400',
    subtitle: data ? `${data.subtitle} · 共 ${chapters.length} 章 ${sectionCount} 节` : '把野人的微博头条文章整理成一本书',
    asOf: data?.updated_at ? { text: `更新于 ${data.updated_at}` } : null,
    stats: data ? [
      { label: '收录小节', value: `${sectionCount} 节` },
      { label: '作者', value: data.author },
    ] : undefined,
  });

  const jumpTo = (key: string) => {
    setActiveKey(key);
    // 目录项被折叠时，跳转前自动展开所属章
    const entry = entries.find((item) => item.key === key);
    if (entry) {
      setCollapsedChapters((prev) => (prev[entry.chapter.index] ? { ...prev, [entry.chapter.index]: false } : prev));
    }
    document.getElementById(key)?.scrollIntoView({ behavior: 'smooth', block: 'start' });
  };

  // 滚动时让目录高亮跟随当前阅读到的小节
  useEffect(() => {
    const scroller = document.querySelector('main .overflow-y-auto');
    if (!scroller || entries.length === 0) return;
    let raf = 0;
    const onScroll = () => {
      if (raf) return;
      raf = window.requestAnimationFrame(() => {
        raf = 0;
        const top = scroller.getBoundingClientRect().top;
        let current = entries[0].key;
        for (const entry of entries) {
          const el = document.getElementById(entry.key);
          if (el && el.getBoundingClientRect().top - top <= 80) current = entry.key;
        }
        setActiveKey(current);
      });
    };
    scroller.addEventListener('scroll', onScroll, { passive: true });
    return () => {
      scroller.removeEventListener('scroll', onScroll);
      if (raf) window.cancelAnimationFrame(raf);
    };
  }, [entries]);

  const coverChar = useMemo(() => data?.title?.slice(0, 1) || '书', [data?.title]);

  return (
    <div className="p-6">
      {error && (
        <div className="mb-5">
          <Notice tone="warn">
            书稿加载失败：{error}。{data ? '当前保留最近一次成功数据。' : '暂无可展示数据，请稍后重试。'}
          </Notice>
        </div>
      )}

      {isLoading && !data && (
        <div className="glass-card rounded-2xl p-12 text-center text-sm text-slate-500">书稿加载中…</div>
      )}

      {!isLoading && !data && !error && (
        <div className="glass-card rounded-2xl p-6">
          <EmptyState text="暂无书稿数据" hint="书稿由人工整理微博头条文章后放入 data/yeren-book.json" />
        </div>
      )}

      {data && (
        <>
          {/* 封面区 */}
          <div className="glass-card mb-5 overflow-hidden rounded-2xl">
            <div className="flex flex-col gap-5 bg-gradient-to-br from-brand-50 via-mint-50 to-ocean-50 p-6 sm:flex-row sm:items-center">
              <div className="flex h-24 w-20 shrink-0 items-center justify-center rounded-lg bg-gradient-to-br from-brand-500 to-mint-500 text-4xl font-bold text-white shadow-lg shadow-brand-200/60">
                {coverChar}
              </div>
              <div className="min-w-0">
                <h1 className="text-2xl font-bold tracking-wide text-slate-800">{data.title}</h1>
                <p className="mt-1 text-sm text-slate-500">{data.author} · {data.subtitle}</p>
                <p className="mt-3 text-xs leading-relaxed text-slate-400">{data.source_note}</p>
              </div>
            </div>
          </div>

          {entries.length === 0 ? (
            <div className="glass-card rounded-2xl p-6">
              <EmptyState text="书稿暂无小节" hint="后续在 data/yeren-book.json 对应章节的 sections 中追加即可" />
            </div>
          ) : (
            <div className="flex flex-col gap-5 lg:flex-row">
              {/* 两级目录：章 → 小节 */}
              <aside className="glass-card h-fit shrink-0 rounded-2xl p-4 lg:sticky lg:top-0 lg:w-60">
                <div className="mb-3 flex items-center gap-2 px-1">
                  <BookIcon className="h-4 w-4 text-brand-500" />
                  <span className="text-sm font-semibold text-slate-700">目录</span>
                  <span className="ml-auto text-xs text-slate-400">{sectionCount} 节</span>
                </div>
                <nav className="space-y-2">
                  {chapters.map((chapter) => {
                    const collapsed = !!collapsedChapters[chapter.index];
                    return (
                      <div key={chapter.index}>
                        <button
                          type="button"
                          onClick={() => setCollapsedChapters((prev) => ({ ...prev, [chapter.index]: !prev[chapter.index] }))}
                          aria-expanded={!collapsed}
                          className="flex w-full items-center gap-1 rounded-lg px-1.5 py-1.5 text-left text-xs font-semibold tracking-wide text-slate-600 transition-colors hover:bg-brand-50/60"
                        >
                          <CollapseChevron open={!collapsed} className="h-3.5 w-3.5" />
                          <span>{chapter.title}</span>
                          <span className="ml-auto text-[11px] font-normal text-slate-400 tabular-nums">
                            {chapter.sections.length} 节
                          </span>
                        </button>
                        {!collapsed && (
                          <div className="mt-1 space-y-0.5 pl-1">
                            {chapter.sections.map((section) => {
                              const key = `sec-${chapter.index}-${section.index}`;
                              const active = key === (activeKey || entries[0].key);
                              return (
                                <button
                                  key={key}
                                  type="button"
                                  onClick={() => jumpTo(key)}
                                  className={`flex w-full items-start gap-2 rounded-lg px-2.5 py-2 text-left text-sm transition-colors ${
                                    active
                                      ? 'bg-brand-50 font-medium text-brand-700'
                                      : 'text-slate-600 hover:bg-brand-50/60'
                                  }`}
                                >
                                  <span className={`mt-0.5 shrink-0 tabular-nums ${active ? 'text-brand-600' : 'text-slate-400'}`}>
                                    {section.index}
                                  </span>
                                  <span className="leading-snug">{section.title}</span>
                                </button>
                              );
                            })}
                          </div>
                        )}
                      </div>
                    );
                  })}
                </nav>
              </aside>

              {/* 正文：按原文顺序逐节呈现，每节独立卡片、边界清晰 */}
              <div className="min-w-0 flex-1">
                <div className="space-y-5">
                  {entries.map((entry) => (
                    <SectionReader key={entry.key} entry={entry} />
                  ))}
                </div>
                <p className="mt-5 text-xs text-slate-300">共 {chapters.length} 章 {sectionCount} 节 · 本书仅作学习整理，不构成任何投资建议</p>

                {/* 小节翻页 */}
                <div className="mt-5 flex items-center justify-between gap-3">
                  <button
                    type="button"
                    disabled={currentPos <= 0}
                    onClick={() => jumpTo(entries[currentPos - 1].key)}
                    className="rounded-lg border border-slate-100 bg-white px-4 py-2 text-sm font-medium text-slate-600 transition-colors hover:border-brand-200 hover:text-brand-700 disabled:cursor-not-allowed disabled:opacity-40"
                  >
                    ← 上一节
                  </button>
                  <span className="text-xs text-slate-400 tabular-nums">{entries[currentPos]?.section.index ?? ''} · {currentPos + 1} / {sectionCount}</span>
                  <button
                    type="button"
                    disabled={currentPos >= sectionCount - 1}
                    onClick={() => jumpTo(entries[currentPos + 1].key)}
                    className="rounded-lg border border-slate-100 bg-white px-4 py-2 text-sm font-medium text-slate-600 transition-colors hover:border-brand-200 hover:text-brand-700 disabled:cursor-not-allowed disabled:opacity-40"
                  >
                    下一节 →
                  </button>
                </div>
              </div>
            </div>
          )}
        </>
      )}
    </div>
  );
}

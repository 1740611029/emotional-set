/**
 * 【全能的野人_】微博转录发文 —— 采集脚本
 *
 * 数据源：新浪新闻聚合页 https://www.sina.cn/media/2789835703
 *   - 微博官方 m.weibo.cn/api 裸请求返回 432 反爬（2026-12-17 实测），故走新浪聚合页
 *   - 该页服务端渲染静态 HTML，每条 = <a class="post-link" href="/news/detail/{mid}.html">
 *     内含 <div class="time"> + <div class="post-text">，实测 100/100 可解析
 *   - 内容定位：该账号把博主抖音口播转成文字发微博（本人会删技术视频，第三方转录保存），
 *     按项目约定视为「本人原声转录稿」，非本人微博账号
 *
 * 逻辑（与同花顺 collect.js 同构）：
 *   1. 纯 HTTP 抓聚合页，正则解析卡片，按 mid 去重，只追加新发文
 *   2. 独立落盘（不与同花顺共写 posts.json，避免两脚本并发覆盖）：
 *        data/posts.json + 根目录【全能的野人】微博发文.md
 *   3. 保留最近 N 天；并发锁防计划任务与手动刷新撞车
 *
 * 零第三方依赖（Node 18+ 自带 fetch）
 */

const fs = require('fs');
const path = require('path');
const { spawnSync } = require('child_process');

// ---------- 路径与常量 ----------
const SCRIPT_DIR = __dirname;
const WORKSPACE = path.resolve(SCRIPT_DIR, '..');
const MD_PATH = path.join(WORKSPACE, '【全能的野人】微博发文.md');
const DATA_DIR = path.join(SCRIPT_DIR, 'data');
const POSTS_FILE = path.join(DATA_DIR, 'posts.json');
const STATE_FILE = path.join(DATA_DIR, 'state.json');
const LOG_DIR = path.join(SCRIPT_DIR, 'logs');
const LOG_FILE = path.join(LOG_DIR, 'run.log');
const LOCK_FILE = path.join(DATA_DIR, 'run.lock');

const TOAST_APP_ID = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe';

const AUTHOR = '全能的野人_';
// 同一转载博主的三个微博号：合并采集，正文相同的发文去重只留一条（主号优先）
const SOURCES = [
  { uid: '2789835703', name: '全能的野人_' },
  { uid: '2994547984', name: '炒饭加火腿_' },
  { uid: '2322703624', name: '全能的野人之天赋异禀·' },
];
const UID = SOURCES[0].uid;
const HOMEPAGE = `https://www.sina.cn/media/${UID}`;
const PAGE_URL = (uid) => `https://www.sina.cn/media/${uid}`;
const DETAIL_URL = (mid) => `https://www.sina.cn/news/detail/${mid}.html`;
/** 详情页抓取间隔（毫秒）：逐条串行 + 节流，避免触发 432 反爬 */
const DETAIL_DELAY_MS = 1000;
const UA = 'Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.0 Mobile/15E148 Safari/604.1';

/** 手动回填模式：node collect.js --backfill（重抓全部已收录发文的详情页全文） */
const BACKFILL = process.argv.includes('--backfill');

/** 永久保存（2026-12-17 用户确认）：不再按天数清理。retention_days=0 仅为兼容旧前端字段，不代表清理 */
const RETENTION_DAYS = 0;
/** 2026-12-17 改为「永久保存」标记，会触发一次整篇重建以更新 md 头部旧文案 */
const MD_FORMAT_MARK = '- 记录范围：全部历史（永久保存，不自动清理）；三个转载号全部入库（同文不丢弃，页面展示时合并标注来源）';

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// ---------- 工具函数 ----------
function ensureDirs() {
  for (const d of [DATA_DIR, LOG_DIR]) {
    if (!fs.existsSync(d)) fs.mkdirSync(d, { recursive: true });
  }
}

function log(msg) {
  const line = `[${cnNow()}] ${msg}`;
  try {
    ensureDirs();
    fs.appendFileSync(LOG_FILE, line + '\n', 'utf8');
  } catch (e) { /* 日志失败不影响主流程 */ }
  console.log(line);
}

function readJSON(file, fallback) {
  try {
    if (!fs.existsSync(file)) return fallback;
    return JSON.parse(fs.readFileSync(file, 'utf8').replace(/^\uFEFF/, ''));
  } catch (e) {
    log(`读取 ${path.basename(file)} 失败：${e.message}`);
    return fallback;
  }
}

function writeJSON(file, data) {
  const tmp = file + '.tmp';
  fs.writeFileSync(tmp, JSON.stringify(data, null, 2), 'utf8');
  fs.renameSync(tmp, file);
}

/** 毫秒时间戳 → 北京时间 {date:'2026-11-10', time:'14:35', full:'...'} */
function toCN(ms) {
  const d = new Date(Number(ms) + 8 * 3600 * 1000);
  const p = (n) => String(n).padStart(2, '0');
  const date = `${d.getUTCFullYear()}-${p(d.getUTCMonth() + 1)}-${p(d.getUTCDate())}`;
  const time = `${p(d.getUTCHours())}:${p(d.getUTCMinutes())}`;
  return { date, time, full: `${date} ${time}:${p(d.getUTCSeconds())}` };
}

function cnNow() { return toCN(Date.now()).full; }

function cutoffDateCN() {
  return toCN(Date.now() - (RETENTION_DAYS - 1) * 86400000).date;
}

/** "YYYY-MM-DD HH:mm"（北京时间字符串）→ 毫秒时间戳 */
function cnStrToMs(s) {
  const m = /^(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2})$/.exec(s || '');
  if (!m) return 0;
  // Date.UTC 按 UTC 解释各字段，再减 8h 得到对应的真实毫秒时间戳
  return Date.UTC(+m[1], +m[2] - 1, +m[3], +m[4], +m[5]) - 8 * 3600 * 1000;
}

// ---------- HTML 解析 ----------
function htmlDecode(s) {
  return String(s)
    .replace(/&nbsp;/g, ' ')
    .replace(/&amp;/g, '&')
    .replace(/&lt;/g, '<')
    .replace(/&gt;/g, '>')
    .replace(/&quot;/g, '"')
    .replace(/&#39;/g, "'")
    .replace(/&#(\d+);/g, (_, d) => String.fromCodePoint(Number(d)));
}

/**
 * 解析聚合页 HTML。
 * 卡片： <a class="post-link" href="/news/detail/{mid}.html"> ... <div class="time">2026-12-17 13:03<span...> ... <div class="post-text">正文</div> ... </a>
 */
function parsePage(html, uid) {
  const out = [];
  // 用 post-link 的 href 分块，mid 即原生唯一 ID
  const re = /<a class="post-link" href="\/news\/detail\/(\d+)\.html">([\s\S]*?)<\/a>/g;
  let m;
  while ((m = re.exec(html)) !== null) {
    const mid = m[1];
    const block = m[2];
    const tm = /<div class="time">(\d{4}-\d{2}-\d{2} \d{2}:\d{2})/.exec(block);
    const pm = /<div class="post-text">([\s\S]*?)<\/div>/.exec(block);
    if (!tm || !pm) continue;
    const rawText = htmlDecode(pm[1].replace(/<br\s*\/?>/gi, '\n').replace(/<[^>]+>/g, ''))
      .replace(/\u200b/g, '') // 微博正文尾部常见的零宽空格
      .trim();
    const ctime = cnStrToMs(tm[1]);
    const cn = toCN(ctime);
    out.push({
      id: `wb_${mid}`,
      ctime,
      ctime_str: tm[1],
      date: cn.date,
      time: cn.time,
      text: rawText,
      stocks: [],          // 微博转录稿无个股标签（同花顺本源才有）
      images: 0,
      image_urls: [],
      url: `https://www.sina.cn/news/detail/${mid}.html`,
      uid: uid || '',
    });
  }
  return out;
}

// ---------- 详情页全文 ----------
// 聚合页列表的 post-text 只是摘要（约 140 字后截断），全文在详情页
// <article class="article-content"><p>…</p></article> 内（2026-12-17 实测）。
/** 从详情页 article-content 提取正文段落 */
function extractDetailText(html) {
  const am = /<article[^>]*class="article-content"[^>]*>([\s\S]*?)<\/article>/.exec(html);
  if (!am) return '';
  const inner = am[1].replace(/<div[^>]*class="publish-info"[^>]*>[\s\S]*?<\/div>/gi, '');
  const paras = [];
  const pw = /<p[^>]*>([\s\S]*?)<\/p>/gi;
  let pm;
  while ((pm = pw.exec(inner)) !== null) {
    const t = htmlDecode(pm[1].replace(/<br\s*\/?>/gi, '\n').replace(/<[^>]+>/g, ''))
      .replace(/\u200b/g, '')
      .replace(/[ \t\u3000\u00a0]+/g, ' ')
      .replace(/\s*\n\s*/g, '\n')
      .trim();
    if (t) paras.push(t);
  }
  return paras.join('\n');
}

/**
 * 提取详情页正文里的配图直链（2026-12-18 新增）。
 * 详情页结构：<div class="image-grid"><img src="http://wx4.sinaimg.cn/...jpg" alt=""></div>
 * 正文可能是「分享图片」这类纯图片帖，图片同样来自 article-content 内。
 */
function extractDetailImages(html) {
  const am = /<article[^>]*class="article-content"[^>]*>([\s\S]*?)<\/article>/.exec(html);
  if (!am) return [];
  const urls = [];
  const im = /<img[^>]*\bsrc="(https?:\/\/[^"]+)"/gi;
  let m;
  while ((m = im.exec(am[1])) !== null) {
    const url = m[1].replace(/&amp;/g, '&').trim();
    if (!/\.(?:jpe?g|png|gif|webp)(?:\?|$)/i.test(url)) continue; // 跳过头像、图标等非正文图片
    if (!urls.includes(url)) urls.push(url);
  }
  return urls;
}

/**
 * 抓一条详情页的正文与配图；失败返回 null（调用方保留列表摘要，不丢数据）。
 * 返回 { text, image_urls }。正文为空但有图时也算成功（纯图片帖）。
 */
async function fetchDetail(mid, attempts = 2, timeoutMs = 15000) {
  for (let i = 1; i <= attempts; i++) {
    try {
      const res = await fetch(DETAIL_URL(mid), {
        headers: { 'user-agent': UA, referer: 'https://www.sina.cn/' },
        redirect: 'follow',
        signal: AbortSignal.timeout(timeoutMs),
      });
      if (res.status === 432) {
        log(`详情页 ${mid} 第 ${i}/${attempts} 次被限流（432）`);
      } else if (!res.ok) {
        log(`详情页 ${mid} 第 ${i}/${attempts} 次 HTTP ${res.status}`);
      } else {
        const html = await res.text();
        const text = extractDetailText(html);
        const image_urls = extractDetailImages(html);
        if (text || image_urls.length) return { text, image_urls };
        log(`详情页 ${mid} 第 ${i}/${attempts} 次未解析到正文或配图`);
      }
    } catch (e) {
      log(`详情页 ${mid} 第 ${i}/${attempts} 次请求失败：${e.message}`);
    }
    if (i < attempts) await sleep(1500);
  }
  return null;
}

// ---------- 抓取 ----------
async function fetchPageOnce(uid, timeoutMs) {
  const res = await fetch(PAGE_URL(uid), {
    headers: { 'user-agent': UA, referer: 'https://www.sina.cn/' },
    redirect: 'follow', // 实测偶发 302，跟随重定向
    signal: AbortSignal.timeout(timeoutMs),
  });
  if (res.status === 432) return { blocked: true };
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const html = await res.text();
  return { html };
}

/** 带重试的抓取 */
async function fetchPage(uid, attempts = 3, timeoutMs = 15000) {
  let lastErr = null;
  for (let i = 1; i <= attempts; i++) {
    try {
      const r = await fetchPageOnce(uid, timeoutMs);
      if (r.blocked) {
        log(`聚合页 ${uid} 第 ${i}/${attempts} 次被限流（432）`);
      } else {
        return r;
      }
    } catch (e) {
      lastErr = e;
      log(`聚合页 ${uid} 第 ${i}/${attempts} 次请求失败：${e.message}`);
    }
    if (i < attempts) await sleep(1500);
  }
  throw lastErr || new Error(`聚合页 ${uid} 连续被限流（432）`);
}

// ---------- Markdown 渲染 ----------
function renderHeader() {
  return [
    `# 【${AUTHOR}】微博转录发文`,
    '',
    `- 转载账号（同一博主的三个微博号，全部入库）：${SOURCES.map((s) => `${s.name}（UID：${s.uid}）`).join('、')}`,
    `- 聚合页：${SOURCES.map((s) => PAGE_URL(s.uid)).join(' ｜ ')}`,
    '- 内容性质：把博主抖音口播转成文字发微博的转录稿（按项目约定视为本人原声来源）',
    '- 记录内容：发布时间（北京时间，精确到分）｜正文原文｜配图直链（如有）',
    MD_FORMAT_MARK,
    '- 数据来源：新浪新闻聚合页自动采集（三个转载号聚合页）；每 10 分钟一次，新发文逐条抓详情页取全文与配图',
    '',
    '> 本文件由脚本自动生成与维护，新发文直接追加在末尾，请勿手工编辑。',
    '',
    '---',
    '',
    '',
  ].join('\n');
}

function renderPostBlock(p) {
  const body = p.text || '（正文为空）';
  const imgs = (p.image_urls || []).length ? `\n\n配图：${p.image_urls.join(' ｜ ')}` : '';
  return `### ${p.time} ｜ 微博转载\n${body}${imgs}\n\n`;
}

function renderFull(posts) {
  const sorted = [...posts].sort((a, b) => a.ctime - b.ctime);
  const out = [renderHeader()];
  let curDate = '';
  for (const p of sorted) {
    if (p.date !== curDate) {
      curDate = p.date;
      out.push(`## ${curDate}\n\n`);
    }
    out.push(renderPostBlock(p));
  }
  return out.join('');
}

function lastDateInMD(text) {
  const matches = [...String(text).matchAll(/^## (\d{4}-\d{2}-\d{2})$/gm)];
  return matches.length ? matches[matches.length - 1][1] : null;
}

function writeMarkdown(posts, fresh) {
  const sortedFresh = [...fresh].sort((a, b) => a.ctime - b.ctime);
  let existing = '';
  try { existing = fs.readFileSync(MD_PATH, 'utf8'); } catch (e) { existing = ''; }

  const lastDate = lastDateInMD(existing);
  const blockCount = (existing.match(/^### /gm) || []).length;
  const needRebuild = !existing
    || !existing.includes(MD_FORMAT_MARK)
    || blockCount !== posts.length
    || (sortedFresh.length > 0 && lastDate && sortedFresh[0].date < lastDate);

  if (needRebuild) {
    fs.writeFileSync(MD_PATH, renderFull(posts), 'utf8');
    return 'rebuild';
  }
  if (!sortedFresh.length) return 'noop';

  let curDate = lastDate;
  let chunk = '';
  for (const p of sortedFresh) {
    if (p.date !== curDate) {
      curDate = p.date;
      chunk += `## ${curDate}\n\n`;
    }
    chunk += renderPostBlock(p);
  }
  fs.appendFileSync(MD_PATH, chunk, 'utf8');
  return 'append';
}

// ---------- 桌面通知 ----------
function escapeXml(s) {
  return String(s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&apos;');
}

function sendDesktopToast(fresh) {
  try {
    const sorted = [...fresh].sort((a, b) => a.ctime - b.ctime);
    const latest = sorted[sorted.length - 1];
    const title = fresh.length === 1 ? '【全能的野人_】微博新发文' : `【全能的野人_】微博新增 ${fresh.length} 条`;
    const plain = (latest.text || '').replace(/\s+/g, ' ').trim();
    const snippet = plain.length > 60 ? `${plain.slice(0, 60)}…` : plain;
    const xml = [
      '<toast duration="short">',
      '<visual><binding template="ToastGeneric">',
      `<text>${escapeXml(title)}</text>`,
      `<text>${escapeXml(latest.ctime_str)} ｜ 微博转录</text>`,
      `<text>${escapeXml(snippet)}</text>`,
      '</binding></visual>',
      '</toast>',
    ].join('');
    const ps = [
      "$ErrorActionPreference='Stop'",
      '[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null',
      '[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null',
      `$appId = '${TOAST_APP_ID}'`,
      "$xml = @'", xml, "'@",
      '$doc = New-Object Windows.Data.Xml.Dom.XmlDocument',
      '$doc.LoadXml($xml)',
      '$toast = New-Object Windows.UI.Notifications.ToastNotification($doc)',
      '[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show($toast)',
      "'TOAST_OK'",
    ].join('\n');
    const encoded = Buffer.from(ps, 'utf16le').toString('base64');
    const r = spawnSync('powershell.exe', [
      '-NoProfile', '-NonInteractive', '-WindowStyle', 'Hidden', '-EncodedCommand', encoded,
    ], { encoding: 'utf8', timeout: 20_000, windowsHide: true });
    const out = String(r.stdout || '').trim();
    if (r.status !== 0 || !out.includes('TOAST_OK')) {
      log(`桌面通知异常：status=${r.status} stdout=${out.slice(0, 160)}`);
      return false;
    }
    return true;
  } catch (e) {
    log(`桌面通知异常：${e.message}`);
    return false;
  }
}

// ---------- 并发锁 ----------
function acquireLock() {
  if (fs.existsSync(LOCK_FILE)) {
    try {
      const age = Date.now() - fs.statSync(LOCK_FILE).mtimeMs;
      if (age < 180000) return false;
    } catch (e) { /* ignore */ }
  }
  fs.writeFileSync(LOCK_FILE, String(process.pid), 'utf8');
  return true;
}

function releaseLock() {
  try { fs.unlinkSync(LOCK_FILE); } catch (e) { /* ignore */ }
}

process.on('exit', () => { releaseLock(); });
process.on('SIGINT', () => { releaseLock(); process.exit(130); });
process.on('uncaughtException', (e) => {
  log(`未捕获异常：${e.message}`);
  releaseLock();
  process.exit(1);
});

// ---------- 去重（大小号同文） ----------
/** 归一化：去掉全部空白与零宽字符 */
function normalizeForDedup(text) {
  return String(text || '').replace(/[\s\u200b]+/g, '');
}

/** "YYYY-MM-DD" + "HH:MM" → 分钟时间戳；解析失败返回 null */
function postTimeMinutes(p) {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(p.date || ''));
  const t = /^(\d{2}):(\d{2})$/.exec(String(p.time || ''));
  if (!m || !t) return null;
  return Date.UTC(+m[1], +m[2] - 1, +m[3], +t[1], +t[2]) / 60000;
}

function isNearTime(a, b, minutes) {
  const ta = postTimeMinutes(a);
  const tb = postTimeMinutes(b);
  if (ta === null || tb === null) return false;
  return Math.abs(ta - tb) <= minutes;
}

/**
 * 判断两条发文是否同文（同一转载博主的多个号转发同一条内容）：
 * 1) 归一化后完全相同：正文 ≥8 字直接判同；极短同文（如纯图片帖「分享图片」）需发布时间差 ≤60 分钟
 * 2) 较短一方（≥30 字）为较长一方的前缀（列表摘要 vs 详情全文）也判同
 */
function isSameContent(a, b) {
  const na = normalizeForDedup(a.text);
  const nb = normalizeForDedup(b.text);
  if (!na || !nb) return false;
  if (na === nb) {
    if (na.length >= 8) return true;
    return isNearTime(a, b, 60);
  }
  const n = Math.min(na.length, nb.length);
  if (n < 30) return false;
  return na.slice(0, n) === nb.slice(0, n);
}

// ---------- 回填：重抓已收录发文的详情页全文 ----------
async function runBackfill(posts) {
  const todo = [...posts].sort((a, b) => a.ctime - b.ctime);
  log(`回填开始：共 ${todo.length} 条，逐条抓详情页全文（间隔 ${DETAIL_DELAY_MS}ms）`);
  let updated = 0;
  let failed = 0;
  let checked = 0;
  for (const p of todo) {
    const mid = String(p.id || '').replace(/^wb_/, '');
    if (!mid) continue;
    const detail = await fetchDetail(mid);
    checked++;
    if (detail) {
      if (detail.text !== p.text || detail.image_urls.length !== (p.image_urls || []).length) updated++;
      p.text = detail.text;
      p.image_urls = detail.image_urls;
      p.images = detail.image_urls.length;
      p.full_text = true;
    } else {
      failed++;
    }
    // 回填耗时可能超过锁的 3 分钟有效期，逐条续期避免计划任务撞车
    try { fs.utimesSync(LOCK_FILE, new Date(), new Date()); } catch (e) { /* ignore */ }
    await sleep(DETAIL_DELAY_MS);
  }
  posts.sort((a, b) => a.ctime - b.ctime);
  fs.writeFileSync(MD_PATH, renderFull(posts), 'utf8');
  writeJSON(POSTS_FILE, {
    meta: { updated_at: cnNow(), retention_days: RETENTION_DAYS, total: posts.length },
    posts,
  });
  log(`回填完成：检查 ${checked} 条，改写 ${updated} 条，失败 ${failed} 条`);
}

// ---------- 主流程 ----------
async function main() {
  ensureDirs();
  if (!acquireLock()) {
    log('上一轮仍在执行，本轮跳过');
    return;
  }

  try {
    const state = readJSON(STATE_FILE, { seen_ids: [] });
    const store = readJSON(POSTS_FILE, { posts: [] });
    const known = new Set(state.seen_ids || []);
    const posts = store.posts || [];

    if (BACKFILL) {
      await runBackfill(posts);
      return;
    }

    // 两个转载号聚合页逐个抓（单源失败不拖垮另一源）
    const parsed = [];
    for (const src of SOURCES) {
      try {
        const { html } = await fetchPage(src.uid, 3);
        if (!html) throw new Error('返回空内容');
        const list = parsePage(html, src.uid);
        log(`聚合页[${src.name}] 解析到 ${list.length} 条`);
        parsed.push(...list);
      } catch (e) {
        log(`聚合页[${src.name}] 抓取失败：${e.message}`);
      }
      await sleep(500);
    }
    if (!parsed.length) {
      log('所有聚合页解析到 0 条，可能被限流或页面结构变更，本轮不改动数据');
      process.exitCode = 1;
      return;
    }

    // 按 mid 去重（微博原生唯一 ID）；同文不再丢弃——三个转载号各自独立入库，
    // 展示层由 blogger.py 合并为一张卡片并标出所有来源号（2026-12-18 用户确认）
    const fresh = [];
    for (const item of parsed) {
      if (!item.id || !item.text) continue;
      if (known.has(item.id)) continue;
      known.add(item.id);
      fresh.push(item);
    }

    // 列表页 post-text 只是摘要（约 140 字截断），新发文逐条抓详情页取全文与配图
    for (const item of fresh) {
      const mid = item.id.replace(/^wb_/, '');
      const detail = await fetchDetail(mid);
      if (detail) {
        item.text = detail.text;
        item.image_urls = detail.image_urls;
        item.images = detail.image_urls.length;
        item.full_text = true;
      } else {
        log(`新发文详情页获取失败，暂存列表摘要：${item.ctime_str}[${item.id}]`);
      }
      await sleep(DETAIL_DELAY_MS);
    }

    if (fresh.length) posts.push(...fresh);

    // 兜底补抓：此前全文获取失败的条目，每轮最多补 3 条（成功后需整篇重建 md）
    let retryUpdated = false;
    const freshIds = new Set(fresh.map((p) => p.id));
    const retryList = posts
      .filter((p) => !freshIds.has(p.id) && p.full_text !== true && (p.full_text_attempts || 0) < 3)
      .sort((a, b) => b.ctime - a.ctime)
      .slice(0, 3);
    for (const p of retryList) {
      const mid = String(p.id || '').replace(/^wb_/, '');
      const detail = mid ? await fetchDetail(mid) : null;
      p.full_text_attempts = (p.full_text_attempts || 0) + 1;
      if (detail) {
        p.text = detail.text;
        p.image_urls = detail.image_urls;
        p.images = detail.image_urls.length;
        p.full_text = true;
        delete p.full_text_attempts;
        retryUpdated = true;
      }
      await sleep(DETAIL_DELAY_MS);
    }
    posts.sort((a, b) => a.ctime - b.ctime);

    // 永久保存：不再按天数清理，全部历史记录原样保留
    const kept = posts;
    const freshKept = fresh;

    let mode;
    if (retryUpdated) {
      // 补抓改写了历史条目正文，追加模式覆盖不到旧段落，整篇重建
      fs.writeFileSync(MD_PATH, renderFull(kept), 'utf8');
      mode = 'rebuild';
    } else {
      mode = writeMarkdown(kept, freshKept);
    }
    if (mode !== 'noop') log(`Markdown 写入方式：${mode === 'append' ? '末尾追加' : '整篇重建'}`);

    writeJSON(POSTS_FILE, {
      meta: { updated_at: cnNow(), retention_days: RETENTION_DAYS, total: kept.length },
      posts: kept,
    });
    state.seen_ids = Array.from(known);
    writeJSON(STATE_FILE, state);

    // 首次导入（本地无历史 posts.json）不弹通知，避免一次性刷屏；之后只对新发文提醒
    const firstRun = store.posts.length === 0;
    if (freshKept.length && !firstRun) {
      const sent = sendDesktopToast(freshKept);
      log(sent ? `已发送桌面通知（${freshKept.length} 条）` : '桌面通知发送失败（不影响数据落盘）');
    } else if (freshKept.length && firstRun) {
      log(`首次导入 ${freshKept.length} 条历史发文，跳过桌面通知`);
    }

    if (fresh.length) {
      log(`新增 ${fresh.length} 条：${fresh.map((p) => `${p.ctime_str}[${p.id}]`).join(' , ')}`);
    } else {
      log(`无新发文（当前已收录 ${kept.length} 条）`);
    }
  } catch (e) {
    log(`执行失败：${e.message}`);
    process.exitCode = 1;
  } finally {
    releaseLock();
  }
}

main();

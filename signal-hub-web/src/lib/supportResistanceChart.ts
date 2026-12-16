/** 指数支撑压力 ECharts option：K 线 + 动态指标 + 水平区域 + 斜向通道/趋势线。
 *  展示原则：图内只画线，文字说明放页面侧栏；Y 轴只按可见 K 线定界，画线不许压扁 K 线。 */
import type { EChartsCoreOption } from 'echarts/core';
import type {
  LevelRole, MethodKey, SupportBar, SupportLevel, SupportTimeframe,
} from '../data/supportResistance';

export const METHOD_LABELS: Record<MethodKey, string> = {
  confluence: '重点共振区', swing: '前高 / 前低', channel: '通道 / 趋势线', box: '震荡箱体',
  gap: '未回补缺口', fib: '斐波那契回撤', ma: '移动平均线', boll: '布林带',
  donchian: '唐奇安通道', pivot: '经典枢轴点', volume: '成交密集区', round: '整数关口',
};

/** 默认图层：只展示多方法共振区与价格结构；单一指标（均线/枢轴/布林等）默认关闭。 */
export const DEFAULT_METHODS: Record<MethodKey, boolean> = {
  confluence: true, swing: true, channel: true, box: true, gap: true, fib: false,
  ma: false, boll: false, donchian: false, pivot: false, volume: false, round: false,
};

function cssVar(name: string, fallback: string): string {
  if (typeof window === 'undefined') return fallback;
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim() || fallback;
}

function palette() {
  return {
    up: cssVar('--sr-up', '#c7473a'), down: cssVar('--sr-down', '#2e8b67'),
    support: cssVar('--sr-support', '#21836b'), resistance: cssVar('--sr-resistance', '#d65f45'),
    near: cssVar('--sr-near', '#a87518'), grid: cssVar('--sr-grid', '#e6ede8'),
    text: cssVar('--sr-text', '#40564c'), muted: cssVar('--sr-muted', '#71837a'),
    latest: cssVar('--sr-latest', '#243b32'), ocean: cssVar('--sr-ocean', '#3c82a8'),
    amber: cssVar('--sr-amber', '#b58a3b'), violet: cssVar('--sr-violet', '#89745f'),
    trend: cssVar('--sr-trend', '#1f6f8b'),
  };
}

export function formatPoint(value: number | null | undefined): string {
  return value == null || !Number.isFinite(value) ? '—' : value.toFixed(2);
}

export function formatLevelRange(level: SupportLevel): string {
  if (level.lower != null && level.upper != null && level.lower !== level.upper) {
    return `${formatPoint(level.lower)} – ${formatPoint(level.upper)}`;
  }
  return formatPoint(level.value);
}

function roleColor(role: LevelRole, colors: ReturnType<typeof palette>): string {
  return role === 'support' ? colors.support : role === 'resistance' ? colors.resistance : colors.near;
}

function dateOrFirst(date: string | undefined, dates: string[]): string {
  return date && dates.includes(date) ? date : dates[0];
}

export interface PanelEntry {
  level: SupportLevel;
  /** 距现价百分比 */
  distancePct: number;
}

function entryDistance(level: SupportLevel, close: number): number {
  return level.value == null ? Infinity : Math.abs(level.value - close) / close * 100;
}

/** 侧栏清单：共振区优先，其次结构区（前高前低/缺口/箱体边），按距现价排序。 */
export function buildLevelPanel(data: SupportTimeframe): Record<LevelRole, PanelEntry[]> {
  const close = data.latest.close;
  const structural = new Set(['swing', 'gap', 'box_boundary']);
  const candidates = [...data.confluences, ...data.levels].filter((level) => (
    level.value != null
    && (level.method === 'confluence'
      // 通道/趋势线的当前投影值（kind=channel）也进侧栏，图内已不写文字。
      || level.kind === 'channel'
      || (level.kind === 'zone' && structural.has(level.method)))
  ));
  const groups: Record<LevelRole, PanelEntry[]> = { support: [], resistance: [], near: [] };
  for (const level of candidates) {
    groups[level.role].push({ level, distancePct: entryDistance(level, close) });
  }
  for (const role of Object.keys(groups) as LevelRole[]) {
    groups[role].sort((left, right) => {
      const lp = left.level.method === 'confluence' ? 0 : 1;
      const rp = right.level.method === 'confluence' ? 0 : 1;
      if (lp !== rp) return lp - rp;
      return left.distancePct - right.distancePct;
    });
    groups[role] = groups[role].slice(0, 8);
  }
  return groups;
}

function indicatorSeries(data: SupportTimeframe, enabled: Record<MethodKey, boolean>) {
  const colors = palette();
  const definitions: Array<{ method: MethodKey; field: keyof SupportBar; label: string; color: string; dashed?: boolean }> = [
    { method: 'ma', field: 'ma20', label: 'MA20', color: colors.ocean },
    { method: 'ma', field: 'ma60', label: 'MA60', color: colors.amber },
    { method: 'ma', field: 'ma120', label: 'MA120', color: colors.violet },
    { method: 'ma', field: 'ma250', label: 'MA250', color: colors.muted, dashed: true },
    { method: 'boll', field: 'boll_upper', label: 'BOLL 上', color: colors.resistance, dashed: true },
    { method: 'boll', field: 'boll_mid', label: 'BOLL 中', color: colors.amber },
    { method: 'boll', field: 'boll_lower', label: 'BOLL 下', color: colors.support, dashed: true },
    { method: 'donchian', field: 'donchian_upper', label: '唐奇安上', color: colors.resistance, dashed: true },
    { method: 'donchian', field: 'donchian_lower', label: '唐奇安下', color: colors.support, dashed: true },
  ];
  return definitions.filter((item) => enabled[item.method]).map((item) => {
    const values = data.bars.map((bar) => bar[item.field] as number | null);
    return {
      name: item.label, type: 'line', data: values, xAxisIndex: 0, yAxisIndex: 0,
      showSymbol: false, symbol: 'none', connectNulls: false, silent: true, z: 3,
      lineStyle: { width: 1.2, color: item.color, type: item.dashed ? 'dashed' : 'solid', opacity: 0.88 },
      emphasis: { disabled: true },
    };
  });
}

export function buildSupportResistanceOption(
  data: SupportTimeframe,
  enabled: Record<MethodKey, boolean>,
): EChartsCoreOption {
  const colors = palette();
  const dates = data.bars.map((bar) => bar.date);
  const lastBar = data.bars[data.bars.length - 1];
  // Y 轴只按可见 K 线定界（±8% 留白）：任何画线（含远端通道投影）都不得压缩 K 线。
  const visibleLow = Math.min(...data.bars.map((bar) => bar.low));
  const visibleHigh = Math.max(...data.bars.map((bar) => bar.high));
  const pad = (visibleHigh - visibleLow) * 0.08 || visibleHigh * 0.02;
  const yMin = Number((visibleLow - pad).toFixed(2));
  const yMax = Number((visibleHigh + pad).toFixed(2));

  const genericLevels = data.levels.filter((level) => (
    enabled[level.method]
    && level.value != null
    && !['indicator', 'channel', 'box_boundary'].includes(level.kind)
  ));
  const confluences = enabled.confluence ? data.confluences : [];
  const markAreas: unknown[] = [];
  const markLines: unknown[] = [];

  const appendZone = (level: SupportLevel, isConfluence = false) => {
    if (level.lower == null || level.upper == null || level.value == null) return;
    const color = roleColor(level.role, colors);
    // 水平支撑/压力区域只画边线，不画填充色带：早于可视窗口的锚点会被钳制到最左边，
    // 形成贴在左边缘的小色块（用户反馈的"方块"）。区间上下界仍在侧栏展示。
    markLines.push({
      name: level.label, yAxis: level.value, symbol: 'none',
      lineStyle: { color, width: isConfluence ? 1.8 : 1.1, type: isConfluence ? 'solid' : 'dashed', opacity: isConfluence ? 0.95 : 0.7 },
      // 图内一律不写字：点位与依据只出现在侧栏，避免标签堆叠遮挡 K 线。
      label: { show: false },
      emphasis: { disabled: true },
    });
  };

  genericLevels.forEach((level) => {
    if (level.kind === 'zone') appendZone(level);
    else {
      const color = roleColor(level.role, colors);
      markLines.push({
        name: level.label, yAxis: level.value, symbol: 'none',
        lineStyle: { color, width: 1, type: level.method === 'pivot' ? 'dotted' : 'dashed', opacity: 0.6 },
        label: { show: false },
        emphasis: { disabled: true },
      });
    }
  });
  confluences.forEach((level) => appendZone(level, true));

  if (enabled.channel) {
    data.channels.forEach((channel) => {
      (['upper', 'lower'] as const).forEach((side) => {
        const line = channel[side];
        if (!line) return;  // 趋势线只有主线一侧
        const isTrendline = channel.kind === 'trendline';
        const color = isTrendline ? colors.trend : roleColor(line.role, colors);
        const sideLabel = isTrendline
          ? channel.label
          : `${channel.label}${side === 'upper' ? '上轨' : '下轨'}`;
        markLines.push([
          {
            name: sideLabel,
            coord: [dateOrFirst(channel.start_date, dates), line.start_value], symbol: 'none',
            lineStyle: { color, width: isTrendline ? 2.2 : 1.8, type: 'solid', opacity: 0.9 },
          },
          {
            coord: [dateOrFirst(channel.end_date, dates), line.end_value], symbol: 'none',
            label: { show: false },
          },
        ]);
      });
    });
  }

  if (enabled.box) {
    data.boxes.forEach((box) => {
      const supportBox = box.upper < data.latest.close;
      const color = supportBox ? colors.support : box.lower > data.latest.close ? colors.resistance : colors.near;
      markAreas.push([
        {
          name: box.label, coord: [dateOrFirst(box.start_date, dates), box.upper],
          itemStyle: { color, opacity: 0.05, borderColor: color, borderWidth: 1, borderType: 'dashed' },
          label: { show: false },
        },
        { coord: [dateOrFirst(box.end_date, dates), box.lower] },
      ]);
      // 箱体上下沿只画边线不写字（数值在侧栏）。
      ([['上沿', box.upper], ['下沿', box.lower]] as const).forEach(([edge, value]) => {
        markLines.push({
          name: `${box.label}${edge}`, yAxis: value, symbol: 'none',
          lineStyle: { color, width: 1.2, type: 'dashed', opacity: 0.8 },
          label: { show: false },
          emphasis: { disabled: true },
        });
      });
    });
  }

  // 最新价是坐标参照，不参与任何支撑压力计算；只画虚线不写字（数值在页头与 Y 轴上）。
  markLines.push({
    name: '最新收盘', yAxis: lastBar.close, symbol: 'none',
    lineStyle: { color: colors.latest, width: 1, type: 'dotted', opacity: 0.72 },
    label: { show: false },
    emphasis: { disabled: true },
  });

  const indicators = indicatorSeries(data, enabled);

  return {
    animation: false,
    backgroundColor: 'transparent',
    textStyle: { fontFamily: 'Noto Sans SC, Microsoft YaHei, sans-serif' },
    tooltip: {
      trigger: 'axis', axisPointer: { type: 'cross', label: { backgroundColor: colors.latest } },
      backgroundColor: 'rgba(255,255,255,0.98)', borderColor: colors.grid, borderWidth: 1,
      textStyle: { color: colors.text, fontSize: 12 },
      formatter: (raw: unknown) => {
        const list = Array.isArray(raw) ? raw : [raw];
        const first = list[0] as { dataIndex?: number } | undefined;
        const bar = data.bars[first?.dataIndex ?? 0];
        if (!bar) return '';
        const change = bar.close - bar.open;
        return [
          `<div style="color:${colors.muted};margin-bottom:4px">${bar.date}${bar.partial ? ' · 本周未收盘' : ''}</div>`,
          `<div>开盘 <b>${formatPoint(bar.open)}</b>　收盘 <b style="color:${change >= 0 ? colors.up : colors.down}">${formatPoint(bar.close)}</b></div>`,
          `<div>最高 <b>${formatPoint(bar.high)}</b>　最低 <b>${formatPoint(bar.low)}</b></div>`,
          `<div style="margin-top:4px;color:${colors.muted}">成交量 ${bar.volume.toLocaleString('zh-CN')}</div>`,
        ].join('');
      },
    },
    axisPointer: { link: [{ xAxisIndex: 'all' }] },
    grid: [
      { left: 16, right: 20, top: 20, height: '57%' },
      { left: 16, right: 20, top: '78%', height: '11%' },
    ],
    xAxis: [
      {
        type: 'category', data: dates, gridIndex: 0, boundaryGap: true,
        axisTick: { show: false }, axisLabel: { show: false },
        axisLine: { lineStyle: { color: colors.grid } }, splitLine: { show: false },
      },
      {
        type: 'category', data: dates, gridIndex: 1, boundaryGap: true,
        axisTick: { show: false },
        axisLabel: { color: colors.muted, fontSize: 11, hideOverlap: true },
        axisLine: { lineStyle: { color: colors.grid } }, splitLine: { show: false },
      },
    ],
    yAxis: [
      {
        type: 'value', scale: false, min: yMin, max: yMax, gridIndex: 0, position: 'right',
        axisLabel: { color: colors.muted, fontSize: 11, formatter: (value: number) => value.toFixed(0) },
        axisLine: { show: false }, splitLine: { lineStyle: { color: colors.grid, type: 'dashed' } },
      },
      {
        type: 'value', scale: true, gridIndex: 1, position: 'right', splitNumber: 2,
        axisLabel: { show: false }, axisLine: { show: false }, splitLine: { show: false },
      },
    ],
    dataZoom: [
      { type: 'inside', xAxisIndex: [0, 1], start: 0, end: 100, zoomOnMouseWheel: true, moveOnMouseMove: true },
      {
        type: 'slider', xAxisIndex: [0, 1], bottom: 2, height: 16,
        borderColor: colors.grid, fillerColor: 'rgba(58,154,106,0.12)',
        handleStyle: { color: colors.support }, textStyle: { color: colors.muted, fontSize: 11 },
      },
    ],
    series: [
      {
        name: 'K线', type: 'candlestick', xAxisIndex: 0, yAxisIndex: 0,
        data: data.bars.map((bar) => [bar.open, bar.close, bar.low, bar.high]),
        itemStyle: { color: colors.up, color0: colors.down, borderColor: colors.up, borderColor0: colors.down },
        // ECharts markLine 默认端点符号是 circle/arrow（左方块、右箭头），这里组件级彻底关掉。
        markLine: {
          silent: true, animation: false, symbol: 'none',
          data: markLines as never[],
        },
        markArea: { silent: true, animation: false, data: markAreas as never[] },
        z: 4,
      },
      {
        name: '成交量', type: 'bar', xAxisIndex: 1, yAxisIndex: 1, barWidth: '60%',
        data: data.bars.map((bar) => ({
          value: bar.volume, itemStyle: { color: bar.close >= bar.open ? colors.up : colors.down, opacity: 0.55 },
        })),
      },
      ...indicators,
    ],
    // 指标线用文字图例区分（仅在手动开启指标时出现），不进图内写标注。
    legend: indicators.length
      ? {
        top: 0, left: 4, itemWidth: 16, itemHeight: 2, itemGap: 10, icon: 'rect',
        textStyle: { fontSize: 10, color: colors.muted },
        data: indicators.map((item) => item.name),
      }
      : undefined,
  } as unknown as EChartsCoreOption;
}

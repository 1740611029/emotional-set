/**
 * 折线图时间滑块（dataZoom）默认区间计算。
 *
 * 口径：默认选中今年，或按最近 N 个自然月起算；若数据区间不足所选窗口则选全部。
 * 仅计算 ECharts dataZoom 的起始百分比，不裁切、不改动任何原始数值。
 */

/** 返回 dataZoom 的 start 百分比（0 表示全部）。 */
export function thisYearStartPercent(dates: string[]): number {
  if (dates.length <= 1) return 0;
  const year = String(new Date().getFullYear());
  const firstThisYear = dates.findIndex((date) => date.startsWith(year));
  if (firstThisYear <= 0) return 0;

  // 数据总跨度不满一年时，“今年”不足以形成完整视角，直接选全部
  const first = Date.parse(dates[0]);
  const last = Date.parse(dates[dates.length - 1]);
  if (Number.isFinite(first) && Number.isFinite(last) && last - first < 365 * 24 * 60 * 60 * 1000) {
    return 0;
  }

  return (firstThisYear / (dates.length - 1)) * 100;
}

/**
 * 以最后一条数据的日期为锚点，返回「最近 months 个自然月」对应的 dataZoom start 百分比。
 * 不足 months 个月的数据直接选全部（0）；只算滑块起点，不裁切原始序列。
 */
export function recentMonthsStartPercent(dates: string[], months: number): number {
  if (dates.length <= 1 || months <= 0) return 0;
  const match = /^(\d{4})-(\d{2})/.exec(dates[dates.length - 1]);
  if (!match) return 0;
  const totalMonths = Number(match[1]) * 12 + (Number(match[2]) - 1) - months;
  const cutoff = `${String(Math.floor(totalMonths / 12)).padStart(4, '0')}-`
    + `${String((totalMonths % 12) + 1).padStart(2, '0')}-01`;
  const firstIndex = dates.findIndex((date) => date >= cutoff);
  if (firstIndex <= 0) return 0;
  return Math.round((firstIndex / (dates.length - 1)) * 10000) / 100;
}

/** 指数支撑压力 K 线图容器：渲染 K 线、成交量、动态指标与结构画线。 */
import { useEffect, useMemo, useRef } from 'react';
import * as echarts from 'echarts/core';
import type { EChartsType } from 'echarts/core';
import { BarChart, CandlestickChart, LineChart } from 'echarts/charts';
import {
  DataZoomComponent, GridComponent, MarkAreaComponent, MarkLineComponent, TooltipComponent,
} from 'echarts/components';
import { CanvasRenderer } from 'echarts/renderers';
import type { MethodKey, SupportTimeframe } from '../data/supportResistance';
import { buildSupportResistanceOption } from '../lib/supportResistanceChart';

echarts.use([
  BarChart, CandlestickChart, LineChart,
  DataZoomComponent, GridComponent, MarkAreaComponent, MarkLineComponent, TooltipComponent,
  CanvasRenderer,
]);

interface Props {
  data: SupportTimeframe;
  enabled: Record<MethodKey, boolean>;
  /** 图表唯一标识（如指数代码 + 周期），避免切换数据时复用旧实例状态 */
  chartKey: string;
}

export function SupportResistanceChart({ data, enabled, chartKey }: Props) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const chartRef = useRef<EChartsType | null>(null);

  const option = useMemo(
    () => buildSupportResistanceOption(data, enabled),
    [data, enabled],
  );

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
  }, [option, chartKey]);

  return <div ref={containerRef} className="w-full h-[430px]" />;
}

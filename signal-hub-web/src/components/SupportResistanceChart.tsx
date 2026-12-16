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

  // ECharts（zrender）在 canvas 上消费滚轮，鼠标停在图上时页面不会滚动；
  // 这里在捕获阶段把滚轮转给外层指数滚动容器，保证三个指数在同一容器里滚轮可滚。
  useEffect(() => {
    const element = containerRef.current;
    if (!element) return undefined;
    const forwardWheel = (event: WheelEvent) => {
      const scroller = element.closest<HTMLElement>('.sr-index-scroll');
      if (!scroller || scroller.scrollHeight <= scroller.clientHeight + 1) return;
      const unit = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? scroller.clientHeight : 1;
      const delta = event.deltaY * unit;
      if (!delta) return;
      event.preventDefault();
      scroller.scrollTop += delta;
    };
    element.addEventListener('wheel', forwardWheel, { passive: false });
    return () => element.removeEventListener('wheel', forwardWheel);
  }, []);

  return <div ref={containerRef} className="w-full h-[430px]" />;
}

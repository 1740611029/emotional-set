/** 【指数支撑压力】API 契约与取数；接口只读本地行情，不在浏览器伪造任何点位。 */
import { ApiError } from './client';

export type TimeframeKey = 'daily' | 'weekly';
export type LevelRole = 'support' | 'resistance' | 'near';
export type MethodKey =
  | 'confluence' | 'swing' | 'channel' | 'box' | 'gap' | 'fib'
  | 'ma' | 'boll' | 'donchian' | 'pivot' | 'volume' | 'round';

export interface SupportBar {
  date: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
  partial: boolean;
  ma20: number | null;
  ma60: number | null;
  ma120: number | null;
  ma250: number | null;
  boll_upper: number | null;
  boll_mid: number | null;
  boll_lower: number | null;
  donchian_upper: number | null;
  donchian_lower: number | null;
}

export interface LevelAnchor {
  date: string;
  price: number | null;
  kind?: 'high' | 'low';
  confirmed_date?: string;
}

export interface LevelEvidence {
  method: MethodKey;
  label: string;
  value: number | null;
}

export interface SupportLevel {
  id: string;
  method: MethodKey;
  label: string;
  kind: 'line' | 'zone' | 'indicator' | 'channel' | 'box_boundary' | 'confluence';
  value: number | null;
  lower: number | null;
  upper: number | null;
  role: LevelRole;
  field?: keyof SupportBar;
  description?: string;
  start_date?: string;
  end_date?: string;
  valid_from?: string;
  touch_count?: number;
  anchors?: LevelAnchor[];
  methods?: MethodKey[];
  method_count?: number;
  evidence?: LevelEvidence[];
  basis_date?: string;
  basis?: { high: number; low: number; close: number };
  ratio?: number;
  volume_share?: number;
  gap_date?: string;
  direction?: 'up' | 'down';
  channel_id?: string;
}

export interface ChannelLine {
  start_value: number;
  end_value: number;
  role: 'support' | 'resistance';
}

export interface TrendChannel {
  id: string;
  method: 'channel';
  direction: 'rising' | 'falling';
  label: string;
  /** channel=双轨通道；trendline=平行线过宽退化的单条趋势线 */
  kind: 'channel' | 'trendline';
  start_date: string;
  end_date: string;
  valid_from: string;
  upper: ChannelLine | null;
  lower: ChannelLine | null;
  slope_per_bar: number;
  touch_count: number;
  anchors: LevelAnchor[];
  description: string;
}

export interface PriceBox {
  id: string;
  method: 'box';
  label: string;
  start_date: string;
  end_date: string;
  upper: number;
  lower: number;
  midpoint: number;
  range_pct: number;
  upper_touches: number;
  lower_touches: number;
  mid_crosses: number;
  description: string;
}

export interface SupportTimeframe {
  as_of: string;
  partial: boolean;
  latest: { close: number; change_pct: number | null };
  bars: SupportBar[];
  levels: SupportLevel[];
  channels: TrendChannel[];
  boxes: PriceBox[];
  confluences: SupportLevel[];
  volume_profile: {
    lookback: number;
    bins: number;
    value_area_ratio: number;
    poc: number;
    vah: number;
    val: number;
    note: string;
  } | null;
  parameters: {
    ma_windows: number[];
    boll: [number, number];
    donchian: number;
    atr: number;
    pivot_left: number;
    pivot_right: number;
    zone_atr_multiplier: number;
    min_zone_ratio: number;
    zone_tolerance: number;
    lookbacks: Record<string, number>;
    profile_bins: number;
    value_area_ratio: number;
  };
  data_range: { start: string; end: string; rows: number };
}

export interface SupportIndex {
  code: string;
  symbol: string;
  name: string;
  source: string;
  adjust: string;
  data_state: 'ready' | 'error';
  error: string | null;
  as_of: string | null;
  timeframes: Record<TimeframeKey, SupportTimeframe | null>;
}

export interface MethodologySource {
  name: string;
  source: string;
  url: string;
  note: string;
}

export interface SupportResistancePayload {
  data_state: 'ready' | 'degraded' | 'preparing';
  algorithm_version: string;
  source: string;
  as_of: string | null;
  generated_at: string;
  indices: SupportIndex[];
  methodology: MethodologySource[];
  notes: string[];
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null;
}

export function normalizeSupportResistance(payload: unknown): SupportResistancePayload {
  if (!isRecord(payload) || !Array.isArray(payload.indices) || !Array.isArray(payload.methodology)) {
    throw new ApiError('指数支撑压力响应缺少 indices / methodology');
  }
  if (!['ready', 'degraded', 'preparing'].includes(String(payload.data_state))) {
    throw new ApiError('指数支撑压力响应状态非法');
  }
  return payload as unknown as SupportResistancePayload;
}

export async function fetchSupportResistance(signal?: AbortSignal): Promise<SupportResistancePayload> {
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), 20_000);
  const forwardAbort = () => controller.abort();
  signal?.addEventListener('abort', forwardAbort);
  try {
    const response = await fetch('/api/support-resistance', {
      cache: 'no-store', headers: { Accept: 'application/json' }, signal: controller.signal,
    });
    if (!response.ok && response.status !== 202) {
      let detail = `指数支撑压力接口返回 ${response.status}`;
      try {
        const body = await response.json();
        if (isRecord(body) && typeof body.detail === 'string') detail = body.detail;
      } catch {
        /* 非 JSON 响应保留 HTTP 状态 */
      }
      throw new ApiError(detail, response.status);
    }
    return normalizeSupportResistance(await response.json());
  } catch (error) {
    if (error instanceof ApiError) throw error;
    if ((error as Error)?.name === 'AbortError') throw new ApiError('指数支撑压力请求超时或已取消');
    throw new ApiError((error as Error)?.message || '指数支撑压力请求失败');
  } finally {
    window.clearTimeout(timer);
    signal?.removeEventListener('abort', forwardAbort);
  }
}

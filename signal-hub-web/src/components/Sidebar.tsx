import { NavLink } from 'react-router-dom';
import type { ComponentType, SVGProps } from 'react';
import { InstitutionIcon, VolumeIcon, PostIcon, LhbIcon, LimitCycleIcon, RadarIcon, LevelsIcon, SimTradeIcon, BookIcon } from './icons';

type IconType = ComponentType<SVGProps<SVGSVGElement>>;

export interface NavItem {
  key: string;
  label: string;
  to: string;
  icon: IconType;
}

export interface NavGroup {
  section: string;
  items: NavItem[];
}

/**
 * 侧边导航分组。
 *
 * 只收录「有真实数据任务支撑」的页面：每个菜单都必须对应一条已落地的计算链路。
 * 无独立计算逻辑的模板页不再占位，避免菜单里出现只有标题不同的重复页面。
 * 指数总览 / 板块趋势已于 2026-11-20 下线，对应入口一并移除。
 */
export const navGroups: NavGroup[] = [
  {
    section: '博主动态',
    items: [
      { key: 'blogger', label: '【全能的野人】发文', to: '/blogger', icon: PostIcon },
      { key: 'yeren-book', label: '野人交易心法', to: '/yeren-book', icon: BookIcon },
      { key: 'yeren-sim', label: '野人规则选股·模拟盘', to: '/yeren-sim', icon: SimTradeIcon },
    ],
  },
  {
    // 独立「消息」板块，位置紧随博主动态；只读产物，不参与任何信号计算
    section: '消息',
    items: [{ key: 'news-radar', label: '消息雷达', to: '/news-radar', icon: RadarIcon }],
  },
  {
    // 指数支撑压力：独立的展示型分析页，自动画线只读，不参与任何信号计算
    section: '指数',
    items: [{ key: 'support-resistance', label: '指数支撑压力', to: '/support-resistance', icon: LevelsIcon }],
  },
  {
    section: '情绪',
    // 连板周期：独立展示数据链，不参与任何既有信号计算
    items: [
      { key: 'limit-cycle', label: '连板周期', to: '/limit-cycle', icon: LimitCycleIcon },
    ],
  },
  {
    section: '龙虎榜',
    items: [{ key: 'lhb', label: '龙虎榜知名游资', to: '/lhb', icon: LhbIcon }],
  },
  {
    section: '量能',
    items: [{ key: 'etf-volume', label: 'ETF 放量', to: '/etf-volume', icon: VolumeIcon }],
  },
  {
    section: '机构持仓',
    items: [{ key: 'institution', label: '机构多空单', to: '/institutions', icon: InstitutionIcon }],
  },
];

/** 路由 -> 标题映射，供 TopBar 使用 */
export const titleByPath = new Map<string, string>(
  navGroups.flatMap((g) => g.items).map((i) => [i.to, i.label]),
);

export function Sidebar() {
  return (
    <aside className="sidebar w-52 flex-shrink-0 border-r border-slate-100 flex flex-col">
      <div className="p-6 border-b border-slate-100">
        <div className="flex items-center gap-3">
          <div className="w-10 h-10 rounded-xl bg-gradient-to-br from-brand-400 to-mint-400 flex items-center justify-center text-white font-bold text-lg shadow-lg shadow-brand-200/50">
            S
          </div>
          <div>
            <h1 className="font-bold text-slate-800 text-lg leading-tight">SignalHub</h1>
            <p className="text-xs text-slate-400">信号指标中心</p>
          </div>
        </div>
      </div>

      <nav className="flex-1 overflow-y-auto py-4">
        {navGroups.map((group, gi) => (
          <div key={group.section} className={gi === 0 ? '' : 'mt-6'}>
            <div className="px-4 mb-2">
              <span className="text-xs font-semibold text-slate-400 uppercase tracking-wider">
                {group.section}
              </span>
            </div>
            {group.items.map((item) => (
              <NavLink
                key={item.key}
                to={item.to}
                end={item.to === '/'}
                className={({ isActive }) =>
                  `nav-item flex items-center gap-2.5 px-3 py-2.5 mx-1.5 rounded-lg text-sm font-medium whitespace-nowrap ${
                    isActive ? 'active' : 'text-slate-600'
                  }`
                }
              >
                <item.icon className="w-5 h-5" />
                {item.label}
              </NavLink>
            ))}
          </div>
        ))}
      </nav>

      <div className="p-4 border-t border-slate-100">
        <div className="glass-card rounded-xl p-3">
          <div className="flex items-center gap-2 mb-1">
            <div className="w-2 h-2 rounded-full bg-mint-500 animate-pulse"></div>
            <span className="text-xs font-medium text-slate-600">系统状态</span>
          </div>
          <p className="text-xs text-slate-400">数据实时同步中</p>
        </div>
      </div>
    </aside>
  );
}

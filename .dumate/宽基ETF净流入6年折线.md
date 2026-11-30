# 宽基 ETF 申购净流入 6 年折线图

## 任务要求

### 用户原始 QUERY

> 先别动任何代码，先仔细分析，etf放量页面我想做一个宽基 ETF 申购净流入总额的折线走势图，而且要近6年的数据

### 明确调整

- 2026-11-30 第四轮（本轮）：① 6 年图上下两块折线的绘图区宽度未对齐；② 6 年图下层轴名称「日频（亿元）」与上层底部刻度叠字；③ 【宽基 ETF 申购净流入】柱状图（非 6 年图）悬停时上证指数折线仍被隐藏。
- 2026-11-27 第三轮：① 6 年图鼠标悬停时不得隐藏「上证指数」与「日频净流入」折线；② 6 年图左上图例文字重叠需修复；③ 6 年图卡片移到「宽基 ETF 申购净流入」柱状图卡片正下方（不再放页尾）。

- 2026-11-27 首轮：本轮为纯分析，不修改代码（用户原始要求）。
- 2026-11-27 后续（同一会话）：改为在【ETF 放量】页面**新增一张独立的 6 年折线图**，不改动现有柱状图及其他任何功能；凡需修改既有共享文件，必须先征得用户同意再动。
- 已确认口径（用户选择）：逐日动态建池（point-in-time，不加规模门槛）；累计净流入与日频净流入两条折线都要；保留上证指数右轴对照。

### 需求清单

- **r1（must，流程约束）**：本轮只做分析，不修改任何项目代码与数据产物。
- **r2（must，content_quality）**：【ETF 放量】页提供「宽基 ETF 申购净流入总额」的折线走势图，替换/改造现有第一张净流入图。
- **r3（must，content_quality）**：数据覆盖近 6 年（约 2020-11 至 2026-11），不是现有 2025 年起的 460 个交易日。
- **r4（must，content_quality）**：客观分析可行性——数据源回溯能力、历史口径是否成立、建库成本与风险，给出明确结论而非直接动手。
- **r5（ideal）**：折线形态与既有页面风格、A股涨红跌绿习惯一致，保留时间范围交互。
- **r6（must，流程约束）**：新增图必须与现有功能隔离——不修改现有柱状图（`EtfShareFlowChart.tsx`/`lib/etfShareFlow.ts`）、成交额两图、其他页面与现有产物；共享文件只允许做纯插入式改动，且须先获用户同意。
- **r7（must，content_quality）**：新图两条折线不可共用同一纵轴——累计（万亿级）与日频（±500 亿级）比值约 40:1，须拆主图 + 副面板，共用 x 轴与同一 dataZoom。
- **r8（must，content_quality）**：新图与现有柱状图口径不同（逐日动态池 vs 单日固化池），同一天数值可能不一致，卡片内必须显式标注口径，避免被读成数据错误。
- **r9（must，content_quality，本轮新增）**：悬停（tooltip/高亮）时三条折线全部保持可见，不得隐藏或淡出「上证指数」「日频净流入」。
- **r10（must，delivery，本轮新增）**：6 年图左上图例文字不得与其他元素（坐标轴名称等）重叠。
- **r11（must，delivery，本轮新增）**：6 年图卡片紧跟「宽基 ETF 申购净流入」柱状图卡片之后（正下方），不再位于页尾。

## 环境理解

项目 `D:\A2项目\emotional-set`（信号看板），Python 解释器须用 `.venv/Scripts/python.exe`（3.13.15，akshare 1.20.65）；系统 `python` 为 2.7，不可用。

现有链路（已核实）：

- 流水线 `pipeline/fetch_etf_share_flow.py`：`build`（建池+采集+计算）/ `universe` / `shares` / `compute`；`update_share_flow()` 供调度增量刷新。
- 产物 `data/etf-share-flow.json`：`data_state=ready`、`as_of=2026-11-26`、`coverage={start:2025-01-02, end:2026-11-26, trading_days:460, etf_count:124, max_counted:124}`；`net_inflow_yi` 460 点；`index_close` 460 点。
- 服务端 `server/etf_share_flow.py`（按 mtime 缓存、异常降级 preparing）→ `GET /api/etf/share-flow`。
- 前端 `useEtfShareFlow.ts` → `lib/etfShareFlow.ts`（`buildShareFlowOption` 红绿柱 + 指数线双轴 + dataZoom）→ `components/EtfShareFlowChart.tsx` → `pages/EtfVolume.tsx` 第一张图。
- 契约文档 `openspec/specs/etf-share-flow/spec.md`：规定柱状图 + 指数双轴 + 横向滑块、宽基池「固化不重建」、只读展示层、不得宣称与同花顺一致。
- 刷新链：`pipeline/bootstrap.py` 数据线 `etf_share_flow`、`server/scheduler.py` `CORE_LINES` 含 `etf_share_flow`。

### 隔离方案与必须触碰的共享插入点（已定位）

零冲突新增（不动任何既有文件）：

- `pipeline/fetch_broad_inflow_6y.py`（可 import 现有模块复用函数，但不修改它）
- `server/broad_inflow_6y.py`
- `data/broad-inflow-6y.json`、`data/raw/broad-inflow-6y/{shares,nav}/`
- `signal-hub-web/src/{components/BroadInflow6yChart.tsx,hooks/useBroadInflow6y.ts,lib/broadInflow6y.ts}`
- `openspec/specs/broad-inflow-6y/spec.md`（新 spec，不改现有 `etf-share-flow/spec.md`）
- 新测试文件

必须的共享插入点（纯插入，不改现有函数体）：

1. `signal-hub-web/src/pages/EtfVolume.tsx`：新增 1 个 hook 调用 + 1 张卡片（本需求页面本身，现有三块卡片零改动）。
2. `signal-hub-web/src/data/client.ts`：新增 1 个 `fetchBroadInflow6y`（照现有函数模板，不动 `normalizeEtfShareFlow`/`fetchEtfShareFlow`）。
3. `server/app.py`：新增 1 行 import + 1 个 `@app.get("/api/etf/broad-inflow-6y")`（不动任何现有路由）。

可选的共享插入点（不纳入则数据只能手动跑脚本刷新）：

4. `pipeline/bootstrap.py`：新增 `update_broad_inflow_6y`、`_broad_inflow_6y_date`、`refresh_daily`/`_ensure_fresh_data_core` 分支与 gap 判定（约 15-20 行，不动现有数据线）。
5. `server/scheduler.py`：`CORE_LINES` 增一项 + `update_*` 调用（约 3 行）。

## 规划及进度

### 当前计划（第四轮，已完成）

- [x] 上下两块绘图区对齐：`grid` 改固定 `left/right=58` 且 `containLabel:false`，两块绘图区与 x 轴完全对齐
- [x] 轴名称叠字：上层高度 42%→40%、下层 top 58%→61%（高度 19%），上下间距拉开后「日频（亿元）」不再压刻度
- [x] 柱状图悬停隐藏指数线：`lib/etfShareFlow.ts` 柱体与指数线均加 `emphasis:{disabled:true}` + `blur` 恢复原样
- [x] build + 页面取证：两图悬停前后指数线像素基本不变、面板文字四带分离、无页面报错

### 当前计划（第三轮，已完成）

- [x] 复现悬停隐藏与图例重叠（Playwright + 本机 Chrome 取证）：悬停时上证指数线像素 2475→152（几乎全消失）；图例首项与左轴名称「累计（亿元）」同行叠印
- [x] 修复悬停隐藏：三条折线均 `emphasis: { disabled: true }` 并显式恢复 `blur` 态，悬停只弹 tooltip
- [x] 修复图例重叠：`grid[0].top` 30→56、图例 `itemGap` 18，图例行与轴名称行间隔 12px
- [x] 卡片顺序：6 年图卡片移至「宽基 ETF 申购净流入」柱状图正下方（间距 mb-8）
- [x] build 通过 + 页面复核：卡片顺序符合预期、图例无叠印、悬停前后线像素不变、既有三图零回归、无页面报错

### 当前计划（第一二轮，已完成）

- [x] 摸清现有净流入图全链路与产物覆盖范围
- [x] 实测四个数据源的历史回溯能力与数据质量
- [x] 量化「单日固化池回算 6 年」的口径缺陷
- [x] 整理折线形态取舍、工程成本与改动面
- [x] 与用户确认关键口径（池构建方式、折线形态、是否保留指数轴）
- [x] 与用户确认共享文件插入点（`EtfVolume.tsx`/`client.ts`/`app.py`）与是否纳入自动刷新
- [x] 建库：份额全量缓存（2020-11 起）→ 逐日动态建池 → 净值补全 → 生成独立产物（1429 个交易日）
- [x] 前端新增双面板折线图卡片并存于现有柱状图（页尾）
- [x] 后端接入：路由 + 取数 + bootstrap/scheduler 四条刷新路径
- [x] 页面渲染校验：页面取证确认双面板图正常、既有三图标题与顺序零回归
- [x] 二次校验：图表 option 结构 11 项断言全部 PASS（发新、三轴、双面板、默认全区间、零轴、单位自适应）

### 未解决项与下一步

- 已获用户批准：3 处必需共享插入点；纳入自动刷新；新图放页尾。
- 已完成：建库、产物、服务端、前端、调度接入；编译与前端 build 均通过。
- 已完成：页面取证（8010 临时实例）与结构断言，临时实例已停；用户 8000 服务未动。
- **已交付说明（2026-11-30）**：本轮只改前端源码与 dist，页面刷新即可看到修复；若 8000 上的旧进程仍缺 `/api/etf/broad-inflow-6y` 路由（首轮情况），仍需用户自行重启服务，重启属高影响操作、不由本轮执行。
- **未完成的核对**：截图附件三次均未能进入可读上下文（含缩小版），未做目视级校对；已用 canvas 尺寸 + 卡片文本 + option 结构断言代替，截图已生成供用户自行查看。
- 已定：历史池 = 逐日动态建池；两条折线 = 累计 + 日频（须上下分面板）；保留指数右轴；现有柱状图与其余功能零改动。

## 关键证据及证据分析

### 本轮修复（2026-11-30 第四轮，r12~r14）

- 绘图区对齐（r12）：修复后两块面板的分割线起止 x 完全一致（DPR2 下 116..2151 即 CSS 58..1075.5）；根因是 `containLabel:true` 按各自轴标签宽度内缩，上层多一条右侧「上证指数」轴，两块宽度天然不等。
- 轴名称叠字（r13）：面板之间文字行分四带 `[[10,18],[30,39],[51,57],[63,69]]`（依次是 -3,000 / 日频（亿元）/ 900 / 600），带间最小间隔 11px，无叠印。
- 柱状图悬停（r14，用户说的“宽基 ETF 申购净流入图表”）：修复前该图上证指数线悬停后整条消失，修复后探针区 indexLine 2420→2425（仅反锯齿级差异）；6 年图验证同步保持：上层 2369→2369、下层 426→426。
- 附带观测（未改）：【合计成交额与上证指数】悬停 indexLine 0→0、【6 只 ETF 单只成交额】11→9，两图无同类隐藏。
- 页面无 JS 报错；`npm run build` 通过，dist 已更新；截图 `.screenshots/sixy-alignment.png`、`sixy-gap.png`、`bar-hover-after.png`。
- 本轮改动文件：`signal-hub-web/src/lib/broadInflow6y.ts`（grid）、`signal-hub-web/src/lib/etfShareFlow.ts`（柱体/指数线 emphasis+blur）；其余未改。

### 上一轮修复（r9~r11）

- 悬停隐藏（r9）：修复前 app 页实测悬停后上证指数线像素 2475→152（左区）/ 2446→56（右区），几乎全消失；独立复现页显示默认 emphasis 状态下非高亮系列会被弱化（12036→10202），`emphasis.disabled` 后 12036→12047 保持不变。修复后 app 页悬停前后：上层区 indexLine 2601→2601、cumLine 1777→1777；下层区 dailyLine 2599→2599，三条线不受悬停影响。
- 图例重叠（r10）：修复前裁剪放大可见图例首项「累计净流入」与左轴名称「累计（亿元）」同 y 叠印；修复后同列深色像素分三带 [[9,22],[34,44],[55,63]]，图例行与轴名称行间隔 12px，第三带为 15,000 刻度。
- 卡片顺序（r11）：修复后 glass-card 顺序 = 宽基 ETF 申购净流入（top 104）→ 宽基 ETF 申购净流入·近 6 年（738）→ 合计成交额与上证指数（1428）→ 6 只 ETF 单只成交额（1914）。
- 回归：页面无 JS 报错；四张图 canvas 高度 384/460/320/320 正常；`npm run build`（tsc + vite）通过，dist 已更新。
- 截图留证（本轮版本）：`.screenshots/legend-zoom-fixed.png`、`broad-6y-card-fixed.png`、`broad-6y-hover-fixed.png`、`hover-before-region.png`、`hover-after-region.png`。
- 本轮改动文件：`signal-hub-web/src/lib/broadInflow6y.ts`（legend/grid/series emphasis+blur）、`signal-hub-web/src/pages/EtfVolume.tsx`（卡片位置与间距）；其余文件未改。后端接口与数据产物本轮零改动，无需重启服务。

### 数据源回溯能力（实测 2026-11-27）

| 数据 | 接口 | 实测结果 | 结论 |
| --- | --- | --- | --- |
| 沪市ETF份额 | `ak.fund_etf_scale_sse(date)` | 2020-11-02 返回 229 只（含简称）；2020-10-30 可用 | 可覆盖 6 年 |
| 深市ETF份额 | `ak.fund_scale_daily_szse(start,end,ETF)` | 2020-10 返回 1729 行；区间≤6个月 | 可覆盖 6 年 |
| 同花顺净值快照 | `ak.fund_etf_spot_ths(date)` | 2020-11-02 返回 1810 行，其中 1511 行净值为 NaN；510300 当值 4.7867 | 历史取值真实（非当前值回填），但只含今日存续标的 |
| 东财单只净值 | `ak.fund_exchange_nav_hist_em(fund,start,end)` | 510300 2020-11-02 = 4.7867（与同花顺逐字一致）；已退市 512860 有值到 2021-03-09，159823 到 2021-12-31 | 可一次取全历史，且能补清盘标的 |
| 上证指数 | `data/raw/indices-ths/sh000001.csv` | 1990-12-19 ~ 2026-11-26，8772 行 | 满足 |

净值真实性交叉验证：东财与同花顺在 510300 / 2020-11-02 同为 4.7867；2020-11-02 与 11-03 两日「当前-单位净值」相同占比 0.0，排除「忽略 date 返回当前值」的假历史。

### 口径缺陷：单日固化池不能回算 6 年

按名称白名单统计当时全市场宽基 ETF 实数：

- 2020-11-02：沪 16 + 深 9 = **25 只**
- 2022-11：沪 23 + 深 53
- 2024-11：沪 42 + 深 88
- 2026-11：今日固化池 124 只（沪 74 + 深 50，含 ≥5 亿规模门槛）

今日 124 只池中仅 **14 只**存在于 2020-11-02，110 只为之后设立；2020 年那 25 只中有 11 只不在今日池内（其中 9 只今日仍在市、仅因规模/关键词未纳入，2 只已清盘）。

→ 直接回算：2020 年仅有 14 只可参与，漏掉 44%，早期总额系统性低估且含幸存者偏差；不可接受。
→ 可用替代：两个份额接口都返回「基金简称」，可**逐日按当日名称动态建池**（point-in-time），无需额外请求。与 spec 现行「固化池」条款冲突，属「换池 = 换一套历史」，须用户确认。

### 折线形态取舍

- 日频净流入：6 年约 1450 点，日间波动 ±数百亿，折线为密集锯齿，能看单日脉冲、看不出趋势。
- 累计净流入：单调性强、6 年蓄水趋势清晰，但掩盖单日事件。
- 20/60 日均线：折中，趋势与脉冲兼顾。
- 量级注意：池子 25→124 只、市场规模扩张数倍，累计曲线斜率天然后段更陡，不能直接读作「资金加速流入」；可加「占宽基 ETF 总规模 %」归一化副口径。

### 工程成本（含实测修正）

- 沪市份额：实测每交易日约 2.3s，6 年约 1479 个交易日，分段 4 次跑完（每段 280-450 日），合计约 55 分钟，零失败。
- 深市份额：6 个月区间分批，与沪市合计后 szse 落盘 1456 个交易日。
- 净值：**东财逐只方案实测不可行**——`fund_exchange_nav_hist_em` 按页翻取全历史，单只约 30 秒，232 只约需 2 小时，两次 30/15 分钟窗口均超时（已缓存 161 只）。改为同花顺逐日快照主源（复用既有只读缓存 460 天 + 新增约 990 天，约 40 分钟），东财仅对同花顺完全查不到的清盘标的做补丁（单轮上限 20 只）。
- 产物体积：1450 点 × 3 列 ≈ 150-200KB，前端 ECharts 无压力。
- 风险：ETF 份额拆分会造成单日假流入（需按份额变动比例做异常检测）；限流冷却 30 分钟（`rate_limiter`），需断点续传兜底；改池后现有 2025 年段数值会被重算改写。

## 工具使用与问题反馈

- 系统 `python` 为 2.7，`python -c` 读取 UTF-8 JSON 报 `encoding` 参数错误；须固定用 `./.venv/Scripts/python.exe`。
- `ak.fund_etf_fund_info_em` 在 akshare 1.20.41 起更名为 `ak.fund_exchange_nav_hist_em`（报错信息明确给出新名）。
- 深市份额抽样首版按 `astype(str)` 比较 `YYYY-MM-DD` 失败（Timestamp 带时分秒），改用 `pd.to_datetime(...).dt.strftime` 后正常。
- 净值主源从东财逐只切为同花顺逐日（见“工程成本（含实测修正）”）。

### 修复后产物指标与验证结果（已核验）

修复后的产物：`data/broad-inflow-6y.json`，`data_state=ready`，覆盖率 2020-11-27~2026-11-26，**1429 个交易日**，`codes_seen=190`，池 `min_pool=27 / max_pool=153`，累计 **+7022.09 亿**，昨日 +113.31 亿，近 60 日 +7174.43 亿；`anomalies={split_skipped:209, nav_missing:2040, incomplete_days:25}`。

修复前后对比：累计 4003.75 → 7022.09 亿（假流出被拦后回升）；最大单日流出 -1836.6 → -973.6 亿；池只数单日跳变>15 的次数 7 → 1（仅 2021-08-20 深市首次覆盖的真实增长）；2025-08-11（深市仅 10 只宽基）与 2026-03-09（45 只）已被门禁排除。

接口验证（8010 实例，不动用户占用 8000 的旧进程）：新接口 200/ready/1429 点；既有 `/api/etf/share-flow` 仍为 200/ready/**460 点**、2025-01-02~2026-11-26，数值未变，两线互不影响。

页面取证（Playwright + 本机 Chrome，截图 `.screenshots/broad-6y-card.png`、`broad-6y-full.png`）：页尾卡片存在且为第 4 张（既有三图标题与顺序未变）；单 canvas 1134×460（双面板同图）；卡片文本含区间累计 +7022.09 亿、昨日 +113.31 亿、近 60 日 +7174.43 亿、区间宽基池 27~153 只、时间轴 2020-11-27 与 2026-11-26（默认全区间生效）、三段口径文案均在。控制台另报 2 条 `<path> attribute d: Expected number`，指向内联 SVG 图标，与 ECharts canvas 无关、非本次新增组件引入。

图表配置结构断言 11/11 PASS：双 grid、两 xAxis、三 yAxis（累计/指数/日频）、三 series 轴位正确、两 dataZoom 默认 0~100 且联动 [0,1]、指数缺失保持 null、零轴 markLine 存在、累计超万亿单位自适应。

未覆盖项：截图的目视校对（颜色、间距、曲线形态美观度）。已保留截图 `.screenshots/broad-6y-card.png`、`broad-6y-full.png`、`broad-6y-chart-small.png`；不作为功能正确性证据，只供人工确认。

### 首版产物发现的三个缺陷（已修复）

1. **池只数稀疏跳变**：2025-08-05、2026-02-02 等池从 174/186 跌到 59/66，共 23 个交易日深市份额文件缺失（接口未返回），当日仍照算 → 只剩沪市参与，数值失真。
2. **份额折算未拦**：510310 在 2024-09-20 份额 1218.6 亿份 → 623.5 亿份（ratio 0.5116）、净值 1.5977 → 3.2021（ratio 2.004），属于 1:2 份额合并；因 ratio 0.5116 略大于阈值 0.5 未触发拦截，造出 -1905.8 亿假流出（当日合计 -1836.59 亿）。
3. **池内误命中**：189 只里混入跨境与策略产品（159577 美国50ETF、159238 沪深300增强ETF、563550 增强A500、562180 红低A500、159861 碳中和50ETF、159106 民企300ETF 等），因为去掉了 5 亿规模门槛、而排除词未覆盖这些品类。

修复方案（均在新增数据线内部，不改现有 `fetch_etf_share_flow.py`/`is_broad`）：
- 份额：新增“当日沪深两侧均齐备”门禁，不齐的交易日不输出并在产物计数；缺失日重试后仍无数据的标为源无数据。
- 拆分：除 2 倍阈值外，增加“份额与净值反向补偿”判定（`|ratio-1|>0.15` 且 `|ratio×nav_ratio-1|<0.15`），本例可拦。
- 池：新增严格排除词（跨境：美国/德国/法国/日本/亚太/全球等；策略：增强/成长/价值/红利/低波/等权/质量/龙头/碳中和/ESG/民企/央视等），不改现有 `is_broad`。

## 中间产物与文档

- 探测脚本（临时，未落项目）：`C:/Users/wr/AppData/Local/Temp/probe_etf_hist.py`、`probe_coverage.py`、`probe_nav2.py`、`probe_final.py`。
- 已新增（本需求全部为新文件或已批准的插入式改动）：
  - `pipeline/fetch_broad_inflow_6y.py`（数据线：份额全量缓存 → 逐日建池 → 净值 → 产物）
  - `data/raw/broad-inflow-6y/{shares/{sse,szse},nav-daily,nav-em}/`
  - `server/broad_inflow_6y.py`（产物读取与降级）+ `server/app.py` 插入 1 个路由
  - `signal-hub-web/src/lib/broadInflow6y.ts`、`hooks/useBroadInflow6y.ts`、`components/BroadInflow6yChart.tsx`
  - `signal-hub-web/src/data/client.ts` 插入取数与结构校验函数
- 已有资量复用：`data/raw/etf-share-flow/nav/*.csv`（460 天，只读）。
- 试点结果（2020-11 单月）：21 个交易日、累计 123.51 亿、池 25~27 只、拆分拦截 0 次。
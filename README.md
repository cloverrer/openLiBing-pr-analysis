# openLiBing PR 执行时长分析 · 采集 + 归因 + 看板

> 把 openLiBing 工程运营看板「PR 执行时长」页的流水线执行明细取下来 → 逐层归档 + 日志取证 → AI 定根因 → 产出可交付的静态看板页面。

口径与看板「PR 执行时长」页完全对齐：粒度 = **流水线执行**（`category=ops-pr-pipeline-run-detail`，同一 PR 重跑多次各算一条），非 PR 粒度。与同级 `openlibing-nightly-rca` 互不干扰，目录与编排约定一致。

---

## 在线看板

在仓库 **Settings → Pages** 中把 Source 设为 `master` 分支根目录后，入口为：

**https://cloverrer.github.io/openLiBing-pr-analysis/out/html/**

页面是**运行时读归档**的静态壳：HTML 本身不含业务数据，打开时去拉同仓库里的 `out/archive/`（明细）与 `out/analysis/`（归因弹窗）。因此改完数据只要重出页面并推到仓库，地址上的内容就自动更新，无需另外部署。

---

## 这是什么

一言以蔽之：**脚本负责取数、归档、取证与出页，AI 只负责中间的根因结论。**

流程把每个开源组件当天的 PR 流水线执行记录全部留存，对命中异常的样本做规则定性、日志非业务取证与 AI 根因下钻，最终生成可按日回看、可逐条核对证据的看板页面。

- **采集口径**：日期一律取【流水线开始时间 startTime】；**不区分工作日**（周末与法定节假日同样统计，无执行即 0 条，仍是有效数据点）。
- **分析窗口**：默认取「前一个自然日」单日；**2026-11-22 之前的日期不再纳入分析**（页面 `ANALYSIS_START=2026-11-22`），更早的归档只作为 28 天滚动基线的样本保留。
- **P90 一律取上游**：页面展示与滚动基线用的三个 P90（执行时长 / 构建资源排队 / 测试资源排队）直接取看板接口返回的当日值，不做本地逐条自算——排队 P90 口径为平台侧独有，本地明细无法重现。

---

## 全流程步骤

| # | 步骤 | 说明 |
|---|---|---|
| 1 | 登录检测 | `auto_login.py` 自检登录态，会话过期时自动补登录 |
| 2 | 圈采集范围 | `step_1_scope` 拉看板仓清单，确定当天要采的产品与仓，带出各组件执行时长阈值 |
| 3 | 拉流水线执行明细 | `step_2_repo_runs` 逐仓拉取当日全部流水线执行记录（看板口径，增量采集） |
| 4 | 取上游 P90 | `step_2b_upstream_p90` 取执行时长 / 构建排队 / 测试排队三个 P90 |
| 5 | 逐层归档 | `step_3_archive` 按【流水线开始日】拆分，一天一目录、一组件一份 json |
| 6 | 规则定性 + 采样 | `step_4_analysis` 对前一日数据做规则定性归因，并在未达标样本里采样 |
| 7 | 任务级明细取证 | `step_5_job_detail` 对采样出的样本逐条取 job 级明细（排队 / 执行） |
| 8 | 判定 needAi | 无 needAi 样本 → 流程结束（当天无待分析数据）；有 → 继续第 9 步 |
| 9 | 日志取证（并发） | `orchestrate.py` 派发当日在分析的仓，2 个取证 worker 并行抓日志，按平台分开处理——GitCode 走原生页面接口（增量复用）、GitHub 走鉴权 token 调 REST、CodeArts 按 `projectId + pipelineId` 拉全量（串行） |
| 10 | 逐仓入队 | 取证完成后逐仓装配 AI 输入并入队 `ai_queue`（一仓一条） |
| 11 | AI 根因分析（与取证并行） | AI worker 读队列逐仓分析，按 `agent/ai_task.md` 写出结论 `result.json`——边取证边分析，不等全部抓完 |
| 12 | 按社区写回 | `ai_rca.py --apply-community` 把一个社区的全部仓结论一次性原子写回，只改 `cls.ai` / `repo.aiSummary` |
| 13 | 计算滚动基线 | `build_baseline.py` 出 28 天滚动基线 |
| 14 | 出 Top 问题榜 | `build_top_problems.py` 按影响时长排当日跨社区 Top 5 |
| 15 | 共性环境问题 | `build_common_env.py` 装配输入 → AI 二次归纳 → 合并（命中社区占比 ≥ 30% 才展示） |
| 16 | 重出页面 | `build_view_index.py` 重出首页与详情页，交付 `out/html/` 静态看板 |

顺序不可颠倒：基线先于视图，Top 榜 / 共性环境也先于视图；任何一步产出后都要重出页面才可见。

---

## 目录与文件

### 入口与配置

| 文件 | 用途 |
|---|---|
| `run_pipeline.py` | 采集段唯一入口，按序执行 7 个采集步骤，支持 `--from` / `--only` 续跑 |
| `auto_login.py` | 登录态自检 / 自动补登录 |
| `config.json` | 主配置：采集区间、目标产品、阈值、基线口径、并发、增量开关 |
| `SKILL.md` | 全流程说明书：流程、完成判据、接口与口径约束 |

### 采集步骤 `steps/`

| 文件 | 做什么 |
|---|---|
| `steps/step_1_scope.py` | 圈采集范围：产品 + 仓清单，带出组件 `targetMinutes` 阈值 |
| `steps/step_2_repo_runs.py` | 逐仓拉流水线执行明细（看板口径，增量） |
| `steps/step_2b_upstream_p90.py` | 取上游看板口径 P90（执行 / 构建排队 / 测试排队） |
| `steps/step_3_archive.py` | 逐层归档：一天一目录、一组件一份 json |
| `steps/step_4_analysis.py` | 规则定性归因（前一日），产出 `out/analysis/` |
| `steps/step_5_job_detail.py` | 采样样本任务级明细取证（job 级等待 / 执行） |

### 工具 `tools/`

| 文件 | 做什么 |
|---|---|
| `tools/orchestrate.py` | 第 2 段取证编排：并发抓日志 + 逐仓装配入队 |
| `tools/ai_queue.py` | 仓级 AI 队列读写（`--list` / `--next`） |
| `tools/ai_rca.py` | 逐仓装配 AI 输入 / 原子写回（`--apply` / `--apply-community`） |
| `tools/log_rca.py` | 逐社区抓日志、挖非业务证据与阶段重试 / 空档 |
| `tools/analyze_repo_day.py` | 单仓单日规则定性归因（采样与判定核心） |
| `tools/build_analysis_detail.py` | 归因结果 → `out/analysis/<日期>/`（step_4 调用） |
| `tools/analyze_log_rules.py` | 日志规则命中证据提取 |
| `tools/analyze_log_gaps.py` | 日志长空档分类（上传 / 下载 / 编译 / 静默） |
| `tools/build_baseline.py` | 28 天滚动基线 |
| `tools/build_top_problems.py` | 当日 Top 问题榜（跨社区） |
| `tools/build_common_env.py` | 跨社区共性环境问题装配 / 归并 |
| `tools/build_view_index.py` | 重出首页 + 详情页视图 |
| `tools/_list_needai.py` | 当日 needAi 样本清单 |
| `tools/_gc_fetch.js` / `_gh_fetch.js` / `_ca_fetch.js` | GitCode / GitHub / CodeArts 三平台日志抓取 |

### 公共库与模板

| 文件 | 用途 |
|---|---|
| `lib/browser.py` | 调试端口自举 / 复用登录态 profile |
| `lib/cdp_exec.py` | 经 CDP 在页面上下文执行取数脚本、配置读取 |
| `lib/cdp_run.js` | CDP 执行入口（Node 侧） |
| `lib/paths.py` | 统一路径常量（archive / analysis / work / state） |
| `lib/run_metrics.py` | 流水线执行级指标字段字典与换算 |
| `tpl/step_1_scope.js` … `step_5_job_detail.js` | 各步页面取数脚本模板 |
| `tpl/login_click.js` / `login_go.js` / `login_probe.js` | 登录页点击 / 跳转 / 登录态探针 |

### AI 分析口径 `agent/`

| 文件 | 用途 |
|---|---|
| `agent/ai_task.md` | AI 根因任务书：读证据 → 写结论的规范 |
| `agent/analysis_profile.json` | 分类体系 / 置信度分档 / 面向业务的措辞规范 |
| `agent/agent_task.md` | 流程编排任务书 |

### 产物

| 路径 | 用途 |
|---|---|
| `out/archive/` | 逐日归档：一组件一天一份 json，**最终交付物，只增不删** |
| `out/analysis/` | 逐日归因产物：规则结论 + 日志证据 + AI 结论 |
| `out/html/` | 看板展示层：`index.html` / `community.html`（弹窗运行时直读 archive + analysis） |

---

## 口径与判据

### 统计量

按「先单日、再跨日」两级聚合：

1. **单日 P90**：某天某组的样本按执行时长升序，取第 `⌊0.9 × N⌋` 个（N = 当天样本数，向下取整）。
2. **基线中位数**：滚动窗口内各活跃日单日 P90 的中位数，无执行日不计入。
3. **MAD**：`1.4826 × median( 每个活跃日单日 P90 与基线中位数的绝对差 )`；乘 1.4826 使其在正态下与标准差可比。
4. **滚动窗口**：28 天，逐日滚动；不足 28 天时从归档起点起算。

### 偏离判据

偏离量统一为 `max( min(k × MAD, 基线 × 封顶), 绝对下限 )`，代入各档系数得判定上界：

| 档位 | 判定条件 |
|---|---|
| 超阈值 | 执行时长 P90 > 社区 `targetMinutes`（缺省 60 min），或 构建 / 测试资源排队 P90 > 5 min |
| 明显偏离 | 执行时长 P90 > `基线 + max( min(2 × MAD, 0.4 × 基线), 10 min )` |
| 轻度偏离 | 执行时长 P90 > `基线 + max( min(1 × MAD, 0.2 × 基线), 5 min )` |

**为什么这么算**：`k × MAD` 给出相对自身抖动的灵敏度（1× 记轻微、2× 记明显）；`基线 × 封顶` 防止 MAD 本就大、波动剧烈的组阈值被放得过宽；`绝对下限` 防止基线极小的稳定仓被一两分钟的正常抖动触发。三者取 max/min 复合，兼顾灵敏度与稳健性。

### 重试判定

判据为「同一原生阶段内任务的入队时间是否明显错开」，三平台统一；任一命中即判该阶段被平台重试：

1. **任务入队时间错开**：同一原生阶段内，某任务比该阶段最早入队的任务晚 ≥ 5 min 才入队，且该任务确有执行（≥ 1 min）。
2. **单任务阶段的跨度对不上**：某阶段只有一个任务时，阶段的真实起止跨度比该任务的「等待 + 执行」时长大 ≥ 5 min。
3. **日志出现重试标记**：任务 job 日志里出现 `[Manual Retry]`，出现几次即重试几次。

**正常串行编排不算重试**：同一原生阶段内声明了依赖更早任务的下游任务（GitCode 记为 `depends_on`），它的晚入队只是等上游任务跑完（如联合阶段 `Buld and UT` 里 UT 声明 `depends_on:["Build_arm"]`），属流水线正常编排，不计入重试。仅当该阶段本身带平台重试暂停（`pause_time > 0`）时，说明确有平台重试，此时不再豁免。

判定一律按流水线返回的**原生阶段**，不按平台侧 build/test/check 的关键字归类。原生字段仅作佐证：GitCode 取 `depends_on`（依赖声明，用于识别正常串行）、`inherited_from_job_run_id`（承接自前一次执行，非空即被重试过）、`apply_time`（平台下发时刻）、`pause_time`（平台重试暂停）；GitHub 取 `run_attempt`（流水线级）/ `attempt`（job 级）；CodeArts 无原生计数字段（`last_dispatch_id` 只是最近下发 id，不是重试次数）。判据用「任务入队时间」而非「开始执行时间」，否则长时间排队但没重试的样本会被误判成重试。

### 采样

- 采样池仅取「未达标」样本（命中任一异常标记，单侧只看变慢）。
- 每仓：未达标样本内按执行时长降序取 **Top2** + 其余未达标样本**随机 3 条**，最多 **5 条**，不足则有多少取多少。
- 当日全部样本均达标时回退按执行时长取头部，避免样本区为空。

### 其他口径

- **P90**：执行 / 构建排队 / 测试排队三个 P90 一律取看板接口返回的当日值，本地不自算（排队 P90 为平台侧独有口径）。
- **排队偏离**：仅超 5 min 硬红线但未超经验值基线 → 只标「超 5 min 红线」不标偏离；超出经验值基线才标偏离，用以区分长期资源短缺与单次临时短缺。
- **影响时长**（Top 榜排序）= `max(执行时长 − 该仓当日基线中位数, 0) + max(排队时长 − 5 min, 0)`，衡量「比预期多拖了多久」而非总时长。
- **共性环境门槛**：同一环境问题命中社区占比 ≥ 30%（分母 = 当日有 PR 的社区数）才判为平台侧共性。
- **空档判定**：流水线中段空档按任务区间间隔 ≥ 5 min；job 日志内长空档告警 180s / 严重 300s。
- **分析窗口**：默认取前一个自然日；更早日期不纳入分析（`ANALYSIS_START = 2026-11-22`），只作 28 天基线样本。

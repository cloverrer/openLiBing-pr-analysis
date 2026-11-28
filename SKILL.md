---
name: openlibing-pr-rca
description: openLiBing PR 执行时长分析全流程（一次调用跑完三段）：① 采集归档（python run_pipeline.py，默认前一个自然日）→ ② 日志取证 + AI 根因（tools/log_rca.py → tools/ai_rca.py --input → AI 写结论 → --apply）→ ③ 看板数据回填（build_baseline.py → build_top_problems.py → build_common_env.py → build_view_index.py）。当用户要求「PR 执行时长分析」「PR 不达标/超阈值根因分析」「更新 PR 看板」「拉前一日 PR 流水线数据」时调用。
---

# openLiBing PR 执行时长分析（采集 → 日志取证 + AI 根因 → 看板回填）

**一处入口、一套流程、一次做完：采集 → 日志取证 + AI 根因 → 看板数据回填。** 脚本负责取数、归档、取证、出页；AI 只负责中间的根因结论。三段之间没有可选项，也没有「先跑到这里，剩下的下次再说」。

口径与工程运营看板「PR 执行时长」页完全对齐：粒度 =【流水线执行】（`category=ops-pr-pipeline-run-detail`，同一 PR 可重跑多次、各算一条），非 PR 粒度。与 `openlibing-nightly-rca` 同级、互不干扰，目录与编排约定一致。

**日期**：默认取「前一个自然日」单日（`config.date_range` 留空即此模式；仅在回溯补数时才显式填区间，或用 `--start <D> --end <D>` 临时覆盖）。日期一律取【流水线开始时间 startTime】；**不区分工作日**，周末与法定节假日同样统计（无执行即 0 条，仍是有效数据点）。**2026-11-22 之前的日期不再纳入分析**（页面 `ANALYSIS_START=2026-11-22`），更早的归档只作为 28 天滚动基线的样本保留。

## 第 0 段 登录态自检 / 自动登录（脚本执行）

```powershell
python auto_login.py              # 已登录则直接退出；未登录则点「登录」走 GitCode 单点静默补登录
python auto_login.py --clicks 1   # 最多点几次登录（默认 2）
python auto_login.py --port 9222  # 指定调试端口（默认取 config.chrome.debug_port）
```

openLiBing 登录态会过期；过期后第 1 步取数直接报 `EMPTY_BODY`/`NOT_LOGGED_IN`（接口 401）。本段用
`ops-overview/main` 是否返回 `code=200` 判定登录态（csrf cookie 在未登录时也可能存在，不能单独当依据）。
退出码 `0` = 已登录，可接着跑第 1 段；`1` = GitCode 会话也过期、需人工扫码/输密码（脚本会保留登录页标签页）。

## 第 1 段 采集归档（脚本执行）

```powershell
python run_pipeline.py                                      # 默认取前一个自然日单日、全部目标产品
python run_pipeline.py --start 2026-11-24 --end 2026-11-24  # 回溯补数：显式指定单日 / 区间
python run_pipeline.py --from stepN                         # 从某步续跑
python run_pipeline.py --only step2                         # 只跑单步
python run_pipeline.py --fresh                              # 跳过增量，全量重取（回溯补历史）
```

一条命令跑完：浏览器自举 → 社区/仓清单 → 逐仓流水线执行明细 → 上游看板口径 P90 → 归档 → 规则定性归因 → 采样样本任务级明细。

步骤：`step_1_scope` → `step_2_repo_runs` → `step_2b_upstream_p90` → `step_3_archive` → `step_4_analysis`（前一日规则定性）→ `step_5_job_detail`（采样样本 job 级明细）。

- 退出码 `0`：采集与归档完成，**必须接着做第 2 段**。
- 退出码 `42`：当天没有任何待分析数据，流程到此结束（唯一的提前结束条件）。
- 退出码非 `0`：按日志修好，用 `python run_pipeline.py --from stepN` 续跑，不得跳过。

终端只透传步骤头与 `!!` 错误行，完整输出在 `out/state/run_pipeline.log`（不要整读，需要时 `Get-Content out\state\run_pipeline.log -Tail 50`）。

## 第 2 段 日志取证 + AI 根因（agent 必须执行，脚本不做）

生产者-消费者：**2 个取证 worker 并发取日志 → 逐仓入队 → AI 读队列逐仓分析 → 一个社区一次性写回**。
入队粒度「一仓一条」，写回粒度「一个社区一次」，单仓失败不影响同社区其它仓，逐仓列明，避免整个社区无感知。

```powershell
python tools/orchestrate.py --date <D>            # 2 取证 worker 并发取证，自动逐仓装配输入并入队（CodeArts 社区串行）；收尾写生产结束哨兵
python tools/orchestrate.py --date <D> --list     # 只列出将取证的社区（不执行）
python tools/ai_worker.py --date <D> --status     # 队列 + 哨兵状态：pending / done / failed / ready
python tools/ai_worker.py --date <D> --wait       # 阻塞取件：有就绪条目→返回一条(0)；池空且生产结束→done(3)；否则 waiting(10)
python tools/ai_queue.py --date <D> --list        # 查看队列与进度：pending / done / failed
# AI 按 agent/ai_task.md 逐仓写出结论文件 out/state/ai/<D>/<C>_<R>.result.json
python tools/ai_rca.py --date <D> --community <C> --apply-community   # 一个社区一次性原子写回全部仓结论
```

- 只对**有 needAi 样本**的社区 / 仓执行；当日执行正常、无任何命中的仓不分析、不采样。
- 写回是「整社区一次性原子写」：`--apply-community` 会打印已写回 / 待分析 / 失败仓，失败仓需单独重跑。
- 失败社区要诚实地重跑，不跳、不合并：`python tools/orchestrate.py --date <D> --communities <失败社区>`。
- 写回成功后立刻做第 3 段，不要在这里收工；尚未处理的社区，首页「状态」列当日显示「待AI分析」。
- 消费者「轮询 + 生产结束哨兵」驱动：全程取证结束时 `orchestrate.py` 写 `out/state/ai/<D>/_producer_done.json`；`ai_worker.py` 据此判定——队列有就绪条目就取件（退出码 0）、池子清空且哨兵在即 done（3，停止等待）、池子空但生产未结束即 waiting（10）。仅输入已装配（`ready`）的条目才派发；局部 `--communities` 运行不写哨兵，避免消费者对整日提前收尾。
- 细粒度控制可回退到底层命令：`log_rca.py --date <D> --community <C> --all`、`ai_rca.py ... --repo-name <R> --input/--apply`。
- AI 只做「读证据 → 写根因结论」：写回只允许改 `cls.ai` / `repo.aiSummary`，不改任何指标、规则结论、日志证据。
- 分析口径（分类体系、置信度分档、**面向业务方的措辞规范**、取证路径）在 `agent/ai_task.md` 与 `agent/analysis_profile.json`；禁止使用「末波 / 晚波 / 五笔 / 该波」等内部黑话。

## 第 3 段 看板数据回填（脚本执行）

```powershell
python tools/build_baseline.py                                     # 滚动基线（28 天窗口，取归档末日）
python tools/build_top_problems.py --date <D> --apply              # 当日 Top 问题榜 → out/work/top_problems.json
python tools/build_common_env.py --date <D> --input                # 跨社区共性环境问题：装配输入
# AI 二次归纳 → out/state/ai/<D>/_common_env.result.json
python tools/build_common_env.py --date <D> --apply                # 合并进 out/work/common_env.json
python tools/build_view_index.py                                   # 重出首页 + 详情页视图（缺省取 config.date_range / 基线全区间）
```

第 2 段写回的是归因产物里的 `cls.ai` / `repo.aiSummary`；页面数据运行时读归档，但首页 / 详情的**静态壳与索引仍需重跑本段**才算这份报告可交付。顺序不能换：基线先于视图，Top 问题榜 / 社区共性先于视图。

## 完成判据（三条同时满足才算跑完）

1. `python run_pipeline.py` 退出码 `0`（当天无数据时为 `42`）
2. 当日 needAi 样本全部已有 `cls.ai`（每个社区 `ai_rca.py --apply-community` 均成功）
3. `python tools/build_view_index.py` 已执行，归档与页面生成均无报错

**禁止**：只跑第 1 段就结束或汇报「已完成」；把「待 AI 根因 N 条」当成任务完成；用「下一步」的口吻把第 2 段留给人；AI 改 HTML、改归档、抓接口。

## 接口（均由前端 chunk + 探针实测确认）

| 用途 | 方法 | 路径 | 关键参数 |
|---|---|---|---|
| 产品清单 | POST | `/gateway/openlibing-ops/manage/ops-overview/main` | startDate / endDate / page / pageSize |
| **仓明细（口径同看板）** | POST | `/gateway/openlibing-ops/manage/common/detail` | `category=ops-repo-detail`、projectId、startDate/endDate、page/pageSize（≤100）；返回**纳入运营统计**的仓（非平台全量仓），含 repoId / repoName / repoUrl / platform / branch |
| **逐仓流水线执行明细（看板口径）** | POST | `/gateway/openlibing-ops/manage/common/detail` | `category=ops-pr-pipeline-run-detail`、**projectId + repoId**、repoUrl、startDate/endDate、page/pageSize（≤100）、`pipelineStatus='true'`、`filterByShowConfig=true`；**缺 projectId 返回 40001** |
| **上游 P90（页面与基线口径）** | POST | `ops-overview/main`（社区级）/ `common/detail`（`category=ops-repo-detail`，仓级） | 逐日 `startDate=endDate=当日`、page/pageSize（**≤100**，>100 报「请求参数异常」）；社区级字段 `prDurationP90/buildQueueP90/dtQueueP90/targetMinutes`，仓级字段 `prDuration/buildQueueP90/dtQueueP90` |
| **采样样本任务级明细** | POST | `/gateway/openlibing-ops/manage/common/detail` | `category=ops-pr-pipeline-job-detail`、**必填 pipelineRunId**（只支持单个 runId 逐条取，无法批量），jobType ∈ BUILD / CHECK / DT / OTHER |
| 单次执行取证 | POST | `/gateway/openlibing-ops/manage/pipeline/info` | type=`pipeline`\|`workflow`(github/gitcode), pipelineRunId, repoUrl |
| 鉴权 | — | 同源 fetch | Header `Csrf-Token-Open-Li-Bing`（取自 cookie `csrf-token-open-li-bing`）+ 登录态 cookie |

**pipelineStatus 的语义**（探针实测，单仓单日）：`'true'` = 只取成功执行（`status=COMPLETED`，看板默认）；
`'false'` = 只取失败执行（`status=FAILED`）；不传 / 空串 = 全部（= true + false）。
`filterByShowConfig` 对返回条数无影响。采集侧默认 `pipelineStatus='true'`，可在 `config.collect.run_pipeline_status` 调整。

指标字段（流水线执行级，单位统一为**分钟**，`npuHours` 为小时）：
主指标 `durationMinutes`（流水线执行时长）；编译 `buildAvg/MaxDurationMinutes`、`buildAvg/MaxPendingMinutes`；
测试 `dtAvg/MaxDurationMinutes`、`dtAvg/MaxPendingMinutes`；检查 `checkAvg/MaxDurationMinutes`；资源 `npuHours`。
字段字典见 `lib/run_metrics.py`。

## 口径与规则

- **日期**：一律取【流水线开始时间 startTime】（与看板「PR 执行时长」页一致）
- **不区分工作日**：流水线在周末与法定节假日同样执行、同样纳入统计；默认区间取「前一个自然日」单日，
  不做工作日回溯，也不排除任何自然日（无执行的日子即 0 条，照样是有效数据点）
- **采集范围**：以 `step_1_scope` 的看板仓明细（`ops-repo-detail`）为唯一依据，
  逐仓直接拉流水线执行；无流水线的仓自然返回 0 条，不做前置空仓筛除
- **P90 一律取上游**：页面展示与滚动基线用的三个 P90（执行时长 / 构建资源排队 / 测试资源排队）
  直接取看板接口返回的当日值（`step_2b_upstream_p90`），**不再本地逐条自算**——
  排队 P90 口径为平台侧独有，本地明细无法重现
- **增量采集**：`config.cache.enabled=true` 时，第 2 步只请求「已采集截止日 + 1 ~ 请求截止日」的新区间、
  第 3 步只重写本次区间，区间外历史归档原样保留；回溯补更早历史用 `run_pipeline.py --fresh` 走全量重取
- **浏览器自举**：调试端口（默认 9222）不通时按 `config.chrome` 自动拉起 Chrome 并导航到看板，
  复用与 nightly-rca 同一 profile 以共享登录态

## 产物

```
out/archive/<日期>/<开源组件名>.json   ← 采集交付物（该组件当日全部仓的流水线执行明细，全字段）
out/archive/_range.json               ← 本次采集的区间级汇总（仓级条数、失败/未归属清单）
out/work/                             ← 第 1/2 步原始响应 + 派生数据（每次覆盖）
out/work/upstream_p90.json            ← 第 2b 步上游 P90（社区级 + 仓级，逐日三个 P90）
out/work/baseline.json                ← 滚动基线（tools/build_baseline.py 生成）
out/work/step_5_job_detail.json       ← 第 5 步任务级明细原始返回
out/work/top_problems.json            ← 当日 Top 问题榜（tools/build_top_problems.py）
out/work/common_env.json              ← 跨社区共性环境问题（tools/build_common_env.py）
out/analysis/<日期>/<开源组件名>.json  ← 归因产物（规则定性 cls.points + 日志证据 cls.logRca + AI 结论 cls.ai / repo.aiSummary）
out/state/ai/<日期>/                  ← AI 输入/结论文件（<社区>_<仓>.input.json / .result.json、_common_env.*）
out/state/run_pipeline.log            ← 完整采集日志（终端只透传关键行）
out/html/                             ← 看板展示层（index.html / community.html；弹窗明细运行时直读 out/archive）
```

归档按【流水线开始日】逐日拆分：一天一个目录、一个开源组件一份 json，区间跨多日时自动拆开，
下游可直接取「组件 × 天」序列；当天无执行的组件不落文件。

> 旧 PR 粒度（`category=pr` / `pr.json` / PR 创建时间）的代码与归档**已废弃并删除**
> （无价值，不再留档）：采集范围、字段字典、归档产物全部以本页的流水线执行口径为准。

## 依赖

- Chrome/Edge（带远程调试端口）+ 已登录 openLiBing
- Node（`lib/cdp_run.js` 经 CDP 在页面上下文执行取数脚本）
- Python 3（标准库即可）

## 需要改代码时才看

| 想改什么 | 去哪 |
|---|---|
| 某一步采集逻辑 | 对应 `steps/step_*.py` 头部 docstring |
| 归因判定 / 基线 / 采样口径 | `tools/analyze_repo_day.py`、`tools/build_analysis_detail.py`、`docs/分析方案.md` |
| 取证并发编排 / AI 队列 | `tools/orchestrate.py`（2 worker 取证 + 仓级入队）、`tools/ai_queue.py`（队列读写） |
| 日志非业务取证 | `tools/log_rca.py`、`tools/analyze_log_rules.py`、`tools/analyze_log_gaps.py` |
| AI 根因输入/写回 | `tools/ai_rca.py`（`--input` / `--apply` / `--apply-community`）、`agent/ai_task.md`、`agent/analysis_profile.json` |
| 跨社区共性 / Top 问题榜 | `tools/build_common_env.py`、`tools/build_top_problems.py` |
| 页面生成 | `tools/build_view_index.py` + `tpl/` |
| 接口、陷阱、归档结构、配置项 | 本页「接口」段 + `docs/实施方案.md`；判定口径见 `docs/分析方案.md` |

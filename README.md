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

一言以蔽之：**脚本负责取数、归档与出页，AI 只负责中间的根因结论。**

流程把每个开源组件当天的 PR 流水线执行记录全部留存，对命中异常的样本做规则定性、日志非业务取证与 AI 根因下钻，最终生成可按日回看、可逐条核对证据的看板页面。

- **采集口径**：日期一律取【流水线开始时间 startTime】；**不区分工作日**（周末与法定节假日同样统计，无执行即 0 条，仍是有效数据点）。
- **分析窗口**：默认取「前一个自然日」单日；**2026-11-22 之前的日期不再纳入分析**（页面 `ANALYSIS_START=2026-11-22`），更早的归档只作为 28 天滚动基线的样本保留。
- **P90 一律取上游**：页面展示与滚动基线用的三个 P90（执行时长 / 构建资源排队 / 测试资源排队）直接取看板接口返回的当日值，不做本地逐条自算——排队 P90 口径为平台侧独有，本地明细无法重现。

---

## 快速开始

### 环境要求

- **Python 3**（实测 3.10；纯标准库，无第三方依赖，无需 pip install）
- **Chrome / Edge**：采集走 CDP 调试端口，脚本在端口不通时按 `config.chrome` 自动拉起浏览器并复用登录态
- **Node**：`lib/cdp_run.js` 经 CDP 在页面上下文执行取数脚本
- 已登录 openLiBing 看板

### 三段流程（一次跑完，中间不能停）

```powershell
# 第 0 段 登录态自检 / 自动登录（会话过期时补登录）
python auto_login.py

# 第 1 段 采集归档（脚本）：圈范围 → 拉流水线执行 → 上游 P90 → 归档 → 规则定性 → 采样取证
python run_pipeline.py

# 第 2 段 日志取证 + AI 根因（agent 执行，脚本不做）
python tools/_list_needai.py <D>                                   # 当日 needAi 样本清单（按社区/仓）
python tools/log_rca.py --date <D> --community <C> --all           # 逐社区抓日志、挖非业务证据
python tools/ai_rca.py --date <D> --community <C> --repo-name <R> --input   # 逐仓装配 AI 输入
#   AI 按 agent/ai_task.md 写出结论 out/state/ai/<D>/<C>_<R>.result.json
python tools/ai_rca.py --date <D> --community <C> --repo-name <R> --apply   # 原子写回

# 第 3 段 看板数据回填（脚本）
python tools/build_baseline.py                                     # 滚动基线（28 天窗口）
python tools/build_top_problems.py --date <D> --apply              # 当日 Top 问题榜
python tools/build_common_env.py --date <D> --input                # 跨社区共性环境问题：装配输入
#   AI 二次归纳 → out/state/ai/<D>/_common_env.result.json
python tools/build_common_env.py --date <D> --apply                # 合并进 out/work/common_env.json
python tools/build_view_index.py                                   # 重出首页 + 详情页视图
```

顺序不能换：基线先于视图，Top 问题榜 / 社区共性先于视图。默认取「前一个自然日」，不回溯历史窗口。

### 完成判据（三条同时满足才算跑完）

1. `python run_pipeline.py` 退出码 `0`（当天无任何待分析数据时为 `42`，是唯一允许的提前结束条件）
2. 当日 needAi 样本全部已有 `cls.ai`（逐仓 `ai_rca.py --apply` 均成功）
3. `python tools/build_view_index.py` 已执行，归档与页面生成均无报错

退出码非 `0`：按 `out/state/run_pipeline.log` 修好后用 `python run_pipeline.py --from stepN` 续跑，不得跳过。

---

## 命令行参数

| 参数 | 说明 |
|---|---|
| （无参） | 默认取「前一个自然日」单日、全部目标产品 |
| `--start / --end` | 指定采集区间，如 `--start 2026-11-24 --end 2026-11-24` |
| `--products` | 限定产品，逗号分隔；`all` 表示全部 |
| `--from stepN` | 从指定步骤续跑（含），前面步骤产物直接复用 |
| `--only stepN` | 只跑单步，如 `--only step2` |
| `--fresh` | 跳过增量，全量重取（回溯补历史时用） |
| `--retries N` | 每步失败后的自动重试次数（默认 1） |
| `--no-launch-browser` | 采集前不自动拉起 Chrome（已手工开好调试端口时） |

终端只透传步骤头与 `!!` 错误行，完整输出落在 `out/state/run_pipeline.log`：

```powershell
Get-Content out\state\run_pipeline.log -Tail 50 -Wait
```

---

## 采集步骤一览

| 步骤 | 内容 |
|---|---|
| `step_1_scope` | 采集范围圈定（产品 + 仓清单，带出看板 `targetMinutes` 阈值） |
| `step_2_repo_runs` | 逐仓拉流水线执行明细（看板口径） |
| `step_2b_upstream_p90` | 上游看板口径 P90（逐日 · 社区级 + 仓级） |
| `step_3_run_evidence` | 单次执行取证（预留，`analysis.enabled=false` 时空转） |
| `step_4_archive` | 逐层归档（一天一个目录、一个组件一份 json） |
| `step_5_analysis` | 规则定性归因（前一日，产出 `out/analysis/`） |
| `step_6_job_detail` | 采样样本任务级明细取证（job 级等待 / 执行） |

---

## 目录结构

```
run_pipeline.py          采集段唯一入口（step_1 ~ step_6）
auto_login.py            登录态自检 / 自动登录
config.json              主配置（区间、产品、口径、浏览器、并发、缓存）
config.local.json        本机私有配置（GitHub token 等凭据，已 gitignore，不入库）
SKILL.md                 全流程说明书（三段流程、完成判据、口径约束、接口清单）
agent/                   AI 分析口径：ai_task.md + analysis_profile.json（+ agent_task.md）
steps/                   各采集步骤（step_1_scope … step_6_job_detail）
lib/                     公共库：browser / cdp_exec / cdp_run.js / paths / run_metrics
tools/                   取数、日志取证、基线 / 榜单 / 出页、AI 装配与写回工具
tpl/                     页面取数脚本模板（step_*.js / login_*.js）
docs/                    分析方案 / 实施方案 / 方案（改口径或改代码时才看）
out/
  archive/               逐日归档（最终交付物，只增不删）
  analysis/              逐日归因产物（规则结论 + 日志证据 + AI 结论）
  html/                  展示层静态壳（index.html / community.html）
  report/                分析报告 HTML
  work/                  第 1/2 步中间产物（每次重跑覆盖）
  state/                 run_pipeline.log 与增量采集游标
  logs/                  运行时抓取的流水线 / 任务日志（体积大，已 gitignore）
```

---

## 产物结构

```
out/archive/<日期>/<开源组件名>.json   ← 采集交付物（该组件当日全部仓的流水线执行明细，全字段）
out/archive/_range.json               ← 本次采集的区间级汇总
out/analysis/<日期>/<开源组件名>.json  ← 归因产物：规则定性 cls.points + 日志证据 cls.logRca + AI 结论 cls.ai / repo.aiSummary
out/state/ai/<日期>/                   ← AI 输入 / 结论文件（<社区>_<仓>.input.json / .result.json、_common_env.*）
out/work/upstream_p90.json            ← 上游 P90（社区级 + 仓级，逐日三个 P90）
out/work/baseline.json                ← 滚动基线（build_baseline.py 生成）
out/work/top_problems.json            ← 当日 Top 问题榜（build_top_problems.py）
out/work/common_env.json              ← 跨社区共性环境问题（build_common_env.py）
out/html/                             ← 看板展示层（index.html / community.html；弹窗运行时直读 out/archive + out/analysis）
```

归档按【流水线开始日】逐日拆分：一天一个目录、一个开源组件一份 json，区间跨多日时自动拆开，当天无执行的组件不落文件。

> 旧 PR 粒度（`category=pr` / `pr.json` / PR 创建时间）的代码与归档已废弃删除，字段与产物全部以流水线执行口径为准。

---

## 口径与规则

- **日期**：一律取【流水线开始时间 startTime】，与看板「PR 执行时长」页一致。
- **不区分工作日**：周末与法定节假日同样统计；无执行的日子即 0 条，照样是有效数据点。
- **采集范围**：以 `step_1_scope` 的看板仓明细（`category=ops-repo-detail`）为唯一依据，逐仓直接拉流水线执行；无流水线的仓自然返回 0 条。
- **P90 取上游**：页面与基线的三个 P90 直接取看板接口当日值，不本地自算。
- **异常判定三层**：超阈值（执行时长 P90 > 组件 `targetMinutes`，或任一排队 P90 > 5 min 绝对红线）→ 明显偏离 → 轻度偏离；明显 / 轻度偏离为执行时长相对滚动基线的「基线 + MAD 分档」判定。
- **滚动基线**：28 天窗口，采用「先按天取当日 P90 → 再对所有活跃天的当日 P90 取中位数」的两段聚合，避免单日大样本量淹没基线。
- **采样**：仅在未达标样本范围内取执行时长 Top2 + 其余未达标样本随机 3 条（不做去重）。
- **增量采集**：`config.cache.enabled=true` 时只请求「已采集截止日 + 1 ~ 请求截止日」的新区间，区间外历史归档原样保留；回溯补历史用 `--fresh` 走全量。
- **重试识别**：按平台原生字段或同阶段任务入队晚波特征判定阶段重试，结论文案统一为「XX 阶段被平台重试 N 次」。

---

## 平台适配

| 平台 | 日志取证方式 |
|---|---|
| **GitCode** | 原生页面接口，`tools/_gc_fetch.js` 抓 job 级 + stage 级日志（增量，已存在则复用） |
| **GitHub Actions** | 鉴权 token 调官方 REST 接口，`tools/_gh_fetch.js` 拉取 job 日志 |
| **CodeArts** | `projectId + pipelineId` 拉全量 job 日志，`tools/_ca_fetch.js`，含 CodeArts 专属时间前缀识别与时区折算 |

三个平台的空档探测器统一使用「告警 180s / 严重 300s」阈值。

---

## 配置

**`config.json`**（在 git 里，随仓库公开）：`date_range` 采集区间、`target` 采集范围与排除项、`community_thresholds` 组件级阈值、`baseline` 基线口径、`sampling` 采样配额、`analysis` AI 开关、`chrome` 浏览器自举、`collect` 并发与重试、`cache` 增量开关。

**凭据不要写进 `config.json`**——该文件在 git 里，`ghp_` 开头的 token 会被 GitHub secret scanning 自动吊销。GitHub token 放 `config.local.json`（已 gitignore，不入库）或环境变量 `GITHUB_TOKEN`（优先级更高）。

---

## 常用工具

| 工具 | 用途 |
|---|---|
| `tools/_list_needai.py <D>` | 当日 needAi 样本清单（第 2 段的入口） |
| `tools/log_rca.py` | 逐社区抓日志、挖非业务证据与阶段重试 / 空档信号 |
| `tools/ai_rca.py` | 逐仓装配 AI 输入（`--input`）/ 原子写回 AI 结论（`--apply`） |
| `tools/analyze_repo_day.py` | 单仓单日规则定性归因（采样与判定核心） |
| `tools/build_analysis_detail.py` | 归因结果 → `out/analysis/<日期>/<组件>.json`（step_5 调用） |
| `tools/analyze_log_rules.py` | 日志规则命中证据提取 |
| `tools/analyze_log_gaps.py` | 日志长空档分类（产物上传 / 依赖下载 / 编译 / 静默） |
| `tools/build_baseline.py` | 28 天滚动基线 |
| `tools/build_top_problems.py` | 当日 Top 问题榜（跨社区） |
| `tools/build_common_env.py` | 跨社区共性环境问题装配 / 归并 |
| `tools/build_view_index.py` | 重出首页 + 详情页视图 |

---

## 交付前检查

```powershell
python run_pipeline.py            # 退出码 0（无数据时 42）：采集归档完成
# 逐仓 ai_rca.py --apply 写回 AI 结论，确认当日 needAi 样本 cls.ai 齐全
python tools/build_view_index.py  # 重出页面，归档与页面生成均无报错
```

改口径只改 `config.json`；改采集逻辑看对应 `steps/step_*.py` 头部 docstring；判定 / 基线 / 采样口径见 `docs/分析方案.md`；完整流程说明见 `SKILL.md`。

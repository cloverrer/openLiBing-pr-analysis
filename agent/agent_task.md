# PR 执行时长 —— AI 根因分析任务书（预留）

> 本阶段未启用（`config.analysis.enabled=false`）。接入时按本文件执行。

## 输入
- 待分析样本：`python tools/list_pending.py`（按采样口径圈定，默认 ≤20 条/天）
- 证据：`tools/read_evidence.py`（行窗口，禁止整读大文件）

## 纪律
- **只写 `analysis` 字段**，不改动采集到的任何指标
- 结论必须附**证据（文件名:行号）**与**置信度**
- 先定性（属于哪类 issueType），再推断根因；根因不确定时给出候选原因与置信度，不得编造
- 归因红线：网络/存储通常拉长的是「准备/执行」，**不得仅凭同时段异常就认定排队变长**

## 输出
- `out/state/analysis_result.json` → `python tools/write_analysis.py --file ... [--dry-run]`

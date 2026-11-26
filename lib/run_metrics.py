# -*- coding: utf-8 -*-
"""流水线执行明细字段字典与解析（采集侧）。

口径与工程运营看板「PR 执行时长」页完全一致：`common/detail` 表
**category=ops-pr-pipeline-run-detail**（流水线执行粒度，非 PR 粒度；同一 PR 可重跑多次）。
日期字段取【流水线开始时间 startTime】，筛选条件 `pipelineStatus='true'`（= 成功执行）。

字段名取自该接口实际返回（已探针核对，2026-11 口径）：

  主指标  durationMinutes               流水线执行时长（分钟，页面 P90 依据）
  编译    buildAvgDurationMinutes       编译平均执行时长
          buildAvgPendingMinutes       编译平均排队时长
          buildMaxDurationMinutes      编译最长执行时长
          buildMaxPendingMinutes       编译最长排队时长
  测试    dtAvgDurationMinutes          测试平均执行时长
          dtAvgPendingMinutes          测试平均排队时长
          dtMaxDurationMinutes         测试最长执行时长
          dtMaxPendingMinutes          测试最长排队时长
  检查    checkAvgDurationMinutes       检查平均执行时长
          checkMaxDurationMinutes      检查最长执行时长
  资源    npuHours                      NPU 卡时（小时）

「时长」与「排队」的区分：*DurationMinutes = 任务执行时长；*PendingMinutes = 排队时长。
所有数值字段可能为 "" / "--" / null（=无数据），统一经 num() 归一化为 float 或 None。
单位一律为【分钟】（npuHours 为小时），采集侧不再做单位换算。
"""
from lib.cdp_exec import is_blank

# 指标分组：(阶段key, 中文名, [字段...])
STAGE_METRICS = [
    ("run", "流水线执行", [
        "durationMinutes",
    ]),
    ("build", "编译", [
        "buildAvgDurationMinutes", "buildAvgPendingMinutes",
        "buildMaxDurationMinutes", "buildMaxPendingMinutes",
    ]),
    ("dt", "测试", [
        "dtAvgDurationMinutes", "dtAvgPendingMinutes",
        "dtMaxDurationMinutes", "dtMaxPendingMinutes",
    ]),
    ("check", "检查", [
        "checkAvgDurationMinutes", "checkMaxDurationMinutes",
    ]),
    ("res", "资源", [
        "npuHours",
    ]),
]

ALL_METRIC_FIELDS = [f for _k, _n, fs in STAGE_METRICS for f in fs]

# 流水线执行级的身份与业务字段（非指标，直接透传；字段名以接口实际返回为准）
RUN_IDENTITY = ["pipelineRunId", "pipelineId", "pipelineName", "runNumber",
                "status", "startTime", "endTime", "platform",
                "repoId", "repoName", "repoUrl"]


def num(v):
    """数值归一化：""/--/null/NaN -> None；数字串 -> float；数字原样。"""
    if is_blank(v):
        return None
    if isinstance(v, bool):
        return float(v)
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).strip())
    except (TypeError, ValueError):
        return None


def extract_metrics(row):
    """从一条流水线执行明细中抽取全部指标，返回 {字段: float|None}。"""
    return {f: num((row or {}).get(f)) for f in ALL_METRIC_FIELDS}


def pick_identity(row, fields):
    """抽取身份/业务字段（保留原值，便于归档与溯源）。"""
    out = {}
    for f in fields:
        if f in (row or {}):
            out[f] = row.get(f)
    return out

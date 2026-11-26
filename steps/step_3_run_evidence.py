# -*- coding: utf-8 -*-
"""第 3 步 单次流水线执行取证（证据层·预留）。

本阶段 config.analysis.enabled=false，默认不采集 —— 只做数据采集，
单次执行的 job/任务级时长与排队留到接 AI 根因分析时按需取证。
接口已就绪：POST pipeline/info {type:'pipeline'|'workflow', pipelineRunId, repoUrl}
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from lib.cdp_exec import OUT_DIR, load_config, load_json, save_json


def main():
    cfg = load_config()
    enabled = bool((cfg.get("analysis") or {}).get("enabled"))
    src = OUT_DIR / "step_2_repo_runs.json"
    if not src.exists():
        print("!! 缺少 step_2_repo_runs.json，请先跑第 2 步")
        return 1
    s3 = load_json(src)
    total = (s3.get("counts") or {}).get("runs", 0)
    if not enabled:
        print("== 第 3 步：AI 分析未启用（config.analysis.enabled=false），跳过单次执行取证；"
              "已采集流水线执行 %d 条，接口 pipeline/info 已预留" % total)
        return 0
    print("!! 第 3 步取证尚未实现（预留）：请在接入 AI 分析时基于采样结果实现")
    return 0


if __name__ == "__main__":
    sys.exit(main())

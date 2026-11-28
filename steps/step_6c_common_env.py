# -*- coding: utf-8 -*-
"""第 6c 步 跨社区共性环境问题（缺省取归档末日）。

首页「共性环境问题」模块的数据源是 out/work/common_env.json，同样是 build_view_index 只注入、
不会自己算。以前这一步独立在流程外，漏跑时首页会显示上一版（或不显示），因此并到采集段、
排在 Top 榜之后、重出页面之前。

链路（详见 tools/build_common_env.py）：
  out/analysis/<日期>/ → 装配 out/state/ai/<日期>/_common_env.input.json
                       → AI 二次归纳 → _common_env.result.json
                       → 合并进 out/work/common_env.json（命中社区占比 ≥ 30% 才展示）

AI 归纳不在脚本里做，所以本步只做两件事：
  · 已有 result.json → 直接合并（不重装配，避免输入与结论不一致）；
  · 没有 result.json → 只装配输入并提示待归纳，等 AI 写入结果后用
    `python tools/build_common_env.py --date <日期> --apply` 合并，再 `--only step7` 重出页面。
当日还没有归因产物时整步跳过，不覆盖已有榜单。
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from lib.paths import iter_archive_days  # noqa: E402
import build_common_env as C  # noqa: E402


def last_archive_day():
    days = [d for d, _ in iter_archive_days()]
    return days[-1] if days else None


def main():
    date = last_archive_day()
    if not date:
        print("!! 尚无归档日：跳过共性环境问题")
        return 0
    day_dir = os.path.join(C.ANALYSIS, date)
    if not (os.path.isdir(day_dir) and [p for p in os.listdir(day_dir) if p.endswith(".json")]):
        print("!! %s 尚无归因产物（out/analysis/%s/ 为空），跳过共性归纳" % (date, date))
        print("   归因回填后补跑：python run_pipeline.py --only step6c")
        return 0

    res = os.path.join(C.STATE_AI, date, "_common_env.result.json")
    print("== 第 6c 步：%s 跨社区共性环境问题" % date)
    if os.path.exists(res):
        print("   已存在二次归纳结果，直接合并：%s" % res)
        C.do_apply(date)
    else:
        C.do_input(date)
        print("   待 AI 二次归纳；写入 %s 后执行：" % res)
        print("     python tools/build_common_env.py --date %s --apply" % date)
    return 0


if __name__ == "__main__":
    sys.exit(main())

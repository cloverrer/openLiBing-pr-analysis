# -*- coding: utf-8 -*-
"""第 6b 步 当日 Top 问题榜（缺省取归档末日）。

首页「Top 问题榜」模块的数据源是 out/work/top_problems.json，而 build_view_index 只负责
把它注入页面、不会自己排榜。以前这一步独立在流程外，漏跑时首页默认日（= 归档末日）取不到
记录，就渲染成空态「当日无可排名的问题样本」（曾表现为 11-27 看不到 Top 5）。因此把排榜
并到采集段、紧随基线之后、重出页面之前。

口径不变（详见 tools/build_top_problems.py）：按「影响时长」降序、跨社区混排取 Top 5。

注意：本步只读 out/analysis/<日期>/，当日还没有归因产物（AI 尚未回填）时直接跳过，
不写空榜单——否则会把该日已有内容覆盖掉。
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

from lib.paths import iter_archive_days  # noqa: E402
import build_top_problems as T  # noqa: E402


def last_archive_day():
    """归档末日（= 页面日期组件上界 = 首页默认选中日）。"""
    days = [d for d, _ in iter_archive_days()]
    return days[-1] if days else None


def main():
    date = last_archive_day()
    if not date:
        print("!! 尚无归档日：跳过 Top 问题榜")
        return 0
    day_dir = os.path.join(T.ANALYSIS, date)
    files = ([p for p in os.listdir(day_dir) if p.endswith(".json") and not p.startswith("_")]
             if os.path.isdir(day_dir) else [])
    if not files:
        print("!! %s 尚无归因产物（out/analysis/%s/ 为空），跳过 Top 榜" % (date, date))
        print("   归因回填后补跑：python run_pipeline.py --only step6b")
        return 0
    print("== 第 6b 步：%s 当日 Top 问题榜" % date)
    T.do_apply(date)
    return 0


if __name__ == "__main__":
    sys.exit(main())

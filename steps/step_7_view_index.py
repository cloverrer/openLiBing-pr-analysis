# -*- coding: utf-8 -*-
"""第 7 步 重出首页 + 详情页（读归档、基线、归因产物，注入 out/html）。

放在采集段末尾，保证「采集一跑完，日期组件就能选到昨天」；第 3 段（AI 回填后）再跑一次
即可刷新 AI 结论。build_view_index 自身还有一道兜底：发现基线末日落后归档末日会自动重建
基线，所以即使单独跑本步也不会出现「日期选不到最新一天」。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import build_view_index as V  # noqa: E402


def main():
    rc = V.main()
    if rc:
        return rc
    print("== 第 7 步：首页与详情页已重出（out/html/）")
    return 0


if __name__ == "__main__":
    sys.exit(main())

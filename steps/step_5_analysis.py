# -*- coding: utf-8 -*-
"""第 5 步 归因分析产物（规则定性版·前一日）。

只出【前一日】的单仓归因结果，落盘 out/analysis/<日期>/<开源组件名>.json，
供社区详情页（community.html）点击代码仓行时内联展示（同 archive 的相对路径）。

- 每天跑前一天：日期口径由 tools/build_analysis_detail.py 统一给出（今天 - 1，不在归档中则回退归档最大日）；
- 增量友好：只写前一日一个日期目录，区间外的历史目录原样保留；
- 仅规则可定性部分（① 纯排队型 / ④ 正常 / ⑦ 其他任务型），②③⑤ 待接入 AI 根因。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import build_analysis_detail as B   # noqa: E402


def main():
    rc = B.main()
    if rc:
        return rc
    print("== 第 5 步：归因产物已落盘 out/analysis/<前一日>/（详情页点击代码仓行即可查看）")
    return 0


if __name__ == "__main__":
    sys.exit(main())

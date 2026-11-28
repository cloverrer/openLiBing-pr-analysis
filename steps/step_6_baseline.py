# -*- coding: utf-8 -*-
"""第 6 步 28 天滚动基线（缺省取归档末日）。

基线只读本地 out/work/upstream_p90.json 与归档，不走浏览器。页面的日期组件上界直接取
baseline.json 的 dayList 末项，所以**基线末日必须等于归档末日**：归档刷新了而基线还停在
前一晚生成的版本时，页面上就少最后一天（曾表现为「日期组件选不到 11-27」）。因此把重建
基线并到采集段末尾，不再依赖第 3 段是否跑到。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import build_baseline as B  # noqa: E402


def main():
    rc = B.main()
    if rc:
        return rc
    print("== 第 6 步：滚动基线已重建（日期列表末项 = 归档末日）")
    return 0


if __name__ == "__main__":
    sys.exit(main())

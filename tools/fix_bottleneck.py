# -*- coding: utf-8 -*-
"""回填「瓶颈阶段」标签（只改 ⑤ 类样本，不重新取数、不重跑分析）。

背景：#707 这类样本「各段自身都没超基线，只有总时长超阈」，以前一律写「其他」当瓶颈，
于是页面上出现「其他 0.6 min」被判为瓶颈、而测试 12.7 min 反而不是瓶颈的自相矛盾。

新口径（按证据打分）：该段自身耗时 + 该段被平台重试拉长的时长，取最大者当瓶颈。
只看一侧都会判错——MindSpeed #405/#406 测试自身仅 0.2/0.3 min 但被重试拉长 60+ min；
AscendForPyTorch #1564 重试落在构建（+23.2 min）但测试自身 47.9 min 才是主体。

用法：
    python tools\\fix_bottleneck.py --dry-run
    python tools\\fix_bottleneck.py
"""
import glob
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from analyze_repo_day import bottleneck_evidence  # noqa: E402

sys.stdout.reconfigure(encoding="utf-8")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DRY = "--dry-run" in sys.argv


def _fmt(bs):
    if not bs:
        return "—"
    return "/".join(("%s(%s)" % (n, t)) if t else n for n, t in bs)


n_file = 0
n_hit = 0

for fp in sorted(glob.glob(os.path.join(ROOT, "out", "analysis", "*", "*.json"))):
    with open(fp, "r", encoding="utf-8") as fh:
        d = json.load(fh)
    changed = False
    for rv in (d.get("repos") or {}).values():
        for s in rv.get("samples") or []:
            cls = s.get("cls") or {}
            if cls.get("code") != "⑤":
                continue
            old = cls.get("bottleneck") or []
            new = bottleneck_evidence(cls.get("ctx") or {}, cls.get("logRca"))
            if not new:
                continue
            if _fmt(old) == _fmt(new):
                continue
            cls["bottleneck"] = new
            changed = True
            n_hit += 1
            print("[%s] %s #%s  %s  ->  %s" % (
                "dry" if DRY else "write",
                fp.split(os.sep)[-1], s.get("runNumber"), _fmt(old), _fmt(new)))
    if changed:
        n_file += 1
        if not DRY:
            with open(fp, "w", encoding="utf-8") as fh:
                json.dump(d, fh, ensure_ascii=False, indent=1)

print("\n合计：文件 %d 个，样本 %d 条（%s）" % (n_file, n_hit, "未落盘" if DRY else "已写回"))

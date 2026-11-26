# -*- coding: utf-8 -*-
"""列出指定日期 out/analysis 下所有 needAi=True 的样本（社区/仓/执行号/瓶颈）。"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from lib.paths import ANALYSIS_ROOT

days = sys.argv[1:] or []
for day in days:
    d = ANALYSIS_ROOT / day
    if not d.exists():
        print("== %s 无归因产物" % day); continue
    print("=" * 70)
    print("== %s" % day)
    total = 0
    for f in sorted(d.glob("*.json")):
        doc = json.loads(f.read_text(encoding="utf-8"))
        comm = doc.get("community") or f.stem
        for rid, repo in (doc.get("repos") or {}).items():
            hits = []
            for s in repo.get("samples") or []:
                cls = s.get("cls") or {}
                if cls.get("needAi"):
                    hits.append((s.get("runNumber"), cls.get("code"), cls.get("name"),
                                 cls.get("bottleneck"), (cls.get("text") or "")[:70]))
            if hits:
                print("  %s / %s (repoId=%s)  needAi=%d" % (comm, repo.get("repo"), rid, len(hits)))
                for rn, code, name, bt, tx in hits:
                    print("      #%s [%s] %s | 瓶颈=%s | %s" % (rn, code, name, bt, tx))
                total += len(hits)
    print("  ---- needAi 合计：%d" % total)

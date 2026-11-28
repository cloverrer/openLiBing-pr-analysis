# -*- coding: utf-8 -*-
"""审计：AI/规则文案里的「重试多耗时约 X」是否与 stageAlign.deltaMin 一致。"""
import glob
import json
import re
import sys

sys.stdout.reconfigure(encoding="utf-8")

DUR = r"(?:(\d+)\s*h\s*)?(?:(\d+)\s*m\s*)?(\d+)\s*s"
RE_HMS = re.compile(r"重试多耗时约\s*" + DUR)
RE_MIN = re.compile(r"重试多耗时约\s*([0-9]+(?:\.[0-9]+)?)\s*min")


def parse_min(t):
    m = RE_HMS.search(t)
    if m:
        return int(m.group(1) or 0) * 60 + int(m.group(2) or 0) + int(m.group(3)) / 60.0
    m = RE_MIN.search(t)
    if m:
        return float(m.group(1))
    return None


def texts(o, acc):
    if isinstance(o, dict):
        for v in o.values():
            texts(v, acc)
    elif isinstance(o, list):
        for v in o:
            texts(v, acc)
    elif isinstance(o, str) and "重试多耗时约" in o:
        acc.append(o)


for fp in sorted(glob.glob("out/analysis/*/*.json")):
    d = json.load(open(fp, encoding="utf-8"))
    for rid, rv in d["repos"].items():
        acc = []
        texts(rv, acc)
        vals = [parse_min(t) for t in acc]
        rns = {s.get("runNumber") for s in (rv.get("samples") or [])}
        for s in rv.get("samples") or []:
            lr = ((s.get("cls") or {}).get("logRca") or {})
            for a in lr.get("stageAlign") or []:
                dm = a.get("deltaMin")
                if dm is None:
                    continue
                print("%-34s #%-7s %-6s deltaMin=%-8s 文案值=%s" %
                      (fp.split("\\")[-1], s.get("runNumber"), a["key"], dm,
                       sorted(set(v for v in vals if v is not None))))

# -*- coding: utf-8 -*-
"""历史回填：把 analysis 科普文案里的内部字段名（stageAlign / nonBusiness /
business / scopeSummary / logConclusion）洗成人话。

模型喂进去的 logs 里带这些键名，它常原样抄进结论，读看板的人看到的是
「无阶段重试（stageAlign 为空）」「（nonBusiness、stageAlign 均为空）」这种。
本脚本只改**给人看的文本**：
  · samples[].cls.ai.points[]（单样本逐点结论）
  · samples[].cls.logRca.conclusion.text（规则结论，若有）
  · repos[].aiSummary.commons[].text / specials[].{title,text} / advice
程序字段（如 conclusion.code = "business_scope"）一律不动。

用法：
  python tools/fix_field_names.py --dry    # 只统计 + 打印改写前后
  python tools/fix_field_names.py          # 写回
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ai_rca import sanitize_terms, _TERM_ANY  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
DAY_DIR = ROOT / "out" / "analysis"
dry = "--dry" in sys.argv
verbose = "--show" in sys.argv

stat = {"files": 0, "points": 0, "summary": 0, "logconcl": 0}
samples = []


def fix_list(lst, where):
    n = 0
    for i, s in enumerate(lst):
        if not isinstance(s, str):
            continue
        t = sanitize_terms(s)
        if t != s:
            if verbose:
                samples.append((where, s, t))
            lst[i] = t
            n += 1
    return n


for f in sorted(DAY_DIR.rglob("*.json")):
    doc = json.loads(f.read_text(encoding="utf-8"))
    touched = False
    for rid, r in (doc.get("repos") or {}).items():
        for s in r.get("samples") or []:
            cls = s.get("cls") or {}
            ai = cls.get("ai") or {}
            if ai.get("points"):
                n = fix_list(ai["points"], "%s %s#%s points" % (f.stem, rid, s.get("runNumber")))
                stat["points"] += n
                touched |= n > 0
            concl = (cls.get("logRca") or {}).get("conclusion") or {}
            txt = concl.get("text")
            if isinstance(txt, str) and _TERM_ANY.search(txt):
                new = sanitize_terms(txt)
                if new != txt:
                    concl["text"] = new
                    stat["logconcl"] += 1
                    touched = True
        blk = r.get("aiSummary") or {}
        n = 0
        for it in blk.get("commons") or []:
            t = sanitize_terms(it.get("text") or "")
            if t != (it.get("text") or ""):
                if verbose:
                    samples.append(("%s %s commons" % (f.stem, rid), it.get("text") or "", t))
                it["text"] = t
                n += 1
        for it in blk.get("specials") or []:
            for k in ("title", "text"):
                t = sanitize_terms(it.get(k) or "")
                if t != (it.get(k) or ""):
                    if verbose:
                        samples.append(("%s %s specials.%s" % (f.stem, rid, k), it.get(k) or "", t))
                    it[k] = t
                    n += 1
        t = sanitize_terms(blk.get("advice") or "")
        if t != (blk.get("advice") or ""):
            if verbose:
                samples.append(("%s %s advice" % (f.stem, rid), blk.get("advice") or "", t))
            blk["advice"] = t
            n += 1
        stat["summary"] += n
        touched |= n > 0
    if touched:
        stat["files"] += 1
        if not dry:
            tmp = f.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(f)

for where, old, new in samples:
    print("-" * 88)
    print("·", where)
    print("旧:", old)
    print("新:", new)
print(("DRY " if dry else "") + json.dumps(stat, ensure_ascii=False))

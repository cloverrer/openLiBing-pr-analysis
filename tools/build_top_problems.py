# -*- coding: utf-8 -*-
"""当日「Top 问题榜」：对当日各社区的异常样本做二次排序（口径 B）。

口径（用户确认）：
  · 单位 = 单个异常样本（一条流水线执行）；不分组、混排；
  · 排序 = 按「影响时长」降序（口径 B）；严重度分级仅作行内标签；
      影响时长 = max(执行时长 − 该仓当日基线中位数, 0) + max(样本排队 − 5 min, 0)；
  · 取值 = Top 5；
  · 严重度 = 超阈值 / 明显偏离 / 轻度偏离（沿用页面既有命名），取**样本自身信号**
      （cls.flags + 各阶段实际值 vs 该阶段基线），不取仓当日 P90 ——
      否则「当日 P90 正常、单次却大幅偏离」的样本会被埋没。

数据源：out/analysis/<date>/<社区>.json（只读，不改动归档）。
产物：out/work/top_problems.json（按日累积），供 build_view_index.py 注入首页。

用法：
  python tools/build_top_problems.py --date 2026-11-22 --apply
  python tools/build_top_problems.py --date 2026-11-22 --show
"""
import io
import os
import sys
import json
import glob
import argparse

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
ANALYSIS = os.path.join(ROOT, "out", "analysis")
WORK = os.path.join(ROOT, "out", "work")

TOP_N = 5
PEND_RED = 5.0           # 排队绝对红线（分钟），与页面 PEND_HARD 同源
SEV = ("超阈值", "明显偏离", "轻度偏离", "正常")


def _stage_level(x):
    """单阶段偏离档位：2=明显偏离（超 hard）、1=轻度偏离（超 soft）、0=达标。"""
    lv = x.get("level")
    v, h, s = x.get("value"), x.get("hard"), x.get("soft")
    if lv == "明显偏离" or (v is not None and h is not None and v > h):
        return 2
    if lv == "轻度偏离" or (v is not None and s is not None and v > s):
        return 1
    return 0


def severity_of(cls):
    """样本自身严重度：超阈值 > 明显偏离 > 轻度偏离 > 正常。"""
    flags = cls.get("flags") or []
    ctx = cls.get("ctx") or {}
    if "执行时长超阈值" in flags or "排队超红线" in flags:
        return "超阈值"
    top = max([_stage_level(x) for x in (ctx.get("stage_bad") or [])] or [0])
    if "执行时长明显偏离" in flags or top >= 2:
        return "明显偏离"
    if top >= 1:
        return "轻度偏离"
    return "正常"


def _clean_rule(text):
    t = text or ""
    for junk in ("，与资源排队无关，需结合日志分析该阶段内部原因（AI）",
                 "，需结合日志分析该阶段内部原因（AI）", "（AI）"):
        t = t.replace(junk, "")
    return t.strip().rstrip("。")


def summary_of(cls):
    """行内问题摘要：优先 AI 成因，其次 AI 判定，回落规则判定。"""
    ai = (cls.get("ai") or {}).get("points") or []
    for p in ai:
        if p.startswith("成因："):
            return p[3:].strip()
    for p in ai:
        if not p.startswith(("未见", "用例范围无异常", "未命中", "该阶段未")):
            return p
    pts = cls.get("points") or []
    if pts:
        return _clean_rule("；".join(pts))
    return _clean_rule(cls.get("text"))


def impact_of(dur, base, pend_bad):
    exc = max((dur - base), 0.0) if (dur is not None and base is not None) else 0.0
    q = max([(x.get("value") or 0) - PEND_RED for x in (pend_bad or [])] or [0.0])
    return round(exc + max(q, 0.0), 1)


def build_day(date):
    rows = []
    for fp in sorted(glob.glob(os.path.join(ANALYSIS, date, "*.json"))):
        doc = json.load(io.open(fp, encoding="utf-8"))
        com = doc.get("community") or os.path.basename(fp)[:-5]
        for _rid, r in (doc.get("repos") or {}).items():
            base = ((r.get("baseline") or {}).get("duration") or {}).get("base")
            red = (r.get("dayVerdict") or {}).get("durationHard")
            for s in r.get("samples") or []:
                c = s.get("cls") or {}
                ctx = c.get("ctx") or {}
                dur = s.get("duration")
                rows.append({
                    "community": com,
                    "repo": r.get("repo"),
                    "repoId": r.get("repoId"),
                    "run": s.get("runNumber"),
                    "typeCode": c.get("code"),
                    "typeName": c.get("name"),
                    "severity": severity_of(c),
                    "impact": impact_of(dur, base, ctx.get("pend_bad")),
                    "duration": dur,
                    "baseline": base,
                    "red": red,
                    "summary": summary_of(c),
                })
    rows.sort(key=lambda x: (-x["impact"], x["community"] or "", x["run"] or 0))
    for i, x in enumerate(rows[:TOP_N], 1):
        x["rank"] = i
    return {"date": date, "topN": TOP_N, "entries": rows[:TOP_N]}


def do_apply(date):
    out = build_day(date)
    store = {}
    sp = os.path.join(WORK, "top_problems.json")
    if os.path.exists(sp):
        store = json.load(io.open(sp, encoding="utf-8"))
    store[date] = out
    os.makedirs(WORK, exist_ok=True)
    io.open(sp, "w", encoding="utf-8").write(json.dumps(store, ensure_ascii=False, indent=1))
    print("写回：%s" % sp)
    print("-- %s：Top %d" % (date, len(out["entries"])))
    for e in out["entries"]:
        print("   %d. [%s] %s %s #%s %s | 影响 +%.1f min"
              % (e["rank"], e["severity"], e["community"], e["repo"], e["run"],
                 e["typeCode"], e["impact"]))
    return sp


def do_show(date):
    sp = os.path.join(WORK, "top_problems.json")
    if not os.path.exists(sp):
        raise SystemExit("!! 尚未生成：%s" % sp)
    store = json.load(io.open(sp, encoding="utf-8"))
    print(json.dumps((store.get(date) or {}), ensure_ascii=False, indent=1))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", required=True, help="日期 yyyy-mm-dd")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--apply", action="store_true", help="计算并合并进 out/work/top_problems.json")
    g.add_argument("--show", action="store_true", help="打印写回后的结果")
    a = ap.parse_args()
    do_apply(a.date) if a.apply else do_show(a.date)
    return 0


if __name__ == "__main__":
    sys.exit(main())

# -*- coding: utf-8 -*-
"""第一步落地：纯排队型异常识别 + 「需要 AI 分析」清单（会话内汇报用）。

判定顺序（按要求：先【其他】、再阶段、最后排队）
  0) 【其他】阶段超出其波动范围            -> ⑤ 指标外型
  1) 排队超 5min 红线 且 阶段耗时偏离基线  -> ② 混合型
  2) 阶段耗时偏离基线                      -> ③ 执行型
  3) 排队超 5min 红线                      -> ① 纯排队型（无需 AI）
  4) 其余                                  -> ④ 正常

指标口径：全部取【最大值】字段（buildMax*/buildMaxPend*/dtMax*/dtMaxPend*/checkMax* + durationMinutes），
          并行任务取 Max 才有意义；【其他】阶段 = 总基线 - Σ(构建/构建排队/测试/测试排队/检查) 基线。

用法：
  python tools/pend_firstpass.py                    # 归档最大日
  python tools/pend_firstpass.py --date 2026-11-19
  python tools/pend_firstpass.py --top 15           # 每类清单打印条数
"""
import argparse
import collections
import json
import sys
from pathlib import Path
from types import SimpleNamespace

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(TOOLS))
from lib.paths import iter_archive_days, STATE_DIR   # noqa: E402
import analyze_repo_day as A                          # noqa: E402
from build_analysis_detail import load_all            # noqa: E402

OPTS = SimpleNamespace(window_days=A.WINDOW_DAYS, top_n=2, extra_n=3,
                       max_samples=5, uncovered_share=A.UNCOVERED_SHARE)
SEG_KEYS = ("build", "build_pend", "dt", "dt_pend", "check")
CODE_ORDER = ("①", "②", "③", "⑤", "④")


def oth_baseline(bl, runs, mode):
    """【其他】阶段基线与波动阈值。

    mode=diff  总基线 - Σ各任务基线（用户口径；并行重叠会使 Σ任务基线 > 总基线 → 基线为负）
    mode=daily 实测【其他】(逐条「总时长 − 各阶段」，截断≥0) 的当日 P90 作基线（自洽，不受相减口径错配影响）
    mode=off   不做【其他】判定
    """
    if mode == "off":
        return None
    if mode == "diff":
        db = (bl.get("duration") or {}).get("base")
        if db is None:
            return None
        seg = sum((bl.get(k) or {}).get("base") or 0.0 for k in SEG_KEYS)
        base, mad, seg_base, dur_base = db - seg, 0.0, seg, db
    else:                                            # daily
        vals = []
        for r in runs:
            dur, seg, _ = A.seg_values(r)
            vals.append(max(0.0, (dur - sum(seg.values()))) if dur is not None else 0.0)
        base = A.p90(vals)
        if base is None:
            return None
        mad = A.median([abs(v - base) for v in vals]) or 0.0
        seg_base = sum((bl.get(k) or {}).get("base") or 0.0 for k in SEG_KEYS)
        dur_base = (bl.get("duration") or {}).get("base")
    return {"mode": mode, "base": base, "mad": mad, "segBase": seg_base, "durBase": dur_base,
            "soft": base + A.dev_amount(base, mad, A.K_SOFT, A.CAP_SOFT, A.ABS_SOFT),
            "hard": base + A.dev_amount(base, mad, A.K_HARD, A.CAP_HARD, A.ABS_HARD)}


def judge(run, bl, orng):
    m = run.get("metrics") or {}
    dur, seg, _res = A.seg_values(run)
    raw = (dur - sum(seg.values())) if dur is not None else None      # 未截断「总时长 − 各阶段」= 实测【其他】
    oth_bad = raw is not None and orng is not None and raw > orng["soft"]

    pend_bad = [{"key": k, "name": n, "value": seg.get(k) or 0.0}
                for k, n, _, isp in A.STAGE_METRICS if isp and (seg.get(k) or 0.0) > A.PEND_RED]
    stage_bad = []
    for k, n, _, isp in A.STAGE_METRICS:
        if isp:
            continue
        b = bl.get(k) or {}
        v = m.get(b.get("field"))
        if v is not None and b.get("soft") is not None and v > b["soft"]:
            stage_bad.append({"key": k, "name": n, "value": v, "base": b["base"], "soft": b["soft"]})

    if oth_bad:
        code = "⑤"
    elif pend_bad and stage_bad:
        code = "②"
    elif stage_bad:
        code = "③"
    elif pend_bad:
        code = "①"
    else:
        code = "④"
    return {"code": code, "dur": dur, "seg": seg, "rawRes": raw,
            "pend_bad": pend_bad, "stage_bad": stage_bad}


def stage_tags(j):
    """该条命中的阶段标签（排队归到对应阶段：构建排队 -> 构建）。"""
    tags = set()
    for p in j["pend_bad"]:
        tags.add("构建" if p["key"].startswith("build") else "测试")
    for s in j["stage_bad"]:
        tags.add(s["name"])
    if j["code"] == "⑤":
        tags.add("其他")
    return sorted(tags)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date")
    ap.add_argument("--top", type=int, default=10)
    ap.add_argument("--oth-mode", default="diff", choices=("diff", "daily", "off"),
                    help="【其他】阶段基线口径：diff=总基线-Σ任务基线；daily=逐条「总时长-各阶段」当日P90；off=不做")
    a = ap.parse_args()

    days_all = [d for d, _ in iter_archive_days()]
    if not days_all:
        print("!! 归档为空")
        return 1
    day = a.date or days_all[-1]
    per = load_all([day])                       # 与归因详情页同口径（目标日 by_day）

    rows = []                                   # 全部 run 的判定
    repo_meta = {}                              # (community,repoId) -> 概况
    oth_diag = []                               # 【其他】基线诊断
    for cname in sorted(per):
        for rid, e in per[cname].items():
            runs = e["days"].get(day) or []
            if not runs:
                continue
            bl = A.build_baseline(e["days"], [day])
            orng = oth_baseline(bl, runs, a.oth_mode)
            if orng:
                oth_diag.append({"community": cname, "repo": e["repo"], "base": orng["base"],
                                 "segBase": orng["segBase"], "durBase": orng["durBase"],
                                 "soft": orng["soft"]})
            verdict = A.day_level(runs, bl)
            for r in runs:
                ident = r.get("identity") or {}
                j = judge(r, bl, orng)
                rows.append({
                    "community": cname, "repo": e["repo"], "repoId": str(rid),
                    "runNumber": ident.get("runNumber"), "pipelineRunId": ident.get("pipelineRunId"),
                    "startTime": ident.get("startTime"), "dayLevel": verdict["level"],
                    "code": j["code"], "codeName": A.CODE_META[j["code"]][0],
                    "needAi": A.CODE_META[j["code"]][2],
                    "dur": j["dur"], "rawRes": j["rawRes"],
                    "pend": [{"name": p["name"], "value": round(p["value"], 1)} for p in j["pend_bad"]],
                    "stage": [{"name": s["name"], "value": round(s["value"], 1),
                               "base": round(s["base"], 1)} for s in j["stage_bad"]],
                    "tags": stage_tags(j),
                })

    cnt = collections.Counter(r["code"] for r in rows)
    need_ai = [r for r in rows if r["needAi"]]
    pure_pend = [r for r in rows if r["code"] == "①"]

    # 需 AI 的阶段分布
    stage_cnt = collections.Counter()
    for r in need_ai:
        if not r["tags"]:
            stage_cnt["（未定位）"] += 1
        for t in r["tags"]:
            stage_cnt[t] += 1
    code_stage = collections.Counter()
    for r in need_ai:
        for t in r["tags"]:
            code_stage[(r["code"], t)] += 1

    print("=" * 66)
    print("第一步：纯排队型异常识别（日期 %s，Max 口径，其他口径=%s，%d 社区 / %d 仓 / %d 条执行）"
          % (day, a.oth_mode, len(per), len({(r['community'], r['repoId']) for r in rows}), len(rows)))
    print("=" * 66)
    print("判定分布：", "  ".join("%s%s %d" % (c, A.CODE_META[c][0], cnt.get(c, 0)) for c in CODE_ORDER))
    print("  -> 纯排队型①（无需 AI）：%d 条 ｜ 需 AI（②③⑤）：%d 条 ｜ 正常④：%d 条"
          % (len(pure_pend), len(need_ai), cnt.get("④", 0)))

    print("\n【需 AI 分析的阶段分布】")
    for t, n in stage_cnt.most_common():
        print("   %-6s %3d 条" % (t, n))
    print("   按类型×阶段：", " ｜ ".join("%s%s=%d" % (c, t, n) for (c, t), n in code_stage.most_common()))

    print("\n【纯排队型①清单（Top %d）】" % a.top)
    for r in sorted(pure_pend, key=lambda x: -(x["dur"] or 0))[:a.top]:
        pd = "、".join("%s %.1f" % (p["name"], p["value"]) for p in r["pend"])
        print("   %-16s %-12s #%-7s %6.1f min ｜ 排队：%s"
              % (r["community"], r["repo"], r["runNumber"], r["dur"] or 0, pd))

    if oth_diag:
        n_neg = sum(1 for d in oth_diag if d["base"] < 0)
        print("\n【【其他】阶段基线诊断】口径 %s ｜ 有效 %d 仓 ｜ 基线为负 %d 个"
              % (a.oth_mode, len(oth_diag), n_neg))
        for d in sorted(oth_diag, key=lambda x: x["base"])[:5]:
            print("   %-16s %-12s 其他基线 %+.1f ｜ soft 阈值 %+.1f"
                  % (d["community"], d["repo"], d["base"], d["soft"]))

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    out = STATE_DIR / ("pend_firstpass_%s_%s.json" % (day, a.oth_mode))
    out.write_text(json.dumps({"date": day, "counts": dict(cnt),
                               "needAi": len(need_ai), "purePend": len(pure_pend),
                               "stageDist": dict(stage_cnt), "rows": rows},
                              ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n明细已落盘：%s" % out)
    return 0


if __name__ == "__main__":
    sys.exit(main())

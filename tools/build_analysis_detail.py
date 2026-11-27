# -*- coding: utf-8 -*-
"""为主看板（社区详情页 community.html）生成「行点击内联归因分析」数据。

产物：out/analysis/<yyyy-mm-dd>/<开源组件名>.json
      {"community": .., "date": .., "repos": {"<repoId>": <单仓分析结果>}}

页面在点击代码仓行时直读该文件（同 archive 的相对路径：../analysis/<日期>/<组件名>.json），
因此只做「规则定性」部分的落盘，不做日志/子任务取证（AI 阶段另接）。

口径与 tools/analyze_repo_day.py 完全一致（同一份函数），命名与目录规则复用 lib/paths。

日期口径：默认只出【前一日】（今天 - 1；不在归档中则回退到归档最大日），每天跑前一天；
需要回填历史时显式传 --date 或 --start/--end。

用法：
  python tools/build_analysis_detail.py                     # 前一日
  python tools/build_analysis_detail.py --date 2026-11-19   # 只出某一天
  python tools/build_analysis_detail.py --start 2026-11-01 --end 2026-11-19   # 回填区间
  python tools/build_analysis_detail.py --community Ascend-CANN
"""
import argparse
import json
import sys
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(TOOLS))
from lib.cdp_exec import save_json   # noqa: E402
from lib.paths import (ANALYSIS_ROOT, archive_day_dir, iter_archive_comp_files,  # noqa: E402
                       iter_archive_days, safe_name)
import analyze_repo_day as A   # noqa: E402

OPTS = SimpleNamespace(window_days=A.WINDOW_DAYS, top_n=2, extra_n=3, max_samples=5,
                       uncovered_share=A.UNCOVERED_SHARE)

SAMPLE_KEYS = ("seq", "runNumber", "pipelineRunId", "pipelineName", "status",
               "startTime", "endTime", "pickedBy", "duration", "seg", "jobs")
# logRca / ai 是由 log_rca.py / ai_rca.py 二次写回的证据与结论，重跑本步必须原样保留
CLS_KEYS = ("code", "name", "flags", "bottleneck", "text", "points", "needAi", "ctx",
            "logRca", "ai")


def trim(res):
    """去掉页面用不到的中间量（cls.ctx / 基线的逐日序列等），控制单文件体积。"""
    out = dict(res)
    samples = []
    for s in res.get("samples") or []:
        t = {k: s.get(k) for k in SAMPLE_KEYS}
        c = s.get("cls") or {}
        t["cls"] = {k: c[k] for k in CLS_KEYS if c.get(k) is not None}
        samples.append(t)
    out["samples"] = samples
    return out


def carry_jobs(bucket, out):
    """重跑本步时保留已写回的二次成果：
      · repo.aiSummary（ai_rca.py 写的跨样本汇总）；
      · sample.jobs（第 5 步任务级取证）；
      · sample.cls.logRca / cls.ai（log_rca.py / ai_rca.py 写回的证据与结论）；
      · doc.jobDetail。
    均按 (repoId, pipelineRunId) 对齐；新采样集里保留的样本得以续用旧结论，被剔除的样本自然丢弃。
    """
    if not out.exists():
        return None
    try:
        doc = json.loads(out.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return None
    prev, prev_repo = {}, {}
    for rid, r in (doc.get("repos") or {}).items():
        if r.get("aiSummary") is not None:
            prev_repo[str(rid)] = r["aiSummary"]
        for s in r.get("samples") or []:
            c = s.get("cls") or {}
            keep = {"jobs": s.get("jobs")}
            if c.get("logRca") is not None:
                keep["logRca"] = c["logRca"]
            if c.get("ai") is not None:
                keep["ai"] = c["ai"]
            if keep["jobs"] or "logRca" in keep or "ai" in keep:
                prev[(str(rid), s.get("pipelineRunId") or s.get("runNumber"))] = keep
    for rid, r in bucket.items():
        if str(rid) in prev_repo:
            r["aiSummary"] = prev_repo[str(rid)]
        for s in r.get("samples") or []:
            keep = prev.get((str(rid), s.get("pipelineRunId") or s.get("runNumber")))
            if not keep:
                continue
            if keep.get("jobs"):
                s["jobs"] = keep["jobs"]
            cls = s.setdefault("cls", {})
            if "logRca" in keep:
                cls["logRca"] = keep["logRca"]
            if "ai" in keep:
                cls["ai"] = keep["ai"]
        # aiSummary 里的执行号引用需与当前采样集对齐：采样收窄后，被剔除样本的
        # 共性/个别条目一并移除，避免页面出现指向不存在样本的悬空执行号。
        ai = r.get("aiSummary")
        if ai:
            sset = {str(s.get("runNumber")) for s in (r.get("samples") or [])}
            ai["specials"] = [sp for sp in (ai.get("specials") or [])
                              if sp.get("runNumber") is None or str(sp.get("runNumber")) in sset]
            for c in (ai.get("commons") or []):
                c["runs"] = [rn for rn in (c.get("runs") or []) if str(rn) in sset]
    return doc.get("jobDetail")


def load_all(days):
    """一次遍历归档：{社区: {repoId: {"repo", "repoId", "days": {day: [run, ...]}}}}。"""
    per = {}
    for d in days:
        for f in iter_archive_comp_files(archive_day_dir(d)):
            try:
                dc = json.loads(f.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                continue
            cname = dc.get("community") or f.stem
            for rid, rinfo in (dc.get("repos") or {}).items():
                e = per.setdefault(cname, {}).setdefault(
                    str(rid), {"repo": rinfo.get("repo"), "repoId": rid, "days": {}})
                e["days"].setdefault(d, []).extend(rinfo.get("runs") or [])
    return per


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start")
    ap.add_argument("--end")
    ap.add_argument("--date", help="只生成某一天（等价于 --start/--end 同值）")
    ap.add_argument("--community", help="只生成某个社区（默认全部）")
    a = ap.parse_args()

    days_all = [d for d, _ in iter_archive_days()]
    if not days_all:
        print("!! 归档为空，请先跑采集")
        return 1

    if a.date:
        start = end = a.date
    elif a.start or a.end:
        start = a.start or a.end
        end = a.end or a.start
    else:
        yday = (date.today() - timedelta(days=1)).isoformat()
        start = end = yday if yday in days_all else days_all[-1]

    days = [d for d in days_all if start <= d <= end]
    if not days:
        print("!! 归档中无 %s ~ %s 的数据，请先跑采集" % (start, end))
        return 1

    # 基线是「逐日 P90 → 对活跃日的逐日 P90 取中位数 + MAD」，必须喂满 [D-27, D] 窗口：
    # 只装请求日会让 by_day 只剩 1 天 → MAD=0、偏离量退化成绝对下限（+5 / +10 min）。
    # 故载入范围取「请求区间 ∪ 其 28 天回看窗口」，输出仍只按请求区间。
    look_start = (date.fromisoformat(days[0]) - timedelta(days=OPTS.window_days - 1)).isoformat()
    load_days = [d for d in days_all if look_start <= d <= days[-1]]
    per = load_all(load_days)
    if a.community:
        per = {a.community: per.get(a.community) or {}}

    n_files = n_repo = n_retry = 0
    print("== 生成归因数据：%s ~ %s（%d 天；基线窗口自 %s 起，载入 %d 天）"
          % (days[0], days[-1], len(days), look_start, len(load_days)))
    for cname in sorted(per):
        repos = per[cname]
        if not repos:
            continue
        hit_day = 0
        for d in days:
            bucket = {}
            for rid, e in repos.items():
                res = A.analyze_with(cname, e["repo"], rid, d, days_all, e["days"], OPTS)
                # 达标仓（当日判定正常且样本无任何命中）不做分析、不采样，不写归因数据
                if res and A.is_candidate(res):
                    bucket[str(rid)] = res          # 先不 trim：任务级复核要读 cls.ctx
            if not bucket:
                continue
            out = ANALYSIS_ROOT / d / (safe_name(cname) + ".json")
            jd = carry_jobs(bucket, out)            # 复用第 5 步已挂上的 sample.jobs
            for r in bucket.values():               # 任务级复核：⑤ 中实为其他任务主导的改判 ⑦
                n_retry += A.apply_task_review(r)
            doc = {"community": cname, "date": d,
                   "repos": {k: trim(v) for k, v in bucket.items()}}
            if jd:
                doc["jobDetail"] = jd
            save_json(out, doc)
            n_files += 1
            n_repo += len(bucket)
            hit_day += 1
        print("   %-20s 仓 %3d ｜ 有执行的天 %2d" % (cname, len(repos), hit_day))

    print("-- 写入 %d 个文件、共 %d 条仓日归因 -> %s" % (n_files, n_repo, ANALYSIS_ROOT))
    print("-- 任务级复核：%d 条样本完成改判（其他阶段偏离→执行型/或规则结案 ⑦）" % n_retry)
    return 0


if __name__ == "__main__":
    sys.exit(main())

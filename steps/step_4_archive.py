# -*- coding: utf-8 -*-
"""第 4 步 逐层归档（按流水线开始日拆分，按开源组件分文件）。

把本次采集区间内的流水线执行明细按【开始时间 startTime】拆到各自自然日，落到
「<日期>/<开源组件名>.json」——一个开源组件一天一份，内含该组件当日全部仓的逐条执行。

口径与看板「PR 执行时长」页一致（category=ops-pr-pipeline-run-detail）：粒度是
【流水线执行】（同一 PR 可重跑多次、各算一条），日期取流水线开始时间。

仓身份一律以 repoId 为准（存在同名仓，如 Ascend/MindSpeed-Ops 与
ComputingActionTest/MindSpeed-Ops，按仓名做键会互相覆盖）：文件内以 repoId 为键组织该仓明细。

不区分工作日：当天完全没有执行的组件不建文件；当天无任何执行的日期不建目录。

增量：只重写「本次采集区间」内的日期目录，区间外的历史归档原样保留（配合第 2 步增量采集，
      无需每次全量重建；全量采集时本次区间即整个请求区间，等价于整体重建）。

同时维护：
  - 归档根 _range.json  归档整体区间级汇总（含本次采集区间与模式）
"""
import collections
import datetime
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from lib.cdp_exec import OUT_DIR, load_config, load_json, save_json
from lib.paths import (ARCHIVE_ROOT, archive_comp_file, date_of, doc,
                       iter_archive_comp_files, iter_archive_days)

RAW_STRIP_KEYS = ("raw",)


def _slim_run(run):
    return {k: v for k, v in run.items() if k not in RAW_STRIP_KEYS}


def _days_between(start, end):
    """区间内的全部自然日（含首尾，不区分工作日）。"""
    d, e = datetime.date.fromisoformat(start), datetime.date.fromisoformat(end)
    out = []
    while d <= e:
        out.append(d.isoformat())
        d += datetime.timedelta(days=1)
    return out


def _rid(community, it):
    rid = it.get("repoId")
    return str(rid) if rid else ("%s/%s" % (community, it.get("repo")))


def main():
    cfg = load_config()
    if not (OUT_DIR / "step_2_repo_runs.json").exists():
        print("!! 缺少 step_2_repo_runs.json，请先跑第 2 步")
        return 1
    s1 = load_json(OUT_DIR / "step_1_scope.json") if (OUT_DIR / "step_1_scope.json").exists() else {}
    s2 = load_json(OUT_DIR / "step_2_repo_runs.json")
    repos = s2.get("repos") or []
    failures = s2.get("failures") or []
    pstatus = s2.get("pipelineStatus")

    if s2.get("skipped"):
        print("== 第 4 步：本次无新增日期（增量采集），归档保持不变")
        return 0

    start = s2.get("startDate") or s1.get("startDate")
    end = s2.get("endDate") or s1.get("endDate")
    if not (start and end):
        print("!! 无法确定采集区间（step_1/2 均未给出 startDate/endDate）")
        return 1
    if start > end:
        start, end = end, start

    # 按【流水线开始日】×【开源组件】分组，组内以 repoId 为键累积该仓当日的全部执行
    agg = {}                                  # d -> 组件 -> repoId -> {repo/repoUrl/platform/runs}
    excluded = collections.Counter()
    for r in repos:
        comp = r.get("community")
        for x in r.get("runs") or []:
            d = date_of((x.get("identity") or {}).get("startTime"))
            if not d:
                excluded[(comp, r.get("repo"), "无开始时间")] += 1
            elif not (start <= d <= end):
                excluded[(comp, r.get("repo"), "超出采集区间")] += 1
            else:
                rid = _rid(comp, r)
                node = agg.setdefault(d, {}).setdefault(comp, {}).setdefault(rid, {
                    "repoId": r.get("repoId"), "repo": r.get("repo"),
                    "repoUrl": r.get("repoUrl"), "platform": r.get("platform"),
                    "runs": []})
                node["runs"].append(_slim_run(x))

    # 只清掉「本次采集区间」内的日期目录，区间外的历史归档保留（增量）
    ARCHIVE_ROOT.mkdir(parents=True, exist_ok=True)
    for d in _days_between(start, end):
        p = ARCHIVE_ROOT / d
        if p.is_dir():
            shutil.rmtree(p)

    days = _days_between(start, end)
    day_summary, wrote_runs = [], 0
    for d in days:
        comps = agg.get(d) or {}
        for comp in sorted(comps):
            rmap = comps[comp]
            n = sum(len(v["runs"]) for v in rmap.values())
            save_json(archive_comp_file(d, comp), {
                "_doc": doc("step_4_archive", community=comp, date=d,
                            range="%s ~ %s" % (start, end)),
                "community": comp, "date": d,
                "range": {"start": start, "end": end},
                "pipelineStatus": pstatus,
                "counts": {"repos": len(rmap), "runs": n},
                "repos": rmap,
            })
            wrote_runs += n
        day_summary.append((d, len(comps), sum(len(v["runs"]) for c in comps.values() for v in c.values())))

    # _range.json 记录归档整体区间（增量下会持续增长），另附本次采集区间
    arc_days, arc_comps, arc_days_with = [], set(), 0
    for d, day_dir in iter_archive_days():
        arc_days.append(d)
        files = iter_archive_comp_files(day_dir)
        if files:
            arc_days_with += 1
        arc_comps.update(f.stem for f in files)
    full = (min(arc_days), max(arc_days)) if arc_days else (start, end)

    save_json(ARCHIVE_ROOT / "_range.json", {
        "_doc": doc("step_4_archive", range="%s ~ %s" % full),
        "range": {"start": full[0], "end": full[1]},
        "lastRun": {"start": start, "end": end, "days": len(days), "runs": wrote_runs,
                    "mode": "incremental" if (s2.get("incremental") or {}).get("enabled") else "full"},
        "pipelineStatus": pstatus,
        "products": s1.get("targets") or [],
        "components": sorted(arc_comps),
        "failures": failures,
        "excluded": [{"community": c, "repo": n, "reason": rs, "count": k}
                     for (c, n, rs), k in sorted(excluded.items())],
        "counts": {"days": len(arc_days),
                   "daysWithRuns": arc_days_with,
                   "repos": len({rid for dd in agg.values() for c in dd.values() for rid in c}),
                   "runs": wrote_runs},
    })

    print("== 第 4 步：本次区间 %s ~ %s 共 %d 天，归档 %d 个组件日 / 流水线执行 %d 条（失败 %d）"
          % (start, end, len(days), sum(n for _d, n, _k in day_summary), wrote_runs, len(failures)))
    print("   归档整体区间 %s ~ %s（%d 天 / %d 个组件）"
          % (full[0], full[1], len(arc_days), len(arc_comps)))
    if excluded:
        print("   !! 未归属到日期的执行 %d 条，详见 _range.json.excluded"
              % sum(excluded.values()))
    print("   区间汇总: %s" % (ARCHIVE_ROOT / "_range.json"))
    return 0


if __name__ == "__main__":
    sys.exit(main())

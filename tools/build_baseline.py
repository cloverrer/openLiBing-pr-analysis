# -*- coding: utf-8 -*-
"""基线中位数计算：开源组件级 + 仓级（每日 P90 直接取上游看板接口，不再本地逐条自算）。

为什么取上游：构建 / 测试资源排队的 P90 口径是平台侧独有的，本地逐条明细无法重算；
执行时长 P90 亦统一取上游，保证页面与看板完全一致。

口径：
  每日 P90   = 上游看板接口返回的当日 P90
               社区级 = ops-overview/main 的 prDurationP90
               仓级   = ops-repo-detail 的 prDuration
  基线中位数 = 窗口内「每日上游 P90」的中位数（当日无执行 / 无值不计入）
  MAD        = 1.4826 × median(|每日上游P90 - 基线中位数|)
  开源组件级 = 组键 = 社区；池化该社区每日上游 P90（不是由仓级汇总派生）
  仓级       = 组键 = 社区 + 仓(repoId)

窗口：默认 28 天（含结束日），由 --end / --window-days 控制；缺省取归档区间末日。
标量字段（baselineMedian / mad / activeDays 等）按该窗口统计；同时为每个社区、每个仓输出
逐日序列 series = {d90, base, mad}（覆盖归档全区间），供页面按所选日期取「当日滚动基线」。
其中 d90 = 上游当日 P90，base / mad = 以当日为终点的滚动窗口结果。

输入：out/work/upstream_p90.json（第 2b 步采集）；out/archive（仅用于「执行数」计数）。
输出：out/work/baseline.json

用法：
  python tools/build_baseline.py
  python tools/build_baseline.py --end 2026-11-17 --window-days 28
"""
import argparse
import json
import statistics
import sys
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from lib.cdp_exec import OUT_DIR, save_json
from lib.paths import ARCHIVE_ROOT, iter_archive_days, iter_archive_comp_files, doc

K_SOFT = 1.0      # 轻度偏离：k × MAD
K_HARD = 2.0      # 明显偏离：k × MAD
CAP_HARD = 0.40   # 明显偏离：MAD 贡献封顶为基线的 40%
CAP_SOFT = 0.20   # 轻度偏离：MAD 贡献封顶为基线的 20%
ABS_HARD = 10.0   # 明显偏离：偏离量绝对下限（分钟）
ABS_SOFT = 5.0    # 轻度偏离：偏离量绝对下限（分钟）

# 绝对红线：构建 / 测试资源排队时长 P90 固定上限（分钟），与社区无关
PEND_HARD = 5.0

UPSTREAM_NAME = "upstream_p90.json"
DEFAULT_HARD = 60


def deviation(base, mad, k, cap, absmin):
    """偏离量 = max( min(k×MAD, 基线×封顶), 绝对下限 )。"""
    return max(min(k * mad, cap * base), absmin)


def r2(v):
    return None if v is None else round(v, 2)


def num(v):
    """上游取值 -> float / None。"""
    if v is None or v == "" or v == "--" or v == "-":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def rid_key(k):
    """仓级键「社区|repoId」-> (社区, repoId)；repoId 尽量还原为 int（与归档一致）。"""
    if "|" not in str(k):
        return None, None
    cname, rid = str(k).split("|", 1)
    return cname, (int(rid) if rid.isdigit() else rid)


def date_list(start, end):
    """闭区间逐日日期列表。"""
    a, b = date.fromisoformat(start), date.fromisoformat(end)
    out, d = [], a
    while d <= b:
        out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def rolling(per_day, days, window):
    """逐日滚动基线：对 days 中每一天 D，取 [D-window+1, D] 内可用「每日上游 P90」的中位数与 MAD。

    序列靠前的日期不足 window 天时，窗口自动收窄到归档起点（页面据此提示实际窗口天数）。
    """
    bases, mads = [], []
    for i in range(len(days)):
        w = [per_day[days[j]] for j in range(max(0, i - window + 1), i + 1) if days[j] in per_day]
        if not w:
            bases.append(None)
            mads.append(None)
            continue
        b = statistics.median(w)
        bases.append(r2(b))
        mads.append(r2(1.4826 * statistics.median([abs(v - b) for v in w]) if len(w) > 1 else 0.0))
    return bases, mads


def archive_range():
    p = ARCHIVE_ROOT / "_range.json"
    if p.is_file():
        try:
            d = json.loads(p.read_text(encoding="utf-8")).get("range") or {}
            if d.get("start") and d.get("end"):
                return d["start"], d["end"]
        except (ValueError, OSError):
            pass
    ds = [d for d, _ in iter_archive_days()]
    return (min(ds), max(ds)) if ds else (None, None)


def load_upstream():
    p = OUT_DIR / UPSTREAM_NAME
    if not p.is_file():
        raise SystemExit("!! 缺少 out/work/%s，请先跑第 2b 步采集上游 P90" % UPSTREAM_NAME)
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (ValueError, OSError) as e:
        raise SystemExit("!! 读取 out/work/%s 失败：%s" % (UPSTREAM_NAME, e))


def upstream_dailies(up, start, end):
    """上游上游 json -> 两级「组键 -> 日期 -> 执行时长 P90 值」，各自独立池化。"""
    comp_daily = defaultdict(dict)                          # 社区 -> 日期 -> v
    repo_daily = defaultdict(dict)                          # (社区,repoId) -> 日期 -> v
    comp_repos = defaultdict(set)                           # 社区 -> {repoId}
    thr = {}                                                # 社区 -> 上游 targetMinutes
    for name, byd in (up.get("community") or {}).items():
        for d, cell in (byd or {}).items():
            if not (start <= d <= end):
                continue
            cell = cell or {}
            if cell.get("targetMinutes") is not None:
                thr.setdefault(name, int(cell["targetMinutes"]))
            v = num(cell.get("runP90"))
            if v is not None:
                comp_daily[name][d] = v
    for k, byd in (up.get("repo") or {}).items():
        cname, rid = rid_key(k)
        if cname is None:
            continue
        comp_repos[cname].add(rid)
        for d, cell in (byd or {}).items():
            if not (start <= d <= end):
                continue
            v = num((cell or {}).get("runP90"))
            if v is not None:
                repo_daily[(cname, rid)][d] = v
    return comp_daily, repo_daily, comp_repos, thr


def archive_runs(start, end):
    """归档 -> 两级「组键 -> 日期 -> 执行条数」（仅用于页面「执行数」列）。"""
    comp_runs = defaultdict(lambda: defaultdict(int))
    repo_runs = defaultdict(lambda: defaultdict(int))
    for d, day_dir in iter_archive_days():
        if not (start <= d <= end):
            continue
        for f in iter_archive_comp_files(day_dir):
            try:
                dc = json.loads(f.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                continue
            comp = dc.get("community") or f.stem
            for rid, rinfo in (dc.get("repos") or {}).items():
                n = len(rinfo.get("runs") or [])
                if not n:
                    continue
                rid = rinfo.get("repoId", rid)
                comp_runs[comp][d] += n
                repo_runs[(comp, rid)][d] += n
    return comp_runs, repo_runs


def summarize(daily, since=None):
    """日期 -> v 变为基线摘要（since 给定时只统计该日及之后，即标量口径的窗口）。

    基线中位数 = 每日上游 P90 的中位数；MAD = 1.4826 × median(|每日P90 - 基线|)。
    """
    per_day = {d: v for d, v in daily.items()
               if (since is None or d >= since) and v is not None}
    if not per_day:
        return None
    days = sorted(per_day)
    vals = [per_day[d] for d in days]
    base = statistics.median(vals)
    mad = 1.4826 * statistics.median([abs(v - base) for v in vals]) if len(vals) > 1 else 0.0
    return {
        "baselineMedian": r2(base),
        "mad": r2(mad),
        "dailyP90Min": r2(min(vals)),
        "dailyP90Max": r2(max(vals)),
        "activeDays": len(days),
        "firstDay": days[0],
        "lastDay": days[-1],
    }


def series_of(daily, days, window):
    """逐日序列：d90（上游当日 P90）+ 以当日为终点的滚动基线 / MAD，均按 days 对齐。"""
    per_day = {d: v for d, v in daily.items() if v is not None}
    bases, mads = rolling(per_day, days, window)
    return {"d90": [r2(per_day.get(d)) for d in days], "base": bases, "mad": mads}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--end", help="窗口结束日 yyyy-mm-dd（缺省取归档区间末日）")
    ap.add_argument("--window-days", type=int, default=28, help="窗口天数（默认 28，含结束日）")
    ap.add_argument("--metric", default="runP90", help="上游取值字段（默认流水线执行时长 P90）")
    a = ap.parse_args()

    ar_start, ar_end = archive_range()
    if not ar_end:
        raise SystemExit("!! 归档为空，请先跑采集")
    end = a.end or ar_end
    win_start = (date.fromisoformat(end) - timedelta(days=a.window_days - 1)).isoformat()
    # 逐日序列覆盖归档全区间（滚动基线要按每一天往前推窗口）；标量字段仍按 win_start ~ end 口径
    start = ar_start or win_start
    days = date_list(start, end)

    up = load_upstream()
    up_start, up_end = up.get("startDate"), up.get("endDate")
    if up_start and up_end and (up_start > start or up_end < end):
        print("!! 注意：上游 P90 区间 %s ~ %s 未覆盖归档区间 %s ~ %s，缺失日按无执行处理"
              % (up_start, up_end, start, end))

    comp_daily, repo_daily, comp_repos, up_thr = upstream_dailies(up, start, end)
    comp_runs, repo_runs = archive_runs(start, end)

    # 超阈值：接口 targetMinutes（优先上游 ops-overview/main，再回落 step_1_scope，缺省 60）
    thr = {}
    scope_p = OUT_DIR / "step_1_scope.json"
    if scope_p.is_file():
        try:
            thr = json.loads(scope_p.read_text(encoding="utf-8")).get("thresholds") or {}
        except (ValueError, OSError):
            thr = {}
    for k, v in up_thr.items():
        thr.setdefault(k, v)   # 红线以 step_1_scope.targetMinutes 为准，上游仅兜底

    components = {}
    for name, daily in comp_daily.items():
        s = summarize(daily, win_start)
        if not s:
            s = {"baselineMedian": None, "mad": None, "dailyP90Min": None, "dailyP90Max": None,
                 "activeDays": 0, "firstDay": None, "lastDay": None}
        s["repos"] = len(comp_repos.get(name) or [])
        s["hardLine"] = thr.get(name, DEFAULT_HARD)
        s["runs"] = sum(comp_runs.get(name, {}).values())
        s["series"] = series_of(daily, days, a.window_days)
        components[name] = s
    # 归档里有、但上游无社区级 P90 的社区，也补一条空基线（保留分母/展示）
    for name in comp_runs:
        if name not in components:
            components[name] = {
                "baselineMedian": None, "mad": None, "dailyP90Min": None, "dailyP90Max": None,
                "activeDays": 0, "firstDay": None, "lastDay": None,
                "repos": len(comp_repos.get(name) or []), "hardLine": thr.get(name, DEFAULT_HARD),
                "runs": sum(comp_runs.get(name, {}).values()),
                "series": series_of({}, days, a.window_days)}
    components = dict(sorted(components.items(), key=lambda kv: -(kv[1]["runs"] or 0)))

    repos = []
    for (c, rid), daily in repo_daily.items():
        s = summarize(daily, win_start) or {}
        s.update({"community": c, "repoId": rid,
                  "hardLine": thr.get(c, DEFAULT_HARD),
                  "runs": sum(repo_runs.get((c, rid), {}).values()),
                  "series": series_of(daily, days, a.window_days)})
        repos.append(s)
    repos.sort(key=lambda x: (x["community"], x["repoId"] if x["repoId"] is not None else 0))

    out = {
        "_doc": doc("baseline", range="%s ~ %s" % (start, end)),
        "range": {"start": start, "end": end, "days": len(days)},
        "dayList": days,
        "windowDays": a.window_days,
        "metric": a.metric,
        "source": "out/work/%s（openLiBing 看板接口：社区级 ops-overview/main、仓级 ops-repo-detail）"
                  % UPSTREAM_NAME,
        "p90Rule": "直接取上游看板接口返回的当日 P90（执行时长 prDurationP90 / 仓级 prDuration），不再本地逐条自算",
        "baselineRule": "基线中位数 = 窗口内每日上游 P90 的中位数（无执行日不计入）",
        "madRule": "MAD = 1.4826 × median(|每日上游P90 - 基线中位数|)，即该组日内 P90 的正常抖动刻度",
        "seriesRule": "componentLevel / repoLevel 的 series = {d90, base, mad}，按 dayList 逐日对齐；"
                      "d90 = 上游当日 P90，base / mad 为以当日为终点的 %d 天滚动窗口结果，窗口不足时收窄到归档起点"
                      % a.window_days,
        "tierRule": {
            "超阈值": "执行时长P90 > 社区 targetMinutes（缺省 60），或构建/测试资源排队 P90 > %gmin（固定）" % PEND_HARD,
            "明显偏离": "当日P90 > 基线 + max(min(%g×MAD, 基线×%g), %gmin)" % (K_HARD, CAP_HARD, ABS_HARD),
            "轻度偏离": "当日P90 > 基线 + max(min(%g×MAD, 基线×%g), %gmin)" % (K_SOFT, CAP_SOFT, ABS_SOFT),
            "偏离量": "max(min(k×MAD, 基线×封顶), 绝对下限)：封顶避免 MAD 大的组被放得过宽，下限避免稳定小仓被一点点抖动触发",
        },
        "levels": {
            "component": "组键 = 社区；取上游社区级 P90（ops-overview/main），独立计算",
            "repo": "组键 = 社区 + 仓(repoId)；取上游仓级 P90（ops-repo-detail）",
        },
        "counts": {"components": len(components), "repos": len(repos),
                   "archivedRuns": sum(s["runs"] for s in components.values())},
        "componentLevel": components,
        "repoLevel": repos,
    }
    save_json(OUT_DIR / "baseline.json", out)

    print("== 基线窗口 %s ~ %s（%d 天，字段 %s，源=上游 P90）" % (start, end, a.window_days, a.metric))
    print("%-18s %10s %8s %8s %10s %6s %8s %10s %10s"
          % ("社区(开源组件)", "基线中位数", "MAD", "超阈值", "明显偏离", "活跃天", "执行数", "日P90最小", "日P90最大"))
    for n, s in components.items():
        b, m = s["baselineMedian"], s["mad"]
        up3 = (b + deviation(b, m, K_HARD, CAP_HARD, ABS_HARD)) if (b is not None and m is not None) else None
        print("%-18s %10s %8s %8s %10s %6d %8d %10s %10s"
              % (n, b, m, s["hardLine"], ("%.2f" % up3) if up3 is not None else "-",
                 s["activeDays"], s["runs"], s["dailyP90Min"], s["dailyP90Max"]))
    print("-- 合计：组件 %d 个（执行 %d 条）/ 仓 %d 个"
          % (len(components), out["counts"]["archivedRuns"], len(repos)))
    print("-- 仓级样例（前 3 条）：")
    for s in repos[:3]:
        print("   %-16s %-10s 基线中位数 %s（活跃 %d 天 / %d 条）"
              % (s["community"], str(s["repoId"]), s["baselineMedian"],
                 s["activeDays"], s["runs"]))
    print("== 已写出 %s" % (OUT_DIR / "baseline.json"))
    return 0


if __name__ == "__main__":
    sys.exit(main())

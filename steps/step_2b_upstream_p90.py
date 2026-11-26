# -*- coding: utf-8 -*-
"""第 2b 步 上游看板口径 P90（逐日，社区级 + 仓级）。

上游排队 P90（构建/测试资源排队）与我们逐条明细的口径不同，无法从明细重算，
必须直接取看板接口；执行时长 P90 亦统一取上游，保证与看板完全一致。

接口（按 statDate 逐日返回当日口径）：
  ① POST /manage/ops-overview/main               → 社区级 prDurationP90 / buildQueueP90 / dtQueueP90
  ② POST /manage/common/detail (ops-repo-detail) → 仓级 prDuration / buildQueueP90 / dtQueueP90

逐日采集、逐日落盘：每天单独跑一次页面脚本并立刻写盘（真实累积结果写 upstream_p90.json，
页面原始返回写 _upstream_p90.raw.json，两者分开避免互相冲掉）。这样：
  · 单次调用远低于 chrome.request_timeout_ms（15 分钟）硬上限，不会像整批 35 天那样被超时打断；
  · 实时可见进度；
  · 中断/失败不丢已完成的天，重跑自动只补缺失的日期。

落盘 out/work/upstream_p90.json（累积）：
  { days: [...], community: {社区: {日期: {runP90, buildPendP90, dtPendP90, targetMinutes}}},
    repo: {"社区|repoId": {日期: {runP90, buildPendP90, dtPendP90}}},
    failures: [...], progress: {requested, done, lastDay}, counts: {...} }

用法：
  python steps/step_2b_upstream_p90.py                 # config.date_range 区间（默认跳过已采集日期）
  python steps/step_2b_upstream_p90.py --start A --end B
  python steps/step_2b_upstream_p90.py --refresh       # 强制重取区间内已有日期
  python steps/step_2b_upstream_p90.py --fresh         # 丢弃历史累积，只保留本次区间
  python steps/step_2b_upstream_p90.py --delay 300     # 请求间隔 ms（缺省取 config.collect.request_delay_ms）
"""
import argparse
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from lib.cdp_exec import OUT_DIR, load_config, load_json, normalize_date_range, run_page_js, save_json
from lib.paths import doc

SCOPE = OUT_DIR / "step_1_scope.json"
OUT_NAME = "upstream_p90.json"          # 累积结果（供基线/视图脚本读）
RAW_NAME = "_upstream_p90.raw.json"     # 单日页面原始返回（中间产物，不会被下一天写坏累积结果）


def day_list(start, end):
    a, b = date.fromisoformat(start), date.fromisoformat(end)
    out = []
    while a <= b:
        out.append(a.isoformat())
        a += timedelta(days=1)
    return out


def all_days(acc):
    ds = set()
    for level in ("community", "repo"):
        for byd in (acc.get(level) or {}).values():
            ds.update(byd.keys())
    return sorted(ds)


def dump(path, acc, ctx):
    """把累积结果整体落盘（每天调用一次，保证中断不丢已采集的天）。"""
    ds = all_days(acc)
    covered = "%s ~ %s" % (ds[0], ds[-1]) if ds else "%s ~ %s" % (ctx["start"], ctx["end"])
    out = {
        "_doc": doc("step_2b_upstream_p90", range=covered),
        "startDate": ds[0] if ds else ctx["start"],
        "endDate": ds[-1] if ds else ctx["end"],
        "days": ds,
        "newRange": {"start": ctx["start"], "end": ctx["end"], "days": ctx["n_days"]},
        "source": "openLiBing 看板接口：社区级 ops-overview/main、仓级 ops-repo-detail（逐日取上游口径，不从明细重算）",
        "fields": {"community": ["prDurationP90", "buildQueueP90", "dtQueueP90", "targetMinutes"],
                   "repo": ["prDuration", "buildQueueP90", "dtQueueP90"]},
        "community": acc["community"],
        "repo": acc["repo"],
        "failures": ctx["failures"],
        "progress": {"requested": ctx["todo"], "done": ctx["done"], "lastDay": ctx["last_day"],
                     "fresh": ctx["fresh"], "refresh": ctx["refresh"]},
        "counts": {"days": len(ds), "communities": len(acc["community"]), "repos": len(acc["repo"]),
                   "communityRows": sum(len(v) for v in acc["community"].values()),
                   "repoRows": sum(len(v) for v in acc["repo"].values()),
                   "calls": ctx["calls"]},
    }
    save_json(path, out)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start")
    ap.add_argument("--end")
    ap.add_argument("--delay", type=int, help="每次请求间隔 ms（缺省取 config.collect.request_delay_ms）")
    ap.add_argument("--fresh", action="store_true", help="丢弃历史累积，只保留本次区间")
    ap.add_argument("--refresh", action="store_true", help="强制重取区间内已有日期（默认跳过已采集日期）")
    a = ap.parse_args()

    cfg = load_config()
    col = cfg.get("collect") or {}
    start, end = normalize_date_range(cfg)
    if a.start and a.end:
        start, end = a.start, a.end
    days = day_list(start, end)

    if not SCOPE.is_file():
        print("!! 缺少 step_1_scope.json，请先跑第 1 步")
        return 1
    s1 = load_json(SCOPE)
    targets = [{"name": c.get("name"), "projectId": c.get("projectId")}
               for c in s1.get("communities") or [] if c.get("projectId")]
    if not targets:
        print("!! 第 1 步社区为空，无需取上游 P90")
        return 1

    prev_path = OUT_DIR / OUT_NAME
    prev = {}
    if prev_path.is_file() and not a.fresh:
        try:
            prev = load_json(prev_path)
        except (ValueError, OSError):
            prev = {}

    acc = {"community": {}, "repo": {}}
    for level in ("community", "repo"):
        acc[level] = {n: dict(byd or {}) for n, byd in (prev.get(level) or {}).items()}
    have = set(all_days(acc))

    todo = days if a.refresh else [d for d in days if d not in have]
    skipped = len(days) - len(todo)
    print("== 第 2b 步：逐日取上游 P90 %s ~ %s（区间 %d 天 / %d 个社区；跳过已采集 %d 天，本次待取 %d 天）"
          % (start, end, len(days), len(targets), skipped, len(todo)))

    ctx = {"start": start, "end": end, "n_days": len(days), "todo": len(todo), "done": 0,
           "last_day": None, "failures": [], "calls": 0, "fresh": a.fresh, "refresh": a.refresh}
    if not todo:
        dump(prev_path, acc, ctx)
        print("   区间内 %d 天均已采集，无需新增（如需重取用 --refresh）" % len(days))
        print("== 已写: %s" % prev_path)
        return 0

    delay = a.delay if a.delay is not None else int(col.get("request_delay_ms", 200))
    for i, day in enumerate(todo, 1):
        params = {
            "days": [day], "targets": targets,
            "pageSize": int(col.get("upstream_page_size", 100)),
            "delay": delay,
            "maxTry": int(col.get("retry_times", 5)),
            "retryBackoffMs": col.get("retry_backoff_ms") or [1500, 2500, 4000, 6000],
        }
        try:
            res = run_page_js("step_2b_upstream_p90.js", params, RAW_NAME, cfg, label="step2b-%s" % day)
        except RuntimeError as e:
            ctx["failures"].append({"day": day, "level": "day", "error": str(e)[:300]})
            dump(prev_path, acc, ctx)
            print("   [%d/%d] %s 失败：%s" % (i, len(todo), day, str(e)[:200]))
            print("   !! 中途失败，已保留前 %d 天数据；修好后重跑即从 %s 续采" % (ctx["done"], day))
            return 1

        for level in ("community", "repo"):
            for name, byd in (res.get(level) or {}).items():
                acc[level].setdefault(name, {}).update(byd or {})
        ctx["failures"].extend(res.get("failures") or [])
        ctx["calls"] += int(res.get("calls") or 0)
        ctx["done"] += 1
        ctx["last_day"] = day
        dump(prev_path, acc, ctx)
        print("   [%d/%d] %s 已落盘（当日 社区 %d 条 / 仓 %d 条；累积 %d 天）"
              % (i, len(todo), day,
                 sum(1 for c in acc["community"].values() if day in c),
                 sum(1 for r in acc["repo"].values() if day in r),
                 len(all_days(acc))))

    ds = all_days(acc)
    print("   本次区间 %s ~ %s；累积覆盖 %s（%d 天），共 %d 次接口调用，失败 %d 条"
          % (start, end, ("%s ~ %s" % (ds[0], ds[-1])) if ds else "-", len(ds),
             ctx["calls"], len(ctx["failures"])))
    print("   社区级 %d 个社区 / %d 条日值；仓级 %d 个仓 / %d 条日值"
          % (len(acc["community"]), sum(len(v) for v in acc["community"].values()),
             len(acc["repo"]), sum(len(v) for v in acc["repo"].values())))
    for f in ctx["failures"][:20]:
        print("   !! %s %s/%s: %s" % (f.get("day"), f.get("level"), f.get("community") or "-", f.get("error")))
    print("== 已写: %s" % prev_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())

# -*- coding: utf-8 -*-
"""跨社区「共性环境问题」二次分析：装配 → 归纳 → 写回。

口径（用户确认）：
  · 不做指标计算，也不新增统计门限；直接对**当日各社区的根因分析结论**做二次归纳；
  · 环境类问题（资源排队/等待拥挤、网络与 IO 延时：依赖下载、拉镜像、代码检出、产物上传归档等）
    若在 ≥ 阈值占比的社区中同为「主因」，则判为「共性环境问题」；
  · 业务类原因（长用例、用例规模、编译单元膨胀等）属单社区自身，不计入环境共性。

链路：
  out/analysis/<date>/<社区>.json（各社区 / 各仓根因结论）
    → 装配 out/state/ai/<date>/_common_env.input.json
    → （AI 二次归纳）→ out/state/ai/<date>/_common_env.result.json
    → 合并进 out/work/common_env.json（按日），供 build_view_index.py 注入首页

用法：
  python tools/build_common_env.py --date 2026-11-22 --input
  python tools/build_common_env.py --date 2026-11-22 --apply
  python tools/build_common_env.py --date 2026-11-22 --show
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
ARCHIVE = os.path.join(ROOT, "out", "archive")
STATE_AI = os.path.join(ROOT, "out", "state", "ai")
WORK = os.path.join(ROOT, "out", "work")

THRESHOLD = 0.30        # 共性门槛：命中社区占「当日有 PR 的社区」的比例
CATEGORIES = {
    "resource_queue": {
        "label": "资源排队/等待拥挤",
        "desc": "构建 / 测试资源排队超红线、等待资源时间变长（含镜像拉起慢导致的等待）",
    },
    "net_io": {
        "label": "网络 / IO 延时",
        "desc": "依赖下载、拉镜像、代码检出、产物上传/归档等网络与 IO 环节变慢",
    },
}


def env_signals(cls):
    """从单样本的规则 / 日志证据里抽取「非业务（环境侧）」信号文本。"""
    out = []
    lr = cls.get("logRca") or {}
    for nb in lr.get("nonBusiness") or []:
        lbl = nb.get("label")
        if lbl:
            out.append(lbl)
    for al in lr.get("stageAlign") or []:
        st = al.get("stage")
        if st:
            out.append("阶段重试：%s" % st)
    return out


def load_pr_community_count(date):
    """当日「有 PR（流水线执行）」的社区数 —— 共性门槛的分母。

    以归档目录当日的组件文件数为准（当天无执行的组件不建文件），再按 counts.runs>0 复核。
    """
    n = 0
    for p in glob.glob(os.path.join(ARCHIVE, date, "*.json")):
        try:
            doc = json.load(io.open(p, encoding="utf-8"))
        except (ValueError, OSError):
            continue
        if ((doc.get("counts") or {}).get("runs") or 0) > 0:
            n += 1
    return n


def pend_dist(doc):
    """当日该社区各样本实测排队时长的分布区间（min~max），供证据展示。

    只统计命中排队红线的样本（cls.ctx.pend_bad），按构建排队 / 测试排队分别聚合。
    """
    agg = {}
    for r in (doc.get("repos") or {}).values():
        for s in r.get("samples") or []:
            ctx = (s.get("cls") or {}).get("ctx") or {}
            for pb in ctx.get("pend_bad") or []:
                k, v = pb.get("key"), pb.get("value")
                if v is None:
                    continue
                agg.setdefault(k, []).append(round(float(v), 1))
    names = {"build_pend": "构建排队", "dt_pend": "测试排队"}
    out = {}
    for k, vs in agg.items():
        out[k] = {"name": names.get(k, k), "min": min(vs), "max": max(vs), "n": len(vs)}
    return out


def load_day(date):
    """读取当日各社区 analysis，装配二次分析输入。"""
    files = sorted(glob.glob(os.path.join(ANALYSIS, date, "*.json")))
    communities = []
    for p in files:
        doc = json.load(io.open(p, encoding="utf-8"))
        name = doc.get("community") or os.path.basename(p)[:-5]
        repos = []
        for _rid, r in (doc.get("repos") or {}).items():
            dv = r.get("dayVerdict") or {}
            commons = [c.get("text") for c in (r.get("aiSummary") or {}).get("commons") or [] if c.get("text")]
            samples = []
            for s in r.get("samples") or []:
                cls = s.get("cls") or {}
                samples.append({
                    "run": s.get("runNumber"),
                    "code": cls.get("code"),
                    "needAi": cls.get("needAi"),
                    "bottleneck": cls.get("bottleneck"),
                    "aiPoints": [x for x in (cls.get("ai") or {}).get("points", [])],
                    "envSignals": env_signals(cls),
                })
            repos.append({
                "repo": r.get("repo"),
                "dayLevel": dv.get("level"),
                "dayText": dv.get("text"),
                "commons": commons,
                "samples": samples,
            })
        communities.append({"name": name, "pendDist": pend_dist(doc), "repos": repos})
    return {
        "date": date,
        "prCommunityCount": load_pr_community_count(date),
        "analyzedCommunityCount": len(communities),
        "threshold": THRESHOLD,
        "categories": CATEGORIES,
        "communities": communities,
    }


def compute(result):
    """按 ≥阈值 占比，判定各环境类问题是否为「共性」。

    同时给出两套占比：全部命中（role 任意）与仅主因命中（role=="主因"），供展示与口径切换。
    """
    n = result.get("communityCount") or 0
    th = result.get("threshold") or THRESHOLD
    issues = []
    for it in result.get("envIssues") or []:
        coms = it.get("communities") or []
        main = [c for c in coms if (c.get("role") or "主因") == "主因"]
        ratio = (len(coms) / n) if n else 0.0
        mratio = (len(main) / n) if n else 0.0
        issues.append({
            "key": it.get("key"),
            "label": it.get("label") or (CATEGORIES.get(it.get("key")) or {}).get("label") or it.get("key"),
            "narrative": it.get("narrative") or "",
            "communities": coms,
            "hitCount": len(coms),
            "ratio": round(ratio, 4),
            "common": ratio >= th,
            "mainCount": len(main),
            "mainRatio": round(mratio, 4),
            "mainCommon": mratio >= th,
        })
    issues.sort(key=lambda x: (-x["ratio"], x["label"] or ""))
    return issues


def do_input(date):
    inp = load_day(date)
    d = os.path.join(STATE_AI, date)
    os.makedirs(d, exist_ok=True)
    fp = os.path.join(d, "_common_env.input.json")
    io.open(fp, "w", encoding="utf-8").write(json.dumps(inp, ensure_ascii=False, indent=1))
    print("装配完成：%s（当日有 PR 社区 %d 个、其中有分析 %d 个，门槛 %.0f%%）"
          % (fp, inp["prCommunityCount"], inp["analyzedCommunityCount"], THRESHOLD * 100))
    return fp


def do_apply(date):
    fp = os.path.join(STATE_AI, date, "_common_env.result.json")
    if not os.path.exists(fp):
        raise SystemExit("!! 缺少二次归纳结果：%s（先由 AI 归纳写入）" % fp)
    res = json.load(io.open(fp, encoding="utf-8"))
    # 分母恒为「当日有 PR 的社区数」，与二次归纳结果无关
    n = load_pr_community_count(date)
    res["communityCount"] = n
    res["threshold"] = res.get("threshold") or THRESHOLD
    out = {
        "date": date,
        "communityCount": n,
        "analyzedCommunityCount": res.get("analyzedCommunityCount"),
        "threshold": res.get("threshold") or THRESHOLD,
        "summary": res.get("summary") or "",
        "envIssues": compute(res),
        "businessExcluded": res.get("businessExcluded") or [],
    }
    store = {}
    sp = os.path.join(WORK, "common_env.json")
    if os.path.exists(sp):
        store = json.load(io.open(sp, encoding="utf-8"))
    store[date] = out
    os.makedirs(WORK, exist_ok=True)
    io.open(sp, "w", encoding="utf-8").write(json.dumps(store, ensure_ascii=False, indent=1))
    shown = [i for i in out["envIssues"] if i["common"]]
    print("写回：%s" % sp)
    print("-- %s：当日有 PR 社区 %d 个；共性环境问题 %d 类" % (date, n, len(shown)))
    for i in out["envIssues"]:
        flag = "共性" if i["common"] else "未达门槛"
        print("   [%s] %s  %d/%d（%.0f%%）" % (flag, i["label"], i["hitCount"], n, i["ratio"] * 100))
    return sp


def do_show(date):
    sp = os.path.join(WORK, "common_env.json")
    if not os.path.exists(sp):
        raise SystemExit("!! 尚未生成：%s" % sp)
    store = json.load(io.open(sp, encoding="utf-8"))
    print(json.dumps(store.get(date) or {}, ensure_ascii=False, indent=1))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", required=True, help="日期 yyyy-mm-dd")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--input", action="store_true", help="装配二次分析输入")
    g.add_argument("--apply", action="store_true", help="合并二次归纳结果到 out/work/common_env.json")
    g.add_argument("--show", action="store_true", help="打印写回后的结果")
    a = ap.parse_args()
    if a.input:
        do_input(a.date)
    elif a.apply:
        do_apply(a.date)
    else:
        do_show(a.date)
    return 0


if __name__ == "__main__":
    sys.exit(main())

# -*- coding: utf-8 -*-
"""首页（社区总览）+ 二级页（社区详情）数据构建。

页面展示的三个 P90（PR 执行时长 / PR 构建资源排队 / PR 测试资源排队）一律直接取
上游 openLiBing 看板接口的当日值（社区级 ops-overview/main，仓级 ops-repo-detail）；
基线（base / mad）与红肿判定取自 out/work/baseline.json（由 build_baseline.py 从上游逐日 P90 生成）。

为什么取上游：构建 / 测试资源排队的 P90 口径为平台侧独有，本地逐条明细无法重算；
执行时长 P90 亦统一取上游，保证页面与看板完全一致。

日期筛选：页面支持选取归档区间内任意一天，「当日」即所选日；基线 / MAD 随所选日滚动
（取以当日为终点的 28 天窗口，由 build_baseline.py 预先算好逐日序列）。为此本脚本把全区间
数据落成「逐日序列」：
  首页：每个社区一行，附逐日序列（执行数 / 三个 P90 / 命中仓数 / 基线 / MAD）；
  二级页：每个仓一行，附逐日序列（执行数 / 三个 P90 / 基线 / MAD）；
  「执行数」取自 out/archive（逐条执行条数）；二级页弹窗明细（逐条执行）不落副本，
  页面运行时直读 out/archive/<日期>/<组件名>.json。

用法：
  python tools/build_view_index.py --start 2026-10-19 --end 2026-11-17
"""
import argparse
import json
import os
import re
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from lib.cdp_exec import OUT_DIR, load_config, normalize_date_range, save_json
from lib.paths import (ANALYSIS_ROOT, ARCHIVE_ROOT, HTML_DIR,  # noqa: E402
                       iter_archive_comp_files, iter_archive_days)

SAMPLE_DIR = HTML_DIR                      # 展示层：out/html（页面壳；弹窗明细运行时直读 out/archive）
INDEX_HTML = SAMPLE_DIR / "index.html"
DETAIL_HTML = SAMPLE_DIR / "community.html"

MARK_BEGIN = "/*<VIEW-DATA>*/"
MARK_END = "/*</VIEW-DATA>*/"
DMARK_BEGIN = "/*<DETAIL-DATA>*/"
DMARK_END = "/*</DETAIL-DATA>*/"

DETAIL_PAGE = "community.html"   # 二级详情页

UPSTREAM_NAME = "upstream_p90.json"

# 上游三级 P90 字段（页面列名 -> 上游取值键）
UP_FIELDS = {
    "runP90": "runP90",               # PR 执行时长 P90
    "buildPendP90": "buildPendP90",   # PR 构建资源排队时长 P90
    "dtPendP90": "dtPendP90",         # PR 测试资源排队时长 P90
}

# 折线默认窗口（最近一周，含所选日）
TREND_DAYS = 7

# ---- 判据（对齐 docs/分析方案.md §4）----
# 偏离量 = max( min(k × MAD, 基线 × 封顶), 绝对下限 )
K_HARD = 2.0      # 明显偏离：k × MAD
K_SOFT = 1.0      # 轻度偏离：k × MAD
CAP_HARD = 0.40   # 明显偏离：MAD 贡献封顶为基线的 40%
CAP_SOFT = 0.20   # 轻度偏离：MAD 贡献封顶为基线的 20%
ABS_HARD = 10.0   # 明显偏离：偏离量绝对下限（分钟）
ABS_SOFT = 5.0    # 轻度偏离：偏离量绝对下限（分钟）

# 绝对红线：构建 / 测试资源排队时长 P90 固定上限（分钟），与社区无关
PEND_HARD = 5.0


def date_list(start, end):
    d0, d1 = date.fromisoformat(start), date.fromisoformat(end)
    out = []
    while d0 <= d1:
        out.append(d0.isoformat())
        d0 += timedelta(days=1)
    return out


def num2(v):
    """上游取值 -> 两位小数 / None。"""
    if v is None or v == "" or v == "--" or v == "-":
        return None
    try:
        return round(float(v), 2)
    except (TypeError, ValueError):
        return None


def upper2(base, mad):
    return base + max(min(K_SOFT * mad, CAP_SOFT * base), ABS_SOFT)


def upper3(base, mad):
    return base + max(min(K_HARD * mad, CAP_HARD * base), ABS_HARD)


def classify(p90v, base, mad, hard, pend=()):
    """当日命中层级：超阈值 / 明显偏离 / 轻度偏离 / 达标。

    超阈值 = 执行时长 P90 > 社区 targetMinutes（hard），或任一排队 P90 > PEND_HARD（绝对红线）；
    明显偏离 / 轻度偏离 = 执行时长 P90 相对滚动基线 + MAD 的偏离（见 docs/分析方案.md §4.2）。
    执行时长缺失（p90v is None）且排队未超线时不判定，返回 None。
    """
    pend_hit = any(p is not None and p > PEND_HARD for p in pend)
    if p90v is None:
        return "超阈值" if pend_hit else None
    if (hard is not None and p90v > hard) or pend_hit:
        return "超阈值"
    if base is None:
        return None
    if p90v > upper3(base, mad):
        return "明显偏离"
    if p90v > upper2(base, mad):
        return "轻度偏离"
    return "达标"


def aligned(arr, n):
    """把基线序列补齐 / 截断到长度 n（缺失位用 None）。"""
    out = list(arr or [])
    if len(out) < n:
        out += [None] * (n - len(out))
    return out[:n]


def load_upstream():
    """读 out/work/upstream_p90.json -> {community:{社区:{日期:{...}}}, repo:{"社区|repoId":{日期:{...}}}}。"""
    p = OUT_DIR / UPSTREAM_NAME
    if not p.is_file():
        raise SystemExit("!! 缺少 out/work/%s，请先跑第 2b 步采集上游 P90" % UPSTREAM_NAME)
    try:
        up = json.loads(p.read_text(encoding="utf-8"))
    except (ValueError, OSError) as e:
        raise SystemExit("!! 读取 out/work/%s 失败：%s" % (UPSTREAM_NAME, e))
    return {"community": up.get("community") or {}, "repo": up.get("repo") or {}}


def rid_key(k):
    """仓级键「社区|repoId」-> (社区, repoId)；repoId 尽量还原为 int（与归档一致）。"""
    s = str(k)
    if "|" not in s:
        return None, None
    cname, rid = s.split("|", 1)
    return cname, (int(rid) if rid.isdigit() else rid)


def collect_runs(start, end):
    """归档 -> {(社区, repoId): {repo, days:{日期: 条数}}}（仅统计执行条数，供「执行数」列）。"""
    data = {}
    for d, day_dir in iter_archive_days():
        if not (start <= d <= end):
            continue
        for f in iter_archive_comp_files(day_dir):
            try:
                dc = json.loads(f.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                continue
            cname = dc.get("community") or f.stem
            for rid, rinfo in (dc.get("repos") or {}).items():
                n = len(rinfo.get("runs") or [])
                if not n:
                    continue
                rid = rinfo.get("repoId", rid)
                e = data.setdefault((cname, rid), {"repo": rinfo.get("repo"), "days": {}})
                e["days"][d] = e["days"].get(d, 0) + n
    return data


def load_baseline():
    """读 out/work/baseline.json -> {days, windowDays, component, repo}（component/repo 均含逐日 series）。"""
    p = OUT_DIR / "baseline.json"
    empty = {"days": [], "component": {}, "repo": {}}
    if not p.is_file():
        return empty
    try:
        b = json.loads(p.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return empty
    return {"days": b.get("dayList") or [],
            "windowDays": b.get("windowDays") or 28,
            "component": b.get("componentLevel") or {},
            "repo": {(s.get("community"), s.get("repoId")): s
                     for s in (b.get("repoLevel") or [])}}


def archive_end():
    """归档实际末日：优先 out/archive/_range.json，回落归档目录最大日期。"""
    p = ARCHIVE_ROOT / "_range.json"
    if p.is_file():
        try:
            r = json.loads(p.read_text(encoding="utf-8")).get("range") or {}
            if r.get("end"):
                return r["end"]
        except (ValueError, OSError):
            pass
    ds = [d for d, _ in iter_archive_days()]
    return max(ds) if ds else None


def ensure_baseline_days(base):
    """基线末日落后归档末日就自动重建基线——否则日期组件选不到归档最新一天。

    日期组件的上界直接取 dayList 末项（`day.max = DL[DL.length-1]`），而 dayList 来自
    baseline.json：当天归档已刷新、基线还停在前一晚生成的版本时，页面就会少最后一天
    （曾表现为「选不到 11-27」）。这里发现落后就自动重跑 build_baseline.py（只读本地
    上游 P90 与归档，不走浏览器），重建仍不达标才回退为按归档末日补齐日期列并告警。
    """
    days = base.get("days") or []
    ar_end = archive_end()
    if not days or not ar_end or ar_end <= days[-1]:
        return base
    print("!! 基线末日 %s 落后归档末日 %s，自动重建基线（否则日期组件选不到 %s）"
          % (days[-1], ar_end, ar_end), flush=True)
    try:
        subprocess.run([sys.executable, str(ROOT / "tools" / "build_baseline.py")],
                       cwd=str(ROOT), check=True,
                       env=dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1"))
        nb = load_baseline()
        if (nb.get("days") or []) and nb["days"][-1] >= ar_end:
            return nb
    except (OSError, subprocess.CalledProcessError) as e:
        print("!! 自动重建基线失败：%s" % e, flush=True)
    base = dict(base)
    base["days"] = date_list(days[0], ar_end)
    print("!! 已按归档末日补齐日期列至 %s（该日基线值留空，请手动跑 tools/build_baseline.py）"
          % ar_end, flush=True)
    return base


def load_scope():
    return json.loads((OUT_DIR / "step_1_scope.json").read_text(encoding="utf-8"))


def load_common_env():
    """读 out/work/common_env.json -> {日期: 跨社区共性环境问题}（由 tools/build_common_env.py 生成）。"""
    p = OUT_DIR / "common_env.json"
    if not p.is_file():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8")) or {}
    except (ValueError, OSError):
        return {}


def load_top_problems():
    """读 out/work/top_problems.json -> {日期: 当日 Top 问题榜}（由 tools/build_top_problems.py 生成）。"""
    p = OUT_DIR / "top_problems.json"
    if not p.is_file():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8")) or {}
    except (ValueError, OSError):
        return {}


def series_pair(node, n):
    """取节点的滚动基线 / MAD 序列，对齐到长度 n。"""
    s = (node or {}).get("series") or {}
    return aligned(s.get("base"), n), aligned(s.get("mad"), n)


def up_cells(store, days):
    """上游某组的逐日单元格列表（按 days 对齐）。"""
    return [(store.get(d) or {}) for d in days]


# ---- 社区级问题归纳（规则口径；数据源：out/analysis/<日期>/<社区>.json + 社区级 P90）----

STAGE_CN = {"build": "构建", "dt": "测试", "check": "检查", "oth": "其他"}


def load_analysis(day):
    """读 out/analysis/<day>/*.json -> {社区名: 文档}（仅每日生成前一日，缺则空）。"""
    d = ANALYSIS_ROOT / day
    out = {}
    if not d.is_dir():
        return out
    for f in sorted(d.glob("*.json")):
        try:
            doc = json.loads(f.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            continue
        out[doc.get("community") or f.stem] = doc
    return out


def r1(v):
    return None if v is None else round(v, 1)


def r2(v):
    return None if v is None else round(v, 2)


def _case_slow(entry):
    """logRca.nonBusiness 的 case_slow 条目 -> (短用例名, 秒) 或 None。"""
    m = re.search(r"最慢用例\s+(\S+?)[（(]", str(entry.get("detail") or ""))
    name = m.group(1).split("/")[-1] if m else None
    sm = re.search(r"(\d+)m(\d+)s", str(entry.get("label") or ""))
    sec = (int(sm.group(1)) * 60 + int(sm.group(2))) if sm else None
    if name is None and sec is None:
        return None
    return (name or "?"), sec


def repo_dur_cause(r):
    """单仓「执行时长偏离」的规则归因 -> dict 或 None。

    从样本的 ctx.stage_bad 取主导偏离阶段与阶段值区间，从 logRca.nonBusiness 取
    case_slow（单用例耗时过久）聚合出「命中了哪些长用例」。
    """
    cnt, vals, runs = {}, {}, []
    ncase, cases = [], {}
    for s in r.get("samples") or []:
        c = s.get("cls") or {}
        ctx = c.get("ctx") or {}
        hit = False
        for x in ctx.get("stage_bad") or []:
            k = x.get("key")
            if k in STAGE_CN and x.get("value") is not None:
                cnt[k] = cnt.get(k, 0) + 1
                vals.setdefault(k, []).append(x.get("value"))
                hit = True
        if hit and s.get("runNumber") is not None:
            runs.append(s.get("runNumber"))
        here = 0
        for e in (c.get("logRca") or {}).get("nonBusiness") or []:
            if e.get("kind") != "case_slow":
                continue
            got = _case_slow(e)
            if got is None:
                continue
            nm, sec = got
            here += 1
            if sec is not None and sec > cases.get(nm, 0):
                cases[nm] = sec
        if here:
            ncase.append(here)
    if not cnt:
        return None
    key = max(cnt, key=lambda x: cnt[x])
    vv = vals.get(key) or []
    bl = (r.get("baseline") or {}).get(key) or {}
    return {"stage": STAGE_CN[key], "stage_key": key, "runs": runs, "n": len(vv),
            "vmin": r1(min(vv)) if vv else None, "vmax": r1(max(vv)) if vv else None,
            "base": bl.get("base"),
            "ncase_min": min(ncase) if ncase else 0, "ncase_max": max(ncase) if ncase else 0,
            "cases": cases}


def community_problem(c, i, doc):
    """社区 × 日期 -> 「社区问题归纳」（规则口径）；当日无问题返回 None。

    c 为 build_view 输出的社区节点（含逐日 P90 / 基线 / 命中仓数），doc 为该社区的分析文档。
    """
    p90, base = c["runP90"][i], c["base"][i]
    level = classify(p90, base, c["mad"][i] or 0.0, c.get("hardLine"),
                     (c["buildPendP90"][i], c["dtPendP90"][i]))
    if level is None or (level == "达标" and not c["hitRepos"][i]):
        return None
    repos = doc.get("repos") or {}
    if not repos:
        return None

    durs, queues, inds = [], [], []
    for rid, r in repos.items():
        rep = r.get("repo") or str(rid)
        dv = r.get("dayVerdict") or {}
        d = repo_dur_cause(r)
        if d:
            pv, pb = dv.get("durationP90"), dv.get("durationBase")
            d["repo"] = rep
            d["over"] = round((pv / pb - 1) * 100, 1) if (pv and pb) else None
            durs.append(d)
        for pk, pn in (("build_pend", "构建"), ("dt_pend", "测试")):
            pv = (dv.get("pendP90") or {}).get(pk)
            if pv is not None and pv > PEND_HARD:
                queues.append({"repo": rep, "name": pn, "value": r1(pv), "pv": pv})
        for sp in (r.get("aiSummary") or {}).get("specials") or []:
            if sp.get("runNumber") is not None:
                inds.append("%s #%s %s" % (rep, sp["runNumber"], (sp.get("title") or "").strip()))

    causes = []
    if durs:
        cases, nlo, nhi = {}, 99, 0
        for d in durs:
            if d["ncase_min"]:
                nlo, nhi = min(nlo, d["ncase_min"]), max(nhi, d["ncase_max"])
            for nm, sec in d["cases"].items():
                if sec is not None and sec > cases.get(nm, 0):
                    cases[nm] = sec
        stage = durs[0]["stage"]
        names = sorted(cases, key=lambda n: -cases[n])
        secs = [v for v in cases.values() if v]
        clo, chi = (round(min(secs) / 60), round(max(secs) / 60)) if secs else (None, None)
        nrun = sum(len(d["runs"]) for d in durs)
        vmin = min([d["vmin"] for d in durs if d["vmin"] is not None] or [None])
        vmax = max([d["vmax"] for d in durs if d["vmax"] is not None] or [None])
        cbase = next((d["base"] for d in durs if d["base"]), None)
        if len(cases) >= 2:
            name = "%s阶段命中多个 %d~%d 分钟级长用例" % (stage, clo, chi)
            text = ("%s阶段每次执行命中 %d~%d 个长用例（%s，各约 %d~%d min），%d 个执行共现；"
                    "%s阶段达 %s~%s min（基线 %s min），是拉动社区 P90 的主因。"
                    % (stage, nlo, nhi, "、".join(names[:4]), clo, chi, nrun,
                       stage, vmin, vmax, cbase))
        elif len(cases) == 1:
            name = "%s阶段存在 %d 分钟级长用例" % (stage, clo)
            text = ("%s阶段最长用例约 %d min（%s），%d 个执行共现，使 %s阶段达 %s~%s min（基线 %s min），"
                    "是拉动社区 P90 的主因。" % (stage, clo, names[0], nrun, stage, vmin, vmax, cbase))
        else:
            name = "%s阶段耗时偏离基线" % stage
            text = ("%s阶段达 %s~%s min（基线 %s min），偏离该阶段自身基线，是拉动社区 P90 的主因。"
                    % (stage, vmin, vmax, cbase))
        causes.append({"name": name, "lead": True, "kind": "dur", "tag": "主导社区 P90",
                       "scope": "%d 仓 · %d 个执行" % (len(durs), nrun), "text": text,
                       "repos": [{"repo": d["repo"], "runs": d["runs"]} for d in durs]})
    hard = c.get("hardLine")
    over_hard = p90 is not None and hard is not None and p90 > hard
    if over_hard and not durs:
        causes.append({"name": "执行时长超社区阈值 %s min" % r1(hard), "lead": True, "kind": "hard",
                       "tag": "超阈值", "scope": "%d 仓命中" % c["hitRepos"][i],
                       "text": "社区 PR 执行时长 P90 %s min 超过社区阈值 %s min（相对基线 %s min 未偏离）。"
                               % (r2(p90), r1(hard), r2(base))})

    qc = [(n, v) for n, v in (("构建", c["buildPendP90"][i]), ("测试", c["dtPendP90"][i]))
          if v is not None and v > PEND_HARD]
    q_peak = {}      # 阶段 -> 当日最高排队(min)，用于社区总结带出严峻程度
    for q in queues:
        q_peak[q["name"]] = max(q_peak.get(q["name"], 0.0), q["pv"])
    for n, v in qc:
        q_peak[n] = max(q_peak.get(n, 0.0), v)
    if queues:
        names_q = "/".join(sorted({q["name"] for q in queues}))
        detail = "、".join("%s %s min" % (q["repo"], q["value"]) for q in queues)
        causes.append({
            "name": "%s资源排队超 %g min 红线" % (names_q, PEND_HARD),
            "lead": False, "kind": "queue", "tag": "资源侧 · 不影响时长 P90",
            "scope": "%d 仓" % len({q["repo"] for q in queues}),
            "text": "%d 个仓 %s资源排队 P90 超 %g min 红线（%s），属资源侧排队。"
                    % (len({q["repo"] for q in queues}), names_q, PEND_HARD, detail)})
    elif qc:
        names_q = "/".join(n for n, _ in qc)
        causes.append({
            "name": "%s资源排队超 %g min 红线" % (names_q, PEND_HARD),
            "lead": False, "kind": "queue", "tag": "资源侧 · 不影响时长 P90", "scope": "社区级",
            "text": "社区 %s资源排队 P90 超 %g min 红线（%s）。"
                    % (names_q, PEND_HARD, "、".join("%s %s min" % (n, r1(v)) for n, v in qc))})
    # 社区总结里带出排队时长量级（否则只写「超 5 min 红线」看不出严峻程度）
    q_bit = ""
    if q_peak:
        q_bit = "%s资源排队超 %g min 红线（%s）" % (
            "/".join(sorted(q_peak)), PEND_HARD,
            "、".join("%s最高 %s min" % (n, r1(v)) for n, v in sorted(q_peak.items())))
    _nname = lambda x: (q_bit if (x["kind"] == "queue" and q_bit) else x["name"])
    if inds:
        causes.append({"name": "个别问题（不构成社区级共性）", "lead": False, "kind": "ind",
                       "text": "；".join(inds[:3])})
    if causes and not any(x["lead"] for x in causes):
        causes[0]["lead"] = True

    hit, total, runs = c["hitRepos"][i], (c["reposWithRuns"][i] or c["repos"]), c["runs"][i]
    over = round((p90 / base - 1) * 100, 1) if (p90 and base) else None
    over_s = ("%+.1f%%" % over) if over is not None else "—"
    if level == "达标":
        # 社区整体达标：措辞改为「社区达标 + 个别仓自身偏离」，避免与 headline 冲突
        for x in causes:
            if x.get("lead"):
                x["tag"] = "仓级偏离 · 社区整体达标"
        narr = ("本社区当日 PR 执行时长 P90 %s min（基线 %s min，%s）整体达标；"
                "%d/%d 仓自身命中异常：%s。"
                % (r2(p90), r2(base), over_s, hit, total,
                   "；".join(_nname(x) for x in causes if x["kind"] != "ind")))
    else:
        bits = []
        if durs:
            bits.append("主因是%s" % causes[0]["name"])
        elif over_hard:
            bits.append("执行时长 P90 超过社区阈值 %s min" % r1(hard))
        bits += [_nname(x) for x in causes if x["kind"] == "queue"]
        narr = ("本社区当日 PR 执行时长 P90 %s min（基线 %s min，%s），%d/%d 仓命中异常%s。"
                % (r2(p90), r2(base), over_s, hit, total,
                   ("；" + "；".join(bits)) if bits else ""))
    if inds:
        narr += "另有 %d 项个别问题。" % len(inds)
    return {"level": level, "p90": r2(p90), "base": r2(base), "over": over,
            "hard": hard, "runs": runs, "hit": hit, "total": total,
            "narr": narr, "causes": causes}


def build_problems(days, view):
    """全部社区 × 日期 -> {社区: {日期: problem}}（仅含 out/analysis 已生成日）。"""
    out = {}
    for i, day in enumerate(days):
        for name, doc in load_analysis(day).items():
            c = next((x for x in view["communities"] if x["name"] == name), None)
            if not c:
                continue
            pr = community_problem(c, i, doc)
            if pr:
                out.setdefault(name, {})[day] = pr
    return out


def ai_pending_days(name, days, ana):
    """该社区逐日「待 AI 分析」标记：当日有 needAi 仓且尚有仓未写回 aiSummary → True。

    首页「状态」列据此在所选日展示「待AI分析」，替代达标/关注/异常。
    """
    out = []
    for d in days:
        doc = (ana.get(d) or {}).get(name)
        if not doc:
            out.append(False)
            continue
        need = [r for r in (doc.get("repos") or {}).values()
                if any((s.get("cls") or {}).get("needAi") for s in (r.get("samples") or []))]
        out.append(bool(need) and any(not r.get("aiSummary") for r in need))
    return out


def build_view(days, runs, base, up):
    """首页数据：每个社区附全区间逐日序列（三个 P90 取上游社区级，基线取 baseline.json）。"""
    n = len(days)
    s1 = load_scope()
    ana = {d: load_analysis(d) for d in days}
    up_comp = up.get("community") or {}
    up_repo = up.get("repo") or {}
    comp = base.get("component") or {}
    repo = base.get("repo") or {}

    communities = []
    for c in s1.get("communities") or []:
        name = c["name"]
        rids = [r.get("repoId") for r in (c.get("repos") or [])]
        cb = comp.get(name) or {}
        cbase, cmad = series_pair(cb, n)
        cells = up_cells(up_comp.get(name) or {}, days)

        # 预取该社区每个仓的基线序列 / 红线 / 上游逐日单元格
        rinfo = []
        for rid in rids:
            rnode = repo.get((name, rid)) or {}
            rb, rm = series_pair(rnode, n)
            rinfo.append({"rid": rid, "base": rb, "mad": rm, "hard": rnode.get("hardLine"),
                          "cells": up_repo.get("%s|%s" % (name, rid)) or {}})

        runs_arr, rwr_arr = [], []
        hit_arr, hard_arr, soft_arr = [], [], []
        for i, d in enumerate(days):
            cnt = 0
            rwr = 0
            hit = hard = soft = 0
            for ri in rinfo:
                e = runs.get((name, ri["rid"]))
                rc = (e or {}).get("days", {}).get(d, 0)
                cnt += rc
                if rc:
                    rwr += 1
                else:
                    continue    # 当日该仓无执行：不参与异常判定（无执行即不显示异常）
                cell = ri["cells"].get(d) or {}
                pv = num2(cell.get("runP90"))
                bp = num2(cell.get("buildPendP90"))
                dp = num2(cell.get("dtPendP90"))
                if pv is None and bp is None and dp is None:
                    continue
                ty = classify(pv, ri["base"][i], ri["mad"][i] or 0.0, ri["hard"], (bp, dp))
                if ty in ("超阈值", "明显偏离", "轻度偏离"):
                    hit += 1
                    if ty == "超阈值":
                        hard += 1
                    else:
                        soft += 1
            runs_arr.append(cnt)
            rwr_arr.append(rwr)
            hit_arr.append(hit)
            hard_arr.append(hard)
            soft_arr.append(soft)

        communities.append({
            "name": name, "repos": c.get("repoCount", len(rids)), "hardLine": cb.get("hardLine"),
            "base": cbase, "mad": cmad,
            "runs": runs_arr, "reposWithRuns": rwr_arr,
            "hitRepos": hit_arr, "hardRepos": hard_arr, "softRepos": soft_arr,
            "runP90": [num2(x.get("runP90")) for x in cells],
            "buildPendP90": [num2(x.get("buildPendP90")) for x in cells],
            "dtPendP90": [num2(x.get("dtPendP90")) for x in cells],
            "aiPending": ai_pending_days(name, days, ana),
        })
    return {
        "generatedAt": s1.get("_doc", {}).get("generatedAt") or "",
        "range": {"start": days[0], "end": days[-1], "days": n},
        "dayList": days, "windowDays": base.get("windowDays") or 28,
        "defaultDay": days[-1], "trendDays": TREND_DAYS, "detailPage": DETAIL_PAGE,
        "source": "三个 P90 取上游看板接口（社区级 ops-overview/main）；基线取 baseline.json",
        "judge": {"kHard": K_HARD, "kSoft": K_SOFT, "capHard": CAP_HARD, "capSoft": CAP_SOFT,
                  "absHard": ABS_HARD, "absSoft": ABS_SOFT, "pendHard": PEND_HARD},
        "communities": communities,
        "commonEnv": load_common_env(),
        "topProblems": load_top_problems(),
    }


def build_detail(days, runs, base, up, view):
    """二级页数据：每个社区的仓 + 逐仓全区间逐日序列（三个 P90 取上游仓级，弹窗明细另按「日期/组件」分文件）。"""
    n = len(days)
    s1 = load_scope()
    repo = base.get("repo") or {}
    comp = base.get("component") or {}
    up_repo = up.get("repo") or {}
    probs = build_problems(days, view)
    out = {}
    for c in s1.get("communities") or []:
        name = c["name"]
        rows = []
        for r in c.get("repos") or []:
            rid = r.get("repoId")
            rnode = repo.get((name, rid)) or {}
            rb, rm = series_pair(rnode, n)
            cells = up_cells(up_repo.get("%s|%s" % (name, rid)) or {}, days)
            e = runs.get((name, rid)) or {}
            rows.append({
                "repo": r.get("repo"), "repoId": rid, "repoUrl": r.get("repoUrl"),
                "platform": r.get("platform"),
                "baselineMedian": rnode.get("baselineMedian"),
                "hardLine": rnode.get("hardLine"),
                "base": rb, "mad": rm,
                "runs": [e.get("days", {}).get(d, 0) for d in days],
                "runP90": [num2(x.get("runP90")) for x in cells],
                "buildPendP90": [num2(x.get("buildPendP90")) for x in cells],
                "dtPendP90": [num2(x.get("dtPendP90")) for x in cells],
            })
        rows.sort(key=lambda x: (x["repoId"] is None, x["repoId"] if x["repoId"] is not None else 0))
        out[name] = {"name": name, "projectId": c.get("projectId"),
                     "repos": c.get("repoCount", len(rows)), "rows": rows,
                     "hardLine": (comp.get(name) or {}).get("hardLine"),
                     "problems": probs.get(name) or {}}
    return {
        "generatedAt": s1.get("_doc", {}).get("generatedAt") or "",
        "range": {"start": days[0], "end": days[-1], "days": n},
        "dayList": days, "defaultDay": days[-1], "trendDays": TREND_DAYS,
        "windowDays": base.get("windowDays") or 28,
        "source": "三个 P90 取上游看板接口（仓级 ops-repo-detail）；基线取 baseline.json",
        "judge": {"kHard": K_HARD, "kSoft": K_SOFT, "capHard": CAP_HARD, "capSoft": CAP_SOFT,
                  "absHard": ABS_HARD, "absSoft": ABS_SOFT, "pendHard": PEND_HARD},
        "communities": out,
    }


def inject(path, view, begin, end_mark, indent=1):
    html = path.read_text(encoding="utf-8")
    if begin not in html or end_mark not in html:
        raise SystemExit("!! %s 缺少数据标记 %s / %s" % (path.name, begin, end_mark))
    if indent:
        js = "const DATA = " + json.dumps(view, ensure_ascii=False, indent=indent) + ";"
    else:
        js = "const DATA = " + json.dumps(view, ensure_ascii=False, separators=(",", ":")) + ";"
    new = re.sub(re.escape(begin) + r".*?" + re.escape(end_mark),
                 begin + "\n" + js + "\n" + end_mark, html, flags=re.S)
    path.write_text(new, encoding="utf-8")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", help="起始日 yyyy-mm-dd（缺省取 config.date_range）")
    ap.add_argument("--end", help="截止日 yyyy-mm-dd（缺省取 config.date_range）")
    a = ap.parse_args()
    cfg = load_config()
    start, end = normalize_date_range(cfg)
    if a.start and a.end:
        start, end = a.start, a.end

    base = ensure_baseline_days(load_baseline())
    days = base.get("days") or date_list(start, end)
    if len(days) < 2:
        raise SystemExit("!! 归档区间不足，请先跑采集与 build_baseline.py")

    up = load_upstream()
    runs = collect_runs(days[0], days[-1])
    view = build_view(days, runs, base, up)
    detail = build_detail(days, runs, base, up, view)
    save_json(OUT_DIR / "view_index.json", view)
    save_json(OUT_DIR / "view_detail.json", detail)
    inject(INDEX_HTML, view, MARK_BEGIN, MARK_END)
    inject(DETAIL_HTML, detail, DMARK_BEGIN, DMARK_END, indent=0)

    print("== 区间 %s ~ %s（%d 天，默认当日 = %s）" % (days[0], days[-1], len(days), days[-1]))
    print("-- 三个 P90 源：上游看板接口（社区级 ops-overview/main、仓级 ops-repo-detail）")
    print("-- 弹窗明细：运行时直读 out/archive/<日期>/<组件名>.json")
    print("%-18s %5s %8s %8s" % ("社区", "仓", "当日执行", "当日异常仓"))
    for c in sorted(view["communities"], key=lambda x: -(x["runs"][-1] or 0)):
        print("%-18s %5d %8d %8d"
              % (c["name"], c["repos"], c["runs"][-1] or 0, c["hitRepos"][-1] or 0))
    return 0


if __name__ == "__main__":
    sys.exit(main())

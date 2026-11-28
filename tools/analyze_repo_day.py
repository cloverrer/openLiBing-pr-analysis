# -*- coding: utf-8 -*-
"""单仓单日归因分析（规则定性版）。

范围
----
- 每次只分析【前一日】的数据（今天 - 1；不在归档中则回退到归档最大日）；
- 默认分析当天全部命中的仓（--all），也可只跑单仓（--repo）。

偏离口径
--------
偏离「方式」沿用看板「PR 执行时长」页：逐日取当日 P90（截断秩，升序第 floor(0.9×N) 个，0.9×N 舍去小数）→ 对活跃日的当日 P90
取中位数得基线、MAD = median(|x - 基线|) → 偏离量 max(min(k x MAD, cap x 基线), 绝对下限)，
分轻度(k=1) / 明显(k=2) 两档。

取值口径用【该阶段最长任务耗时 / 最长排队】（关键路径），不用平均值：
阶段内并行任务的平均值不可加，用平均值会恒定虚高（AscendNPU-IR 实测稳定 ≈40%，
连正常执行也占 40%），并会出现「总时长明显偏离、阶段却判达标」的自相矛盾。

采样
----
每仓固定取「当日未达标样本（命中任一异常标记，向上偏离）」中执行时长 Top2 + 其余未达标样本随机 3 条，
合计最多 5 条；不足则有多少取多少，且不重复取同一条样本。随机取样是为了避免每次都捞同几条、
导致其他问题长期暴露不出来。口径单侧：只看变慢，不检测向下波动（比平时快属正常波动，永不被采样）。
仅当当日全部样本均达标时才回退按执行时长取头部，避免样本区为空。

定性阶梯（方案 §6.3）
--------------------
  第 0 步 指标外闸: 构建 / 测试 / 检查三段关键路径（最长任务 + 最长排队）合计明显小于执行时长
    （占比 > 阈值 且差额 > 2 min） -> ⑤ 指标外型（待 AI，用任务时间轴定位平台重试 / 其他桶任务）
  第 1 步 指标范围内:
    有阶段偏离 + 排队 > 5min        -> ② 混合型（待 AI）
    有阶段偏离 + 排队正常           -> ③ 执行型（待 AI）
    阶段全达标 + 排队 > 5min        -> ① 纯排队型（规则结案）
    阶段全达标 + 排队正常           -> ④ 正常（规则结案）
  第 2 步 任务级复核（需第 5 步的任务明细，见 apply_task_review）:
    ⑤ 且构建/测试/检查各阶段最长任务均达标、耗时落在「其他」桶任务上
                                    -> ⑦ 其他任务型（规则结案）

注：不再按任务「调度 / 开始-结束时间」做重试判定 —— 接口返回的构建/测试/检查并非流水线真实阶段
    （按关键字抓的子任务分组），重试改由 GitCode 真阶段对齐 + 日志取证判定（见 tools/log_rca.py）。

本版只产出规则可定性部分（① / ④ / ⑦）并给出原因文案；②③⑤ 标注命中情况，留待接入 AI。

用法
----
  python tools/analyze_repo_day.py                          # 前一日，全部命中仓
  python tools/analyze_repo_day.py --repo ascend-transformer-boost
  python tools/analyze_repo_day.py --date 2026-11-04 --repo AscendNPU-IR
"""
import argparse
import json
import math
import random
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from lib.cdp_exec import load_config, load_json, save_json
from lib.paths import (WORK_DIR, archive_day_dir, iter_archive_comp_files,
                       iter_archive_days, OUT_DIR as OUT_ROOT)

# ---------------------------------------------------------------- 指标与阈值
# (键, 展示名, 归档字段, 是否排队类)
STAGE_METRICS = [
    ("build",      "构建",     "buildMaxDurationMinutes", False),
    ("build_pend", "构建排队", "buildMaxPendingMinutes",  True),
    ("dt",         "测试",     "dtMaxDurationMinutes",    False),
    ("dt_pend",    "测试排队", "dtMaxPendingMinutes",     True),
    ("check",      "检查",     "checkMaxDurationMinutes", False),
]
DUR_KEY = ("duration", "执行时长", "durationMinutes")

K_SOFT, CAP_SOFT, ABS_SOFT = 1.0, 0.2, 5.0
K_HARD, CAP_HARD, ABS_HARD = 2.0, 0.4, 10.0
PEND_RED = 5.0          # 排队硬红线: 单次排队 > 5 min 即异常
DUR_RED = 60.0          # 执行时长硬红线回落值：社区未配 targetMinutes 时用（正常按社区取，见 dur_red_of）
WINDOW_DAYS = 28
UNCOVERED_SHARE = 0.10  # 未覆盖耗时显著: 占比 > 该值
UNCOVERED_ABS = 2.0     # 未覆盖耗时显著: 且绝对值 > 该分钟数

# 任务级复核（需第 5 步的任务明细）：⑤ 存在未覆盖耗时，需从任务时间轴定位真实归属。
# 只复核这三个阶段：「其他」阶段的跨度恒等于整条流水线（首尾包装任务 Detect_file_changes /
# query_pipeline），不构成阶段，参与判定会把任何样本都误判成「其他阶段多波」。
RETRY_STAGES = [("BUILD", "build", "构建"), ("DT", "dt", "测试"), ("CHECK", "check", "检查")]

# 空档判定：全任务时间轴合并后，相邻忙碌区间之间 >= 该值（min）即记为一段「空档」。
IDLE_GAP_MIN = 5.0

# 「其他」桶里贯穿整条流水线的包装任务（首尾钩子），统计其他任务耗时前先剔除
WRAPPER_TASKS = ("Detect_file_changes", "query_pipeline", "associate_pr_comment")


# ---------------------------------------------------------------- 社区阈值
_THRESH = None


def community_thresholds():
    """社区级超阈值红线：step_1_scope.json 的 thresholds（= 接口 targetMinutes，按社区）。

    与 build_baseline.py / build_view_index.py 同源，保证三处判定口径一致；缺失回落 DUR_RED。
    """
    global _THRESH
    if _THRESH is None:
        _THRESH = {}
        p = WORK_DIR / "step_1_scope.json"
        if p.is_file():
            try:
                _THRESH = load_json(p).get("thresholds") or {}
            except (ValueError, OSError):
                _THRESH = {}
    return _THRESH


def dur_red_of(community):
    return community_thresholds().get(community) or DUR_RED

CODE_META = {
    "①": ("资源排队型", "排队超时", False),
    "②": ("混合型", "排队 + 排队外因素", True),
    "③": ("执行型", "阶段自身耗时偏离", True),
    "④": ("正常", "正常波动", False),
    "⑤": ("指标外型", "未纳入指标的其他任务", True),
    "⑦": ("其他任务型", "未纳入指标的其他任务（规则结案）", False),
}
CODE_CLS = {"①": "1", "②": "2", "③": "3", "④": "4", "⑤": "5", "⑦": "7"}
LEVEL_CLS = {"正常": "4", "轻度偏离": "3", "明显偏离": "2", "超阈值": "1"}

# 证据页「命中标记」不展示的标记：「存在未覆盖耗时」仍需保留在 flags 内参与样本抽取与异常判定
HIDDEN_FLAGS = ("存在未覆盖耗时",)


# ---------------------------------------------------------------- 基础算法
def p90(xs):
    xs = sorted(v for v in xs if v is not None)
    if not xs:
        return None
    return xs[max(1, int(0.9 * len(xs))) - 1]


def median(xs):
    xs = sorted(x for x in xs if x is not None)
    if not xs:
        return None
    n = len(xs)
    return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2.0


def dev_amount(base, mad, k, cap, floor):
    return max(min(k * (mad or 0.0), cap * base), floor)


def r1(v, dash="—"):
    """分钟原值，保留一位小数、末尾 0 省略（与页面样例一致）。"""
    if v is None:
        return dash
    return ("%.1f" % v).rstrip("0").rstrip(".")


def fmt_ts(s):
    s = str(s or "")
    return (s[:4] + "/" + s[5:7] + "/" + s[8:10] + s[10:]) if len(s) >= 10 else (s or "—")


def clamp(v, lo, hi):
    return max(lo, min(hi, v))


# ---------------------------------------------------------------- 取数
def day_runs(day, community):
    """某归档日某社区的全部仓 -> {repo: {'repoId','repoUrl','runs':[...]}}。"""
    out = {}
    for f in iter_archive_comp_files(archive_day_dir(day)):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if d.get("community") != community:
            continue
        for rid, rinfo in (d.get("repos") or {}).items():
            out[(rinfo.get("repo") or "")] = {
                "repoId": str(rinfo.get("repoId", rid)),
                "repoUrl": rinfo.get("repoUrl"),
                "runs": rinfo.get("runs") or [],
            }
    return out


def load_window(days, community):
    """一次性把窗口内该社区的归档读进内存：{day: {repo: {'repoId','runs'}}}。"""
    cache = {}
    for day in days:
        m = {}
        for f in iter_archive_comp_files(archive_day_dir(day)):
            try:
                d = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if d.get("community") != community:
                continue
            for rid, rinfo in (d.get("repos") or {}).items():
                name = rinfo.get("repo") or ""
                slot = m.setdefault(name, {"repoId": str(rinfo.get("repoId", rid)), "runs": []})
                slot["runs"].extend(rinfo.get("runs") or [])
        cache[day] = m
    return cache


_WIN_CACHE = {}


def collect(community, repo_id, d0, day):
    """窗口内单仓逐日执行明细：{day: [run, ...]}（按 repoId 过滤，窗口读一次即缓存）。"""
    days_all = [d for d, _ in iter_archive_days()]
    win = tuple(d for d in days_all if d0 <= d <= day)
    key = (community, win)
    if key not in _WIN_CACHE:
        _WIN_CACHE[key] = load_window(win, community)
    cache = _WIN_CACHE[key]
    out = {}
    for d in win:
        runs = []
        for _, info in (cache.get(d) or {}).items():
            if str(info.get("repoId")) == str(repo_id):
                runs = info.get("runs") or []
                break
        out[d] = runs
    return out


# ---------------------------------------------------------------- 基线
def oth_derived(m):
    """「其他」派生值：因取不到该阶段独立时长，用 执行时长 − max(构建+排队) − max(测试+排队) − 检查。

    仅用于「其他」阶段经验值（基线）的构建与当前值回退；不是阶段独立指标。
    """
    dur = m.get(DUR_KEY[2])
    if dur is None:
        return None
    b = (m.get("buildMaxDurationMinutes") or 0.0) + (m.get("buildMaxPendingMinutes") or 0.0)
    d = (m.get("dtMaxDurationMinutes") or 0.0) + (m.get("dtMaxPendingMinutes") or 0.0)
    c = m.get("checkMaxDurationMinutes") or 0.0
    return max(0.0, dur - b - d - c)


def _baseline(dailies):
    base = median(dailies)
    mad = median([abs(x - base) for x in dailies]) if base is not None else None
    return {
        "base": base, "mad": mad, "activeDays": len(dailies),
        "soft": (base + dev_amount(base, mad, K_SOFT, CAP_SOFT, ABS_SOFT)) if base is not None else None,
        "hard": (base + dev_amount(base, mad, K_HARD, CAP_HARD, ABS_HARD)) if base is not None else None,
    }


def build_baseline(by_day, days):
    """两段聚合: 逐日 P90 -> 对逐日 P90 取中位数与 MAD。"""
    res = {}
    for key, name, field, *_ in [DUR_KEY] + STAGE_METRICS:
        dailies = []
        for day in days:
            v = p90([(r.get("metrics") or {}).get(field) for r in by_day.get(day, [])])
            if v is not None:
                dailies.append(v)
        res[key] = dict(_baseline(dailies), name=name, field=field)
    # 「其他」：归档无该阶段字段，逐日用「执行时长 − 三段关键路径」派生值同法算经验值
    dailies = []
    for day in days:
        v = p90([oth_derived(r.get("metrics") or {}) for r in by_day.get(day, [])])
        if v is not None:
            dailies.append(v)
    res["oth"] = dict(_baseline(dailies), name="其他", field=None, derived=True)
    return res


# ---------------------------------------------------------------- 单条定性
def seg_values(run):
    m = run.get("metrics") or {}
    seg = {k: (m.get(f) or 0.0) for k, _, f, _ in STAGE_METRICS}
    dur = m.get(DUR_KEY[2])
    uncovered = max(0.0, (dur - sum(seg.values()))) if dur is not None else 0.0
    return dur, seg, uncovered


def classify(run, bl, uncovered_share, dur_red=DUR_RED):
    # 注：不再用「执行时长 − 四段关键路径」的残差口径判「未覆盖耗时」——并行阶段的关键路径之和
    # 本就不等于墙钟执行时长（各阶段并行），该差值结构性非零，会把正常样本误判为「指标外型」，
    # 并把「测试阶段偏离」这类样本的瓶颈阶段错标成「其他」。改用：阶段偏离 / 排队超红线 / 总时长偏离。
    m = run.get("metrics") or {}
    dur, seg, _uncovered = seg_values(run)

    pend_bad = [{"key": k, "name": n, "value": seg.get(k) or 0.0}
                for k, n, _, is_pend in STAGE_METRICS
                if is_pend and (seg.get(k) or 0.0) > PEND_RED]
    stage_bad = []
    for k, n, _, is_pend in STAGE_METRICS:
        if is_pend:
            continue
        b = bl.get(k) or {}
        v = m.get(b.get("field"))
        if v is not None and b.get("soft") is not None and v > b["soft"]:
            stage_bad.append({"key": k, "name": n, "value": v,
                              "base": b["base"], "soft": b["soft"], "hard": b["hard"]})

    flags = []
    if pend_bad:
        flags.append("排队超红线")
    if stage_bad:
        flags.append("阶段偏离基线")
    b_dur = bl.get("duration") or {}
    dur_hard = (dur is not None and b_dur.get("hard") is not None and dur > b_dur["hard"])
    if dur_hard:
        flags.append("执行时长明显偏离")
    if dur is not None and dur > dur_red:
        flags.append("执行时长超阈值")
    # 无阶段偏离、无排队超红线，仅总时长偏离 → 交由任务级复核判断是否「其他任务主导」(⑤→⑦)
    dur_dev = bool(dur_hard or (dur is not None and dur > dur_red))

    if stage_bad and pend_bad:
        code = "②"
    elif stage_bad:
        code = "③"
    elif pend_bad:
        code = "①"
    elif dur_dev:
        code = "⑤"
    else:
        code = "④"

    ctx = {"dur": dur, "seg": seg,
           "pend_bad": pend_bad, "stage_bad": stage_bad}
    return {"code": code, "name": CODE_META[code][0], "short": CODE_META[code][1],
            "needAi": CODE_META[code][2], "flags": flags, "ctx": ctx,
            "bottleneck": bottleneck_of(code, ctx),
            "text": render_text(code, ctx), "points": points_of(code, ctx)}


def bottleneck_evidence(ctx, log_rca=None):
    """⑤ 无超标段时，按「该段自身耗时 + 该段被平台重试拉长的时长」打分，取最大者当瓶颈。

    只看一侧都会判错，实测反例：
      - 只看段值：MindSpeed #405/#406 的测试自身只有 0.2/0.3 min，却被平台重试拉长 60+ min，
        会被错标成「其他」；
      - 只看重试：AscendForPyTorch #1564 重试落在构建（+23.2 min），但测试自身 47.9 min 才是
        主体，会被错标成「构建」。
    把两笔时间加总，谁吃掉的分钟数最多，谁就是瓶颈；「其他」桶同样参与打分。
    """
    seg = ctx.get("seg") or {}
    delta = {}
    for a in (log_rca or {}).get("stageAlign") or []:
        k, d = a.get("key"), a.get("deltaMin") or 0
        if k and d > 0 and d > (delta.get(k) or 0):
            delta[k] = d          # 同一原生阶段可能多条对齐记录，取最大增量
    best = None
    for k, n, _f, is_pend in STAGE_METRICS:
        # 排队类指标不含重试增量（重试拉长的是阶段业务时长，已归到 build/dt 上）
        v = (seg.get(k) or 0.0) + (0.0 if is_pend else (delta.get(k) or 0.0))
        if v > 0 and (best is None or v > best[1]):
            best = (n, v, "排队" if is_pend else None)
    ov = ctx.get("otherVal")
    if ov is None:
        ov = seg.get("oth")
    if ov is not None:
        ov = (ov or 0.0) + (delta.get("oth") or 0.0)
        if ov > 0 and (best is None or ov > best[1]):
            best = ("其他", ov, None)
    if best is None:
        # 看板指标整段缺失（seg 全 0，如 SgLang #186769/#187042 的 jobs 为空）时，退回日志取证
        # 里的 GitCode 阶段显示时长判定主导阶段——总比拿「其他」占位可信。
        disp = (log_rca or {}).get("stageDisp") or {}
        for k, n, _f, _p in STAGE_METRICS:
            v = disp.get(k) or 0.0
            if v > 0 and (best is None or v > best[1]):
                best = (n, v, None)
        if (disp.get("oth") or 0.0) > 0 and (best is None or disp["oth"] > best[1]):
            best = ("其他", disp["oth"], None)
    return [(best[0], best[2])] if best else None


def bottleneck_of(code, ctx, log_rca=None):
    """瓶颈阶段标签（用于明细表「瓶颈阶段」列）。"""
    if code == "①":
        return [(p["name"], "排队") for p in ctx["pend_bad"]]
    if code == "③":
        s = max(ctx["stage_bad"], key=lambda x: x["value"] / (x["base"] or 1))
        return [(s["name"], None)]
    if code == "②":
        out = [(p["name"], "排队") for p in ctx["pend_bad"]]
        s = max(ctx["stage_bad"], key=lambda x: x["value"] / (x["base"] or 1))
        out.append((s["name"], None))
        return out
    if code == "⑤":
        return bottleneck_evidence(ctx, log_rca) or [("—", None)]
    return [("—", None)]


def pend_text(pend_bad):
    return "、".join("%s %.1f min（超 5 min 红线 %.1f min）"
                     % (p["name"], p["value"], p["value"] - PEND_RED) for p in pend_bad)


def stage_text(stage_bad):
    return "、".join("%s %.1f min（基线 %.1f min，超出 %+.0f%%）"
                     % (s["name"], s["value"], s["base"],
                        (s["value"] - s["base"]) / (s["base"] or 1) * 100)
                     for s in stage_bad)


def points_of(code, ctx):
    """结论拆点：排队超时（资源侧）与任务执行超时（阶段自身，需 AI）分开成两条独立问题。"""
    pend_bad, stage_bad = ctx.get("pend_bad") or [], ctx.get("stage_bad") or []
    if code == "①":
        return ["排队超时：" + pend_text(pend_bad)]
    if code in ("②", "③"):
        pts = []
        if pend_bad:
            pts.append("排队超时：" + pend_text(pend_bad))
        if stage_bad:
            pts.append("任务执行超时：" + stage_text(stage_bad)
                       + "，与资源排队无关，需结合日志分析该阶段内部原因（AI）")
        return pts or None
    return None


def render_text(code, ctx):
    if code == "①":
        return "；".join(points_of("①", ctx)) + "。属资源排队导致的执行变慢（排队主导），无需 AI 下钻。"
    if code == "④":
        return "各阶段耗时与资源排队均在自身基线范围内，属正常波动，不构成异常，不产出原因。"
    if code == "②":
        return "；".join(points_of("②", ctx)) + "。"
    if code == "③":
        return "；".join(points_of("③", ctx)) + "。"
    if code == "⑤":
        hit = "、".join(s["name"] for s in ctx["stage_bad"])
        lead = ("各阶段中 %s 的耗时已偏离自身基线，" % hit) if hit \
            else "各阶段耗时与资源排队均已落在自身基线内，"
        return (lead + "但执行时长的超出部分由未纳入指标的其他任务造成；"
                "需结合子任务时间轴定位归属（平台重试 / 其他桶任务），"
                "未挂任务明细的样本无法进一步拆分归属。")
    return ""


# ---------------------------------------------------------------- 任务级复核：⑦ 其他任务型改判
def _ts_parse(v):
    try:
        return datetime.strptime(str(v)[:19], "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None


def _hm(dt):
    return dt.strftime("%m/%d %H:%M")


def _iso(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _gap_json(g):
    """空档转成可落盘的 JSON（时刻转字符串）。"""
    return {"start": _iso(g["start"]), "end": _iso(g["end"]), "dur": g["dur"]}


def _stage_tasks(jobs, jt):
    """该 jobType 下所有任务的时间区间（startTime/endTime 缺失的丢弃）。"""
    out = []
    for j in jobs or []:
        if (j.get("jobType") or "").upper() != jt:
            continue
        st, en = _ts_parse(j.get("startTime")), _ts_parse(j.get("endTime"))
        if st is None or en is None:
            continue
        out.append({"name": j.get("jobName") or "—", "start": st, "end": en,
                    "dur": float(j.get("durationMinutes") or 0.0)})
    return out


def _busy_intervals(jobs, window=None):
    """所有任务 [startTime, endTime] 区间的并集（合并重叠 / 首尾相接），用于找流水线中段间隔。

    window=(start, end) 时，先裁剪到该窗口：样本挂的 jobs 可能混入同一条流水线**其它次运行**
    （重试/重跑）的任务，跨次比对会算出「隔夜」间隔，不是本次执行内的等待。
    """
    w0, w1 = (window or (None, None))
    iv = []
    for j in jobs or []:
        st, en = _ts_parse(j.get("startTime")), _ts_parse(j.get("endTime"))
        if st is None or en is None or en <= st:
            continue
        if w0 and st < w0:
            st = w0
        if w1 and en > w1:
            en = w1
        if en <= st:
            continue
        iv.append((st, en))
    iv.sort()
    merged = []
    for a, b in iv:
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged


def idle_gaps(jobs, floor=IDLE_GAP_MIN, window=None, cap=None):
    """流水线中段间隔：合并后的忙碌区间之间 >= floor(min) 的间隔。

    window=(start, end)：只在该样本自身的执行窗口内找间隔（见 _busy_intervals）。
    cap：间隔上限，超过样本自身执行时长（duration）的间隔不是本次执行内的等待
    （重跑把任务推到次日，墙钟上隔了一夜），直接丢弃——否则会出现「等待 626.4 min，
    而本 PR 总共只执行 78.2 min」这种自相矛盾的证据。

    返回 [{start, end, dur}]（start/end 为 datetime，dur 为 min，按时间升序）；无间隔返回 []。
    """
    merged = _busy_intervals(jobs, window)
    out = []
    for i in range(1, len(merged)):
        g = (merged[i][0] - merged[i - 1][1]).total_seconds() / 60.0
        if g < floor:
            continue
        if cap is not None and g > float(cap):
            continue
        out.append({"start": merged[i - 1][1], "end": merged[i][0], "dur": round(g, 1)})
    return out


def sample_gaps(s, jobs=None):
    """样本的「任务未运行区间」：只取本样本执行窗口内、且不超过其自身执行时长的间隔。

    样本挂的 jobs 会混入同一条流水线其它次运行的任务（重试/重跑），跨次比对算出的隔夜间隔
    既不在本次执行窗口内、也大于本 PR 的执行时长，作为证据自相矛盾，一律丢弃。
    """
    jb = s.get("jobs") if jobs is None else jobs
    w0, w1 = _ts_parse(s.get("startTime")), _ts_parse(s.get("endTime"))
    w = (w0, w1) if (w0 and w1) else None
    return idle_gaps(jb, window=w, cap=s.get("duration"))


def _gap_phrase(gaps, dur=None):
    """无任务运行区间：指出最长的「任务未运行」区间，按平台重试叙说。

    这段耗时既不是任务执行、也不是资源排队，不能再叫「空档」（会被读成流水线空闲），
    也不再用「把执行时长从 X 拉长到 Y」：时段合计可能大于超出量，会算出负数。
    """
    gs = [g for g in (gaps or []) if g.get("dur")]
    if not gs:
        return ""
    g0 = max(gs, key=lambda g: g["dur"])
    total = sum(g["dur"] for g in gs)
    more = "（共 %d 段，合计 %s min）" % (len(gs), r1(total)) if len(gs) > 1 else ""
    return ("%s → %s 之间任务未运行，%s min%s，这段不属于任务执行或资源排队"
            % (_hm(g0["start"]), _hm(g0["end"]), r1(g0["dur"]), more))


def retry_sents(cls):
    """该样本日志取证得到的原生阶段重试句子（logRca.stageAlign）；未取证返回 []。

    规则层（本脚本）跑在日志取证之前，故新样本这里通常为空；重跑分析或回填归档时
    （build_analysis_detail 保留 logRca）即可拿到，文案随之改成重试叙说。
    """
    aligns = ((cls or {}).get("logRca") or {}).get("stageAlign") or []
    if not aligns:
        return []
    try:
        from log_rca import retry_texts
    except ImportError:
        return []
    return retry_texts(aligns)


def uncovered_text(ctx, gaps=(), dur=None, retries=()):
    """⑤ 样本：有日志取证时按重试叙说耗时归属，无取证时直说「这段没有任务在跑」。"""
    hit = "、".join(s["name"] for s in (ctx.get("stage_bad") or []))
    lead = ("各阶段中 %s 的耗时已偏离自身基线，" % hit) if hit \
        else "各阶段耗时与资源排队均在自身基线内，"
    if retries:
        tail = "日志取证显示，%s；其余耗时由阶段内并行任务及未纳入指标的其他任务叠加造成。" \
            % "；".join(retries)
    else:
        gap = _gap_phrase(gaps, dur)
        tail = ("任务时间轴显示，%s，属平台重试或调度等待造成的非执行耗时。" % gap) if gap \
            else "任务时间轴显示各时段均有任务在跑，"
        tail += "耗时由阶段内并行任务及未纳入指标的其他任务叠加造成。"
    # 已从日志定位到重试时不再劝「继续查日志」——结论到此收束。
    advice = "结论：属「指标外型」。" if retries \
        else "结论：属「指标外型」，建议结合日志进一步拆解。"
    return (lead + "但三个阶段的关键路径未能覆盖全部执行时长。" + tail + advice)



def _task_time(j):
    """任务执行窗口：起跑取 scheduleTime（缺失回落 startTime），结束取 endTime。"""
    st = _ts_parse(j.get("scheduleTime")) or _ts_parse(j.get("startTime"))
    return st, _ts_parse(j.get("endTime"))


def other_stage_value(jobs):
    """「其他」阶段值：jobType=OTHER 的任务里 Max(执行时长 + 排队时长)（该阶段的关键路径任务）。

    这是真实存在于 OTHER 类型任务中的关键路径值；无 OTHER 任务时返回 None（调用方留空）。
    """
    best = None
    for j in jobs or []:
        if (j.get("jobType") or "").upper() != "OTHER":
            continue
        v = float(j.get("durationMinutes") or 0.0) + float(j.get("pendingMinutes") or 0.0)
        if best is None or v > best:
            best = v
    return round(best, 1) if best is not None else None


def detect_other_cause(sample, bl):
    """复核单条样本：构建/测试/检查最长任务均达标时，未覆盖耗时是否由「其他」桶任务主导。

    判据（全部满足才算命中）
      1) 构建 / 测试 / 检查 三个阶段（有任务的）「最长任务」均 <= 各自 soft 基线（阶段全达标）；
      2) 「其他」桶剔除包装任务（Detect_file_changes / query_pipeline / associate_pr_comment）后仍有任务；
      3) 这些其他任务的任务窗净跨度 >= max(2 min, 执行时长 × 30%)，能覆盖未覆盖耗时的显著部分。

    单条任务占净跨度 60% 以上记为「单任务主导」，否则记为「多任务散落/串行」。
    """
    if not (sample.get("jobs") or []):
        return None
    dur = float(sample.get("duration") or 0.0)
    for jt, key, name in RETRY_STAGES:
        ts = _stage_tasks(sample.get("jobs"), jt)
        if not ts:
            continue
        soft = (bl.get(key) or {}).get("soft")
        if soft is not None and max(t["dur"] for t in ts) > soft:
            return None                      # 该阶段最长任务已超基线 → 不是「其他任务」这条因
    oth = []
    for j in sample.get("jobs") or []:
        if (j.get("jobType") or "").upper() in ("BUILD", "DT", "CHECK"):
            continue
        if str(j.get("jobName") or "") in WRAPPER_TASKS:
            continue
        st, en = _task_time(j)
        if st is None or en is None:
            continue
        oth.append({"name": j.get("jobName"), "start": st, "end": en,
                    "dur": float(j.get("durationMinutes") or 0.0),
                    "pend": float(j.get("pendingMinutes") or 0.0)})
    if not oth:
        return None
    span = (max(t["end"] for t in oth) - min(t["start"] for t in oth)).total_seconds() / 60.0
    if span < max(2.0, 0.30 * dur):
        return None
    top = max(oth, key=lambda t: t["dur"])
    return {"n": len(oth), "span": span, "single": top["dur"] >= 0.6 * span,
            "top": {"name": top["name"], "dur": top["dur"], "pend": top["pend"]}}


def other_text(o, pend_bad=()):
    t = o.get("top") or {}
    pend = "，排队 %.1f min" % t["pend"] if t.get("pend") else ""
    if o.get("single"):
        cause = "以「%s」一条 %.1f min 的任务为主%s，该任务超长是本次变慢的直接原因" % (
            t.get("name"), t.get("dur") or 0, pend)
    else:
        cause = ("%d 条其他任务在 %.1f min 内散落执行，最长「%s」%.1f min%s"
                 % (o.get("n") or 0, o.get("span") or 0, t.get("name"), t.get("dur") or 0, pend))
    extra = ("；另有 %s" % pend_text(pend_bad)) if pend_bad else ""
    return ("构建、测试、检查各阶段最长任务均在自身基线内，执行时长的超出部分由未纳入指标的其他任务造成"
            "——%s%s。结论：属「其他任务主导」，无需 AI 进一步下钻。" % (cause, extra))


def _keep_secondary(old_cls, new_cls, keys=("logRca", "ai")):
    """任务级复核重建 cls 时，把二次写回的字段（日志证据 / AI 结论）原样带回，避免改判丢证据。"""
    for k in keys:
        if old_cls.get(k) is not None:
            new_cls[k] = old_cls[k]
    return new_cls


def apply_task_review(res):
    """对已挂上任务明细的仓库结果做任务级复核（只作用于 ⑤）：

      - 「其他」阶段自身超出其基线（派生序列已有独立基线）-> 执行型（③/②），送 AI 下钻；
      - 各阶段最长任务均达标、耗时落在未纳入指标的其他任务上，且「其他」阶段本身也达标
        -> ⑦ 其他任务型（规则结案，不送 AI）；
      - 其余 ⑤ 维持「指标外型」：已做日志取证的按原生阶段重试叙说耗时归属，
        未取证的直说「该时段任务未运行，属平台重试或调度等待」，不再叫「空档」。

    注：重试不再在此判定（接口返回的构建/测试/检查并非流水线真实阶段，按调度时间极差判重试
        会被关键子任务分组误导），改由 GitCode 真阶段对齐 + 日志取证判定（见 tools/log_rca.py）。
    改判后 code 变 ③/②/⑦，幂等（重复调用不再命中）。
    """
    bl = res.get("baseline") or {}
    n = 0
    for s in res.get("samples") or []:
        c = s.get("cls") or {}
        ctx0 = c.get("ctx")
        jobs = s.get("jobs") or []
        if isinstance(ctx0, dict) and jobs:
            ctx0["gaps"] = [_gap_json(g) for g in sample_gaps(s, jobs)]
            ov = other_stage_value(jobs)                    # 「其他」= OTHER 类型任务的关键路径值
            if ov is not None:
                if isinstance(s.get("seg"), dict):
                    s["seg"]["oth"] = ov
                ctx0["otherVal"] = ov
                ctx0["otherN"] = sum(1 for j in jobs
                                     if (j.get("jobType") or "").upper() == "OTHER")
        if c.get("code") != "⑤":
            continue
        ctx = dict(c.get("ctx") or {})          # 保留各阶段值，供证据弹窗展示
        for k in ("pend_bad", "stage_bad"):
            ctx.setdefault(k, [])
        flags = list(c.get("flags") or [])
        gaps = sample_gaps(s, jobs)
        dur = s.get("duration")
        ctx["gaps"] = [_gap_json(g) for g in gaps]

        o = detect_other_cause(s, bl)            # ⑦ 其他任务主导
        # 「其他」阶段自身基线偏离：其他 = 执行时长 − max(构建+排队) − max(测试+排队) − max(检查) 的
        # 派生序列，已随各阶段一并算出基线，故与其他阶段同等参与偏离判定——一旦「其他」阶段自身超过
        # soft 线，就不能再按「规则结案」的 ⑦ 处理，应按执行型（③/②）定性并送 AI 下钻该阶段内部原因，
        # 否则页面会出现「其他」已标明显偏离、结论却称「各阶段均在自身基线内」的自相矛盾。
        ob = bl.get("oth") or {}
        ov = ctx.get("otherVal")
        if ov is not None and ob.get("soft") is not None and ov > ob["soft"]:
            ctx["stage_bad"] = [{"key": "oth", "name": ob.get("name") or "其他", "value": ov,
                                 "base": ob.get("base"), "soft": ob.get("soft"),
                                 "hard": ob.get("hard"),
                                 "level": "明显偏离" if (ob.get("hard") is not None and ov > ob["hard"])
                                          else "轻度偏离"}]
            if o:
                ctx["other"] = o
            if "其他阶段偏离基线" not in flags:
                flags.append("其他阶段偏离基线")
            code = "②" if ctx.get("pend_bad") else "③"
            s["cls"] = {"code": code, "name": CODE_META[code][0], "short": CODE_META[code][1],
                        "needAi": True, "flags": flags,
                        "bottleneck": bottleneck_of(code, ctx),
                        "text": render_text(code, ctx), "points": points_of(code, ctx), "ctx": ctx}
            _keep_secondary(c, s["cls"])       # 保留已写回的日志证据/AI 结论，改判不丢证据
            n += 1
            continue
        if o:
            if "其他任务主导" not in flags:
                flags.append("其他任务主导")
            ctx["other"] = o
            s["cls"] = {"code": "⑦", "name": CODE_META["⑦"][0], "short": CODE_META["⑦"][1],
                        "needAi": False, "flags": flags,
                        "bottleneck": [("其他", None)],
                        "text": other_text(o, ctx["pend_bad"]), "ctx": ctx}
            _keep_secondary(c, s["cls"])   # 保留已写回的日志证据/AI 结论，改判不丢证据
            n += 1
            continue

        s["cls"] = {"code": "⑤", "name": CODE_META["⑤"][0], "short": CODE_META["⑤"][1],
                    "needAi": True, "flags": flags,
                    # 瓶颈按证据打分：该段自身耗时 + 该段被平台重试拉长的时长，取最大者。
                    # 不再无条件写「其他」（会出现「其他 0.6 min」占着瓶颈位、测试 12.7 min 反而不是）。
                    "bottleneck": (bottleneck_evidence(ctx, c.get("logRca"))
                                   or c.get("bottleneck") or [("其他", None)]),
                    "text": uncovered_text(ctx, gaps, dur, retry_sents(c)), "ctx": ctx}
        _keep_secondary(c, s["cls"])       # 同上：⑤ 复核重建 cls 时不冲掉 logRca/ai
    if n:
        res["summary"] = summarize(res.get("samples") or [])
    return n


# ---------------------------------------------------------------- 组级判定
def day_level(runs, bl, dur_red=DUR_RED):
    d = bl.get("duration") or {}
    dur_p90 = p90([(r.get("metrics") or {}).get(DUR_KEY[2]) for r in runs])
    hits, level = [], "正常"
    if dur_p90 is not None:
        if dur_p90 > dur_red:
            hits.append("执行时长 P90 %.1f min 超过 %d min 硬红线" % (dur_p90, int(dur_red)))
            level = "超阈值"
        elif d.get("hard") is not None and dur_p90 > d["hard"]:
            hits.append("执行时长 P90 %.1f min 明显偏离基线 %.1f min" % (dur_p90, d["base"]))
            level = "明显偏离"
        elif d.get("soft") is not None and dur_p90 > d["soft"]:
            hits.append("执行时长 P90 %.1f min 轻度偏离基线 %.1f min" % (dur_p90, d["base"]))
            level = "轻度偏离"
    pend_p90 = {}
    for k, name, field, is_pend in STAGE_METRICS:
        if not is_pend:
            continue
        v = p90([(r.get("metrics") or {}).get(field) for r in runs])
        pend_p90[k] = v
        if v is not None and v > PEND_RED:
            hits.append("%s P90 %.1f min 超过 5 min 红线" % (name, v))
            if level == "正常":
                level = "超阈值"
    return {"level": level, "hits": hits, "durationP90": dur_p90, "durationBase": d.get("base"),
            "durationSoft": d.get("soft"), "durationHard": d.get("hard"), "pendP90": pend_p90,
            "label": "、".join(hits) if hits else "各项指标均在基线/红线内，未命中异常"}


# ---------------------------------------------------------------- 采样
def id_of(r):
    return (r.get("identity") or {}).get("pipelineRunId") or str((r.get("identity") or {}).get("runNumber"))


def is_deviating(cls):
    """「向上偏离」样本：命中任一异常标记（排队超红线 / 阶段偏离基线 / 执行时长偏离）。

    口径单侧——只看变慢，不检测向下波动（比平时快属正常波动，永不算偏离）。
    与 classify 的 flags 一致：code ① ② ③ ⑤ ⑦ 必有 flags，code ④ 必为空。
    """
    return bool(cls.get("flags")) or cls.get("code") != "④"


def pick_samples(runs, cls_by_id, top_n, extra_n, max_samples, seed=None):
    ordered = sorted(runs, key=lambda r: (r.get("metrics") or {}).get(DUR_KEY[2]) or 0, reverse=True)
    # 头部 top-N 只在「未达标样本」里取（按执行时长降序）；其余未达标样本随机取，避免每次都捞同几条、
    # 导致其他问题长期暴露不出来。仅在「当日全部样本均达标」时才回退按执行时长取头部，避免样本区为空。
    dev = [r for r in ordered if is_deviating(cls_by_id[id_of(r)])]
    src = dev or ordered
    head = src[:top_n]
    head_ids = {id_of(r) for r in head}
    pool = [r for r in src if id_of(r) not in head_ids]
    rng = random.Random(seed)
    extra = rng.sample(pool, min(extra_n, len(pool))) if pool else []
    picked = (head + extra)[:max_samples]
    out = []
    for i, r in enumerate(picked, 1):
        m = r.get("metrics") or {}
        ident = r.get("identity") or {}
        dur, seg, _unc = seg_values(r)
        out.append({
            "seq": i, "runNumber": ident.get("runNumber"),
            "pipelineRunId": ident.get("pipelineRunId"),
            "pipelineName": ident.get("pipelineName"), "status": ident.get("status"),
            "repoUrl": ident.get("repoUrl"),
            "startTime": ident.get("startTime"), "endTime": ident.get("endTime"),
            "pickedBy": "未达标Top2" if id_of(r) in head_ids else "未达标随机",
            "duration": dur, "seg": seg,
            "cls": cls_by_id[id_of(r)],
        })
    return out


# ---------------------------------------------------------------- 归纳（共性 / 个别 / 建议）
def summarize(samples):
    """把样本定性上卷成「共性成因 + 个别问题 + 建议」。"""
    real = [s for s in samples if s["cls"]["code"] != "④"]
    groups = {}
    for s in real:
        groups.setdefault(s["cls"]["code"], []).append(s)
    if not groups:
        return {"common": None, "specials": [], "advice": ["各样本均在基线范围内，无需处置。"]}
    main_code = max(groups, key=lambda c: (len(groups[c]), -list(CODE_CLS).index(c)))
    main = groups[main_code]
    others = [s for s in real if s["cls"]["code"] != main_code]
    name = CODE_META[main_code][0]
    common = {"code": main_code, "name": name, "count": len(main), "total": len(samples),
              "text": common_text(main_code, main), "range": common_range(main_code, main)}
    specials = [{"code": s["cls"]["code"], "name": s["cls"]["name"], "runNumber": s["runNumber"],
                 "text": special_text(s)} for s in others]
    return {"common": common, "specials": specials, "advice": advice_text(main_code, main, others)}


def common_text(code, group):
    n, tot = len(group), len(group)
    if code == "①":
        return ("抽样调查后发现，%d 条样本全部因「资源排队超时」导致：%s，"
                "拉高当天执行时长 P90。" % (n, _pend_span(group)))
    if code == "③":
        return ("抽样调查后发现，%d 条样本因「%s」导致：%s，"
                "均偏离该阶段自身基线，拉高当天执行时长 P90。"
                % (n, _stage_names(group), _stage_span(group)))
    if code == "②":
        return ("抽样调查后发现，%d 条样本同时命中「资源排队超时」与「%s」：%s；%s。"
                % (n, _stage_names(group), _pend_span(group), _stage_span(group)))
    if code == "⑤":
        return ("抽样调查后发现，%d 条样本各阶段耗时与资源排队均在基线内，"
                "执行时长的超出部分无法归属到构建 / 测试 / 检查任一阶段，"
                "指向未纳入指标的其他任务或平台重试造成的非执行时段。" % n)
    if code == "⑦":
        return ("抽样调查后发现，%d 条样本构建、测试、检查各阶段最长任务均在自身基线内，"
                "执行时长的超出部分由未纳入指标的其他任务主导（其他任务净跨度 %s）。"
                "该类样本无需 AI 进一步下钻。" % (n, _other_span(group)))
    return ""


def _pend_span(group):
    names, vals = set(), []
    for s in group:
        for p in s["cls"]["ctx"]["pend_bad"]:
            names.add(p["name"])
            vals.append(p["value"])
    if not vals:
        return "排队超红线"
    return "%s %.1f ~ %.1f min，均超过 5 min 红线" % ("/".join(sorted(names)), min(vals), max(vals))


def _stage_names(group):
    order = []
    for s in group:
        for b in s["cls"]["ctx"]["stage_bad"]:
            if b["name"] not in order:
                order.append(b["name"])
    if not order:
        return "阶段耗时偏离基线"
    return "/".join(order) + "阶段耗时偏离基线"


def _stage_span(group):
    hits = [b for s in group for b in s["cls"]["ctx"]["stage_bad"]]
    if not hits:
        return ""
    return ("阶段耗时 %.1f ~ %.1f min，基线 %.1f min"
            % (min(b["value"] for b in hits), max(b["value"] for b in hits), max(b["base"] for b in hits)))


def _gap_span(group):
    """组内任务未运行区间（min）。"""
    vals = [x["dur"] for s in group for x in (s["cls"]["ctx"].get("gaps") or [])]
    return "%.1f ~ %.1f min" % (min(vals), max(vals)) if vals else ""


def _other_span(group):
    """⑦ 组内「其他」任务净跨度区间。"""
    vals = [(s["cls"]["ctx"].get("other") or {}).get("span") for s in group]
    vals = [v for v in vals if v is not None]
    return "%.1f ~ %.1f min" % (min(vals), max(vals)) if vals else "—"


def _other_top(group):
    """⑦ 组内其他任务耗时最高的任务名（去重）。"""
    names = []
    for s in group:
        nm = ((s["cls"]["ctx"].get("other") or {}).get("top") or {}).get("name")
        if nm and nm not in names:
            names.append(nm)
    return "/".join(names) if names else "其他任务"


def common_range(code, group):
    if code == "①":
        vals = [p["value"] for s in group for p in s["cls"]["ctx"]["pend_bad"]]
        return "%.1f ~ %.1f min" % (min(vals), max(vals)) if vals else "—"
    if code in ("②", "③"):
        vals = [b["value"] for s in group for b in s["cls"]["ctx"]["stage_bad"]]
        return "%.1f ~ %.1f min" % (min(vals), max(vals)) if vals else "—"
    if code == "⑤":
        g = _gap_span(group)
        return "任务未运行 %s" % g if g else "未覆盖耗时"
    if code == "⑦":
        sp = [(s["cls"]["ctx"].get("other") or {}).get("span") for s in group]
        sp = [x for x in sp if x is not None]
        return "其他任务净跨度 %.1f ~ %.1f min" % (min(sp), max(sp)) if sp else "其他任务主导"
    return "—"


def special_text(s):
    c = s["cls"]
    if c["code"] == "①":
        return "属资源排队型：%s" % pend_text(c["ctx"]["pend_bad"])
    if c["code"] == "③":
        return ("属执行型：%s" % "、".join("%s %.1f min（基线 %.1f min）"
                                          % (b["name"], b["value"], b["base"])
                                          for b in c["ctx"]["stage_bad"]))
    if c["code"] == "②":
        return "属混合型：排队超线且 %s 同时偏离基线" % "、".join(
            b["name"] for b in c["ctx"]["stage_bad"])
    if c["code"] == "⑤":
        rs = retry_sents(c)                      # 已做日志取证：直接按重试叙说，不提「空档」
        if rs:
            return "属指标外型（含平台重试）：" + "；".join(rs)
        g = c["ctx"].get("gaps") or []
        if g:
            g0 = max(g, key=lambda x: x["dur"])
            return ("属指标外型：任务时间轴 %s → %s 有 %.1f min 任务未运行，属平台重试或调度等待"
                    "造成的非执行耗时，各阶段关键路径覆盖不到全程"
                    % (fmt_ts(g0["start"])[5:], fmt_ts(g0["end"])[11:], g0["dur"]))
        return ("属指标外型：任务时间轴各时段均有任务在跑，"
                "耗时由阶段内并行任务及未纳入指标的其他任务叠加造成，需结合日志拆解")
    if c["code"] == "⑦":
        o = c["ctx"].get("other") or {}
        t = o.get("top") or {}
        return ("属其他任务型：%d 条未纳入指标的任务在 %.1f min 内执行，最长「%s」%.1f min，各阶段最长任务均达标"
                % (o.get("n") or 0, o.get("span") or 0, t.get("name"), t.get("dur") or 0))
    return "各阶段与排队均正常"


def advice_text(code, main, others):
    out = []
    if code == "①":
        out.append("① 按共性优先处理资源排队（提额度 / 拆并发），针对 %s；" % _pend_names(main))
        out.append("② 再复核排队是否长期存在，避免演变为常态瓶颈。")
    elif code == "③":
        out.append("① 优先核查 %s 阶段耗时（%s）；" % (_stage_names(main).replace("阶段耗时偏离基线", ""),
                                                 common_range(code, main)))
        out.append("② 阶段内部的真实原因（网络 / 镜像 / 缓存 / 依赖）待 AI 阶段接入后定位。")
    elif code == "②":
        out.append("① 先按共性处理资源排队；")
        out.append("② 再单独排查 %s 阶段自身的耗时偏离。" % _stage_names(main).replace("阶段耗时偏离基线", ""))
    elif code == "⑤":
        out.append("① 抓取对应单次执行的子任务明细，确认是否为未纳入指标的任务类型所致；")
        out.append("② 建议把该类任务纳入指标体系后再评估。")
    elif code == "⑦":
        out.append("① 定位「其他」桶中耗时最长的任务类型（如 %s），确认其是否必要、能否并行或裁剪；"
                   % _other_top(main))
        out.append("② 建议把该类任务纳入指标体系后再评估。")
    if others:
        out.append("③ 另有 %d 条属其他类型，见「个别问题」。" % len(others))
    return out


def _pend_names(group):
    names = []
    for s in group:
        for p in s["cls"]["ctx"]["pend_bad"]:
            if p["name"] not in names:
                names.append(p["name"])
    return "/".join(names) if names else "资源排队"


# ---------------------------------------------------------------- 单仓分析
def analyze_with(community, repo, repo_id, day, days_all, by_day, args):
    """by_day：{day: [run, ...]} 单仓逐日明细（调用方预加载，避免逐仓重复读盘）。"""
    d0 = (date.fromisoformat(day) - timedelta(days=args.window_days - 1)).isoformat()
    window = [d for d in days_all if d0 <= d <= day]
    runs = by_day.get(day) or []
    if not runs:
        return None
    bl = build_baseline(by_day, window)
    dur_red = community_thresholds().get(community) or DUR_RED
    cls_by_id = {id_of(r): classify(r, bl, args.uncovered_share, dur_red) for r in runs}
    samples = pick_samples(runs, cls_by_id, args.top_n, args.extra_n, args.max_samples,
                           seed="%s|%s|%s" % (community, repo, day))
    verdict = day_level(runs, bl, dur_red)
    longest = max(runs, key=lambda r: (r.get("metrics") or {}).get(DUR_KEY[2]) or 0)
    return {
        "community": community, "repo": repo, "repoId": repo_id, "date": day,
        "window": {"start": window[0], "end": day, "days": len(window)},
        "counts": {"runs": len(runs), "samples": len(samples)},
        "baseline": {k: {kk: v[kk] for kk in ("name", "base", "mad", "soft", "hard", "activeDays")}
                     for k, v in bl.items()},
        "dayVerdict": verdict,
        "longest": {"runNumber": (longest.get("identity") or {}).get("runNumber"),
                    "startTime": (longest.get("identity") or {}).get("startTime"),
                    "duration": (longest.get("metrics") or {}).get(DUR_KEY[2])},
        "sampling": {"topN": args.top_n, "extraN": args.extra_n,
                     "maxSamples": args.max_samples, "uncoveredShare": args.uncovered_share},
        "samples": samples,
        "summary": summarize(samples),
    }


def analyze_repo(community, repo, repo_id, day, days_all, args):
    d0 = (date.fromisoformat(day) - timedelta(days=args.window_days - 1)).isoformat()
    return analyze_with(community, repo, repo_id, day, days_all,
                        collect(community, repo_id, d0, day), args)


def is_candidate(res):
    return res["dayVerdict"]["level"] != "正常" or any(s["cls"]["flags"] for s in res["samples"])


# ---------------------------------------------------------------- 页面
PALETTE = {
    "build": "#4a72c8", "build_pend": "#9db9e5", "dt": "#2a8f72",
    "dt_pend": "#82c8ac", "check": "#c67f2e", "oth": "#8e99a8",
}
BAR_ORDER = [("build", "构建"), ("build_pend", "构建排队"), ("dt", "测试"),
             ("dt_pend", "测试排队"), ("check", "检查"), ("oth", "其他")]


def bar_html(seg, scale, mini=False):
    out, total = [], max(scale or 0.0, 0.001)
    vals = dict(seg)
    # 「其他」段取 jobType=OTHER 任务的关键路径值（seg.oth，由任务明细算出）；无明细则不画该段
    vals["oth"] = seg.get("oth")
    for k, name in BAR_ORDER:
        v = vals.get(k) or 0.0
        if v <= 0:
            continue
        pct = v / total * 100
        cls = "seg wait" if k.endswith("_pend") else "seg"
        lbl = ""
        if pct >= 10:
            lbl = r1(v)
        out.append('<span class="%s" style="width:%.2f%%;background:%s" title="%s %s min">%s</span>'
                   % (cls, pct, PALETTE[k], name, r1(v), lbl))
    return "".join(out)


def ev_stage_rows(s, bl):
    """证据表行：项目 / 时长 / 基线 / 轻度偏离 / 明显偏离 / 状态。

    状态为「标签列表」：排队行同时看「5 min 绝对红线」与「经验值（滚动基线）」，
    两者都超则并列标出（即可区分「平时资源就短缺」与「仅这一次短缺」）。
    """
    seg = s.get("seg") or {}
    rows = []
    for k, name, _f, is_pend in STAGE_METRICS:
        v = seg.get(k)
        if v is None:
            continue
        b = (bl or {}).get(k) or {}
        base, soft, hard = b.get("base"), b.get("soft"), b.get("hard")
        th = [r1(base) if base is not None else "—",
              ("≥ " + r1(soft)) if soft is not None else "—",
              ("≥ " + r1(hard)) if hard is not None else "—"]
        if is_pend:                                  # 排队：5 min 红线 + 与自身基线的偏离分档
            pills = []
            if v > PEND_RED:
                pills.append(("超 5 min 红线", "hot"))
            if hard is not None and v > hard:
                pills.append(("明显偏离", "hot"))
            elif soft is not None and v > soft:
                pills.append(("轻度偏离", "warn"))
            if not pills:
                pills.append(("正常", "ok"))
            rows.append([name, v] + th + [pills])
        else:                                        # 耗时：比自身滚动基线
            if hard is not None and v > hard:
                pill = ("明显偏离", "hot")
            elif soft is not None and v > soft:
                pill = ("轻度偏离", "warn")
            else:
                pill = ("达标", "ok")
            rows.append([name, v] + th + [[pill]])
    # 「其他」：当前值取 jobType=OTHER 任务关键路径值，无任务明细时回退派生值；
    # 经验值因取不到阶段独立时长，由「执行时长 − 三段关键路径」逐日派生后同法算基线。
    ob = (bl or {}).get("oth") or {}
    ov = seg.get("oth")
    if ov is None:
        ov = oth_derived({"durationMinutes": s.get("duration"),
                          "buildMaxDurationMinutes": seg.get("build"),
                          "buildMaxPendingMinutes": seg.get("build_pend"),
                          "dtMaxDurationMinutes": seg.get("dt"),
                          "dtMaxPendingMinutes": seg.get("dt_pend"),
                          "checkMaxDurationMinutes": seg.get("check")})
    base, soft, hard = ob.get("base"), ob.get("soft"), ob.get("hard")
    if ov is None:
        pill = ("—", "mut")
    elif hard is not None and ov > hard:
        pill = ("明显偏离", "hot")
    elif soft is not None and ov > soft:
        pill = ("轻度偏离", "warn")
    else:
        pill = ("达标", "ok")
    pills = [pill]
    rows.append(["其他", ov, r1(base) if base is not None else "—",
                 ("≥ " + r1(soft)) if soft is not None else "—",
                 ("≥ " + r1(hard)) if hard is not None else "—", pills])
    return rows


def page_html(res):
    dv, sm, samp = res["dayVerdict"], res["summary"], res["sampling"]
    total = res["counts"]["runs"]
    over = ("%+.1f%%" % ((dv["durationP90"] - dv["durationBase"]) / dv["durationBase"] * 100)
            if dv["durationP90"] and dv["durationBase"] else "—")
    main = sm["common"]

    # 三张卡
    card_bottleneck = "—"
    if res["samples"]:
        cnt = {}
        for s in res["samples"]:
            for nm, tag in s["cls"]["bottleneck"]:
                if nm != "—":
                    cnt[nm] = cnt.get(nm, 0) + 1
        if cnt:
            top = max(cnt, key=lambda k: cnt[k])
            vals = [s["seg"].get(_key_of(top)) for s in res["samples"] if s["seg"].get(_key_of(top))]
            card_bottleneck = ("<b>%s阶段</b><div class=\"mut\">样本均值 %s min</div>"
                               % (top, r1(sum(vals) / len(vals)) if vals else "—"))
    card_common = "<span class=\"mut\">本次样本无共性成因</span>"
    if main:
        card_common = ("<b class=\"warn\">%s</b><div class=\"mut\">%d/%d 条样本命中：%s</div>"
                       % (main["name"] + common_tail(main["code"]), main["count"], len(res["samples"]),
                          main["range"]))
    lg = res["longest"]

    # 共性 / 个别 / 建议
    cons = []
    if main:
        cons.append("<div class=\"pane pane-common\"><span class=\"ptag\">共性成因</span> %s</div>"
                    % main["text"])
    else:
        cons.append("<div class=\"pane pane-common\"><span class=\"ptag\">共性成因</span> "
                    "本次样本均在基线范围内，无共性成因。</div>")
    if sm["specials"]:
        items = "".join("<li><b>#%s</b> — %s</li>"
                        % (t["runNumber"], t["text"]) for t in sm["specials"])
        cons.append("<div class=\"pane pane-special\"><span class=\"ptag\">个别问题</span>"
                    "<ol class=\"tight\">%s</ol></div>" % items)
    else:
        cons.append("<div class=\"pane pane-special\"><span class=\"ptag\">个别问题</span>"
                    "样本定性一致，无个别问题。</div>")
    cons.append("<div class=\"pane pane-advice\"><span class=\"ptag\">建议</span>"
                "<ol class=\"tight\">%s</ol></div>"
                % "".join("<li>%s</li>" % a for a in sm["advice"]))

    # 样本对比条
    mean_seg = {k: (sum((s["seg"].get(k) or 0.0) for s in res["samples"]) / len(res["samples"]))
                for k, _ in BAR_ORDER if k != "oth"} if res["samples"] else {}
    mean_oth = (sum((s["seg"].get("oth") or 0.0) for s in res["samples"]) / len(res["samples"])) \
        if res["samples"] else 0.0
    bars = []
    for s in res["samples"]:
        bars.append('<div class="brow"><div class="bl mono">#%s</div><div class="btrack">%s</div>'
                    '<div class="bv mono">%s</div></div>'
                    % (s["runNumber"], bar_html(s["seg"], s["duration"]), r1(s["duration"])))
    if res["samples"]:
        mean_all = dict(mean_seg, oth=mean_oth)
        bars.append('<div class="brow mean"><div class="bl">样本均值</div><div class="btrack">%s</div>'
                    '<div class="bv mono">%s</div></div>'
                    % (bar_html(mean_all, sum(mean_all.values())), r1(sum(mean_all.values()))))

    # 明细表
    rows = []
    for s in res["samples"]:
        c = s["cls"]
        stages = {k: s["seg"].get(k) for k, _, _, _ in STAGE_METRICS}
        bt = " ".join('<span class="pill p-%s">%s%s</span>'
                      % ("red" if tag == "排队" else "amber", nm, "+排队" if tag == "排队" else "")
                      for nm, tag in c["bottleneck"])
        rows.append(
            '<tr><td class="ctr">%d</td><td class="mono">#%s</td><td class="mono mut">%s</td>'
            '<td class="mono">%s ~ %s</td><td class="num">%s</td><td class="num">%s</td>'
            '<td class="num">%s</td><td class="num">%s</td><td class="num">%s</td>'
            '<td>%s</td><td class="ctr"><button class="ev" data-ev="%d">证据</button></td></tr>'
            % (s["seq"], s["runNumber"], (s["pipelineName"] or "—").replace("PR-pipeline_", "PR:"),
               fmt_ts(s["startTime"])[5:], fmt_ts(s["endTime"])[11:],
               r1(stages["build"]), r1(stages["build_pend"]), r1(stages["dt"]),
               r1(stages["dt_pend"]), r1(stages["check"]), bt, s["seq"]))

    # 证据弹窗内容
    modals = []
    for s in res["samples"]:
        c = s["cls"]
        ev = []
        trs = "".join(
            '<tr><td>%s</td><td class="num">%s</td><td class="num">%s</td><td class="num">%s</td>'
            '<td class="num">%s</td><td>%s</td></tr>'
            % (nm, r1(v), base, soft, hard,
               "".join('<span class="%s">%s</span>' % (cl, st) for st, cl in pills))
            for nm, v, base, soft, hard, pills in ev_stage_rows(s, res["baseline"]))
        ev.append('<table class="evtbl"><thead><tr><th>项目</th><th class="num">时长</th>'
                  '<th class="num">基线</th><th class="num">轻度偏离</th><th class="num">明显偏离</th>'
                  '<th>状态</th></tr></thead><tbody>%s</tbody></table>' % trs)
        if c["code"] == "⑦":                       # ⑦ 已定性为其他任务主导，补充其他任务证据
            o = c["ctx"].get("other") or {}
            t = o.get("top") or {}
            ev.append('<div class="evl"><b>其他任务</b> %d 条，净跨度 %.1f min，最长「%s」%.1f min'
                      '<span class="hot">各阶段最长任务均达标</span></div>'
                      % (o.get("n") or 0, o.get("span") or 0, t.get("name"), t.get("dur") or 0))
        rts = retry_sents(c)                        # 日志取证到的原生阶段重试
        gaps = c["ctx"].get("gaps") or []
        if gaps and not rts:                       # 已定位到重试就不再并列「未运行区间」，避免两个耗时口径打架
            g0 = max(gaps, key=lambda x: x["dur"])
            ev.append('<div class="evl"><b>任务未运行区间</b> %d 段，最长 %s → %s 共 %.1f min，属平台重试或调度等待'
                      '<span class="hot">该区间不含任务执行与排队</span></div>'
                      % (len(gaps), fmt_ts(g0["start"])[5:], fmt_ts(g0["end"])[11:], g0["dur"]))
        if rts:
            ev.append('<div class="evl"><b>平台重试</b> %s</div>'
                      % "；".join('<span class="hot">%s</span>' % t for t in rts))
        shown = [f for f in (c.get("flags") or []) if f not in HIDDEN_FLAGS]
        ev.append('<div class="evl mut">命中标记：%s</div>' % (" · ".join(shown) or "无"))
        pts = c.get("points") or ([c["text"]] if c.get("text") else [])
        if pts:                                     # 结论：带边框盒子，按点写（保留序号）
            inner = ('<ol class="evconcl">%s</ol>' % "".join("<li>%s</li>" % p for p in pts)
                     if len(pts) > 1 else '<div class="evconcl1">%s</div>' % pts[0])
            ev.append('<div class="evconclbox"><div class="ct">结论</div>%s</div>' % inner)
        if c.get("needAi"):                     # 无需 AI 下钻的样本不展示日志原文占位
            ev.append('<div class="evnote">日志原文证据（正则命中片段）待 AI 阶段接入后填充。</div>')
        title = "#%s · %s %s" % (s["runNumber"], c["code"], c["name"])
        modals.append('<div class="modal" id="ev%d"><div class="mbox"><div class="mhd">'
                      '<span>%s</span><button class="mclose">关闭(Esc)</button></div>'
                      '<div class="mbd">%s</div></div></div>' % (s["seq"], title, "".join(ev)))

    body = PAGE % {
        "repo": res["repo"], "date": res["date"], "level": dv["level"],
        "levelcls": LEVEL_CLS.get(dv["level"], "4"), "p90": r1(dv["durationP90"]),
        "base": r1(dv["durationBase"]), "over": over, "runs": total,
        "topn": samp["topN"], "extra": samp["extraN"], "maxs": samp["maxSamples"],
        "community": res["community"], "window": "%s ~ %s（%d 天）" % (
            res["window"]["start"], res["window"]["end"], res["window"]["days"]),
        "cons": "".join(cons), "c0": card_bottleneck, "c1": card_common,
        "c2": "<b>%s min</b><div class=\"mut\">#%s · %s</div>" % (r1(lg["duration"]), lg["runNumber"],
                                                                 fmt_ts(lg["startTime"])),
        "bars": "".join(bars), "rows": "".join(rows), "modals": "".join(modals),
        "rule": "未达标 Top%d + 其余未达标随机 %d 条" % (samp["topN"], samp["extraN"]),
        "legend": legend_html(),
    }
    return body


def common_tail(code):
    return {"①": "（资源排队超时）", "②": "（排队 + 阶段偏离）", "③": "（阶段耗时偏离基线）",
            "⑤": "（未纳入指标的其他任务）",
            "⑦": "（未纳入指标的其他任务主导）"}.get(code, "")


def _key_of(name):
    for k, n, _, _ in STAGE_METRICS:
        if n == name:
            return k
    return "oth"


def legend_html():
    items = []
    for k, name in BAR_ORDER:
        cls = "lg wait" if k.endswith("_pend") else "lg"
        items.append('<span class="%s" style="background:%s"></span>%s' % (cls, PALETTE[k], name))
    return "".join(items)


PAGE = """<div class="hd"><div class="hdt">
<span class="crumb">代码仓分析</span><b>%(repo)s</b>
<span class="tag c%(levelcls)s">%(level)s</span>
<span class="mut">执行时长 P90 <b>%(p90)s</b> min，基线 <b>%(base)s</b> min，超出 <b>%(over)s</b>
· 样本 当日 %(runs)s 次执行中取未达标 Top%(topn)s + 其余未达标随机 %(extra)s 条</span></div>
<button class="close">关闭(Esc)</button></div>
<div class="wrap">
%(cons)s
<div class="cards">
  <div class="card"><div class="ct">主瓶颈阶段</div>%(c0)s</div>
  <div class="card"><div class="ct">共性成因</div>%(c1)s</div>
  <div class="card"><div class="ct">最长单次</div>%(c2)s</div>
</div>
<div class="sec"><div class="sect">样本对比 · 均值对比</div></div>
<div class="bars">%(bars)s</div>
<div class="legend">%(legend)s</div>
<div class="read mut">读法：条越长说明该次执行越慢；排队段（构建排队 / 测试排队）以斜纹区分，
条内数字为该阶段分钟数。</div>
<div class="sec"><div class="sect">抓取样本明细</div>
<div class="secs">点击行末「证据」查看该次执行的定性依据（%(rule)s）</div></div>
<table class="tbl"><thead><tr>
<th class="ctr">#</th><th>执行号</th><th>流水线</th><th>启动 ~ 结束</th><th class="num">执行时长</th>
<th class="num">构建</th><th class="num">构建排队</th><th class="num">测试</th><th class="num">测试排队</th>
<th class="num">检查</th><th>瓶颈阶段</th><th class="ctr">证据</th>
</tr></thead><tbody>%(rows)s</tbody></table>
<div class="foot mut">社区 %(community)s ｜ 分析日 %(date)s ｜ 基线窗口 %(window)s ｜
各阶段取【该阶段最长任务耗时 / 最长排队】（关键路径口径）。
本版规则可定性部分：① 资源排队型 / ④ 正常 / ⑥ 阶段重试型 / ⑦ 其他任务型；②③⑤ 需结合任务日志归因。</div>
</div>
%(modals)s
<script>
(function(){
  function close(){document.querySelectorAll('.modal.on').forEach(function(m){m.classList.remove('on')});}
  document.querySelectorAll('.ev').forEach(function(b){
    b.addEventListener('click',function(){
      var m=document.getElementById('ev'+b.dataset.ev); if(m) m.classList.add('on');
    });
  });
  document.querySelectorAll('.mclose,.modal').forEach(function(el){
    el.addEventListener('click',function(e){ if(el.classList.contains('modal')&&e.target!==el) return; close(); });
  });
  document.querySelectorAll('.close').forEach(function(b){b.addEventListener('click',close)});
  document.addEventListener('keydown',function(e){if(e.key==='Escape')close()});
})();
</script>"""

STYLE = """
:root{--bg:#f2f4f8;--card:#fff;--line:#e2e7ef;--ink:#1f2a37;--sub:#64707f;
--blue:#2b6cb0;--warn:#b26a00;}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:13px/1.6 "Microsoft YaHei","PingFang SC",Segoe UI,sans-serif}
.hd{display:flex;justify-content:space-between;align-items:center;background:#1f2a37;color:#fff;padding:11px 20px}
.hdt{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.crumb{color:#9fb0c4}
.hdt b{font-weight:600}
.hdt .mut{color:#b9c6d6}
.hdt .mut b{color:#fff;font-weight:600}
.close{background:transparent;border:1px solid #55637a;color:#cfd8e3;border-radius:4px;padding:3px 10px;cursor:pointer;font-size:12px}
.wrap{max-width:1320px;margin:0 auto;padding:16px 20px 40px}
.tag{display:inline-block;padding:1px 8px;border-radius:10px;font-size:12px;white-space:nowrap}
.tag.c1{background:#e6f0fb;color:#1f5fa8}.tag.c2{background:#fdeee0;color:#b26a00}
.tag.c3{background:#fdf1e2;color:#a56a12}.tag.c4{background:#e8f5ee;color:#1f7a4d}
.tag.c5{background:#f2eafb;color:#6b3fa0}
.hd .tag.c1,.hd .tag.c2,.hd .tag.c3{background:#fff3d6;color:#a56a12}
.pane{border-radius:6px;padding:9px 12px;margin-bottom:8px;font-size:13px}
.pane-common{background:#eef5fd;border:1px solid #cfe2f7}
.pane-special{background:#fdf6ec;border:1px solid #f3dfc2}
.pane-advice{background:#eef7f1;border:1px solid #cfe8db}
.ptag{display:inline-block;background:#2b6cb0;color:#fff;border-radius:3px;padding:1px 7px;font-size:12px;margin-right:6px}
.pane-special .ptag{background:#c67f2e}.pane-advice .ptag{background:#2a8f72}
ol.tight{margin:5px 0 0 20px;padding:0}ol.tight li{margin:2px 0}
.cards{display:flex;gap:12px;margin:12px 0}
.card{flex:1;background:var(--card);border:1px solid var(--line);border-radius:8px;padding:10px 13px}
.ct{color:var(--sub);font-size:12px;margin-bottom:4px}
.card b{font-size:15px}.card b.warn{color:var(--warn)}
.mut{color:var(--sub)}
.sec{display:flex;align-items:baseline;gap:12px;margin:16px 0 8px}
.sect{font-weight:600;font-size:14px}
.secs{color:var(--sub);font-size:12px}
.bars{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:12px 14px}
.brow{display:flex;align-items:center;gap:10px;margin:5px 0}
.bl{width:74px;text-align:right;color:var(--sub);font-size:12px;flex:none}
.brow.mean .bl{color:var(--ink);font-weight:600}
.btrack{flex:1;display:flex;height:27px;border-radius:3px;overflow:hidden;background:#edf1f6}
.bv{width:64px;text-align:right;font-size:12px;flex:none}
.seg{display:flex;align-items:center;justify-content:center;color:#fff;font-size:11px;overflow:hidden;white-space:nowrap}
.seg.wait{background-image:repeating-linear-gradient(45deg,rgba(255,255,255,.5) 0 4px,transparent 4px 8px)}
.brow.mean .btrack{opacity:.92}
.legend{margin:8px 0 0;color:var(--sub);font-size:12px}
.lg{display:inline-block;width:14px;height:11px;border-radius:2px;margin:0 5px 0 12px;vertical-align:middle}
.lg:first-child{margin-left:0}.lg.wait{background-image:repeating-linear-gradient(45deg,rgba(255,255,255,.5) 0 3px,transparent 3px 6px)}
.read{margin-top:4px;font-size:12px}
table.tbl{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--line);border-radius:8px;overflow:hidden}
.tbl th,.tbl td{border-bottom:1px solid var(--line);padding:7px 9px;text-align:left;font-size:12.5px}
.tbl th{background:#f0f3f8;color:var(--sub);font-weight:600;white-space:nowrap}
.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.ctr{text-align:center}
.mono{font-family:Consolas,Menlo,monospace}
.pill{display:inline-block;padding:0 6px;border-radius:9px;font-size:12px;margin-right:4px}
.p-amber{background:#fdf1e2;color:#a56a12}.p-red{background:#fdeceb;color:#c0392b}
.ev{background:#eef5fd;border:1px solid #cfe2f7;color:var(--blue);border-radius:4px;padding:2px 9px;cursor:pointer;font-size:12px}
.ev:hover{background:#e2eefb}
.modal{display:none;position:fixed;inset:0;background:rgba(20,28,40,.5);z-index:9;align-items:center;justify-content:center}
.modal.on{display:flex}
.mbox{background:#fff;border-radius:8px;width:880px;max-width:94vw;max-height:82vh;display:flex;flex-direction:column}
.mhd{display:flex;justify-content:space-between;align-items:center;padding:11px 16px;border-bottom:1px solid var(--line);font-weight:600}
.mclose{background:#f0f3f8;border:1px solid var(--line);border-radius:4px;padding:3px 10px;cursor:pointer;font-size:12px}
.mbd{padding:13px 16px;overflow:auto}
.evh{font-weight:600;margin-bottom:8px}
.evl{padding:4px 0;border-bottom:1px dashed #eef1f6}
.evl .hot{color:#c0392b;font-weight:600;margin-left:6px}
.evl .ok{color:#1f7a4d;margin-left:6px}
.evtbl{width:100%;border-collapse:collapse;margin:2px 0 8px}
.evtbl th,.evtbl td{border-bottom:1px solid #eef1f6;padding:5px 9px;font-size:12.5px;text-align:left}
.evtbl th{color:#7b879a;font-weight:600;background:#f7f9fc;white-space:nowrap}
.evtbl .num{text-align:right;font-variant-numeric:tabular-nums}
.evtbl .hot{color:#c0392b;font-weight:600}
.evtbl .warn{color:#c58a12;font-weight:600}
.evtbl .ok{color:#1f7a4d}
.evtbl .mut{color:#7b879a}
.evnote{margin-top:10px;color:var(--sub);font-size:12px}
.evconclbox{margin-top:10px;border:1px solid var(--line);border-radius:6px;
  padding:8px 12px;background:#fbfcfe}
.evconclbox .ct{font-weight:600;color:var(--sub);font-size:12px;margin-bottom:2px}
.evconcl{margin:2px 0 0;padding:0 0 0 20px;color:#333;font-size:12.5px;line-height:1.85}
.evconcl li{margin:2px 0}
.evconcl1{color:#333;font-size:12.5px;line-height:1.85}
.foot{margin-top:12px;font-size:12px;line-height:1.8}
"""


def write_page(res):
    rep = OUT_ROOT / "report"
    rep.mkdir(parents=True, exist_ok=True)
    p = rep / ("analysis_%s_%s.html" % (res["repo"], res["date"]))
    html = ('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            '<title>代码仓分析 · %s · %s</title><style>%s</style></head><body>%s</body></html>'
            % (res["repo"], res["date"], STYLE, page_html(res)))
    p.write_text(html, encoding="utf-8")
    return p


def write_index(results, day):
    rep = OUT_ROOT / "report"
    rep.mkdir(parents=True, exist_ok=True)
    def _hit(r):
        h = "、".join(r["dayVerdict"]["hits"])
        return h if h else "组级未超线 · 样本命中异常规则"
    rows = "".join(
        '<tr><td><a href="analysis_%s_%s.html">%s</a></td><td>%s</td><td>%s</td>'
        '<td class="num">%s</td><td class="num">%s</td><td>%s</td>'
        '<td>%s</td><td class="num">%s</td></tr>'
        % (r["repo"], day, r["repo"], r["community"], r["dayVerdict"]["level"],
           r1(r["dayVerdict"]["durationP90"]), r1(r["dayVerdict"]["durationBase"]),
           _hit(r),
           "、".join(sorted({s["cls"]["code"] + s["cls"]["name"] for s in r["samples"]})),
           r["counts"]["samples"])
        for r in results)
    html = ('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>归因分析 %s</title>'
            '<style>%s</style></head><body><div class="wrap"><div class="sec">'
            '<div class="sect">代码仓归因分析 · %s</div>'
            '<div class="secs">共 %d 个命中仓（规则定性 + 日志归因）</div></div>'
            '<table class="tbl"><thead><tr><th>仓</th><th>社区</th><th>组级判定</th>'
            '<th class="num">当日 P90</th><th class="num">基线</th><th>命中</th><th>样本定性</th>'
            '<th class="num">样本数</th></tr></thead><tbody>%s</tbody></table></div></body></html>'
            % (day, STYLE, day, len(results), rows))
    p = rep / ("analysis_index_%s.html" % day)
    p.write_text(html, encoding="utf-8")
    return p


# ---------------------------------------------------------------- 主流程
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--community", default="Ascend-CANN")
    ap.add_argument("--repo", default=None, help="只分析单个仓（默认分析当日全部命中仓）")
    ap.add_argument("--repo-id", default=None)
    ap.add_argument("--date", default=None, help="分析日（默认前一日）")
    ap.add_argument("--window-days", type=int, default=WINDOW_DAYS)
    ap.add_argument("--top-n", type=int, default=2)
    ap.add_argument("--extra-n", type=int, default=3)
    ap.add_argument("--max-samples", type=int, default=5)
    ap.add_argument("--uncovered-share", type=float, default=UNCOVERED_SHARE)
    args = ap.parse_args()

    load_config()
    days_all = [d for d, _ in iter_archive_days()]
    if not days_all:
        print("!! 归档为空，请先跑采集")
        return 1
    yday = (date.today() - timedelta(days=1)).isoformat()
    day = args.date or (yday if yday in days_all else days_all[-1])
    if day not in days_all:
        print("!! 归档中不存在日期 %s（现有 %s ~ %s）" % (day, days_all[0], days_all[-1]))
        return 1

    if args.repo:
        info = day_runs(day, args.community).get(args.repo)
        if not info:
            print("!! %s 当日（%s）无执行，或在归档中不存在" % (args.repo, day))
            return 1
        targets = [(args.community, args.repo, args.repo_id or info["repoId"])]
    else:
        targets = [(args.community, repo, info["repoId"])
                   for repo, info in sorted(day_runs(day, args.community).items())]

    results, skipped = [], 0
    for community, repo, repo_id in targets:
        res = analyze_repo(community, repo, repo_id, day, days_all, args)
        if not res:
            skipped += 1
            continue
        if is_candidate(res):
            results.append(res)

    if not results:
        print("== %s：%d 个仓中无命中仓（全部正常）" % (day, len(targets)))
        return 0

    for res in results:
        write_page(res)
        save_json(WORK_DIR / ("analysis_%s_%s.json" % (res["repo"], res["date"])), res)
    idx = write_index(results, day)

    print("分析日: %s（前一日）| 扫 %d 个仓，命中 %d 个" % (day, len(targets) - skipped, len(results)))
    for res in results:
        dv = res["dayVerdict"]
        print("  %-28s %-6s P90 %6s min / 基线 %6s min ｜ %s"
              % (res["repo"], dv["level"], r1(dv["durationP90"]), r1(dv["durationBase"]),
                 "、".join(sorted({s["cls"]["code"] + s["cls"]["name"] for s in res["samples"]}))))
    print("索引: %s" % idx)
    return 0


if __name__ == "__main__":
    sys.exit(main())

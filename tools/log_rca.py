# -*- coding: utf-8 -*-
"""样本驱动的日志非业务根因取证。

定位：输入是**基线分析已经挑出的偏离样本**（needAi / 排队偏离），只抓该样本
「偏离阶段」对应 job 的日志，从中挖**非业务问题**（资源申请不到、镜像过大、
网络抖动导致下载慢、阶段内任务被平台重试等）。

链路：
  out/analysis/<date>/<community>.json  samples[]
    → repoUrl 取 GitCode project；pipelineRunId 取 run（已验证 == URL 中的 id）
    → 偏离阶段(seg key: build/dt/check) → 该阶段 Top-N job + 重试 job
    → tools/_gc_fetch.js 抓 job 级 + step 级日志（增量，已存在则复用）
    → 规则压缩出「非业务阶段耗时表」+ 疑点切片(±25 行)
    → 写回 sample.cls.logRca

用法:
  python tools/log_rca.py --date 2026-11-22 --community AscendForPyTorch [--repo-name pytorch]
                          [--sample-seq 1,3] [--all] [--jobs-per-stage 2] [--dry-run]
"""
import io
import os
import re
import sys
import json
import time
import subprocess
import datetime
from collections import deque

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
from analyze_log_rules import OUTER_RE, ANSI_RE, parse_outer, body, fmt_sec, analyze  # noqa: E402

# ---------------------------------------------------------------- 非业务阶段正则
RES_APPLY = re.compile(r"Immediate apply resource, .*?image: (\S+)")
RES_READY = re.compile(r"Elastic resource ready and runner registered")
RES_PEND = re.compile(r'Query resource status completely, result: \{"status":"(\w+)"\}')
RUNNER_ASSIGN = re.compile(r"Job assigned to runner set")
ACTION_START = re.compile(r"Start download repository action: (\S+)")
ACTION_DONE = re.compile(r"Download action repository '([^']+)'")
FETCH_START = re.compile(r"Start fetch git repo")
SPARSE = re.compile(r"Setting up sparse checkout")
CO_START = re.compile(r"Checking out the ref")
SUB_START = re.compile(r"Start initialize and update submodules")
REMOVE_AUTH = re.compile(r"Removing auth")
PIP_PROC = re.compile(r"Processing \./torch_npu|Looking in indexes:")
PIP_DONE = re.compile(r"Successfully installed")
DL_CMD = re.compile(r"\b(wget|curl)\b.*?(https?://\S+)")
# 平台重试记号：GitCode 把任务重新放回队列执行时会打印一次 `[Manual Retry]` 横幅，
# 并重新申请一次 runner。出现次数即该任务被平台重试的次数。
MANUAL_RETRY = re.compile(r"\[Manual Retry\]")
# 平台「排队超时」：GitCode 任务首轮排队到上限仍未拿到执行机，会打印 `任务排队超时 / Queued timeout`
# 并被判失败，随后由人工/平台重试。命中该记号即说明本阶段的重试由资源排队（执行机不足）引起，
# 而非任务自身用例失败重跑——这类重试不能只报一个增量数字，必须直白给出排队→重试的时间线。
QUEUE_TIMEOUT = re.compile(r"排队超时|Queued timeout")
# job 级日志文件名：现行 `<jobName>__<id>.job.log`，早期 `<jobName>__<id>.log`；
# step 日志为 `__<id>__sX_….step.log`（id 后紧跟 `__`，不会被该正则命中）。
JOBLOG_RE = re.compile(r"__([0-9a-f]{32}|\d+)(?:\.job)?\.log$")

# 固定经验阈值（warn, bad），单位秒。实测基线：资源申请→就绪 10~21s；action下载 0.6~3s；
# git fetch 1~22s；submodule ~48s；单用例 p50 40~60s。
# checkout / runner就绪→任务分配 的告警线按 3 min 起（2 分多钟属正常抖动，不提示），
# 严重线统一 5 min，避免把常态波动误报成「偏慢」。
PHASES = [
    ("资源申请→就绪", RES_APPLY, RES_READY, 120, 300),
    ("runner就绪→任务分配", RES_READY, RUNNER_ASSIGN, 180, 300),
    ("git fetch", FETCH_START, SPARSE, 120, 300),
    ("checkout", CO_START, REMOVE_AUTH, 180, 300),
    ("submodule更新", SUB_START, REMOVE_AUTH, 300, 600),
    ("依赖安装(pip)", PIP_PROC, PIP_DONE, 300, 600),
]
# 「资源申请→就绪」＝等 runner 的资源排队耗时，与排队指标（build_pend/dt_pend）是同一事实，
# 不再计为「非业务异常」，避免与排队红线结论重复展示。
QUEUE_PHASES = {"资源申请→就绪"}
CASE_TH = 300.0        # 单用例耗时告警线
PHASE_MAX = 1800.0     # 成对阶段的合理跨度上限；超过视为跨波次/跨步骤串配的伪命中
SLICE = 25             # 疑点上下文行数

# ---------------------------------------------------------------- GitHub 证据提取
# GitHub Actions 日志特征：
#   · 每行前缀 ISO UTC 时间戳 `2026-11-21T21:05:18.7Z `，分组 `##[group]名称`/`##[endgroup]`；
#   · 测试以 pytest 为主，会话结束打印汇总行 `= N passed, … in 1794.95s (0:29:54) =`，
#     一行即一个「测试批次」的总量与墙时（GitHub 不提供逐用例耗时）；
#   · 部分仓以 `=== TEST INFO ===` / `=== Running target: <file> ===` / `=== TEST SUMMARY ===` 组织目标。
GH_PYTEST_SUM = re.compile(r"(\d+)\s+passed\b[^\n]*?\bin\s+([\d.]+)s\s*\(([\d:]+)\)")
GH_RUN_TARGET = re.compile(r"===\s*Running target:\s*(\S+?)\s*===")
GH_TESTINFO_BULLET = re.compile(r"^\s*-\s+(\S+\.py)\s*$")
GH_PYTEST_CMD = re.compile(r"-m pytest\b[^\n]*?\s([\w./-]+)\s*$")
GH_LIT_TESTS = re.compile(r"--\s*Testing:\s*(\d+)\s+tests")
GH_GROUP = re.compile(r"^##\[group\](.*)$")
GH_ENDGROUP = re.compile(r"^##\[endgroup\]")
GH_INFRA_KEY = re.compile(r"checkout|submodule|cache|install|download|setup|restore|prepare", re.I)
GH_PHASE_WARN, GH_PHASE_BAD = 180.0, 600.0


def extract_gh(rows):
    """GitHub 日志证据：pytest 批次（总量+墙时）、测试目标、lit 规模、分组跨度。"""
    batches, targets, lit = [], [], 0
    seen_t = set()
    for r in rows:
        b = body(r["raw"])
        m = GH_PYTEST_SUM.search(b)
        if m:
            batches.append({"passed": int(m.group(1)), "sec": float(m.group(2)), "hms": m.group(3)})
        m = GH_RUN_TARGET.search(b)
        if m and m.group(1) not in seen_t:
            seen_t.add(m.group(1))
            targets.append(m.group(1))
        m = GH_TESTINFO_BULLET.match(b)
        if m and m.group(1) not in seen_t:
            seen_t.add(m.group(1))
            targets.append(m.group(1))
        if not b.lstrip().startswith("#"):   # 跳过被注释掉的 pytest 命令
            m = GH_PYTEST_CMD.search(b)
            if m and m.group(1) not in seen_t:
                seen_t.add(m.group(1))
                targets.append(m.group(1))
        m = GH_LIT_TESTS.search(b)
        if m:
            lit = max(lit, int(m.group(1)))
    cases = {}
    if batches:
        worst = max(batches, key=lambda x: x["sec"])
        cases = {"count": sum(x["passed"] for x in batches), "batches": len(batches),
                 "max_sec": worst["sec"], "max_human": worst["hms"]}
    scope = {}
    if targets:
        scope["testTargets"] = targets
    if batches:
        scope["pytestBatches"] = batches
    if lit:
        scope["litTests"] = lit
    # 分组跨度：仅对基础设施关键字分组（checkout/submodule/cache/install…）判定偏慢；
    # 以 .py 结尾的测试目标分组（vllm 会把每个 target 开成一组）归用例证据，不计非业务异常。
    spans, cur = [], None
    for r in rows:
        b = body(r["raw"])
        m = GH_GROUP.match(b)
        if m:
            cur = {"name": m.group(1).strip(), "ts": r["ts"], "no": r["no"]}
        elif GH_ENDGROUP.match(b) and cur:
            if cur["ts"] and r["ts"]:
                spans.append({"name": cur["name"], "sec": round((r["ts"] - cur["ts"]).total_seconds(), 1),
                              "start": cur["ts"].strftime("%m-%d %H:%M:%S"), "start_line": cur["no"]})
            cur = None
    phases = []
    for s in spans:
        if s["name"].endswith(".py") or not GH_INFRA_KEY.search(s["name"]):
            continue
        lvl = "bad" if s["sec"] >= GH_PHASE_BAD else ("warn" if s["sec"] >= GH_PHASE_WARN else "ok")
        if lvl == "ok":
            continue
        phases.append({"name": s["name"], "sec": s["sec"], "human": fmt_sec(s["sec"]), "level": lvl,
                       "threshold": {"warn": GH_PHASE_WARN, "bad": GH_PHASE_BAD},
                       "start": s["start"], "start_line": s["start_line"],
                       "start_text": s["name"][:150], "end_text": "分组结束"})
    return {"scope": scope or None, "cases": cases,
            "infra": {"phases": phases, "pending": 0, "applyCount": 0}}


def gh_scope_text(sc, cases=None):
    """GitHub 侧「用例范围」汇总：测试目标 + pytest 批次（总量/墙时）+ lit 规模。"""
    if not sc:
        return None
    bits = []
    tg = sc.get("testTargets") or []
    if tg:
        head = "、".join(tg[:6]) + ("…（共 %d 个）" % len(tg) if len(tg) > 6 else "")
        bits.append("本次选中测试目标 %d 个：%s" % (len(tg), head))
    b = sc.get("pytestBatches") or []
    if b:
        bt = "、".join("%s 通过 %d 条" % (x["hms"], x["passed"]) for x in sorted(b, key=lambda x: -x["sec"])[:8])
        bits.append("实测 pytest 批次 %d 个（%s）" % (len(b), bt))
    if sc.get("litTests"):
        bits.append("另含 MLIR/lit 用例 %d 条" % sc["litTests"])
    if not bits:
        return None
    return "用例范围：" + "；".join(bits) + "。"


def rows_of(path):
    if not os.path.exists(path):
        return []
    raw = io.open(path, encoding="utf-8", errors="replace").read().split("\n")
    out = []
    for i, ln in enumerate(raw):
        if ln.strip():
            ln = ANSI_RE.sub("", ln)
            out.append({"no": i + 1, "ts": parse_outer(ln), "raw": ln})
    return out


def slice_ev(rows, no, ctx=SLICE):
    lo = max(0, no - 1 - ctx)
    hi = min(len(rows), no + ctx)
    return [r["raw"] for r in rows[lo:hi]]


def extract_infra(rows):
    """成对抓取非业务阶段：start 行 → 紧随其后的 end 行，算实际耗时。"""
    stamped = [i for i, r in enumerate(rows) if r["ts"]]
    phases = []
    for name, sre, ere, warn, bad in PHASES:
        hits = []
        i = 0
        while i < len(rows):
            if not (rows[i]["ts"] and sre.search(body(rows[i]["raw"]))):
                i += 1
                continue
            start = rows[i]
            end = None
            j = i + 1
            while j < len(rows):
                txt = body(rows[j]["raw"])
                # 跨重试边界（平台重放 [Manual Retry] / 同一步骤再次 start）：前一次尝试被中断，
                # 该配对不成立，否则会把「上次 start → 重试后 end」之间的空档算成阶段耗时。
                if MANUAL_RETRY.search(txt) or (rows[j]["ts"] and sre.search(txt)):
                    break
                if rows[j]["ts"] and ere.search(txt):
                    end = rows[j]
                    break
                j += 1
            if end is None:
                i += 1
                continue
            hits.append((start, end))
            i = j + 1
        for k, (s, e) in enumerate(hits):
            sec = round((e["ts"] - s["ts"]).total_seconds(), 1)
            if sec > PHASE_MAX:
                continue   # 跨波次/跨步骤串配，丢弃
            lvl = "bad" if sec >= bad else ("warn" if sec >= warn else "ok")
            rec = {"name": name, "sec": sec, "human": fmt_sec(sec), "level": lvl,
                   "threshold": {"warn": warn, "bad": bad},
                   "start": s["ts"].strftime("%m-%d %H:%M:%S"),
                   "start_line": s["no"], "start_text": body(s["raw"])[:150],
                   "end_text": body(e["raw"])[:150]}
            if name == "资源申请→就绪":
                m = RES_APPLY.search(body(s["raw"]))
                rec["image"] = m.group(1) if m else None
            phases.append(rec)
    # action 下载：逐个动作成对取（start → 紧随其后的同名 done），与上面 PHASES 同口径。
    # 不能拿「首个 start → 文件内最后一个 done」：同一个 job 的日志里常有多轮下载
    # （排队数小时被调度后业务步骤重跑、或 job 级日志覆盖整段生命周期），首末相减会把
    # 中间几小时的排队空档算成下载耗时 —— 实测出过 12h52m29s，远超整条流水线时长。
    i = 0
    n_dl = 0
    while i < len(rows):
        ms = rows[i]["ts"] and ACTION_START.search(body(rows[i]["raw"]))
        if not ms:
            i += 1
            continue
        name = (ms.group(1) or "").split("@")[0]
        s = rows[i]
        e = None
        j = i + 1
        while j < len(rows):
            txt = body(rows[j]["raw"])
            # 跨重试边界（平台重放 [Manual Retry] / 同一动作再次 start）：前一次下载尝试被中断，
            # 该配对不成立，否则会把「上次 start → 重试后 done」之间的排队空档算成下载耗时
            # （实测出过 12h57m34s / 4h32m34s 这类远超整条流水线时长的伪命中）。
            if MANUAL_RETRY.search(txt) or (rows[j]["ts"] and ACTION_START.search(txt)):
                break
            if rows[j]["ts"]:
                md = ACTION_DONE.search(txt)
                if md and (md.group(1) or "").split("@")[0] == name:
                    e = rows[j]
                    break
            j += 1
        if e is None:
            i += 1
            continue
        sec = round((e["ts"] - s["ts"]).total_seconds(), 1)
        i = j + 1
        if sec > PHASE_MAX:
            continue   # 跨波次/跨步骤串配，丢弃
        n_dl += 1
        phases.append({"name": "action下载", "sec": sec, "human": fmt_sec(sec),
                       "level": "bad" if sec >= 300 else ("warn" if sec >= 120 else "ok"),
                       "threshold": {"warn": 120, "bad": 300}, "count": n_dl,
                       "start": s["ts"].strftime("%m-%d %H:%M:%S"), "start_line": s["no"],
                       "start_text": body(s["raw"])[:150], "end_text": body(e["raw"])[:150]})
    # 资源待调度
    pend = [r for r in rows if r["ts"] and RES_PEND.search(body(r["raw"]))]
    app = [r for r in rows if r["ts"] and RES_APPLY.search(body(r["raw"]))]
    return {"phases": phases, "pending": len(pend), "applyCount": len(app)}


# ---------------------------------------------------------------- CodeArts 证据提取
# CodeArts（华为云流水线 / openLiBing 托管）单 job 日志 = 整个 job 生命周期流
# （PRE_ENV 资源准备 → 缓存检查 → 代码检出 → 编译 → 产物归档/上传）。
# 其耗时偏离多表现为「阶段内长空档」：编译中途单点慢、依赖下载慢、产物归档上传 OBS 停滞。
# 以相邻「带戳行」间隔挖空档，再据空档前后文本判类型，作为非业务证据（口径与 GitCode/GitHub 对齐）。
CA_GAP_WARN, CA_GAP_BAD = 180.0, 300.0
CA_UPLOAD = re.compile(r"\d+\s*MB/\d|/s\s|obs\.|upload", re.I)
CA_DOWNLOAD = re.compile(r"\b(wget|curl)\b|URL:|Downloading", re.I)
CA_ARCHIVE = re.compile(r"\btar\b|归档|archive\b|pack(?:age|ing)\b|\.zip\b", re.I)
CA_COMPILE = re.compile(r"\[(\d+)/(\d+)\]\s+\[|ccec-|\bLinking\b|\bBuilding\b")


def classify_ca_gap(g):
    txt = "%s %s" % (g.get("prev") or "", g.get("next") or "")
    if CA_DOWNLOAD.search(txt):
        return "依赖下载"
    if CA_UPLOAD.search(txt):
        return "产物上传/归档"
    if CA_ARCHIVE.search(txt):
        return "产物归档"
    if CA_COMPILE.search(txt):
        return "编译"
    return "静默"


def extract_ca_gaps(rows, st):
    """CodeArts 长空档 → 非业务信号（含严重/告警分档与上下文切片）。"""
    out = []
    for g in (st.get("gaps") or []):
        sec = g.get("seconds") or 0
        if sec < CA_GAP_WARN:
            continue
        lvl = "bad" if sec >= CA_GAP_BAD else "warn"
        out.append({"name": classify_ca_gap(g), "sec": sec, "human": fmt_sec(sec), "level": lvl,
                    "threshold": {"warn": CA_GAP_WARN, "bad": CA_GAP_BAD},
                    "start": g.get("at"), "start_line": g.get("next_no") or g.get("prev_no"),
                    "start_text": (g.get("next") or g.get("prev") or "")[:150]})
    return out


# ---------------------------------------------------------------- 业务规模 / 用例范围
# 各仓 CI 会把「本次改动文件」与「据此选定的用例集」直接打进步骤日志，是非业务异常之外
# 最可解释的耗时来源（如：改 C++/单测 → 触发全量冒烟；只改 DSL → 只跑 DSL）。
CHANGED_HDR = re.compile(r"^\s*(?:changed files|modify files|改动文件)\s*[:：]?\s*$", re.I)
SCOPE_HDR = re.compile(r"^\s*Test items to run\s*[:：]?\s*$", re.I)
OPUT_HDR = re.compile(r"^\s*(?:op ut files|ut files)\s*[:：]?\s*$", re.I)
HDR_ANY = re.compile(r"^\s*(?:changed files|modify files|改动文件|Test items to run|"
                     r"op ut files|ut files)\s*[:：]?\s*$", re.I)
SEP_LINE = re.compile(r"^\s*[=\-*#]{3,}\s*$")
KV_LINE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(.*?)\s*$")
PATH_LINE = re.compile(r"^[\w./+\-*]{3,}$")
BUILD_OBJ_RE = re.compile(r"Building (?:CXX|C|ASC|CUDA|HIP) object")
BUILD_LINK_RE = re.compile(r"Linking (?:CXX|C|ASC) (?:executable|static library|shared library)")
SUITE_CN = {"example_cases": "示例用例", "pyext": "Python扩展", "cppgen": "C++代码生成",
            "mstuner": "调优用例", "unittest": "C++单测", "self_contained": "头文件自包含",
            "dsl": "DSL用例"}
KIND_ORDER = ("C++ 源码/头文件", "单测", "Python/DSL", "文档/配置", "其他")


def block_after(rows, hdr_re, maxn=600):
    """取某标题行之后、到分隔线/下一个标题之前的非空内容行。"""
    for i, r in enumerate(rows):
        if hdr_re.match(body(r["raw"])):
            out = []
            for j in range(i + 1, min(len(rows), i + 1 + maxn)):
                b = body(rows[j]["raw"]).strip()
                if SEP_LINE.match(b) or HDR_ANY.match(b):
                    break
                if b:
                    out.append(b)
            return out
    return []


def _clean_path(p):
    """去掉容器内绝对前缀（/…/CODE/…），保留仓内相对路径。"""
    p = p.strip()
    i = p.find("/CODE/")
    return p[i + 6:] if i >= 0 else p.lstrip("/")


def classify_files(files):
    k = {}
    for f in files:
        fl = _clean_path(f).lower()
        base = fl.rsplit("/", 1)[-1]
        if fl.endswith((".md", ".rst", ".txt", ".json", ".yaml", ".yml", ".ini", ".cfg")) or "/docs/" in fl:
            kk = "文档/配置"
        elif "/test" in fl or base.startswith("test_") or base.startswith("test-") or "_test." in base:
            kk = "单测"
        elif fl.endswith((".cpp", ".cc", ".cxx", ".c", ".h", ".hh", ".hpp", ".hxx", ".td")):
            kk = "C++ 源码/头文件"
        elif fl.endswith(".py") or "/python/" in fl or "dsl" in fl:
            kk = "Python/DSL"
        else:
            kk = "其他"
        k[kk] = k.get(kk, 0) + 1
    return {x: k[x] for x in KIND_ORDER if k.get(x)}


def scope_label(suites):
    ec = suites.get("example_cases") or 0
    on = [k for k, v in suites.items() if v is True and k != "example_cases"]
    if ec and len(on) >= 3:
        return "全量冒烟"
    parts = (["示例用例%d项" % ec] if ec else []) + [SUITE_CN.get(k, k) for k in on]
    return " + ".join(parts) if parts else "无"


def extract_scope(rows):
    if not rows:
        return None
    out = {}
    ch = block_after(rows, CHANGED_HDR)
    files = [x for x in ch if PATH_LINE.match(x)]
    if files:
        out["changedFiles"] = files
        out["changedKinds"] = classify_files(files)
    sc = block_after(rows, SCOPE_HDR)
    suites = {}
    for ln in sc:
        m = KV_LINE.match(ln)
        if not m:
            continue
        k, v = m.group(1), m.group(2).strip()
        if k == "example_cases":
            suites[k] = 0 if (not v or v in ("<none>", "none", "None")) else len(v.split())
        elif v.lower() in ("true", "false"):
            suites[k] = (v.lower() == "true")
    if suites:
        out["suites"] = suites
    op = block_after(rows, OPUT_HDR)
    ofiles = [x for x in op if PATH_LINE.match(x) and "." in x]
    if ofiles:
        out["opUtFiles"] = [_clean_path(x) for x in ofiles]
    nb = sum(1 for r in rows if BUILD_OBJ_RE.search(body(r["raw"])))
    if nb:
        out["buildObjects"] = nb
        out["buildLinks"] = sum(1 for r in rows if BUILD_LINK_RE.search(body(r["raw"])))
    return out or None


def merge_scope(dst, src):
    if not src:
        return dst
    dst = dst or {}
    if src.get("changedFiles") and len(src["changedFiles"]) >= len(dst.get("changedFiles") or []):
        dst["changedFiles"] = src["changedFiles"]
        dst["changedKinds"] = src.get("changedKinds") or {}
    if src.get("opUtFiles") and len(src["opUtFiles"]) >= len(dst.get("opUtFiles") or []):
        dst["opUtFiles"] = src["opUtFiles"]
    if src.get("suites"):
        cur = dst.get("suites") or {}
        cur.update(src["suites"])
        dst["suites"] = cur
    for k in ("buildObjects", "buildLinks", "litTests"):
        if src.get(k):
            dst[k] = max(dst.get(k) or 0, src[k])
    # GitHub 测试证据（目标 + pytest 批次）按「单 job 整体」择优，避免 A job 的目标配 B job 的批次
    s_pb, s_tg = src.get("pytestBatches") or [], src.get("testTargets") or []
    d_pb, d_tg = dst.get("pytestBatches") or [], dst.get("testTargets") or []
    if (len(s_pb), max((x["sec"] for x in s_pb), default=0)) > (len(d_pb), max((x["sec"] for x in d_pb), default=0)):
        if s_pb:
            dst["pytestBatches"] = s_pb
        if s_tg:
            dst["testTargets"] = s_tg
    elif s_tg and not d_tg:
        dst["testTargets"] = s_tg
    return dst


def scope_text(sc, cases=None):
    """把「改动范围 + 用例集选定 + 构建/用例规模」归纳成一条业务侧原因。"""
    if not sc:
        return None
    bits = []
    cf = sc.get("changedFiles") or []
    kinds = sc.get("changedKinds") or {}
    if cf:
        kd = "、".join("%s %d" % (k, v) for k, v in kinds.items())
        bits.append("本次改动 %d 个文件（%s）" % (len(cf), kd))
    su = sc.get("suites")
    if su:
        bits.append("CI 据此选定用例集＝%s" % scope_label(su))
    if sc.get("buildObjects"):
        bits.append("构建编译单元 %d 个(入链接 %d)" % (sc["buildObjects"], sc.get("buildLinks") or 0))
    if sc.get("opUtFiles"):
        bits.append("命中用例文件 %d 个" % len(sc["opUtFiles"]))
    if cases and cases.get("count"):
        bits.append("实测执行用例 %d 条，最长 %s" % (cases["count"], fmt_sec(cases.get("max_sec") or 0)))
    concrete = bool(su or sc.get("buildObjects") or sc.get("opUtFiles") or (cases and cases.get("count")))
    if not concrete:
        return None
    return "用例/改动范围：" + "；".join(bits) + "。"


def retry_marks(rows):
    """job 日志里的平台重试记号 → 该任务被重试的次数。

    GitCode 实测：任务被平台重放时会打印一次 `[Manual Retry]`，并重新申请一次 runner，
    故「重试次数 == `[Manual Retry]` 出现次数 == 资源申请轮次 − 1」。仅有两次资源申请、
    但没有 `[Manual Retry]` 的是平台内部双申请（非重试），不计入。
    """
    mr = ap = 0
    for r in rows:
        if not r["ts"]:
            continue
        b = body(r["raw"])
        if MANUAL_RETRY.search(b):
            mr += 1
        if RES_APPLY.search(b):
            ap += 1
    return max(mr, ap - 1) if mr >= 1 else 0


def mine_file(path, is_job_log=False, infra=True, platform="gitcode"):
    if not os.path.exists(path):
        return None
    rows = rows_of(path)
    rc = retry_marks(rows)
    if platform == "github":
        gh = extract_gh(rows)
        gh_infra = gh["infra"] if infra else {"phases": [], "pending": 0, "applyCount": 0}
        sig = []
        for p in gh_infra["phases"]:
            sig.append({"kind": "phase_slow", "label": "%s偏慢 %s" % (p["name"], p["human"]),
                        "detail": "实测 %s，超过%s线 %ds" % (p["human"],
                                                            "严重" if p["level"] == "bad" else "告警",
                                                            p["threshold"]["warn"]),
                        "evidence_line": p["start_line"], "evidence": slice_ev(rows, p["start_line"])})
        return {"file": path, "bytes": os.path.getsize(path), "infra": gh_infra,
                "cases": gh["cases"], "scope": gh["scope"], "errors": [], "failures": [],
                "gaps": [], "signals": sig, "retryCount": rc}
    if platform == "codearts":
        st = analyze(path, CA_GAP_WARN, CASE_TH, 10)
        sc = extract_scope(rows)
        gaps = [g for g in (st.get("gaps") or []) if not g.get("cross_segment")]
        sig = []
        for p in extract_ca_gaps(rows, st):
            # 用「停顿」而非「空档」：这段是步骤日志连续无输出（编译/上传/下载卡在同一个动作上），
            # 属任务内部非业务停顿，与「流水线阶段之间没有任务」是两回事，不该同名。
            sig.append({"kind": "gap_slow",
                        "label": "%s停顿 %s" % (p["name"], p["human"]),
                        "detail": "实测 %s（起点 %s），超过%s线 %ds"
                                  % (p["human"], p["start"],
                                     "严重" if p["level"] == "bad" else "告警",
                                     int(p["threshold"]["bad"] if p["level"] == "bad"
                                         else p["threshold"]["warn"])),
                        "evidence_line": p["start_line"],
                        "evidence": slice_ev(rows, p["start_line"])})
        return {"file": path, "bytes": os.path.getsize(path),
                "infra": {"phases": [], "pending": 0, "applyCount": 0},
                "cases": st.get("cases") or {}, "scope": sc,
                "errors": (st.get("errors") or [])[:6],
                "failures": (st.get("failures") or [])[:6],
                "gaps": gaps[:6], "signals": sig, "retryCount": rc}
    st = analyze(path, 180.0, CASE_TH, 10)
    # 业务大步骤（Compile/UT/冒烟）里也混着 pip、依赖下载等字样，成对抓取易跨阶段误配
    # （实测把 catlass 一次冒烟误判成「依赖安装 7m46s」），故业务步骤只取用例范围/规模，
    # 基础设施阶段判定只在 job 级日志与 checkout/初始化等短步骤日志上做。
    infra = extract_infra(rows) if infra else {"phases": [], "pending": 0, "applyCount": 0}
    scope = extract_scope(rows)
    # 非业务疑点判定（仅保留「非业务阶段偏慢」与「单用例耗时过久」；
    # 重试/空档类判定改由 GitCode 真阶段对齐驱动，见 stage_alignment）
    sig = []
    for p in infra["phases"]:
        if p["name"] in QUEUE_PHASES:
            continue   # 排队类耗时，交由排队口径呈现
        if p["level"] != "ok":
            sig.append({"kind": "phase_slow", "label": "%s偏慢 %s" % (p["name"], p["human"]),
                        "detail": "实测 %s，超过%s线 %ds" % (p["human"],
                                                            "严重" if p["level"] == "bad" else "告警",
                                                            p["threshold"]["warn"]),
                        "evidence_line": p["start_line"], "evidence": slice_ev(rows, p["start_line"])})
    cases = st.get("cases") or {}
    if cases.get("max_sec", 0) >= CASE_TH:
        worst = (st.get("runs") or [{}])[0]
        sig.append({"kind": "case_slow", "label": "单用例耗时过久 %s" % fmt_sec(cases["max_sec"]),
                    "detail": "最慢用例 %s（%s）" % (
                        worst.get("path"), fmt_sec(cases["max_sec"])),
                    "evidence": None})
    gaps = [g for g in (st.get("gaps") or []) if not g.get("cross_segment")]
    # 空档/重试不再由日志侧判定：跨波次重试、阶段跨度与入队对不上统一由 GitCode 真阶段对齐驱动
    # （见 stage_alignment），避免 job 级 / 初始化步骤日志的「运行期静默」产出 1h+ 伪空档。
    return {"file": path, "bytes": os.path.getsize(path), "infra": infra,
            "cases": cases, "scope": scope, "errors": (st.get("errors") or [])[:6],
            "failures": (st.get("failures") or [])[:6],
            "gaps": gaps[:3], "signals": sig, "retryCount": rc}


# ---------------------------------------------------------------- 样本 → job 定位
KEY2NAME = {"build": "构建", "dt": "测试", "check": "检查", "oth": "其他"}
KEY2TYPE = {"build": "BUILD", "dt": "DT", "check": "CHECK", "oth": "OTHER"}


def _norm_key(k):
    return k[:-5] if (k and k.endswith("_pend")) else k


def deviating(sample):
    cls = sample.get("cls") or {}
    ctx = cls.get("ctx") or {}
    keys = set()
    for sb in (ctx.get("stage_bad") or []):
        keys.add(_norm_key(sb.get("key")))
    for pb in (ctx.get("pend_bad") or []):
        keys.add(_norm_key(pb.get("key")))
    keys.discard(None)
    return sorted(keys), ctx


def epoch(v):
    """GitCode 时间字段 → UNIX 秒；兼容毫秒整数、毫秒数字字符串与 ISO 字符串。"""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v) / 1000.0
    s = str(v).strip()
    if s.isdigit():
        return float(s) / 1000.0
    try:
        return datetime.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def fmt_hm(e):
    return datetime.datetime.fromtimestamp(e).strftime("%m-%d %H:%M:%S")


# GitCode 真阶段名 → openLiBing 阶段键（按关键字）
GC_STAGE_HINTS = (("build", ("build",)), ("check", ("codecheck", "check")), ("dt", ("ut", "test")))
STAGE_LATE_MIN = 5.0    # 同一原生阶段内任务的入队时间极差 >= 该值(min)：判定该阶段发生重试/重跑
RETRY_MIN_DUR = 1.0     # 判定为重试的那个任务执行时长 >= 该值(min) 才认作重试，用于排除流水线
                        # 末尾天然晚入队的收尾标记类小任务（query_pipeline 0.1 / Test_finish
                        # 0.2 / ci-gate 0.4 min），它们入队晚但没有重新执行任何实质工作
QUEUE_CAUSED_PEND_MIN = 30.0   # 被重试任务自身的排队时长 >= 该值(min)：无日志佐证时，兜底判定为
                              # 「资源排队导致的重试」（正常失败重跑的排队量级在 1 min 内，30 min
                              # 只可能来自执行机长时间短缺）


def gc_stage_key(name):
    n = str(name or "").lower()
    for key, hts in GC_STAGE_HINTS:
        if any(h in n for h in hts):
            return key
    return None


def _ol_enq(jobs):
    """openLiBing 任务 → {入队时刻, 排队 min, 执行 min}，按 jobName 与 父/子名 双键索引。

    约定（与看板样本数据一致）：job.startTime = 任务**入队时刻**；pendingMinutes = 排队时长；
    durationMinutes = 执行时长；scheduleTime = 入队 + 排队 = 开始执行时刻。
    三平台 run.json 都只给到「开始执行」时刻，无法区分「排队久」与「重新入队」，故重试判定必须
    回到入队时刻：入队时刻一致 → 只是排队，不是重试。
    """
    m = {}
    for j in jobs or []:
        enq = epoch(j.get("startTime"))
        if enq is None:
            continue
        rec = {"enq": enq, "pend": float(j.get("pendingMinutes") or 0.0),
               "dur": float(j.get("durationMinutes") or 0.0)}
        nm = str(j.get("jobName") or "")
        if nm:
            m.setdefault(nm, rec)
            m.setdefault(nm.split("/")[-1], rec)
    return m


def _native_retry(run_json, row):
    """平台原生重试记号（GitHub attempt），作为「入队时间错开」判定的佐证。

    三平台重试机制不同，但 openLiBing 已把 jobType 与入队时刻归一，故主判据统一为「阶段内任务
    入队时间错开」；原生记号只做佐证，不单独触发重试：
      - GitCode ：失败任务在原任务上直接重试，无 attempt 计数，只能靠入队时间错开识别；
      - GitHub  ：Re-run 会新建一次 attempt（run_id 不变、run_attempt+1）并把失败/全部 job 重跑，
                  被重跑 job 的 attempt 即重跑序号（>1 为重跑）——这是唯一可信的原生重试记号；
      - CodeArts：任务被重下发后重新入队，但 **每个已执行 job 都带 last_dispatch_id**（实测 #9449
                  的 prepare / pre-commit / Build_* 全非空），它只是「最近一次下发的 id」、并非重试
                  计数，故不作为重试佐证，CodeArts 重试同样只靠入队时间错开识别。
    """
    if (run_json.get("platform") or "").lower() != "github":
        return None
    b = row.get("raw") or {}
    for v in (b.get("attempt"), run_json.get("runAttempt"), run_json.get("run_attempt")):
        try:
            n = int(v)
        except (TypeError, ValueError):
            continue
        if n > 1:
            return "GitHub attempt=%d" % n
    return None


def native_run_retry(run_json):
    """整条流水线级重试记号：GitHub workflow 被「Re-run」→ run_attempt > 1。

    与阶段级「入队时间错开」互补：GitHub Re-run 会把**全部 job 重跑一遍**，各阶段内部任务仍是
    一起入队，时间口径看不出错开，只能靠 run_attempt 识别（run_id 不变、attempt 递增）。
    CodeArts 无 run 级重试记号（重试以 job 为单位，且无静态计数，只能靠入队时间错开识别）。
    """
    at = run_json.get("runAttempt") or run_json.get("run_attempt")
    try:
        n = int(at)
    except (TypeError, ValueError):
        return None
    return ("GitHub run_attempt=%d（该 workflow 被 Re-run，全部 job 重跑过一次）" % n) if n > 1 else None


def _dur_text(mins):
    """分钟 → 直白时长（如 12m 18s / 1h 02m 05s / 45s），不带小数。"""
    s = int(round(abs(mins) * 60))
    h, r = divmod(s, 3600)
    m, sec = divmod(r, 60)
    if h:
        return "%dh %02dm %02ds" % (h, m, sec)
    if m:
        return "%dm %02ds" % (m, sec)
    return "%ds" % sec


def _cap_delta(v, run_exec):
    """重试增量硬上限：不得超过该次 PR 的「执行总时长」（run 墙钟 − 平台重试暂停）。

    增量的语义是「这段重试把业务执行时长拉长了多少」，逻辑上不可能超过整条 PR 的业务时长；
    一旦越界就是口径出错（典型是拿含 pause 的墙钟跨度当阶段时长），此处统一兜底并归零负数。
    """
    if v is None:
        return None
    try:
        v = round(float(v), 1)
    except (TypeError, ValueError):
        return None
    v = max(v, 0.0)
    if run_exec is not None and v > run_exec:
        v = round(run_exec, 1)
    return v


def _key_path_min(is_gitcode, rows, ent):
    """单次执行的「理论关键路径」（分钟）= 该阶段在无重试情况下本应占用的业务时长。

    口径（与业务确认一致，不看墙钟、只看任务自身的「等待 + 执行」）：
      - 并行阶段（阶段内任务无 depends_on）：关键路径 = max(排队 + 执行)；
      - 串行阶段（阶段内任务有 depends_on）  ：关键路径 = 依赖 DAG 最长链路的 Σ(排队 + 执行)，
        用拓扑 DP 求最长路，既能处理单链，也能处理「多分支各跑各的」这种混合形态。
    仅 GitCode 落了 depends_on，故非 GitCode 返回 None。
    """
    if not is_gitcode:
        return None
    nodes = {}
    for r in ent:
        nodes.setdefault(r["ol"], r)
    if not nodes:
        return None
    w = {ol: (r["olRec"]["dur"] + r["olRec"]["pend"]) for ol, r in nodes.items()}
    name2ol = {}
    for r in rows:
        name2ol.setdefault(str(r.get("name")), r["ol"])
    adj = {ol: [] for ol in w}
    indeg = {ol: 0 for ol in w}
    for ol, r in nodes.items():
        for d in r.get("dep") or []:
            pol = name2ol.get(str(d))
            if pol and pol in w and pol != ol:
                adj[pol].append(ol)
                indeg[ol] += 1
    q = deque([ol for ol in w if indeg[ol] == 0])
    best = dict(w)
    seen = 0
    while q:
        u = q.popleft()
        seen += 1
        for v in adj[u]:
            if best[u] + w[v] > best[v]:
                best[v] = best[u] + w[v]
            indeg[v] -= 1
            if indeg[v] == 0:
                q.append(v)
    pred = max(best.values()) if seen == len(w) else max(w.values())
    return round(pred, 1)


def _retry_delta_min(key_path, span_net):
    """GitCode 重试增量（仅用于「非排队导致」的重试）= 阶段业务跨度 span_net − 关键路径。

    span_net 是「阶段墙钟跨度 − 平台重试暂停」，即 GitCode 页面显示的阶段时长口径：pause_time
    已由平台单独记账并从阶段时长里扣掉，不能再算进重试增量，否则同一段暂停会被重复计一次。
    关键路径见 _key_path_min（并行 max / 串行最长链 Σ）。「排队导致的重试」不走这里
    （见 stage_alignment 的 queueCaused），直接给时间线文案，不报增量数字。
    """
    if key_path is None or span_net is None:
        return None
    return round(span_net - key_path, 1)


def _stage_label(key, stage):
    """阶段标签：openLiBing 归类键（build/dt/check/oth）译成「构建/测试/检查/其他阶段」；
    未归类时用平台原生阶段名——名字自带「阶段」字样的原样引用（「后处理阶段」、「阶段_1」），
    其余加引号再补「阶段」（「default」阶段、「CI门禁」阶段），避免拼出「阶段_1阶段」「default阶段」。"""
    nm = KEY2NAME.get(key)
    if nm:
        return nm + "阶段"
    raw = str(stage or "").strip()
    if not raw:
        return "原生阶段"
    if raw.endswith("阶段") or not raw.isprintable():
        return raw
    return ("「%s」" % raw) if ("阶段" in raw) else ("「%s」阶段" % raw)


def _queue_retry_narr(stage_nm, retried, timeout_evidenced):
    """「资源排队导致的重试」单句：直白给出任务—入队—排队—执行的时间线，不报增量数字。
    timeout_evidenced=True（日志命中「排队超时」）时点名「排队超时」，否则只说「资源排队」。"""
    reason = "排队超时" if timeout_evidenced else "资源排队"
    names = [r["name"] for r in retried]
    span_txt = ("%s ~ %s" % (names[0], names[-1])) if len(names) > 1 else names[0]
    pends = sorted(r["pend"] for r in retried)
    durs = sorted(r["dur"] for r in retried)
    def rng(v):
        return str(v[0]) if v[0] == v[-1] else ("%s ~ %s" % (v[0], v[-1]))
    return ("%s %s 共 %d 个任务因%s被平台重试：重试任务于 %s 重新入队、排队 %s min，"
            "执行 %s min，属非业务耗时"
            % (stage_nm, span_txt, len(retried), reason, retried[0]["enq"], rng(pends), rng(durs)))


def stage_alignment(run_json, dev_keys, jobs=None, retry_ids=None, qto_ids=None):
    """原生阶段重试对齐（三平台统一口径）：以平台返回的原生阶段为单位，判定该阶段是否发生
    「任务被平台重新执行」的重试。不再按平台关键字子分组——openLiBing 侧按关键字归类的
    build / test / check 并非流水线真实阶段，据此判定会被误导，一律以前端抓到的原生阶段为准。

    四种触发，任一命中即判该阶段重试：
      ① 入队时间错开：同一原生阶段内某任务的入队时刻明显晚于该阶段最早入队时刻
         （>= STAGE_LATE_MIN），且该任务本身实质执行（dur >= RETRY_MIN_DUR）；
      ② 单任务阶段跨度错配：阶段内只有一个任务（按 openLibing 任务去重，父/子 job 算一个）时，
         阶段真实跨度远大于该任务自身「执行+等待」（>= STAGE_LATE_MIN）——多出来的时段是任务
         被重新放回队列的等待；
      ③ 日志重试记号：任务 job 日志里出现 >= 1 次 `[Manual Retry]`（次数即重试次数）；
      ④ 平台重试暂停记账：阶段 pause_time >= RETRY_MIN_DUR（平台为等重试而整体挂起该阶段）。
         各任务自身排队/执行都正常、也没有日志记号时，只有 pause_time 能暴露重试——它的时长
         就是重试等待，属纯非业务耗时，绝不能被当成流水线空闲。

    retry_ids: {任务 id: 重试次数}，取自已抓取的 job 日志（②③ 需要用真实阶段跨度 / 日志记号）。
    qto_ids: {任务 id}，job 日志中命中「排队超时」的任务——用于识别「本阶段的重试由资源排队
             （执行机不足）引起」，此类重试不给增量数字，改为直白的时间线文案。
    入队时刻取自 openLiBing 任务 startTime（job.startTime = 入队），按 jobName 映射到阶段内任务。
    """
    om = _ol_enq(jobs)
    retry_ids = retry_ids or {}
    qto_ids = qto_ids or set()
    # 仅 GitCode 落了 depends_on（作为识别同阶段串行/并行的原生依据），重试增量也只对 GitCode 测算
    is_gitcode = any("depends_on" in b for st in (run_json.get("stages") or [])
                     for b in (st.get("jobs") or []))
    # 本次 PR 的「执行总时长」= run 墙钟 − 平台重试暂停（平台页面同口径），作为重试增量的硬上限：
    # 单个阶段的重试增量不可能超过整条 PR 的业务执行时长。
    run_exec = None
    _rs, _re = epoch(run_json.get("start")), epoch(run_json.get("end"))
    if _rs and _re and _re > _rs:
        try:
            _rp = float(run_json.get("pause") or 0) / 60000.0
        except (TypeError, ValueError):
            _rp = 0.0
        run_exec = max(round((_re - _rs) / 60.0 - _rp, 1), 0.0)
    out = []
    for st in run_json.get("stages") or []:
        jl = st.get("jobs") or []
        # 「父 job（steps=0）→ 子 job（有步骤）」配对：子 job 仅取前面的父名，父 job 取紧随的子名
        parent, parent_of, child_of = None, {}, {}
        for b in jl:
            if b.get("steps"):
                parent_of[b.get("id")] = parent
                if parent:
                    child_of[parent] = b.get("name")
            else:
                parent = b.get("name")
        rows = []
        parent_job = None
        for b in jl:
            # 依赖声明（depends_on）挂在父 job（steps=0）上，子 job 自身无字段；故把父 job 的依赖
            # 一并带到子行，否则真正带日志的子 job 会漏掉「同阶段串行依赖」的判定。
            owner = b if not b.get("steps") else parent_job
            if not b.get("steps"):
                parent_job = b
            s, e = epoch(b.get("start_time")), epoch(b.get("end_time"))
            if s is None or e is None:
                continue
            if b.get("steps"):
                par = parent_of.get(b.get("id"))
                ol = ("%s/%s" % (par, b.get("name"))) if par else b.get("name")
            else:
                ch = child_of.get(b.get("name"))
                ol = ("%s/%s" % (b.get("name"), ch)) if ch else b.get("name")
            rows.append({"name": b.get("name"), "id": b.get("id"), "ol": ol,
                         "start": s, "end": e, "dur": round((e - s) / 60.0, 1),
                         "dep": (owner or {}).get("depends_on") or [],
                         "raw": b, "olRec": om.get(ol) or om.get(b.get("name"))})
        ent = [r for r in rows if r["olRec"]]
        if not ent:
            continue
        key = gc_stage_key(st.get("name"))
        ss, se = epoch(st.get("start_time")), epoch(st.get("end_time"))
        span = round((se - ss) / 60.0, 1) if (ss and se) else None
        pause_min = round((st.get("pause_time") or 0) / 60000.0, 1)
        # 阶段业务跨度 = 墙钟跨度 − 平台重试暂停：GitCode 页面显示的阶段时长就是这个口径，
        # 平台已把 pause 单独记账并从阶段时长里扣掉，重试增量必须基于它测算，否则会重复计入。
        span_net = (round(max(span - pause_min, 0.0), 1) if span is not None else None)
        # 整阶段按入队时刻判定：某任务明显晚于该阶段最早入队、且确有实质执行，才判重试
        e0 = min(r["olRec"]["enq"] for r in ent)
        # 同阶段内被显式声明依赖更早任务的「下游任务」，其晚入队是流水线串行编排的必然结果
        # （如 GitCode 联合阶段 `Buld and UT` 内 UT 声明 depends_on:["Build_arm"]，只是等上游跑完），
        # 不计入重试；但该阶段若本身带平台重试暂停（pause_time>0），说明确有重试，此时不豁免。
        names = {str(b.get("name")) for b in jl}
        paused = (st.get("pause_time") or 0) > 0

        def _serial_dep(r):
            return any(str(d) in names and str(d) != r["name"] for d in r["dep"])

        late = [r for r in ent
                if (r["olRec"]["enq"] - e0) / 60.0 >= STAGE_LATE_MIN
                and r["olRec"]["dur"] >= RETRY_MIN_DUR
                and not (_serial_dep(r) and not paused)]
        # 同一 openLibing 任务在原生阶段里以「父 job(steps=0)+子 job」两行出现（ol 相同），
        # 判定「阶段内只有一个任务」必须按 ol 去重后的任务数算，否则 GitCode 阶段永远被判成多任务。
        ent_u, seen_u = [], set()
        for r in ent:
            if r["ol"] in seen_u:
                continue
            seen_u.add(r["ol"])
            ent_u.append(r)
        top, basis, retried_rows = None, None, []
        if late:                                              # ① 入队时间错开
            retried_rows = list(late)
            top, basis = max(late, key=lambda r: r["olRec"]["enq"]), "wave"
        elif key and len(ent_u) == 1 and span_net is not None:  # ② 单任务阶段跨度错配
            r0 = ent_u[0]
            if span_net - (r0["olRec"]["pend"] + r0["olRec"]["dur"]) >= STAGE_LATE_MIN:
                top, basis, retried_rows = r0, "span", [r0]
        if top is None:                                       # ③ 日志重试记号
            marked = [r for r in ent if (retry_ids.get(str(r.get("id"))) or 0) > 0]
            if marked:
                retried_rows = list(marked)
                top, basis = max(marked, key=lambda r: retry_ids.get(str(r.get("id"))) or 0), "log"
        if top is None and pause_min >= RETRY_MIN_DUR:         # ④ 平台重试暂停记账
            # stage.pause_time 是平台「为等待重试而整体挂起该阶段」的直接记账（GitCode 阶段时长
            # 显示时也扣掉这部分）。它>0 就说明该阶段确有重试发生；即使各任务自身排队/执行都正常，
            # 这段暂停也是纯非业务耗时，不能当成流水线空闲。取阶段内最晚入队的任务作为重试落点。
            r0 = max(ent, key=lambda r: r["olRec"]["enq"])
            top, basis, retried_rows = r0, "pause", [r0]
        if top is None:
            continue
        pen = top["olRec"]
        # 重试次数取该阶段内任务的最大日志记号数（重试过的那个任务即代表本阶段的重试）
        n_retry = max([retry_ids.get(str(r.get("id"))) or 0 for r in ent] + [0])
        occ = round(pen["pend"] + pen["dur"], 1)
        # 被平台重试的任务清单：同一 openLibing 任务在原生阶段里以「父 job(steps=0)+子 job」两行
        # 出现（ol 相同），按 ol 去重；并行阶段可能有多个任务各自重试，逐个落盘供页面标注。
        retried, seen_ol = [], set()
        for r in sorted(retried_rows, key=lambda r: -(r["olRec"]["enq"])):
            if r["ol"] in seen_ol:
                continue
            seen_ol.add(r["ol"])
            rec = r["olRec"]
            retried.append({"name": r["name"], "olJob": r["ol"],
                            "enq": fmt_hm(rec["enq"]),
                            "pend": round(rec["pend"], 1), "dur": round(rec["dur"], 1)})
        # 是否「资源排队导致的重试」：首轮排队超时被平台重试（日志命中「排队超时」），或被重试
        # 任务自身排队就已超长（无日志佐证时的兜底）。命中则不给增量数字，改为时间线文案。
        qc_ev = bool(qto_ids and ({str(r.get("id")) for r in retried_rows} & qto_ids))
        qc = qc_ev or bool(retried and min(x["pend"] for x in retried) >= QUEUE_CAUSED_PEND_MIN)
        stage_nm = _stage_label(key, st.get("name"))
        # 关键路径基准（分钟）：并行 = max(等待+执行)，串行 = 依赖 DAG 最长链 Σ(等待+执行)。
        kp = _key_path_min(is_gitcode, rows, ent)
        out.append({"stage": st.get("name"), "key": key,
                    "span": span, "spanNet": span_net, "pauseMin": pause_min or None,
                    "waveSpan": round((max(r["end"] for r in rows) - e0) / 60.0, 1),
                    "occ": occ,
                    "retries": n_retry or None, "basis": basis,
                    "enqueue": fmt_hm(e0), "nLate": len(retried),
                    "delay": round((pen["enq"] - e0) / 60.0, 1),
                    "criticalPath": max(r["dur"] for r in rows),
                    # 关键路径基准（含等待）：与 deltaMin 严格自洽——spanNet − predMin = deltaMin
                    "predMin": kp,
                    "queueCaused": qc,
                    "queueNarr": _queue_retry_narr(stage_nm, retried, qc_ev) if qc else None,
                    # 增量统一口径：阶段业务时长（spanNet，已减去平台重试暂停）− 单次执行关键路径。
                    # 并行阶段关键路径 = max(执行+等待)，串行阶段 = 依赖 DAG 最长链路的 Σ(执行+等待)；
                    # 结果再以该 PR 的执行总时长封顶（增量不可能超过整条 PR 的业务时长）。
                    "deltaMin": (None if qc else
                                 _cap_delta(_retry_delta_min(kp, span_net), run_exec)),
                    "retried": retried,
                    "lateMax": {"name": top["name"], "olJob": top["ol"],
                                "enq": fmt_hm(pen["enq"]), "pend": round(pen["pend"], 1),
                                "dur": round(pen["dur"], 1)},
                    "nativeRetry": _native_retry(run_json, top),
                    "deviating": bool(key and key in dev_keys),
                    "needAi": bool(key and key in dev_keys)})
    return out


def stage_disp(run_json):
    """按 GitCode 阶段「显示时长」（span − pause）汇总各看板段时长，对齐 GitCode 页面口径。

    GitCode 页面显示的阶段时长 = 阶段起止跨度 − 该阶段平台重试暂停时长；流水线总时长同理。
    仅当「构建 / 测试 / 检查」三个耗时阶段都能清晰映射、且 run.json 带 pause 字段时才给出结果
    （clear=True）；阶段不清晰（缺阶段或缺 pause）时 clear=False，调用方回退旧的「关键路径」口径。
    """
    vals = {"build": 0.0, "dt": 0.0, "check": 0.0, "oth": 0.0}
    stages = []
    for st in run_json.get("stages") or []:
        ss, se = epoch(st.get("start_time")), epoch(st.get("end_time"))
        if ss is None or se is None:
            continue
        disp = max(round((se - ss) / 60.0 - (st.get("pause_time") or 0) / 60000.0, 1), 0.0)
        key = gc_stage_key(st.get("name"))
        stages.append({"name": st.get("name"), "key": key, "disp": disp})
        vals[key if key in vals else "oth"] += disp
    rs, re_ = epoch(run_json.get("start")), epoch(run_json.get("end"))
    total = round((re_ - rs) / 60.0 - (run_json.get("pause") or 0) / 60000.0, 1) if (rs and re_) else None
    clear = bool("pause" in run_json and any(s["key"] == "build" for s in stages)
                 and any(s["key"] == "dt" for s in stages) and any(s["key"] == "check" for s in stages))
    return {"build": round(vals["build"], 1), "dt": round(vals["dt"], 1),
            "check": round(vals["check"], 1), "oth": round(vals["oth"], 1),
            "total": total, "clear": clear, "stages": stages}


def flat_jobs(run_json):
    out = []
    for st in (run_json.get("stages") or []):
        for b in (st.get("jobs") or []):
            out.append({"stage": st.get("name"), "name": b.get("name"), "id": b.get("id"),
                        "steps": b.get("steps") or [], "cost": b.get("cost") or 0,
                        "start": b.get("start_time")})
    return out


def resolve_child(jobs, job_name):
    """看板 jobName → 可运行 job（带日志的那个）。

    GitCode：jobName 形如 `UT_inductor_03/JOB_UT` = 父名/子名，父 job steps=0，子 job 才有日志。
    GitHub：jobName 即 GitHub job 全名（含 `A / B`），与 API 返回的 job.name 完全一致，直接整名精确命中。
    """
    for b in jobs:
        if b["name"] == job_name and b.get("steps"):
            return b, b["name"]
    parent, _, child = job_name.partition("/")
    child = child or parent
    for i, b in enumerate(jobs):
        if b["name"] == parent:
            for c in jobs[i + 1:]:
                if c["name"] == child and c["steps"]:
                    return c, b["name"]
    cands = [b for b in jobs if b["name"] == parent or b["name"].startswith(parent) or parent.startswith(b["name"])]
    for cand in sorted(cands, key=lambda x: -len(x["name"])):
        idx = jobs.index(cand)
        for c in jobs[idx + 1:]:
            if c["name"] == child and c["steps"]:
                return c, cand["name"]
    for b in jobs:
        if b["name"] == child and b["steps"]:
            return b, parent
    return None, parent


STAGE_HINT = {"build": r"build", "check": r"codecheck|check", "dt": r"^ut\b|test"}


def fallback_select(run_json, key, n):
    """样本没带 per-job 数据时（jobs=null），按偏离阶段在 GitCode 侧挑耗时最长的可运行 job。"""
    hint = STAGE_HINT.get(key)
    if not hint:
        return []
    jobs = [b for b in flat_jobs(run_json) if b["steps"]]
    cand = [b for b in jobs if re.search(hint, str(b["stage"] or ""), re.I)]
    if not cand and key == "dt":
        cand = [b for b in jobs if re.search(r"job_ut|test", str(b["name"] or ""), re.I)]
    return sorted(cand, key=lambda x: -(x["cost"] or 0))[:n]


def run_node(a, timeout_s=360):
    last = None
    for attempt in range(3):
        try:
            p = subprocess.run(["node"] + a, cwd=ROOT, capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=timeout_s)
        except subprocess.TimeoutExpired:
            last = "node 进程超时(%ss)被终止" % timeout_s
            time.sleep(2.0 * (attempt + 1))
            continue
        if p.returncode == 0 and (p.stdout or "").find('"ok": false') < 0:
            return p.stdout or ""
        last = (p.stdout or "")[-400:] + (p.stderr or "")[-400:]
        time.sleep(2.0 * (attempt + 1))
    raise RuntimeError(last or "node 调用失败")


# 抓「非业务信号」所在的小日志（job 级日志：资源申请/镜像/action下载；短步骤：
# checkout/初始化 = git 拉取/子模块/依赖）+ **该 job 耗时最长的 1 个业务步骤**——
# 业务步骤头部会打印「本次改动文件 / CI 据此选定的用例集 / 构建编译单元」，
# 是耗时偏离最可解释的业务侧原因，取头部即可（max-mb 截断不影响头部证据）。
SHORT_STEPS = "checkout|初始化|Prepare"
# 基础设施阶段（资源/镜像/action 下载/git 拉取/子模块/依赖）只出现在这些步骤与 job 级日志里；
# 其余步骤（Compile/UT/冒烟）视为业务步骤，只取用例范围/规模。
INFRA_STEP_RE = re.compile(r"checkout|初始化|prepare|setup|download|oidc|auth|后处理|cleanup|install",
                           re.I)
DEEP = False


def ensure_logs(project, run_id, run_number, want_ids, platform="gitcode",
                pipeline_id=None, project_id=None):
    out_root = os.path.join(ROOT, "out", "logs")
    run_dir = os.path.join(out_root, project.replace("/", "_"), str(run_number))
    rj = os.path.join(run_dir, "run.json")
    if platform == "github":
        fetch_js, base = "tools/_gh_fetch.js", ["--repo", project, "--run", run_id]
    elif platform == "codearts":
        # CodeArts 日志走 openLiBing 已鉴权网关：需数字 projectId + pipelineId（非 repo 名）
        fetch_js = "tools/_ca_fetch.js"
        base = ["--repo", project, "--project", str(project_id),
                "--pipeline", str(pipeline_id), "--run", run_id]
    else:
        fetch_js, base = "tools/_gc_fetch.js", ["--project", project, "--run", run_id]
    if not os.path.exists(rj):
        run_node([fetch_js] + base + ["--jobs", "__none__", "--out", "out/logs", "--timeout", "25"])
    run_json = json.load(io.open(rj, encoding="utf-8"))
    have = set()
    logd = os.path.join(run_dir, "logs")
    for f in (os.listdir(logd) if os.path.isdir(logd) else []):
        m = re.search(r"__([0-9a-f]{32}|\d+)(?:__|\.)", f)
        if m:
            have.add(m.group(1))
    missing = [i for i in want_ids if str(i) not in have]
    if missing:
        ids = ",".join(str(i) for i in missing)
        if platform == "github":
            # GitHub 无 step 级日志接口，只抓 job 级；超时覆盖整段 body（大日志 + 网络抖动）
            run_node([fetch_js] + base + ["--jobs", ids, "--max-mb", "20",
                      "--timeout", "90", "--out", "out/logs"])
        elif platform == "codearts":
            # CodeArts 亦无 step 级接口：一个 job 一个 step，step 日志即整 job 生命周期流；
            # max-mb 放宽到 40 覆盖含构建 + 产物上传的大 job 日志
            run_node([fetch_js] + base + ["--jobs", ids, "--max-mb", "40",
                      "--timeout", "150", "--out", "out/logs"])
        else:
            run_node([fetch_js] + base + ["--jobs", ids, "--job-log", "--steps",
                      "--max-steps", "2" if DEEP else "1",
                      "--steps-name", SHORT_STEPS,
                      "--max-mb", "2", "--max-pages", "200",
                      "--timeout", "20", "--out", "out/logs"])
    return run_json, run_dir


def retry_ids_in(run_dir):
    """{jobId: 重试次数}，扫描该 run 已缓存的**全部** job 级日志。

    不局限于本次选中的任务：同一 run 历轮抓取的日志都会保留，重试记号往往落在
    未被选中的那个任务上，只统计选中任务会漏掉次数（退化成「发生重试」无次数）。
    """
    ids = {}
    logd = os.path.join(run_dir, "logs")
    for f in (os.listdir(logd) if os.path.isdir(logd) else []):
        m = JOBLOG_RE.search(f)
        if not m:
            continue
        jid = m.group(1)
        rc = retry_marks(rows_of(os.path.join(logd, f)))
        ids[jid] = max(ids.get(jid, 0), rc)
    return ids


def queue_timeout_ids(run_dir):
    """{任务 id}：job 级日志中出现「排队超时 / Queued timeout」的任务集合。

    命中即说明该任务的这轮执行是被「排队超时」判失败后重试的——重试由资源排队引起，
    不是任务自身失败重跑。与 `retry_ids_in` 一样扫全量已缓存 job 日志，不局限于选中任务。
    """
    ids = set()
    logd = os.path.join(run_dir, "logs")
    for f in (os.listdir(logd) if os.path.isdir(logd) else []):
        m = JOBLOG_RE.search(f)
        if not m:
            continue
        if any(r["ts"] and QUEUE_TIMEOUT.search(body(r["raw"]))
               for r in rows_of(os.path.join(logd, f))):
            ids.add(m.group(1))
    return ids


def collect_files(run_dir, job_id):
    d = os.path.join(run_dir, "logs")
    if not os.path.isdir(d):
        return None, []
    job_id = str(job_id)
    joblog = None
    steps = []
    for f in sorted(os.listdir(d)):
        full = os.path.join(d, f)
        if "__" + job_id + "." in f and f.endswith(".job.log"):
            joblog = full
        elif "__" + job_id + "__" in f and f.endswith(".step.log"):
            steps.append(full)
    # 「初始化步骤」step 日志与 job 级日志逐字节相同（同一份 runner 生命周期流），
    # 两者都解析会把资源申请/任务分配等阶段重复计一遍，故有 job 级日志时跳过它。
    if joblog:
        steps = [s for s in steps if "初始化步骤" not in os.path.basename(s)]
    return joblog, steps


def process_sample(sample, project, run_id, run_number, jobs_per_stage, dry, platform="gitcode",
                   pipeline_id=None, project_id=None):
    keys, ctx = deviating(sample)
    types = [KEY2TYPE[k] for k in keys if k in KEY2TYPE]
    sel = []
    by_type = {}
    for j in (sample.get("jobs") or []):
        by_type.setdefault(j.get("jobType"), []).append(j)
    for t in types:
        for j in sorted(by_type.get(t, []), key=lambda x: -(x.get("durationMinutes") or 0))[:jobs_per_stage]:
            sel.append(j["jobName"])
    # ⑦ 其他任务型（无阶段偏离）：耗时落在「其他」桶任务上，取该任务以读其步骤日志里的改动/用例范围
    oth = (ctx.get("other") or {}).get("top") or {}
    if oth.get("name"):
        sel.append(oth["name"])
    # 兜底：无任何阶段偏离时取耗时最长的任务，保证能取到业务侧范围证据
    if not sel:
        for j in sorted((sample.get("jobs") or []), key=lambda x: -(x.get("durationMinutes") or 0))[:jobs_per_stage]:
            sel.append(j["jobName"])
    seen = set()
    sel = [x for x in sel if not (x in seen or seen.add(x))]

    dev_names = [KEY2NAME[k] for k in keys]
    if oth.get("name") and "其他" not in dev_names:
        dev_names.append("其他")
    res = {"runId": run_id, "project": project, "runNumber": run_number,
           "deviatingStages": dev_names, "selected": sel, "jobs": [], "nonBusiness": []}
    if dry:
        return res
    run_json, run_dir = ensure_logs(project, run_id, run_number, [], platform, pipeline_id, project_id)   # 先确保 run.json
    # 真阶段重试对齐：用「入队时刻」（openLiBing startTime）找出被重新入队的重试阶段
    align = stage_alignment(run_json, set(keys), sample.get("jobs"))
    res["stageAlign"] = align
    res["stageDisp"] = stage_disp(run_json)   # GitCode 显示时长口径（阶段清晰时供页面/AI 对齐）
    res["runRetry"] = native_run_retry(run_json)      # 整条流水线级（GitHub Re-run）重试记号
    for a in align:
        ol = a["lateMax"].get("olJob")
        if ol and ol not in sel:
            sel.append(ol)
    jobs = flat_jobs(run_json)
    want = []
    for name in sel:
        c, pname = resolve_child(jobs, name)
        if c:
            want.append((name, pname, c))
    if not want:
        for k in keys:
            for c in fallback_select(run_json, k, jobs_per_stage):
                if not any(w[2]["id"] == c["id"] for w in want):
                    want.append((c["name"], c["name"], c))
        if want:
            res["selectedSource"] = "gitcode-stage-fallback"
    if not want:
        return res
    res["selected"] = [w[0] for w in want]
    run_json, run_dir = ensure_logs(project, run_id, run_number, [c["id"] for _, _, c in want], platform,
                                    pipeline_id, project_id)
    scope = None
    best_cases = None
    for name, pname, c in want:
        joblog, steps = collect_files(run_dir, c["id"])
        jrec = {"jobName": name, "parent": pname, "jobId": c["id"],
                "gitcodeCostMin": round((c.get("cost") or 0) / 60000.0, 1),
                "jobLog": None, "steps": [], "signals": [], "retryCount": 0}
        if joblog:
            m = mine_file(joblog, is_job_log=True, platform=platform)
            if m:
                jrec["jobLog"] = {"bytes": m["bytes"], "infra": m["infra"]}
                jrec["retryCount"] = m.get("retryCount") or 0
                jrec["signals"] += m["signals"]
                scope = merge_scope(scope, m.get("scope"))
        for sp in steps:
            m = mine_file(sp, infra=bool(INFRA_STEP_RE.search(os.path.basename(sp))), platform=platform)
            if not m:
                continue
            srec = {"file": os.path.basename(sp), "bytes": m["bytes"],
                    "cases": m["cases"], "phases": [p for p in m["infra"]["phases"]],
                    "errors": m["errors"], "failures": m["failures"]}
            jrec["steps"].append(srec)
            jrec["signals"] += m["signals"]
            scope = merge_scope(scope, m.get("scope"))
            if (m["cases"] or {}).get("count") and (
                    not best_cases or m["cases"]["count"] > best_cases["count"]):
                best_cases = m["cases"]
        res["jobs"].append(jrec)
    # 取到 job 日志后补一次真阶段对齐：把「日志重试记号」与「单任务阶段跨度错配」纳入，
    # 覆盖「阶段只挂一个任务但它被平台反复重放」这类入队时间错开查不到的样本。
    retry_ids = retry_ids_in(run_dir)
    for j in res["jobs"]:
        if j.get("jobId"):
            j["retryCount"] = max(j.get("retryCount") or 0, retry_ids.get(str(j["jobId"])) or 0)
    res["stageAlign"] = stage_alignment(run_json, set(keys), sample.get("jobs"), retry_ids,
                                        queue_timeout_ids(run_dir))
    for j in res["jobs"]:
        for s in j["signals"]:
            res["nonBusiness"].append(dict(s, job=j["jobName"]))
    if scope:
        res["scope"] = scope
        res["business"] = (gh_scope_text(scope, best_cases) if platform == "github"
                           else scope_text(scope, best_cases))
    res["conclusion"] = conclude(res["jobs"], res["nonBusiness"], res.get("stageAlign"),
                                 res.get("business"), res.get("runRetry"))
    return res


INFRA_KINDS = {"phase_slow", "gap_slow"}


def retry_text(a):
    """重试阶段单句：给出平台重试次数；GitCode 另附「重试多耗时」增量。
    增量口径 = 阶段业务时长（spanNet，已扣平台重试暂停）− 单次执行关键路径，并以该 PR 执行总时长
    封顶，故不会出现「增量大于 PR 执行时长」的自相矛盾。
    「排队导致的重试」直接给时间线文案（不给增量数字），避免把资源短缺错说成重试开销。
    仅有 pause_time 证据（无日志记号）时：不臆造重试次数，直说「因平台重试被暂停 N」，且说明该段
    暂停已从执行总时长里扣除（不能拿它当增量，否则同一段暂停会被算两遍）。"""
    if a.get("queueNarr"):
        return a["queueNarr"]
    nm = _stage_label(a.get("key"), a.get("stage"))
    d = a.get("deltaMin")
    if a.get("basis") == "pause" and not a.get("retries"):
        pm = a.get("pauseMin")
        ev = ("stage.pause_time 记账：平台为等重试整体挂起该阶段 %s，该段已从执行总时长中扣除"
              % _dur_text(pm)) if (pm and pm > 0) else "stage.pause_time 记账"
        dtail = ("，重试多耗时约 %s" % _dur_text(d)) if (d is not None and d > 0) else ""
        return ("%s因平台重试被暂停（%s）" % (nm, ev)) + dtail + "，属非业务耗时"
    core = ("%s被平台重试 %d 次" % (nm, a["retries"])) if a.get("retries") \
        else ("%s发生重试" % nm)
    dtail = ("，重试多耗时约 %s" % _dur_text(d)) if (d is not None and d > 0) else ""
    tail = "（%s 佐证）" % a["nativeRetry"] if a.get("nativeRetry") else ""
    return core + dtail + "，属非业务耗时" + tail


def retry_texts(align):
    """多条重试叙说（去重、保序）：多个原生阶段归到同一归类键时（如 GitHub 的
    extra-c-acc-test-16/2-npu-a3 都归「测试」），不重复同一句话。"""
    out = []
    for a in align or []:
        t = retry_text(a)
        if t and t not in out:
            out.append(t)
    return out


def conclude(jobs, nbs, align=None, biz=None, runretry=None):
    kinds = {n["kind"] for n in nbs}
    infra = [n for n in nbs if n["kind"] in INFRA_KINDS]
    # 不再以「该阶段自身是否偏离(deviating)」作闸：#707 / MindSpeed-MM #847 这类样本的各阶段
    # 自身耗时与排队均达标，但原生阶段真实跨度远大于其自身占用（span − 关键路径），多出来的
    # 时段本身就是重试产生的非业务耗时。若因 deviating=false 丢弃重试，结论会退化写成
    # 「中段空档」，把重试误判为流水线空闲。故凡 stage_alignment 检出的重试一律如实叙说。
    retry = list(align or [])
    parts = []
    if infra:
        parts.append("发现基础设施异常：" + "；".join(sorted({n["label"] for n in infra})))
    parts += retry_texts(retry)
    if runretry:
        parts.append(runretry + "，属非业务耗时")
    if parts:
        text = "；".join(parts)
        if biz:
            text += "；" + biz
        code = "infra_anomaly" if infra else ("run_retry" if (runretry and not retry) else "stage_retry")
        return {"code": code, "text": text, "needAi": any(a.get("needAi") for a in retry)}
    if biz:
        return {"code": "business_scope", "text": biz, "needAi": False}
    if kinds:
        return {"code": "business_only",
                "text": "未发现资源/下载/镜像类基础设施异常，耗时来自业务侧用例本身"}
    if not jobs:
        return {"code": "no_log", "text": "未取到日志"}
    return {"code": "clean", "text": "日志中未命中任何异常"}


# ---------------------------------------------------------------- main
def main():
    a = sys.argv[1:]
    def arg(f, d=None):
        return a[a.index(f) + 1] if f in a else d
    date = arg("--date")
    community = arg("--community")
    repo_name = arg("--repo-name")
    seqs = [int(x) for x in (arg("--sample-seq") or "").split(",") if x.strip()]
    only_all = "--all" in a
    dry = "--dry-run" in a
    jobs_per_stage = int(arg("--jobs-per-stage", "2"))
    if not date or not community:
        print("用法: python tools/log_rca.py --date <YYYY-MM-DD> --community <name> [--repo-name x] [--sample-seq 1,2] [--all]")
        sys.exit(1)
    ana_p = os.path.join(ROOT, "out", "analysis", date, community + ".json")
    arc_p = os.path.join(ROOT, "out", "archive", date, community + ".json")
    ana = json.load(io.open(ana_p, encoding="utf-8"))
    arc = json.load(io.open(arc_p, encoding="utf-8"))
    # 社区 → 数字 projectId（CodeArts 走 openLiBing 网关需数字项目号，非 repo 名）
    proj_by_comm = {}
    scope_p = os.path.join(ROOT, "out", "work", "step_1_scope.json")
    if os.path.exists(scope_p):
        sc = json.load(io.open(scope_p, encoding="utf-8"))
        for c in (sc.get("communities") or []) + (sc.get("targets") or []):
            if c.get("name") and c.get("projectId") is not None:
                proj_by_comm.setdefault(c["name"], c["projectId"])
    pmap = {}
    for rid, r in (arc.get("repos") or {}).items():
        url = r.get("repoUrl") or ""
        for run in (r.get("runs") or []):
            ident = run.get("identity") or {}
            plat = ident.get("platform") or ("github" if "github.com" in url else "gitcode")
            host = "https://github.com/" if plat == "github" else "https://gitcode.com/"
            proj = url.replace(host, "").replace(".git", "")
            pmap[ident.get("pipelineRunId")] = {"project": proj, "platform": plat,
                                                "runNumber": ident.get("runNumber"),
                                                "repoName": ident.get("repoName"),
                                                "pipelineId": ident.get("pipelineId"),
                                                "projectId": proj_by_comm.get(community)}
    n_done = 0
    for rid, r in (ana.get("repos") or {}).items():
        if repo_name and r.get("repo") != repo_name:
            continue
        for s in (r.get("samples") or []):
            cls = s.get("cls") or {}
            ctx = cls.get("ctx") or {}
            # 目标样本：执行/其他任务类偏离（②③⑤⑦）或排队偏离；① 纯排队与 ④ 正常无需日志取证
            target = (only_all or cls.get("needAi") or bool(ctx.get("pend_bad"))
                      or cls.get("code") in ("②", "③", "⑤", "⑦"))
            if seqs and s.get("seq") not in seqs:
                continue
            if not target:
                continue
            info = pmap.get(s.get("pipelineRunId"))
            if not info:
                print("!! run %s 在 archive 中找不到 project 映射，跳过" % s.get("pipelineRunId"))
                continue
            print("--- %s run%s(%s[%s]) 偏离阶段=%s" % (r.get("repo"), s["runNumber"], info["project"],
                                                    info["platform"],
                                                    [KEY2NAME[k] for k in deviating(s)[0]]))
            res = process_sample(s, info["project"], s["pipelineRunId"], info["runNumber"],
                                 jobs_per_stage, dry, info["platform"],
                                 info.get("pipelineId"), info.get("projectId"))
            res["generatedAt"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            cls["logRca"] = res
            s["cls"] = cls
            n_done += 1
            print("    选中 job: %s" % res["selected"])
            for a in res.get("stageAlign") or []:
                print("    [真阶段] %-14s 跨度%s min ｜ 重试%s 次（%s） ｜ 任务「%s」执行+等待 %s min%s"
                      % (a["stage"], a["span"], a.get("retries") or "?", a.get("basis"),
                         a["lateMax"]["name"], a.get("occ"),
                         "  ★偏离阶段需AI" if a.get("needAi") else ""))
            for nb in res["nonBusiness"]:
                print("    [非业务] %-22s %s | %s" % (nb["kind"], nb["label"], nb.get("detail", "")[:70]))
            if not res["nonBusiness"]:
                print("    [非业务] 未命中非业务异常")
            if res.get("business"):
                print("    [范围  ] %s" % res["business"])
            print("    结论: %s" % (res.get("conclusion") or {}).get("text"))
    if not dry:
        io.open(ana_p, "w", encoding="utf-8").write(json.dumps(ana, ensure_ascii=False, indent=1))
        print("\n已写回: %s  (共 %d 个样本)" % (ana_p, n_done))


if __name__ == "__main__":
    main()

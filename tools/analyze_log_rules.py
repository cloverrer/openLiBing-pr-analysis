# -*- coding: utf-8 -*-
"""GitCode 流水线日志规则命中器（只做取证，不做 AI 归因）。

已沉淀的日志事实（来自 Ascend/pytorch #8342 UT 步骤样本）：
  1. 行首 `[YYYY-MM-DD HH:MM:SS.mmm+08:00]` 是**日志落盘/刷盘时间**，不是事件真实发生时间；
     真正的执行时刻藏在消息体内的 UTC 内层时间戳（`[...+00:00]`、glog 的 `[W1123 ...]`）。
     因此输出被批量缓冲，会出现「大段静默 + 一次性涌出」的假空档。
  2. 用例执行器会先打印 `op ut files:` 及其后的文件清单，然后进入**静默批跑窗口**，
     跑完才打印 `***** Total result:`，随后逐条 `exec ut <path> (success|failed). [Ns]`。
     所以以 `op ut files:` 结尾的长空档 = 批量用例执行期（缓冲导致），不是空闲。
  3. 每条 `exec ut ... [Ns]` 自带**单用例文件耗时**，可直接定位慢文件，无需靠空档反推。
  4. `failed!`（无耗时）是批跑过程中的失败标记；`failed. [Ns]` 是结果汇总里的正式记录。
  5. `step_run_id` 取回的日志可能**串了多个 shell 步骤**（每个 `official_shell` 步骤都会打印一次
     `No shell specified, using platform default:`），跨步骤之间的调度空档必须单独识别、不得算作步骤内空档。

用法:
  python tools/analyze_log_rules.py <logfile> [...] [--gap 180] [--slow 120] [--top 8] [--json out.json]
"""
import io
import re
import sys
import json
from datetime import datetime, timedelta

OUTER_RE = re.compile(
    r"^\[(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,6}))?(?:[+-]\d{2}:?\d{2}| GMT[+-]\d{2}:\d{2})?\]\s?")
# GitHub Actions 日志前缀：`2026-11-21T21:05:18.7001292Z 内容`（ISO UTC，无方括号）。
# 每行都带该前缀，且时间戳为 UTC，解析后统一折算到 +08:00，与 GitCode 日志口径一致。
GH_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,9}))?Z\s?")
# CodeArts（华为云流水线）日志前缀：`[2026/11/22 20:34:08.899 GMT+08:00] 内容`。
# 日期用 `/` 分隔、时区带 `GMT` 前缀；按带内偏移折算到 +08:00，与 GitCode/GitHub 口径一致。
CA_RE = re.compile(
    r"^\[(\d{4})/(\d{2})/(\d{2})[ T](\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,9}))?\s*GMT([+-])(\d{2}):(\d{2})\]\s?")
# ANSI 颜色码：GitHub 日志大量使用（如 `\x1b[36;1m…\x1b[0m`），会破坏 `…$` 锚定的规则匹配
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
INNER_UTC_RE = re.compile(
    r"\[(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,9}))?\+00:00\]")
INNER_GLOG_RE = re.compile(r"\[([WEIF])(\d{2})(\d{2}) (\d{2}):(\d{2}):(\d{2})\.(\d{1,9})")
RUN_RE = re.compile(r"exec ut (\S+?) (success|failed)[.!](?:\s*\[([\d.]+)s\])?")
RUN_SUMMARY_RE = re.compile(r"exec ut (\S+?) (success|failed)\.\s*\[([\d.]+)s\]")
BATCH_START_RE = re.compile(r"^\s*op ut files:")
BATCH_END_RE = re.compile(r"^\s*\*+\s*Total result:")
STEP_BOUNDARY_RE = re.compile(r"^\s*No shell specified, using platform default")
BATCH_FAIL_MARK_RE = re.compile(r"exec ut \S+ failed!")
ERR_RE = re.compile(r"^\s*(?:\[[^\]]*\]\s*)?(Traceback|AssertionError|Error:|::error::|\w*Error\b)")
RETRY_RE = re.compile(r"\[Manual Retry\]|\bRetry\b|RETRY|重新执行|重跑")


def parse_outer(line):
    m = OUTER_RE.match(line)
    if m:
        y, mo, d, h, mi, s, frac = m.groups()
        micro = int((frac or "0").ljust(6, "0")[:6])
        try:
            return datetime(int(y), int(mo), int(d), int(h), int(mi), int(s), micro)
        except ValueError:
            return None
    m = GH_RE.match(line)
    if m:
        y, mo, d, h, mi, s, frac = m.groups()
        micro = int((frac or "0").ljust(6, "0")[:6])
        try:
            return (datetime(int(y), int(mo), int(d), int(h), int(mi), int(s), micro)
                    + timedelta(hours=8))
        except ValueError:
            return None
    m = CA_RE.match(line)
    if not m:
        return None
    y, mo, d, h, mi, s, frac, sign, oh, om = m.groups()
    micro = int((frac or "0").ljust(6, "0")[:6])
    try:
        dt = datetime(int(y), int(mo), int(d), int(h), int(mi), int(s), micro)
    except ValueError:
        return None
    off_min = (1 if sign == "+" else -1) * (int(oh) * 60 + int(om))
    # 带内偏移 → UTC → +08:00，与 GitCode/GitHub 口径一致
    return dt - timedelta(minutes=off_min) + timedelta(hours=8)


def parse_inner_utc(line, ref):
    m = INNER_UTC_RE.search(line)
    if not m:
        return None
    y, mo, d, h, mi, s, frac = m.groups()
    micro = int((frac or "0").ljust(6, "0")[:6])
    try:
        return datetime(int(y), int(mo), int(d), int(h), int(mi), int(s), micro) + timedelta(hours=8)
    except ValueError:
        return None


def parse_inner_glog(line, ref):
    m = INNER_GLOG_RE.search(line)
    if not m:
        return None
    lv, mo, d, h, mi, s, frac = m.groups()
    micro = int((frac or "0").ljust(6, "0")[:6])
    try:
        return datetime(ref.year, int(mo), int(d), int(h), int(mi), int(s), micro)
    except ValueError:
        return None


def body(line):
    for rx in (OUTER_RE, GH_RE, CA_RE):
        m = rx.match(line)
        if m:
            line = line[m.end():]
            break
    return ANSI_RE.sub("", line).rstrip()


def fmt_sec(sec):
    sec = int(round(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h:
        return "%dh%02dm%02ds" % (h, m, s)
    if m:
        return "%dm%02ds" % (m, s)
    return "%ds" % s


def analyze(path, gap_threshold, slow_threshold, top):
    raw = io.open(path, encoding="utf-8", errors="replace").read().split("\n")
    rows = []
    for i, ln in enumerate(raw):
        if not ln.strip():
            continue
        rows.append({"no": i + 1, "ts": parse_outer(ln), "raw": ln})

    stamped = [r for r in rows if r["ts"]]
    # 规则 0：按 shell 步骤边界切段，识别本文件实际覆盖了哪几个步骤
    boundary_nos = set()
    segments = []
    cur = None
    for r in rows:
        if STEP_BOUNDARY_RE.match(body(r["raw"])):
            if cur:
                segments.append(cur)
            cur = {"first_no": r["no"], "start": r["ts"], "last_no": r["no"], "end": r["ts"], "lines": 0}
            boundary_nos.add(r["no"])
        if cur:
            cur["last_no"] = r["no"]
            cur["lines"] += 1
            if r["ts"]:
                cur["end"] = r["ts"]
    if cur:
        segments.append(cur)

    out = {"file": path, "total_lines": len(raw), "stamped_lines": len(stamped),
           "segments": [{"lines": s["lines"],
                         "start": s["start"].strftime("%H:%M:%S") if s["start"] else None,
                         "end": s["end"].strftime("%H:%M:%S") if s["end"] else None,
                         "seconds": round((s["end"] - s["start"]).total_seconds(), 1) if (s["start"] and s["end"]) else None}
                        for s in segments],
           "gaps": [], "runs": [], "failures": [], "errors": [], "retries": [],
           "phase": {}, "verdict": None}
    if not stamped:
        return out

    out["span"] = {
        "start": stamped[0]["ts"].strftime("%m-%d %H:%M:%S"),
        "end": stamped[-1]["ts"].strftime("%m-%d %H:%M:%S"),
        "seconds": (stamped[-1]["ts"] - stamped[0]["ts"]).total_seconds(),
    }

    # 规则 1：长静默窗 + 归因（以窗口「末行」语义判定触发阶段）
    for k in range(1, len(stamped)):
        dt = (stamped[k]["ts"] - stamped[k - 1]["ts"]).total_seconds()
        if dt <= gap_threshold:
            continue
        prev_body = body(stamped[k - 1]["raw"])
        nxt_body = body(stamped[k]["raw"])
        inner = parse_inner_utc(nxt_body, stamped[k]["ts"]) or parse_inner_glog(nxt_body, stamped[k]["ts"])
        if STEP_BOUNDARY_RE.match(nxt_body):
            kind = "步骤边界(跨步骤调度)"
        elif BATCH_START_RE.match(prev_body):
            kind = "用例批跑静默(输出缓冲)"
        elif BATCH_FAIL_MARK_RE.search(prev_body):
            kind = "用例批跑静默(输出缓冲)"
        elif "Running" in prev_body:
            kind = "用例执行静默(输出缓冲)"
        else:
            kind = "未知静默"
        out["gaps"].append({
            "seconds": round(dt, 1), "human": fmt_sec(dt),
            "at": stamped[k - 1]["ts"].strftime("%H:%M:%S"),
            "prev_no": stamped[k - 1]["no"], "prev": prev_body[:120],
            "next_no": stamped[k]["no"], "next": nxt_body[:120],
            "kind": kind, "cross_segment": STEP_BOUNDARY_RE.match(nxt_body) is not None,
            "inner_resume": inner.strftime("%H:%M:%S") if inner else None,
        })
    out["gaps"].sort(key=lambda g: -g["seconds"])

    # 规则 2：阶段边界 + 批跑窗口（op ut files: -> Total result:）
    out["phase"] = {
        "op_ut_files": sum(1 for r in rows if BATCH_START_RE.match(body(r["raw"]))),
        "total_result": sum(1 for r in rows if BATCH_END_RE.match(body(r["raw"]))),
    }
    batch_windows = []
    bstart = None
    for r in rows:
        b = body(r["raw"])
        if BATCH_START_RE.match(b):
            bstart = r["ts"]
        elif BATCH_END_RE.match(b) and bstart and r["ts"]:
            batch_windows.append(round((r["ts"] - bstart).total_seconds(), 1))
            bstart = None
    out["phase"]["batch_windows"] = batch_windows

    # 规则 3：单用例文件耗时（以带 [Ns] 的汇总行为准）
    seen = {}
    for r in rows:
        b = body(r["raw"])
        m = RUN_RE.search(b)
        if not m:
            continue
        path_, status, sec = m.group(1), m.group(2), m.group(3)
        if sec is None:
            continue
        rec = seen.setdefault(path_, {"path": path_, "runs": []})
        rec["runs"].append({"status": status, "sec": float(sec),
                            "at": r["ts"].strftime("%H:%M:%S") if r["ts"] else None})
    runs = []
    for p, rec in seen.items():
        secs = [x["sec"] for x in rec["runs"]]
        runs.append({"path": p, "count": len(secs), "max_sec": max(secs),
                     "status": "failed" if any(x["status"] == "failed" for x in rec["runs"]) else "success"})
    runs.sort(key=lambda x: -x["max_sec"])
    out["runs"] = runs
    case_total_sec = round(sum(x["sec"] for rec in seen.values() for x in rec["runs"]), 1)
    case_max_sec = runs[0]["max_sec"] if runs else 0
    case_median_sec = sorted(x["max_sec"] for x in runs)[len(runs) // 2] if runs else 0
    batch_window_sec = round(sum(out["phase"]["batch_windows"]), 1)
    dominance = round(case_max_sec / case_total_sec, 3) if case_total_sec else 0
    fill_ratio = round(case_total_sec / batch_window_sec, 3) if batch_window_sec else 0
    out["cases"] = {"count": len(runs), "total_sec": case_total_sec, "max_sec": case_max_sec,
                    "median_sec": case_median_sec, "batch_window_sec": batch_window_sec,
                    "dominance": dominance, "fill_ratio": fill_ratio}

    # 规则 4：失败与错误
    for r in rows:
        b = body(r["raw"])
        m = re.search(r"exec ut (\S+?) failed!", b)
        if m:
            out["failures"].append({"path": m.group(1), "type": "batch_marker",
                                    "at": r["ts"].strftime("%H:%M:%S") if r["ts"] else None})
            continue
        if RUN_SUMMARY_RE.search(b) and "failed" in b:
            out["failures"].append({"path": RUN_SUMMARY_RE.search(b).group(1), "type": "summary",
                                    "at": r["ts"].strftime("%H:%M:%S") if r["ts"] else None})
    for r in rows:
        b = body(r["raw"])
        if ERR_RE.search(b) and not b.startswith("exec ut"):
            kind = ERR_RE.search(b).group(1)
            out["errors"].append({"kind": kind, "at": r["ts"].strftime("%H:%M:%S") if r["ts"] else None,
                                  "text": b[:160]})
    for r in rows:
        b = body(r["raw"])
        if RETRY_RE.search(b):
            out["retries"].append({"at": r["ts"].strftime("%H:%M:%S") if r["ts"] else None, "text": b[:160]})

    # 规则 5：判定
    #   核心经验：该执行器近乎「串行批跑」，墙时 ≈ Σ单用例耗时（fill_ratio ≈ 1）。
    #   若没有任何单用例占据主导（dominance 低），则慢的根因是「全量 Case 累计」，而非单点瓶颈。
    in_step_gaps = [g for g in out["gaps"] if not g["cross_segment"]]
    big_gap = in_step_gaps[0]["seconds"] if in_step_gaps else 0
    batch_gap = max([g["seconds"] for g in in_step_gaps if g["kind"].startswith("用例批跑")] or [0])
    if len(runs) >= 3 and fill_ratio >= 0.75 and dominance <= 0.35:
        verdict = {"kind": "batch_accumulate",
                   "reason": "无单点瓶颈：用例串行批跑，墙时≈Σ单用例耗时(填充率%.2f)，最长用例仅占%.0f%%"
                             % (fill_ratio, dominance * 100)}
    elif case_max_sec >= slow_threshold and dominance > 0.35:
        verdict = {"kind": "single_case", "reason": "存在单用例主导耗时(占%.0f%%, %.1fs)"
                                                    % (dominance * 100, case_max_sec), "worst": runs[0]}
    elif batch_gap >= gap_threshold:
        verdict = {"kind": "coarse_batch", "reason": "无单用例偏慢，耗时来自批量用例静默批跑窗口",
                   "window_sec": batch_gap}
    elif big_gap >= gap_threshold:
        verdict = {"kind": "unexplained_gap", "reason": "存在步骤内长停顿且非批跑静默，需进一步取证",
                   "window_sec": big_gap}
    else:
        verdict = {"kind": "no_slow_stage", "reason": "未发现显著慢阶段/慢用例"}
    verdict["dominance"] = dominance
    verdict["fill_ratio"] = fill_ratio
    verdict["in_step_max_gap"] = big_gap
    verdict["batch_window_sec"] = batch_gap
    verdict["suggest_precise_test"] = (verdict["kind"] in ("batch_accumulate", "coarse_batch"))
    out["verdict"] = verdict
    out["gaps"] = out["gaps"][:top]
    out["runs"] = runs[:top]
    out["errors"] = out["errors"][:12]
    return out


def print_report(o, gap_threshold):
    print("=" * 100)
    print("文件: %s" % o["file"])
    if not o.get("span"):
        print("  无带时间戳日志行（总行=%d）" % o["total_lines"])
        return
    s = o["span"]
    print("  行数: 带时间戳=%d / 总=%d   跨度: %s -> %s (%s)" % (
        o["stamped_lines"], o["total_lines"], s["start"], s["end"], fmt_sec(s["seconds"])))
    segs = o.get("segments") or []
    print("  覆盖 shell 步骤段: %d 段%s" % (len(segs), "  ⚠ 文件串了多步骤，跨步骤空档已剔除" if len(segs) > 1 else ""))
    for i, sg in enumerate(segs):
        print("    段%d: %s -> %s (%s) 行=%d" % (i + 1, sg["start"], sg["end"],
                                                 fmt_sec(sg["seconds"]) if sg["seconds"] else "-", sg["lines"]))
    print("  阶段标记: op ut files=%d  Total result=%d" % (
        o["phase"].get("op_ut_files", 0), o["phase"].get("total_result", 0)))
    print("  长静默窗(> %ss): %d 个" % (gap_threshold, len(o["gaps"])))
    for g in o["gaps"]:
        tag = " ⚠跨步骤" if g.get("cross_segment") else ""
        print("    GAP %-10s @%s  [%s]%s" % (g["human"], g["at"], g["kind"], tag))
        print("        末行[%d]: %s" % (g["prev_no"], g["prev"]))
        if g.get("inner_resume"):
            print("        续行[%d]: %s   (内层恢复时刻 %s)" % (g["next_no"], g["next"], g["inner_resume"]))
        else:
            print("        续行[%d]: %s" % (g["next_no"], g["next"]))
    print("  用例文件耗时 Top:")
    for r in o["runs"][:8]:
        flag = " FAIL" if r["status"] == "failed" else ""
        print("    %8.1fs  x%d  %s%s" % (r["max_sec"], r["count"], r["path"], flag))
    c = o["cases"]
    print("  用例规模: n=%d  Σ=%.1fs(%s)  max=%.1fs  p50=%.1fs  批跑窗=%.1fs  填充率=%.2f  单点占比=%.0f%%" % (
        c["count"], c["total_sec"], fmt_sec(c["total_sec"]), c["max_sec"], c["median_sec"],
        c["batch_window_sec"], c["fill_ratio"], c["dominance"] * 100))
    print("  失败: %d 条  错误行: %d 条  重试标记: %d 条" % (
        len(o["failures"]), len(o["errors"]), len(o["retries"])))
    for f in o["failures"][:6]:
        print("    FAIL[%s] %s @%s" % (f["type"], f["path"], f["at"]))
    for e in o["errors"][:6]:
        print("    ERR   %s: %s" % (e["kind"], e["text"]))
    v = o["verdict"]
    print("  判定: %s — %s" % (v["kind"], v["reason"]))
    print("       步骤内最大空档=%s  填充率=%.2f  单点占比=%.0f%%" % (
        fmt_sec(v["in_step_max_gap"]), v["fill_ratio"], v["dominance"] * 100))
    if v.get("suggest_precise_test"):
        print("  建议: 考虑精确测试、减少全量 Case 执行次数")


if __name__ == "__main__":
    args = sys.argv[1:]
    gap = 180.0
    slow = 120.0
    top = 8
    json_out = None
    files = []
    i = 0
    while i < len(args):
        if args[i] == "--gap":
            gap = float(args[i + 1]); i += 2
        elif args[i] == "--slow":
            slow = float(args[i + 1]); i += 2
        elif args[i] == "--top":
            top = int(args[i + 1]); i += 2
        elif args[i] == "--json":
            json_out = args[i + 1]; i += 2
        else:
            files.append(args[i]); i += 1
    if not files:
        print("用法: python tools/analyze_log_rules.py <logfile> [--gap 180] [--slow 120] [--top 8] [--json out.json]")
        sys.exit(1)
    results = []
    for f in files:
        o = analyze(f, gap, slow, top)
        results.append(o)
        print_report(o, gap)
    if json_out:
        io.open(json_out, "w", encoding="utf-8").write(json.dumps(results, ensure_ascii=False, indent=1))
        print("\nJSON 已写入: %s" % json_out)

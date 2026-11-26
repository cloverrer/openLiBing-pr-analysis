# -*- coding: utf-8 -*-
"""日志时间间隙分析：解析带时间戳的日志行，统计相邻行间隔，命中长空档/重试/异常关键字。

用法:
  python tools/analyze_log_gaps.py <logfile> [<logfile> ...] [--gap 180] [--show 8]
"""
import io
import re
import sys
from datetime import datetime, timedelta

TS_RE = re.compile(r"^\[(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,6}))?")
PREFIX_RE = re.compile(r"^\[[^\]]*\]\s?")
RETRY_RE = re.compile(r"\[Manual Retry\]|Retry|RETRY")
KEY_RE = re.compile(r"\b(ERROR|FAIL|FAILED|Killed|OOM|Timeout|timed out|TimeoutError|执行失败|超时)\b")


def parse_ts(line):
    m = TS_RE.match(line)
    if not m:
        return None
    y, mo, d, h, mi, s, frac = m.groups()
    micro = int((frac or "0").ljust(6, "0"))
    try:
        return datetime(int(y), int(mo), int(d), int(h), int(mi), int(s), micro)
    except ValueError:
        return None


def fmt(delta):
    sec = int(delta.total_seconds())
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h:
        return "%dh%02dm%02ds" % (h, m, s)
    if m:
        return "%dm%02ds" % (m, s)
    return "%ds" % s


def body(line):
    return PREFIX_RE.sub("", line).rstrip()[:160]


def analyze(path, gap_threshold=180.0, top=8):
    lines = io.open(path, encoding="utf-8", errors="replace").read().split("\n")
    stamped = []
    no_ts = 0
    for i, ln in enumerate(lines):
        t = parse_ts(ln)
        if t is None:
            if ln.strip():
                no_ts += 1
            continue
        stamped.append((i, t, ln))
    print("=" * 100)
    print("文件: %s" % path)
    if not stamped:
        print("  无带时间戳日志行（总行=%d）" % len(lines))
        return
    print("  带时间戳行=%d  无时间戳行=%d  总行=%d" % (len(stamped), no_ts, len(lines)))
    print("  时间范围: %s -> %s  跨度=%s" % (
        stamped[0][1].strftime("%m-%d %H:%M:%S"), stamped[-1][1].strftime("%m-%d %H:%M:%S"),
        fmt(stamped[-1][1] - stamped[0][1])))
    gaps = []
    for k in range(1, len(stamped)):
        dt = (stamped[k][1] - stamped[k - 1][1]).total_seconds()
        if dt > gap_threshold:
            gaps.append((dt, k - 1, k))
    gaps.sort(reverse=True)
    print("  长空档(> %ss): %d 个" % (gap_threshold, len(gaps)))
    for dt, a, b in gaps[:top]:
        print("    GAP %-10s  %s  ->  %s" % (
            fmt(timedelta(seconds=dt)),
            stamped[a][1].strftime("%H:%M:%S"),
            stamped[b][1].strftime("%H:%M:%S")))
        print("       末行[%d]: %s" % (stamped[a][0] + 1, body(stamped[a][2])))
        print("       续行[%d]: %s" % (stamped[b][0] + 1, body(stamped[b][2])))
    # 关键字命中
    hits = [ln for ln in lines if KEY_RE.search(ln)]
    retries = [ln for ln in lines if RETRY_RE.search(ln)]
    print("  关键字命中(ERROR/FAIL/超时等)=%d  重试标记=%d" % (len(hits), len(retries)))
    for ln in retries[:5]:
        print("    RETRY: %s" % body(ln))
    for ln in hits[:5]:
        print("    KEY: %s" % body(ln))


if __name__ == "__main__":
    args = sys.argv[1:]
    gap = 180.0
    top = 8
    files = []
    i = 0
    while i < len(args):
        if args[i] == "--gap":
            gap = float(args[i + 1]); i += 2
        elif args[i] == "--show":
            top = int(args[i + 1]); i += 2
        else:
            files.append(args[i]); i += 1
    if not files:
        print("用法: python tools/analyze_log_gaps.py <logfile> [--gap 180] [--show 8]")
        sys.exit(1)
    for f in files:
        analyze(f, gap, top)

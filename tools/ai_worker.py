# -*- coding: utf-8 -*-
"""AI 分析消费者驱动：轮询取件 + 生产结束哨兵。

与 orchestrate.py（生产者）配套，实现「池子有值就取件分析、生产结束就收尾、
当前池子消费完即停止等待」：
  · 生产者收尾时写 out/state/ai/<date>/_producer_done.json（见 orchestrate.mark_producer_done）；
  · 本脚本据此判定是否还应继续等待，供 AI 侧（agent / 外部驱动）循环取件。

单次判定（--next / --wait）：
  队列有 pending      → 输出该条目 JSON，退出码 0    (ready)
  无 pending 且有哨兵  → 输出 {"status":"done",…}，退出码 3   (全部完成，停止等待)
  无 pending 且无哨兵  → 输出 {"status":"waiting",…}，退出码 10 (生产未结束，继续等)
  --wait 轮询至超时    → 输出 {"status":"timeout",…}，退出码 2

用法：
  python tools/ai_worker.py --date 2026-11-27 --status
  python tools/ai_worker.py --date 2026-11-27 --next
  python tools/ai_worker.py --date 2026-11-27 --wait --poll 5 --timeout 1800
  python tools/ai_worker.py --date 2026-11-27 --mark-done   # 手动写收尾哨兵（局部运行/补写）
"""
import argparse
import datetime
import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
import ai_queue  # noqa: E402

RC_READY, RC_TIMEOUT, RC_DONE, RC_WAITING = 0, 2, 3, 10
SENTINEL = "_producer_done.json"


def _entries(day):
    return ai_queue.load(day).get("entries") or []


def counts(day):
    c = {"pending": 0, "done": 0, "failed": 0}
    for e in _entries(day):
        k = e.get("state") or "pending"
        c[k] = c.get(k, 0) + 1
    return c


def input_ready(day, e):
    """pending 条目的 AI 输入是否已装配：rebuild() 会预置条目，输入文件随取证完成才落盘。"""
    p = ai_queue.AI_DIR / day / (e.get("input") or "")
    return bool(e.get("input")) and p.is_file() and p.stat().st_size > 0


def next_pending(day):
    for e in _entries(day):
        if (e.get("state") or "pending") == "pending" and input_ready(day, e):
            return e
    return None


def producer_done(day):
    p = ai_queue.AI_DIR / day / SENTINEL
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return None


def snapshot(day):
    c = counts(day)
    pd = producer_done(day)
    ready = sum(1 for e in _entries(day)
                if (e.get("state") or "pending") == "pending" and input_ready(day, e))
    return {"date": day, "queue": c, "ready": ready, "total": sum(c.values()),
            "producerDone": bool(pd), "producer": pd}


def probe(day):
    """单次判定：(退出码, 负载)。"""
    e = next_pending(day)
    if e:
        return RC_READY, e
    snap = snapshot(day)
    if snap["producerDone"]:
        return RC_DONE, {"status": "done", "date": day, "queue": snap["queue"],
                         "failedCommunities": (snap["producer"] or {}).get("failed") or []}
    return RC_WAITING, {"status": "waiting", "date": day, "queue": snap["queue"]}


def mark_done(day, failed=None):
    d = ai_queue.AI_DIR / day
    d.mkdir(parents=True, exist_ok=True)
    doc = {"date": day,
           "finishedAt": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
           "communities": None, "ok": None, "failed": failed or [], "queued": None,
           "manual": True}
    p = d / SENTINEL
    tmp = d / (SENTINEL + ".tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(str(tmp), str(p))
    return p


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", required=True, help="分析日期 yyyy-mm-dd")
    ap.add_argument("--next", action="store_true", help="非阻塞取件一次")
    ap.add_argument("--wait", action="store_true", help="阻塞轮询：有件可取 / 生产结束 / 超时即返回")
    ap.add_argument("--status", action="store_true", help="打印队列与哨兵状态")
    ap.add_argument("--mark-done", action="store_true", help="手动写生产结束哨兵（局部运行或补写时用）")
    ap.add_argument("--poll", type=float, default=5.0, help="--wait 轮询间隔秒（默认 5）")
    ap.add_argument("--timeout", type=float, default=1800.0, help="--wait 总超时秒（默认 1800，0=不限）")
    a = ap.parse_args()

    if a.mark_done:
        p = mark_done(a.date)
        print("已写生产结束哨兵：%s" % p)
        return RC_DONE

    if a.status:
        print(json.dumps(snapshot(a.date), ensure_ascii=False, indent=1))
        return RC_READY

    if a.wait:
        t0 = time.time()
        while True:
            rc, payload = probe(a.date)
            if rc != RC_WAITING:
                print(json.dumps(payload, ensure_ascii=False))
                return rc
            if a.timeout and (time.time() - t0) >= a.timeout:
                print(json.dumps({"status": "timeout", "date": a.date,
                                  "queue": counts(a.date)}, ensure_ascii=False))
                return RC_TIMEOUT
            time.sleep(max(0.5, a.poll))

    rc, payload = probe(a.date)
    print(json.dumps(payload, ensure_ascii=False))
    return rc


if __name__ == "__main__":
    sys.exit(main())

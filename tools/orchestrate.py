# -*- coding: utf-8 -*-
"""第 2 段取证编排器：2 个取证 worker 并发取日志，逐仓入队等 AI 分析。

生产者-消费者：
  · 生产者（本脚本）：2 个 worker 从社区清单持续取任务 → `log_rca.py --date D --community C --all`；
    社区取证完成后，对其 needAi 的仓逐个 `ai_rca.py --input` 装配 AI 输入，按「一仓一条」写入队列。
  · 消费者（AI worker）：读队列逐仓分析，产出 result.json；再按「一个社区一次性写回」
    （`ai_rca.py --date D --community C --apply-community`）落回 out/analysis，防止单仓失败导致
    整个社区结果不可见。

并发安全：
  · GitCode / GitHub 社区：日志由 Node 直连平台 API（仅从 Chrome 读 cookie），可 2 并发。
  · CodeArts 社区：日志需在 openLiBing 页面上下文执行，多进程共用同一标签页会互相拖慢甚至挂起，
    故用全局锁串行；其仍与其它平台的社区并发。

用法：
  python tools/orchestrate.py --date 2026-11-26
  python tools/orchestrate.py --date 2026-11-26 --communities Ascend-CANN,vllm-ascend
  python tools/orchestrate.py --date 2026-11-26 --workers 2
  python tools/orchestrate.py --date 2026-11-26 --list            # 只列出将处理的社区
"""
import argparse
import concurrent.futures as cf
import datetime
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT))
from lib.paths import ANALYSIS_ROOT, ARCHIVE_ROOT, safe_name  # noqa: E402
import ai_queue  # noqa: E402

TARGET_CODES = ("②", "③", "⑤", "⑦")
_loglock = threading.Lock()
_ca_lock = threading.Lock()
_queue_lock = threading.Lock()


def log(msg):
    with _loglock:
        print("[%s] %s" % (datetime.datetime.now().strftime("%H:%M:%S"), msg), flush=True)


def target_count(doc):
    """doc 中「需日志取证」的样本数（对齐 log_rca 的目标样本口径）。"""
    n = 0
    for r in (doc.get("repos") or {}).values():
        for s in (r.get("samples") or []):
            cls = s.get("cls") or {}
            ctx = cls.get("ctx") or {}
            if cls.get("needAi") or ctx.get("pend_bad") or cls.get("code") in TARGET_CODES:
                n += 1
    return n


def needai_repos(doc):
    out = []
    for rid, r in (doc.get("repos") or {}).items():
        n = sum(1 for s in (r.get("samples") or []) if (s.get("cls") or {}).get("needAi"))
        if n:
            out.append((rid, r.get("repo"), n))
    return out


def pick_communities(day):
    d = ANALYSIS_ROOT / day
    out = []
    if not d.is_dir():
        return out
    for f in sorted(d.glob("*.json")):
        try:
            doc = json.loads(f.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            continue
        n = target_count(doc)
        if n:
            out.append((doc.get("community") or f.stem, n))
    return out


def community_platform(day, comm):
    f = ARCHIVE_ROOT / day / (comm + ".json")
    if not f.exists():
        return "gitcode"
    try:
        doc = json.loads(f.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return "gitcode"
    plats = set()
    for r in (doc.get("repos") or {}).values():
        for run in (r.get("runs") or []):
            p = (run.get("identity") or {}).get("platform")
            if p:
                plats.add(p)
    if "codearts" in plats:
        return "codearts"
    return sorted(plats)[0] if plats else "gitcode"


def run_log_rca(day, comm):
    cmd = [sys.executable, str(HERE / "log_rca.py"), "--date", day,
           "--community", comm, "--all"]
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    p = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def assemble_inputs(day, comm):
    """对该社区 needAi 的仓逐个装配 AI 输入，返回「一仓一条」的队列条目。"""
    ana = ANALYSIS_ROOT / day / (comm + ".json")
    if not ana.exists():
        return []
    doc = json.loads(ana.read_text(encoding="utf-8"))
    entries = []
    for rid, repo, n in needai_repos(doc):
        p = subprocess.run([sys.executable, str(HERE / "ai_rca.py"), "--date", day,
                            "--community", comm, "--repo-name", repo, "--input"],
                           cwd=str(ROOT), capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
        ok = p.returncode == 0
        entries.append({"community": comm, "repo": repo, "repoId": rid, "needAi": n,
                        "input": "%s_%s.input.json" % (safe_name(comm), safe_name(repo)),
                        "state": "pending" if ok else "failed"})
        log("    · 入队 %s/%s（needAi=%d）%s" % (comm, repo, n, "" if ok else " ← 输入装配失败"))
    return entries


def process(day, comm, n_target, platform):
    t0 = time.time()
    log("▶ 取证 %s（%s，目标样本 %d）…" % (comm, platform, n_target))
    if platform == "codearts":
        with _ca_lock:
            rc, out = run_log_rca(day, comm)
    else:
        rc, out = run_log_rca(day, comm)
    dt = time.time() - t0
    if rc != 0:
        log("✗ 取证失败 %s（exit=%d，耗时 %.1fs）" % (comm, rc, dt))
        for ln in out.strip().splitlines()[-8:]:
            log("   " + ln)
        return {"community": comm, "ok": False, "sec": dt, "queued": 0}
    entries = assemble_inputs(day, comm)
    with _queue_lock:
        ai_queue.upsert(day, entries)
    log("✓ 取证完成 %s（耗时 %.1fs，入队 %d 仓）" % (comm, dt, len(entries)))
    return {"community": comm, "ok": True, "sec": dt, "queued": len(entries)}


def mark_producer_done(day, results):
    """生产者收尾哨兵：告知 AI 消费者「本轮不会再往池子里加东西了」。

    消费者（tools/ai_worker.py）据此在队列清空后停止等待；无哨兵时只当作「生产仍在进行」。
    局部运行（--communities）不写，避免消费者对整日提前收尾。
    """
    d = ai_queue.AI_DIR / day
    d.mkdir(parents=True, exist_ok=True)
    doc = {
        "date": day,
        "finishedAt": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "communities": len(results),
        "ok": sum(1 for r in results if r["ok"]),
        "failed": sorted(r["community"] for r in results if not r["ok"]),
        "queued": sum(r["queued"] for r in results),
    }
    p = d / "_producer_done.json"
    tmp = d / "_producer_done.json.tmp"
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(str(tmp), str(p))
    return p


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", required=True, help="分析日期 yyyy-mm-dd")
    ap.add_argument("--communities", help="逗号分隔的社区名；缺省自动识别需取证的社区")
    ap.add_argument("--workers", type=int, default=2, help="取证 worker 数（默认 2）")
    ap.add_argument("--list", action="store_true", help="只列出将处理的社区，不执行")
    a = ap.parse_args()

    if a.communities:
        plan = [(c.strip(), None) for c in a.communities.split(",") if c.strip()]
    else:
        plan = pick_communities(a.date)

    if not plan:
        print("!! %s 下没有需要日志取证的社区（先跑采集段 step_4 规则定性）" % a.date)
        if not a.communities:
            print("   ✓ 生产结束哨兵已写：%s" % mark_producer_done(a.date, []).name)
        return 1

    print("== 取证编排 %s ｜ worker=%d ｜ 社区 %d 个 ==" % (a.date, a.workers, len(plan)))
    for name, n in plan:
        plat = community_platform(a.date, name)
        print("   · %-22s 平台=%-8s 目标样本=%s" % (name, plat, n if n is not None else "?"))
    if a.list:
        return 0

    # 预先重建队列（保留既有 failed 标记），保证「待 AI 分析」清单与 analysis 一致
    ai_queue.rebuild(a.date)

    t0 = time.time()
    results = []
    with cf.ThreadPoolExecutor(max_workers=max(1, a.workers)) as ex:
        futs = {}
        for name, n in plan:
            plat = community_platform(a.date, name)
            futs[ex.submit(process, a.date, name, n or 0, plat)] = name
        for fu in cf.as_completed(futs):
            results.append(fu.result())

    ok = sum(1 for r in results if r["ok"])
    queued = sum(r["queued"] for r in results)
    print("== 取证完成：成功 %d / %d，累计入队 %d 仓，总耗时 %.1fs ==" % (ok, len(results), queued, time.time() - t0))
    for r in sorted(results, key=lambda x: x["community"]):
        print("   %s %-22s %.1fs %s" % ("✓" if r["ok"] else "✗", r["community"], r["sec"],
                                        ("入队 %d 仓" % r["queued"]) if r["ok"] else "失败"))
    for r in results:
        if not r["ok"]:
            print("   !! 失败社区 %s 需重跑：python tools/orchestrate.py --date %s --communities %s"
                  % (r["community"], a.date, r["community"]))
    print("-- 队列：out/state/ai/%s/_queue.json（AI 侧读队列逐仓分析，社区级写回）" % a.date)
    if a.communities:
        print("   （--communities 局部运行：不写生产结束哨兵，避免消费者对整日提前收尾）")
    else:
        print("   ✓ 生产结束哨兵已写：%s（AI worker 池子清空后据此停止等待）"
              % mark_producer_done(a.date, results).name)
    return 0 if ok == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())

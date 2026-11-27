# -*- coding: utf-8 -*-
"""AI 分析队列：第 2 段取证产出的「待 AI 分析仓」工作清单（生产者-消费者解耦）。

产物：out/state/ai/<date>/_queue.json
  { "date": "...", "generatedAt": "...",
    "entries": [ {community, repo, repoId, needAi, input, state, updatedAt} ] }

state 语义：
  pending  取证完成、AI 输入已就绪，等待 AI 分析
  done     该仓 AI 结论已写回 out/analysis/<date>/<community>.json
  failed   输入装配或 AI 写回失败，需重试

入队粒度为「一个仓一条」，写回粒度为「一个社区一次性写回」（见 ai_rca.py --apply-community）。

用法：
  python tools/ai_queue.py --date 2026-11-26 --list
  python tools/ai_queue.py --date 2026-11-26 --next
  python tools/ai_queue.py --date 2026-11-26 --set --community C --repo R --state done
  python tools/ai_queue.py --date 2026-11-26 --rebuild
"""
import argparse
import datetime
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
from lib.paths import ANALYSIS_ROOT, STATE_DIR, safe_name  # noqa: E402

AI_DIR = STATE_DIR / "ai"


def _now():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def input_name(community, repo):
    return "%s_%s.input.json" % (safe_name(community), safe_name(repo))


def queue_path(day):
    d = AI_DIR / day
    d.mkdir(parents=True, exist_ok=True)
    return d / "_queue.json"


def load(day):
    p = queue_path(day)
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            pass
    return {"date": day, "generatedAt": _now(), "entries": []}


def save(day, doc):
    p = queue_path(day)
    doc["generatedAt"] = _now()
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(str(tmp), str(p))
    return p


def scan(day):
    """扫 out/analysis/<day> 得出「有 needAi 样本」的仓条目（state 依 aiSummary 推断）。"""
    out = []
    d = ANALYSIS_ROOT / day
    if not d.is_dir():
        return out
    for f in sorted(d.glob("*.json")):
        try:
            doc = json.loads(f.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            continue
        comm = doc.get("community") or f.stem
        for rid, r in (doc.get("repos") or {}).items():
            n = sum(1 for s in (r.get("samples") or []) if (s.get("cls") or {}).get("needAi"))
            if not n:
                continue
            out.append({"community": comm, "repo": r.get("repo"), "repoId": rid, "needAi": n,
                        "input": input_name(comm, r.get("repo")),
                        "state": "done" if r.get("aiSummary") else "pending"})
    return out


def upsert(day, new_entries):
    """按 (community, repo) 合并：已有条目保留自身状态（如 failed），扫描判为 done 时也随之置 done。"""
    doc = load(day)
    cur = {(e["community"], e["repo"]): e for e in doc.get("entries") or []}
    for e in new_entries:
        k = (e["community"], e["repo"])
        old = cur.get(k)
        if not old:
            e = dict(e, updatedAt=_now())
            cur[k] = e
            continue
        merged = dict(old)
        merged.update({kk: vv for kk, vv in e.items() if kk != "state"})
        if e.get("state") == "done":
            merged["state"] = "done"
        merged.setdefault("state", "pending")
        if merged["state"] != old.get("state"):
            merged["updatedAt"] = _now()
        cur[k] = merged
    doc["entries"] = sorted(cur.values(), key=lambda x: (x["community"], str(x.get("repo"))))
    save(day, doc)
    return doc["entries"]


def set_state(day, community, repo, state):
    doc = load(day)
    hit = False
    for e in doc.get("entries") or []:
        if e["community"] == community and e["repo"] == repo:
            e["state"] = state
            e["updatedAt"] = _now()
            hit = True
    if not hit:
        doc.setdefault("entries", []).append({
            "community": community, "repo": repo, "repoId": None, "needAi": None,
            "input": input_name(community, repo), "state": state, "updatedAt": _now()})
    save(day, doc)
    return hit


def rebuild(day):
    """从 analysis 全量重建；保留既有 failed 标记。"""
    old = {(e["community"], e["repo"]): e for e in (load(day).get("entries") or [])}
    fresh = scan(day)
    for e in fresh:
        prev = old.get((e["community"], e["repo"]))
        if prev and prev.get("state") == "failed" and e["state"] != "done":
            e["state"] = "failed"
    entries = sorted(fresh, key=lambda x: (x["community"], str(x.get("repo"))))
    doc = {"date": day, "generatedAt": _now(), "entries": entries}
    save(day, doc)
    return entries


def grouped(day):
    """按社区分组：{community: {"pending": n, "done": n, "failed": n, "repos": [entry...]}}"""
    g = {}
    for e in load(day).get("entries") or []:
        c = g.setdefault(e["community"], {"pending": 0, "done": 0, "failed": 0, "repos": []})
        c[e.get("state") or "pending"] = c.get(e.get("state") or "pending", 0) + 1
        c["repos"].append(e)
    return g


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", required=True, help="分析日期 yyyy-mm-dd")
    ap.add_argument("--list", action="store_true", help="按社区列出队列与进度")
    ap.add_argument("--next", action="store_true", help="打印下一个 pending 条目（JSON）")
    ap.add_argument("--set", action="store_true", help="设置某仓状态")
    ap.add_argument("--rebuild", action="store_true", help="从 analysis 全量重建队列")
    ap.add_argument("--community")
    ap.add_argument("--repo", "--repo-name", dest="repo")
    ap.add_argument("--state", choices=["pending", "done", "failed"])
    a = ap.parse_args()

    if a.rebuild:
        es = rebuild(a.date)
        print("已重建队列：%d 仓" % len(es))
        print("   路径 %s" % queue_path(a.date))
        return 0
    if a.set:
        if not (a.community and a.repo and a.state):
            sys.exit("!! --set 需要 --community / --repo / --state")
        existed = set_state(a.date, a.community, a.repo, a.state)
        print("已置 %s/%s = %s%s" % (a.community, a.repo, a.state, "" if existed else "（新增条目）"))
        return 0
    if a.next:
        for e in load(a.date).get("entries") or []:
            if (e.get("state") or "pending") == "pending":
                print(json.dumps(e, ensure_ascii=False))
                return 0
        print("队列无 pending 条目")
        return 0
    # 默认 --list
    g = grouped(a.date)
    if not g:
        print("队列为空：%s" % queue_path(a.date))
        return 0
    tot = {"pending": 0, "done": 0, "failed": 0}
    print("== AI 分析队列 %s ==" % a.date)
    for name in sorted(g):
        c = g[name]
        for k in tot:
            tot[k] += c[k]
        print("▶ %-22s pending %d / done %d / failed %d" % (name, c["pending"], c["done"], c["failed"]))
        for e in c["repos"]:
            print("     [%s] %s（needAi=%s）" % (e.get("state"), e.get("repo"), e.get("needAi")))
    print("-- 合计 pending %d / done %d / failed %d" % (tot["pending"], tot["done"], tot["failed"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())

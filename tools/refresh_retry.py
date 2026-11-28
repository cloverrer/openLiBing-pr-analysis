# -*- coding: utf-8 -*-
"""历史回填：用已缓存日志重算各样本的 stageAlign + 结论文案（离线，不触发抓取）。

背景：阶段重试判定新增了两类触发（日志 `[Manual Retry]` 记号、单任务阶段跨度错配），
历史归档里的 stageAlign 需要按新口径重算，页面才会显示「重试 N 次」的新文案。

用法：
  python tools/refresh_retry.py --dry-run      # 只打印将要变化的样本
  python tools/refresh_retry.py                # 就地写回 out/analysis/<date>/<community>.json
"""
import argparse
import glob
import io
import json
import os
import sys

sys.stdout.reconfigure(encoding="utf-8")
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import log_rca as L  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    n_files = n_hit = n_skip = 0
    for f in sorted(glob.glob(os.path.join(ROOT, "out", "analysis", "*", "*.json"))):
        date = os.path.basename(os.path.dirname(f))
        doc = json.load(io.open(f, encoding="utf-8"))
        changed = False
        for _rid, r in (doc.get("repos") or {}).items():
            for s in r.get("samples") or []:
                cls = s.get("cls") or {}
                lr = cls.get("logRca")
                if not lr or not lr.get("jobs"):
                    continue
                proj = (lr.get("project") or "").replace("/", "_")
                run_dir = os.path.join(ROOT, "out", "logs", proj, str(lr.get("runNumber")))
                if not os.path.isfile(os.path.join(run_dir, "run.json")):
                    n_skip += 1
                    continue
                run = json.load(io.open(os.path.join(run_dir, "run.json"), encoding="utf-8"))
                keys = L.deviating(s)[0]
                align = L.stage_alignment(run, set(keys), s.get("jobs"),
                                          L.retry_ids_in(run_dir), L.queue_timeout_ids(run_dir))
                concl = L.conclude(lr.get("jobs") or [], lr.get("nonBusiness") or [], align,
                                   lr.get("business"), lr.get("runRetry"))
                if align != (lr.get("stageAlign") or []) or concl != (lr.get("conclusion") or {}):
                    old = [a.get("stage") for a in (lr.get("stageAlign") or [])]
                    new = [a.get("stage") for a in align]
                    print("%s %-14s #%-6s align %s -> %s" % (date, doc.get("community"),
                                                             lr.get("runNumber"), old, new))
                    for a in align:
                        if a.get("deviating"):
                            print("        %s" % L.retry_text(a))
                    lr["stageAlign"] = align
                    lr["conclusion"] = concl
                    changed = True
                    n_hit += 1
        n_files += 1
        if changed and not args.dry_run:
            io.open(f, "w", encoding="utf-8").write(json.dumps(doc, ensure_ascii=False, indent=1))
    print("\n扫描 %d 个分析文件，命中变更 %d 个样本，跳过（无缓存日志）%d 个%s"
          % (n_files, n_hit, n_skip, "  [dry-run 未写回]" if args.dry_run else ""))


if __name__ == "__main__":
    main()

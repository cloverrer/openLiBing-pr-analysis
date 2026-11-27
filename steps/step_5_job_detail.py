# -*- coding: utf-8 -*-
"""第 5 步 采样样本的任务级明细取证（job 级等待 / 执行时长）。

数据源
------
POST /gateway/openlibing-ops/manage/common/detail
  category = ops-pr-pipeline-job-detail
  必填 pipelineRunId（不传 / 只传 repoId 一律 40001），**接口只支持按单个
  pipelineRunId 取，无法批量**；每次执行 = 一个 pipelineRunId = 一份任务清单。

jobType 取值域实测为 4 类：BUILD / CHECK / DT / OTHER。没有独立的「等待」类型——
等待体现在同一任务的 pendingMinutes（scheduleTime → startTime），
执行体现在 durationMinutes（startTime → endTime）。

范围
----
只取【前一日】归因产物里被采样的执行：读 out/analysis/<日期>/<社区>.json 的
repos[].samples[]（每仓 ≤5 条，即页面样本对比区展示的那些），不拉当日全部执行。

落盘
----
1) out/work/step_5_job_detail.json —— 接口原始返回（逐 run 完整记录，不删字段）
2) out/analysis/<日期>/<社区>.json —— 把精简后的任务明细挂到对应 sample.jobs
   （读取 → 合并 → 写回，幂等），供页面内联展示，无需二次请求。

用法
----
  python steps/step_5_job_detail.py                 # 在线取数并回写
  python steps/step_5_job_detail.py --offline       # 不打接口，用 out/work 缓存回写
"""
import argparse
import json
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))
from lib.cdp_exec import OUT_DIR, load_config, load_json, save_json, run_page_js  # noqa: E402
from lib.paths import ANALYSIS_ROOT  # noqa: E402
import analyze_repo_day as A  # noqa: E402

JOB_FIELDS = ("jobName", "jobType", "jobStatus", "durationMinutes",
              "pendingMinutes", "startTime", "endTime", "scheduleTime")


def resolve_day():
    """前一日；该日无归因产物则回退到 out/analysis 下的最大日期。"""
    days = sorted(p.name for p in ANALYSIS_ROOT.iterdir() if p.is_dir()) if ANALYSIS_ROOT.exists() else []
    if not days:
        return None
    yday = (date.today() - timedelta(days=1)).isoformat()
    return yday if yday in days else days[-1]


def load_scope():
    """社区 -> projectId；repoId -> repoUrl。"""
    p = OUT_DIR / "step_1_scope.json"
    if not p.exists():
        raise RuntimeError("缺少 out/work/step_1_scope.json，请先跑第 1 步")
    sc = load_json(p)
    pid = {c["name"]: c["projectId"] for c in sc.get("communities") or []}
    url = {}
    for c in sc.get("communities") or []:
        for r in c.get("repos") or []:
            url[int(r["repoId"])] = r.get("repoUrl") or ""
    return pid, url


def slim(recs):
    return [{k: r.get(k) for k in JOB_FIELDS} for r in recs]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--offline", action="store_true",
                    help="不请求接口，直接用 out/work/step_5_job_detail.json 缓存回写 sample.jobs")
    ap.add_argument("--date", help="指定某一天 yyyy-mm-dd（默认前一日；回填历史时逐天传入）")
    a = ap.parse_args()

    day = a.date or resolve_day()
    if not day:
        print("!! out/analysis 下无归因产物，请先跑第 4 步")
        return 1
    pid, repo_url = load_scope()

    files = sorted(ANALYSIS_ROOT.glob("%s/*.json" % day))
    if not files:
        print("!! 未找到 %s 的归因产物" % day)
        return 1

    runs, docs = [], []
    for f in files:
        doc = load_json(f)
        comm = doc.get("community") or f.stem
        if comm not in pid:
            print("!! 社区 %s 无 projectId，跳过" % comm)
            continue
        docs.append((comm, doc, f))
        for repo in doc["repos"].values():
            for s in repo.get("samples") or []:
                runs.append({
                    "key": "%s|%s|%s" % (comm, repo["repoId"], s["runNumber"]),
                    "projectId": pid[comm], "repoId": repo["repoId"],
                    "repoUrl": repo_url.get(int(repo["repoId"]), ""),
                    "pipelineRunId": s.get("pipelineRunId"),
                })

    if not runs:
        print("!! %s 的归因产物里没有采样样本" % day)
        return 1

    cache = OUT_DIR / "step_5_job_detail.json"
    if a.offline:
        if not cache.exists():
            print("!! 缺少缓存 %s，请先在线跑一次第 5 步" % cache)
            return 1
        res = load_json(cache)
        print("== 离线模式：复用缓存 %s" % cache)
    else:
        cfg = load_config()
        col = cfg.get("collect") or {}
        res = run_page_js("step_5_job_detail.js", {
            "startDate": day, "endDate": day, "runs": runs,
            "pageSize": 200, "conc": int(col.get("request_concurrency") or 5),
            "delay": int(col.get("request_delay_ms") or 250),
            "maxTry": int(col.get("retry_times") or 3),
            "retryBackoffMs": col.get("retry_backoff_ms") or [1000, 2000],
        }, "step_5_job_detail.json", cfg, label="step6-job-detail")

    # ---- 写回分析产物：sample.jobs ----
    got = res.get("runs") or {}
    ok = fail = 0
    n_jobs = 0
    n_retry = 0
    fails = []
    for comm, doc, f in docs:
        for repo in doc["repos"].values():
            for s in repo.get("samples") or []:
                key = "%s|%s|%s" % (comm, repo["repoId"], s["runNumber"])
                rec = got.get(key)
                if rec and rec.get("code") == 200:
                    s["jobs"] = slim(rec["data"]["records"])
                    ok += 1
                    n_jobs += len(s["jobs"])
                else:
                    s["jobs"] = []
                    fail += 1
                    fails.append((key, (rec or {}).get("error") or ("code=" + str((rec or {}).get("code")))))
            # 任务级复核：⑤（指标外耗时显著）中实为「其他」桶任务主导的改判为 ⑦（规则结案）
            n_retry += A.apply_task_review(repo)
        doc["jobDetail"] = {"source": "ops-pr-pipeline-job-detail", "fetchedAt": day,
                            "note": "逐 pipelineRunId 取证的任务级等待/执行时长，字段见 jobName/jobType/pendingMinutes/durationMinutes"}
        save_json(f, doc)

    # ---- 自检 ----
    print("== 第 5 步：采样样本任务级明细（%s）" % day)
    print("   归因产物 %d 个社区 | 请求 %d 条 | 成功 %d | 失败 %d | 任务合计 %d"
          % (len(docs), len(runs), ok, fail, n_jobs))
    print("   任务级复核：%d 条样本由 ⑤ 改判为 ⑦（规则结案，不再送 AI）" % n_retry)
    for c, d, _ in docs:
        n = sum(len(r.get("samples") or []) for r in d["repos"].values())
        j = sum(len(s.get("jobs") or []) for r in d["repos"].values() for s in (r.get("samples") or []))
        print("   %-20s 样本 %3d  任务 %4d" % (c, n, j))
    if fails:
        print("   失败明细（前 5）:")
        for k, e in fails[:5]:
            print("     %s -> %s" % (k, e))
    # 抽一条样本对账：任务级求和 vs 流水线执行时长（验证并行度）
    for _, d, _ in docs:
        for repo in d["repos"].values():
            for s in repo.get("samples") or []:
                if s.get("jobs"):
                    sd = sum((x.get("durationMinutes") or 0) for x in s["jobs"])
                    sp = sum((x.get("pendingMinutes") or 0) for x in s["jobs"])
                    print("   示例 %s #%s: 任务 %d 个, Σ执行 %.1f min, Σ排队 %.1f min, 流水线 %.1f min"
                          % (repo["repo"], s["runNumber"], len(s["jobs"]), sd, sp, s.get("duration") or 0))
                    return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())

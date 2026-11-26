# -*- coding: utf-8 -*-
"""第 2 步 逐仓流水线执行明细（支持增量采集）。

直接以第 1 步「仓明细」(category=ops-repo-detail，即看板口径) 的仓清单为范围，
逐仓传 projectId + repoId 拉该仓在区间内的全部流水线执行明细
(category=ops-pr-pipeline-run-detail，看板「PR 执行时长」页口径)。

增量采集（config.cache.enabled=true 且本次未加 --fresh）：
  以 state/cache/collection.json 记录的「已采集截止日 collectedEnd」为准，本次只请求
  [collectedEnd+1, 请求截止日]；区间内没有新日期时直接跳过请求（skipped=true）。
  历史归档由第 4 步按「只重写本次采集区间」的方式保留，不重复拉取。
  需要回溯补更早历史（请求区间早于 collectedEnd）时用 --fresh 走全量重取。
  state 缺失时以现有归档的最大日期作为 collectedEnd 兜底，避免首次升级即全量重拉。

口径要点：
- 粒度为「流水线执行」而非 PR：同一 PR 可触发多次流水线重跑，各算一条；
- 日期取【流水线开始时间 startTime】，与看板一致；
- pipelineStatus 默认 'true'（= 成功执行 COMPLETED），与看板默认口径一致，
  可在 config.collect.run_pipeline_status 调整（'false'=失败，''=全部）；
- projectId 必填（接口缺失时返回 40001），由第 1 步社区清单带出。
"""
import json
import sys
import time
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from lib.cdp_exec import (OUT_DIR, load_config, load_json, normalize_date_range,
                          run_page_js, save_json)
from lib.paths import STATE_DIR, doc, iter_archive_days
from lib.run_metrics import RUN_IDENTITY, extract_metrics, pick_identity

DEFAULT_STATE = STATE_DIR / "cache" / "collection.json"


def _state_path(cfg):
    """增量状态文件路径：config.cache.path 优先（相对 state/），否则 state/cache/collection.json。"""
    p = str((cfg.get("cache") or {}).get("path") or "").strip()
    return (STATE_DIR / p) if p else DEFAULT_STATE


def _load_state(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _archived_max_day():
    days = [d for d, _ in iter_archive_days()]
    return max(days) if days else None


def resolve_incremental(start, end, cfg):
    """算出本次实际要请求的日期区间。

    返回 (fetch_start, fetch_end, enabled, prev_end)；fetch_start=None 表示无新增日期。
    """
    cache = cfg.get("cache") or {}
    enabled = bool(cache.get("enabled"))
    prev_end = None
    if enabled:
        prev_end = (_load_state(_state_path(cfg)).get("collectedEnd")
                    or _archived_max_day())
    if not enabled or not prev_end:
        return start, end, enabled, prev_end
    if prev_end >= end:
        return None, None, enabled, prev_end
    if prev_end >= start:
        nxt = (date.fromisoformat(prev_end) + timedelta(days=1)).isoformat()
        return nxt, end, enabled, prev_end
    return start, end, enabled, prev_end


def _fetch_pass(repos_meta, pstatus, fetch_start, fetch_end, col, cfg, out_name, label,
                delay_ms=None, conc=None):
    """跑一轮逐仓取数，返回 (key -> resp, key -> 仓元信息)。

    WAF 限流/会话抖动会让部分仓返回 401 空响应，故失败仓可由上层再跑若干轮补采，
    不需要整批重拉（整批重拉会放大请求量、更容易触发限流踢出登录态）。
    """
    params_repos, keyed = [], {}
    for i, it in enumerate(repos_meta):
        key = "r%d" % i
        params_repos.append({"key": key, "projectId": it["projectId"], "repoId": it["repoId"],
                             "repoUrl": it.get("repoUrl") or ""})
        keyed[key] = it
    params = {
        "startDate": fetch_start, "endDate": fetch_end,
        "pageSize": int(col.get("run_page_size", 100)),
        "pipelineStatus": pstatus,
        "repos": params_repos,
        "conc": conc if conc is not None else int(col.get("request_concurrency", 1)),
        "delay": delay_ms if delay_ms is not None else int(col.get("request_delay_ms", 2000)),
        "maxTry": int(col.get("retry_times", 5)),
        "retryBackoffMs": col.get("retry_backoff_ms") or [1500, 2500, 4000, 6000],
    }
    res = run_page_js("step_2_repo_runs.js", params, out_name, cfg, label=label)
    return res.get("runs") or {}, keyed


def _parse(keyed, runs_map):
    """把一轮响应解析成 (成功仓数据, 失败仓元信息列表)。"""
    ok_repos, bad = [], []
    for key, it in keyed.items():
        resp = runs_map.get(key) or {}
        if resp.get("code") != 200:
            bad.append({"community": it["community"], "repo": it["repo"],
                        "repoId": it.get("repoId"),
                        "error": resp.get("error") or ("code=%s" % resp.get("code"))})
            continue
        records = ((resp.get("data") or {}).get("records")) or []
        runs = [{"runNumber": row.get("runNumber"),
                 "metrics": extract_metrics(row),
                 "identity": pick_identity(row, RUN_IDENTITY),
                 "raw": row} for row in records]
        ok_repos.append({
            "community": it["community"], "projectId": it.get("projectId"),
            "repo": it["repo"], "repoId": it["repoId"],
            "repoUrl": it.get("repoUrl"), "platform": it.get("platform"),
            "runCount": len(runs), "runs": runs,
        })
    return ok_repos, bad


def main():
    cfg = load_config()
    col = cfg.get("collect") or {}
    start, end = normalize_date_range(cfg)

    src = OUT_DIR / "step_1_scope.json"
    if not src.exists():
        print("!! 缺少 step_1_scope.json，请先跑第 1 步")
        return 1
    s1 = load_json(src)
    repos = []
    for c in s1.get("communities") or []:
        for r in c.get("repos") or []:
            repos.append({
                "community": c.get("name"), "projectId": c.get("projectId"),
                "repo": r.get("repo"), "repoId": r.get("repoId"),
                "repoUrl": r.get("repoUrl"), "platform": r.get("platform"),
            })
    if not repos:
        print("!! 第 1 步目标仓为空，无需逐仓采集")
        return 0

    pstatus = str(col.get("run_pipeline_status", "true"))
    fetch_start, fetch_end, incr, prev_end = resolve_incremental(start, end, cfg)

    if fetch_start is None:
        print("== 第 2 步：增量采集 —— 无新增日期（已采集至 %s，本次请求 %s ~ %s），跳过请求"
              % (prev_end, start, end))
        save_json(OUT_DIR / "step_2_repo_runs.json", {
            "_doc": doc("step_2_repo_runs", range="%s ~ %s" % (start, end)),
            "startDate": None, "endDate": None,
            "pipelineStatus": pstatus, "repos": [], "failures": [], "skipped": True,
            "incremental": {"enabled": incr, "prevEnd": prev_end,
                            "requested": {"start": start, "end": end}},
            "counts": {"repos": 0, "runs": 0, "failures": 0},
        })
        return 0

    # 请求键只用位置：存在同名仓（不同 repoId，如 Ascend/MindSpeed-Ops 与
    # ComputingActionTest/MindSpeed-Ops），若按「社区||仓名」做键会互相覆盖、并被重复计数
    runs_map, keyed = _fetch_pass(repos, pstatus, fetch_start, fetch_end, col, cfg,
                                  "step_2_repo_runs.raw.json", "step2")
    out_repos, failures = _parse(keyed, runs_map)

    # 失败仓补采：仅对失败仓追加若干轮（间隔递增、请求更慢），避免整批重拉放大流量
    rounds = int(col.get("retry_rounds", 3))
    round_wait = int(col.get("retry_round_wait_ms", 20000))
    for r in range(1, rounds + 1):
        if not failures:
            break
        failed_ids = set(f["repoId"] for f in failures)
        retry_meta = [it for it in repos if it.get("repoId") in failed_ids]
        print("== 第 2 步：第 %d 轮补采 %d 个失败仓（等待 %d ms 后开始）"
              % (r, len(retry_meta), round_wait))
        time.sleep(round_wait / 1000.0)
        rmap, keyed2 = _fetch_pass(retry_meta, pstatus, fetch_start, fetch_end, col, cfg,
                                   "step_2_repo_runs.retry%d.raw.json" % r,
                                   "step2-retry%d" % r, delay_ms=3000, conc=1)
        ok2, failures = _parse(keyed2, rmap)
        out_repos.extend(ok2)

    out = {
        "_doc": doc("step_2_repo_runs", range="%s ~ %s" % (fetch_start, fetch_end)),
        "startDate": fetch_start, "endDate": fetch_end,
        "pipelineStatus": pstatus,
        "incremental": {"enabled": incr, "prevEnd": prev_end},
        "repos": out_repos, "failures": failures,
        "counts": {"repos": len(out_repos),
                   "runs": sum(r["runCount"] for r in out_repos),
                   "failures": len(failures)},
    }
    save_json(OUT_DIR / "step_2_repo_runs.json", out)

    # 记录已采集截止日，供下次增量使用（失败仓不阻断：日期级游标按请求区间推进）
    if incr:
        state_path = _state_path(cfg)
        st = _load_state(state_path)
        st["collectedEnd"] = max([d for d in (st.get("collectedEnd"), fetch_end) if d])
        st["lastRun"] = {"start": fetch_start, "end": fetch_end,
                         "repos": out["counts"]["repos"], "runs": out["counts"]["runs"],
                         "at": out["_doc"].get("generatedAt")}
        save_json(state_path, st)

    print("== 第 2 步：%s采集 %s ~ %s，仓 %d 个、流水线执行 %d 条（pipelineStatus=%s，失败 %d 个仓）"
          % ("增量" if incr else "全量", fetch_start, fetch_end,
             out["counts"]["repos"], out["counts"]["runs"], pstatus, len(failures)))
    for r in out_repos:
        print("   + %s/%s  执行 %d 条" % (r["community"], r["repo"], r["runCount"]))
    for f in failures:
        print("   !! %s/%s 拉取失败: %s" % (f["community"], f["repo"], f["error"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())

# -*- coding: utf-8 -*-
"""第 1 步 采集范围圈定：产品清单（T1 一级汇总）→ 目标产品与 projectId。"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from lib.cdp_exec import (OUT_DIR, load_config, normalize_date_range,
                          run_page_js, save_json)
from lib.paths import doc


def main():
    cfg = load_config()
    start, end = normalize_date_range(cfg)
    tgt = cfg.get("target") or {}
    col = cfg.get("collect") or {}

    params = {
        "startDate": start, "endDate": end,
        "t1PageSize": int(col.get("t1_page_size", 100)),
        "onlyProducts": tgt.get("products") or [],
        "excludeProducts": tgt.get("exclude") or [],
        "repoPageSize": int(col.get("repo_page_size", 100)),
        "delay": int(col.get("request_delay_ms", 250)),
        "maxTry": int(col.get("retry_times", 3)),
        "retryBackoffMs": col.get("retry_backoff_ms") or [1000, 2000],
    }
    res = run_page_js("step_1_scope.js", params, "step_1_scope.raw.json", cfg, label="step1")

    repos_by = res.get("reposByCommunity") or {}
    th_cfg = cfg.get("community_thresholds") or {}
    default_min = (th_cfg.get("default") or {}).get("total_min")
    overrides = th_cfg.get("overrides") or {}
    communities, empty_communities = [], []
    for p in res.get("targets") or []:
        repos = repos_by.get(p.get("name")) or []
        # 超阈值优先级：接口 targetMinutes（看板当前组件阈值）> config overrides > default
        tgt = p.get("targetMinutes")
        if tgt is None:
            tgt = overrides.get(p.get("name"), default_min)
        item = {
            "name": p.get("name"), "projectId": p.get("projectId"),
            "targetMinutes": p.get("targetMinutes"), "thresholdMin": tgt,
            "repoCount": len(repos), "repos": repos,
        }
        (communities if repos else empty_communities).append(item)
    n_repos = sum(c["repoCount"] for c in communities)
    all_products = res.get("allProducts") or []

    out = {
        "_doc": doc("step_1_scope", range="%s ~ %s" % (start, end)),
        "startDate": start, "endDate": end,
        "allProducts": all_products,
        "targets": res.get("targets") or [],
        "communities": communities,
        "thresholds": {c["name"]: c["thresholdMin"] for c in communities},
        "emptyCommunities": empty_communities,
        "repoFailures": res.get("repoFailures") or [],
        "counts": {"communities": len(communities), "repos": n_repos,
                   "emptyCommunities": len(empty_communities), "products": len(all_products)},
    }
    save_json(OUT_DIR / "step_1_scope.json", out)

    print("== 第 1 步：有效社区 %d 个（空社区 %d 个 / 全量产品 %d），仓合计 %d 个，取仓失败 %d 个（区间 %s ~ %s）"
          % (len(communities), len(empty_communities), len(all_products), n_repos,
             len(out["repoFailures"]), start, end))
    for c in communities:
        print("   - %s (projectId=%s) 仓 %d 个，阈值 %s min"
              % (c["name"], c["projectId"], c["repoCount"], c["thresholdMin"]))
    for c in empty_communities:
        print("   - %s (projectId=%s) 仓 0 个 → 已剔除" % (c["name"], c["projectId"]))
    for f in out["repoFailures"]:
        print("   !! %s 取仓失败: %s" % (f.get("community"), f.get("error")))


if __name__ == "__main__":
    sys.exit(main())

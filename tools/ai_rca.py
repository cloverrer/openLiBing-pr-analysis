# -*- coding: utf-8 -*-
"""AI 根因分析：输入装配 + 结论写回（对齐「脚本出输入、AI 只写结论」的既有模式）。

与本仓 log_rca.py 的关系：
  log_rca.py   → 用规则从日志里挖「非业务证据」（重试 / 用例范围 / 非业务阶段耗时）写回 cls.logRca
  本脚本       → 把「logRca 证据 + 规则结论(cls.points) + 任务明细」拼成 AI 输入；AI 整合后写回
                 cls.ai（单样本逐点整合结论）与 repo.aiSummary（跨样本：共性分点 + 个别 + 建议）

AI 输入 = 日志证据（含 阶段/job/checkout 内容）+ 规则结论 + 任务明细，
并按仓把当日全部样本打包成一次「跨样本共性汇总」的输入。

输出结构（AI 结论文件）：
  {
    "samples": [{"runNumber": 8342, "points": ["点1", "点2"], "confidence": "中"}],
    "aiSummary": {
      "commons":  [{"runs": [8342, 8308], "text": "共性描述"}],   # 分点，点明共享执行号
      "specials": [{"runNumber": 8342, "title": "UT 阶段重试", "text": "…"}],  # 标题加粗
      "advice":   "…"
    }
  }

用法：
  python tools/ai_rca.py --date 2026-11-22 --community AscendForPyTorch --repo-name pytorch --input
      → out/state/ai/2026-11-22/AscendForPyTorch_pytorch.input.json
  # AI（agent）读该输入，按 agent/ai_task.md 写出结论文件
      → out/state/ai/2026-11-22/AscendForPyTorch_pytorch.result.json
  python tools/ai_rca.py --date 2026-11-22 --community AscendForPyTorch --repo-name pytorch --apply
      → 原子写回 out/analysis/<date>/<community>.json 的 repo.aiSummary 与 sample.cls.ai

纪律：只写 ai 字段，不改动任何指标 / 规则结论 / 日志证据。
"""
import argparse
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, ROOT)
from lib.paths import ANALYSIS_ROOT, STATE_DIR, safe_name  # noqa: E402

AI_DIR = STATE_DIR / "ai"

STAGE_ORDER = ("build", "build_pend", "dt", "dt_pend", "check", "oth")


def analysis_file(day, community):
    return ANALYSIS_ROOT / day / (community + ".json")


def ai_dir(day):
    d = AI_DIR / day
    d.mkdir(parents=True, exist_ok=True)
    return d


def input_file(day, community, repo):
    return ai_dir(day) / ("%s_%s.input.json" % (safe_name(community), safe_name(repo)))


def result_file(day, community, repo):
    return ai_dir(day) / ("%s_%s.result.json" % (safe_name(community), safe_name(repo)))


def load_repo(day, community, repo):
    f = analysis_file(day, community)
    if not f.exists():
        sys.exit("!! 分析文件不存在：%s" % f)
    doc = json.loads(f.read_text(encoding="utf-8"))
    for rid, r in (doc.get("repos") or {}).items():
        if r.get("repo") == repo:
            return doc, rid, r
    sys.exit("!! 未找到仓库 %s（community=%s）" % (repo, community))


def level_of(value, bl):
    """阶段值相对基线的档位：达标 / 轻度偏离 / 明显偏离。"""
    if value is None or not bl:
        return None
    if bl.get("hard") is not None and value >= bl["hard"]:
        return "明显偏离"
    if bl.get("soft") is not None and value >= bl["soft"]:
        return "轻度偏离"
    return "达标"


def scope_summary(scope):
    """把 scope 结构压成一句可读摘要（不塞文件清单全文）。"""
    if not scope:
        return None
    parts = []
    if scope.get("opUtFiles"):
        parts.append("命中用例文件 %d 个" % len(scope["opUtFiles"]))
    if scope.get("buildObjects"):
        parts.append("构建编译单元 %d 个" % scope["buildObjects"])
    if scope.get("buildLinks"):
        parts.append("入链接 %d" % scope["buildLinks"])
    return "；".join(parts) if parts else None


# 看板 job 名 → 阶段中文名（供 AI 描述「哪个阶段的哪个 job」）
def job_stage(name):
    n = str(name or "").lower()
    if "build" in n or "compile" in n:
        return "构建"
    if "ut" in n or "test" in n:
        return "测试"
    if "check" in n or "scan" in n or "lint" in n:
        return "检查"
    return "其他"


def submodule_paths(evidence):
    """从 phase_slow 证据里抽出被 checkout 的子模块路径，用于「checkout 什么内容」定位。"""
    seen, out = set(), []
    for ln in evidence or []:
        m = re.search(r"Submodule path '([^']+)'", str(ln))
        if m and m.group(1) not in seen:
            seen.add(m.group(1))
            out.append(m.group(1))
    return out


def enrich_nb(nb):
    """非业务信号 → 给 AI 的可定位描述：阶段 + job + （checkout 类补子模块内容）。"""
    d = {"kind": nb.get("kind"), "label": nb.get("label"), "detail": nb.get("detail"),
         "job": nb.get("job"), "stage": job_stage(nb.get("job"))}
    subs = submodule_paths(nb.get("evidence"))
    if subs:
        head = "、".join(subs[:10])
        d["content"] = ("git submodule 递归拉取：%s%s"
                        % (head, "…（共 %d 个）" % len(subs) if len(subs) > 10 else ""))
    return d


def task_summary(jobs):
    """按 jobType 归并任务明细（jobName / 执行 / 排队），供 AI 拆解阶段内部耗时构成。"""
    out = {}
    for j in jobs or []:
        out.setdefault(j.get("jobType") or "OTHER", []).append(
            {"jobName": j.get("jobName"),
             "dur": j.get("durationMinutes"), "pend": j.get("pendingMinutes")})
    for lst in out.values():
        lst.sort(key=lambda x: -(x.get("dur") or 0))
    return out or None


def stage_hits(seg, baseline):
    """该样本各阶段「值 / 基线 / 档位」，供 AI 判断偏离口径。"""
    out = []
    for k in STAGE_ORDER:
        v = seg.get(k)
        if not v:
            continue
        bl = baseline.get(k) or {}
        out.append({"key": k, "name": bl.get("name") or k, "value": v,
                    "base": bl.get("base"), "soft": bl.get("soft"), "hard": bl.get("hard"),
                    "level": level_of(v, bl)})
    return out


def build_input(day, community, repo, out):
    _doc, rid, r = load_repo(day, community, repo)
    baseline = r.get("baseline") or {}
    samples = []
    for s in r.get("samples") or []:
        c = s.get("cls") or {}
        lr = c.get("logRca") or {}
        samples.append({
            "runNumber": s.get("runNumber"),
            "code": c.get("code"), "name": c.get("name"),
            "bottleneck": c.get("bottleneck"),
            "duration": s.get("duration"),
            "seg": s.get("seg"),
            # GitCode 阶段「显示时长」口径（span − pause，阶段清晰时 clear=true）：
            # 各阶段时长、总时长均按此对齐 GitCode 页面；阶段不清晰时 clear=false，回退 seg 口径。
            "stageDisp": lr.get("stageDisp"),
            "stageHits": stage_hits(s.get("seg") or {}, baseline),
            # 规则结论（图二「结论」里的那几条）——必须与日志一起喂给 AI
            "ruleConclusion": c.get("points") or ([c.get("text")] if c.get("text") else []),
            "needAi": bool(c.get("needAi")),
            # 任务明细（按 jobType 归并）——供 AI 拆解阶段内部耗时构成（补 8307 这类缺明细样本）
            "tasks": task_summary(s.get("jobs")),
            # 日志证据（来自 log_rca）：非业务信号已补「阶段 + job + checkout 内容」便于定位
            "logs": {
                "deviatingStages": lr.get("deviatingStages"),
                "nonBusiness": [enrich_nb(n) for n in (lr.get("nonBusiness") or [])],
                "stageAlign": lr.get("stageAlign") or [],
                "business": lr.get("business"),
                "scopeSummary": scope_summary(lr.get("scope")),
                "logConclusion": (lr.get("conclusion") or {}).get("text"),
            },
        })
    payload = {
        "community": community, "date": day, "repo": repo, "repoId": rid,
        "dayVerdict": r.get("dayVerdict"),
        "baseline": {k: {"name": v.get("name"), "base": v.get("base"),
                         "soft": v.get("soft"), "hard": v.get("hard")}
                     for k, v in baseline.items()},
        "samples": samples,
    }
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


def normalize_summary(ai):
    """跨样本汇总 → 统一结构：commons[{runs, text}] / specials[{runNumber,title,text}] / advice。"""
    commons = ai.get("commons") or ai.get("commonPoints")
    if not commons and ai.get("common"):            # 兼容旧的单段 common
        commons = [{"runs": ai.get("commonRuns") or [], "text": ai["common"]}]
    out = []
    for it in (commons or []):
        if isinstance(it, str):
            out.append({"runs": [], "text": it})
        else:
            out.append({"runs": it.get("runs") or [], "text": it.get("text") or ""})
    specials = []
    for it in (ai.get("specials") or []):
        if isinstance(it, str):
            specials.append({"runNumber": None, "title": "", "text": it})
        else:
            specials.append({"runNumber": it.get("runNumber"), "title": it.get("title") or "",
                             "text": it.get("text") or it.get("detail") or ""})
    return {"commons": out, "specials": specials, "advice": ai.get("advice") or ""}


def apply_result(day, community, repo, res):
    doc, rid, r = load_repo(day, community, repo)
    ai = res.get("aiSummary")
    # 跨样本共性（分点）/ 个别问题（带加粗标题）/ 建议
    if ai:
        r["aiSummary"] = normalize_summary(ai)
    # 单样本整合结论（逐点）
    by_run = {str(s.get("runNumber")): s for s in (res.get("samples") or [])}
    n_ok = 0
    for s in r.get("samples") or []:
        a = by_run.get(str(s.get("runNumber")))
        if not a:
            continue
        c = s.setdefault("cls", {})
        pts = a.get("points")
        if not pts and a.get("conclusion"):
            pts = [a["conclusion"]]
        c["ai"] = {"points": [p for p in (pts or []) if p], "confidence": a.get("confidence") or "中"}
        n_ok += 1
    f = analysis_file(day, community)
    tmp = f.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(str(tmp), str(f))
    return n_ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", required=True)
    ap.add_argument("--community", required=True)
    ap.add_argument("--repo-name", required=True)
    ap.add_argument("--input", action="store_true", help="装配 AI 输入")
    ap.add_argument("--apply", action="store_true", help="写回 AI 结论")
    ap.add_argument("--file", help="AI 结论文件（--apply 时；默认按约定路径找）")
    a = ap.parse_args()
    if not a.input and not a.apply:
        sys.exit("用法：--input 或 --apply 二者其一")

    if a.input:
        f = input_file(a.date, a.community, a.repo_name)
        p = build_input(a.date, a.community, a.repo_name, f)
        print("== AI 输入已生成：%s（样本 %d 条）" % (f, len(p["samples"])))
        return

    f = a.file or result_file(a.date, a.community, a.repo_name)
    if not os.path.exists(f):
        sys.exit("!! AI 结论文件不存在：%s" % f)
    res = json.loads(open(f, encoding="utf-8").read())
    n = apply_result(a.date, a.community, a.repo_name, res)
    print("== AI 结论已写回：%s → %s（覆盖样本 %d 条）"
          % (f, analysis_file(a.date, a.community), n))


if __name__ == "__main__":
    main()

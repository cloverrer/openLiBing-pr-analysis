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

try:
    import ai_queue  # noqa: E402  队列为可选增强，缺失不影响写回主流程
except Exception:
    ai_queue = None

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


def _align_fix(blk, r):
    """AI 的标题 / 建议是自由文本，可能仍按旧「空档」口径写成「平台未派发任务的时段」。
    若该仓样本已有 stageAlign 重试证据，标题再这么说就与正文的「发生重试」自相矛盾，
    故按执行号逐条核验后改回重试叙说；顺带收敛残留断句标点、清掉被掏空的条目。"""
    try:
        import refresh_retry as R
    except Exception:
        return 0
    by_run = {}
    for s in (r.get("samples") or []):
        al = ((s.get("cls") or {}).get("logRca") or {}).get("stageAlign")
        by_run[s.get("runNumber")] = al or []
    n = R.retext_summary_align(blk, by_run, repo_align=any(by_run.values()))
    return n + R.drop_empty(blk)


CONCL_CUE = (r"(?:判定|整合结论|结论|成因|主因|根因|关键成因|主要偏离|日志取证|日志侧|"
             r"日志(?:中|里)?未(?:命中|发现|检出|出现)|"
             r"未见|未检出|未发现|未命中|用例范围|用例[/／·]?改动范围|本次改动|本次命中|并列证据|待补齐)")
# 结论归类：同一类（同一件事）并成一条，不同类各成一条。顺序敏感（专属词在前）
CONCL_CATS = [
    ("none", r"^(?:日志(?:中|里)?未|未见|未检出|未发现|未命中|未取到|无异常|不存在)"),
    ("scope", r"^(?:用例[/／·]?改动范围|用例范围|用例集|改动范围|本次改动|本次命中|用例)"),
    ("todo", r"^(?:待补齐|待补|需补齐)"),
    ("cause", r"^(?:成因|主因|根因|关键成因|日志取证|日志侧|并列证据|证据)"),
    ("verdict", r"^(?:判定|整合结论|结论|主要偏离)"),
]
_CONCL_SEP = re.compile(r"[。；;]\s*(?=" + CONCL_CUE + r")")
_CONCL_ENUM = re.compile(r"(?=[\u2460-\u2473])")
_CONCL_HEAD = re.compile(r"^[\s。；;、，,：:\-—\u2460-\u2473]+")
_CONCL_TAIL = re.compile(r"[\s。；;、，,]+$")
_CONCL_LABEL = re.compile(r"^(?:整合|结论|判定|分析|汇总)$")


def _c_clean(s):
    return _CONCL_TAIL.sub("", _CONCL_HEAD.sub("", str(s or ""))).strip()


def _c_cat(s):
    t = _CONCL_HEAD.sub("", str(s or ""))
    for name, pat in CONCL_CATS:
        if re.match(pat, t):
            return name
    return None


def _c_join(a, b):
    a, b = _c_clean(a), _c_clean(b)
    if not a:
        return b
    if not b:
        return a
    return a + "；" + b


def _c_short(s):
    return len(s) < 8 and not re.search(r"\d", s)


def split_conclusion(text):
    """结论单段 → 逐点，口径「同一件事归并成一条，不相干的事各成一条」：
    ① 按「。；」+ 结构引导词（判定 / 成因 / 未见 / 用例·改动范围 / 待补齐）切句；
    ② 点内 ①②③ 枚举各自成条（引导语并进 ①）；
    ③ 同一引导词的句子并回同一条，不同类各留一条；
    ④ 纯标签残句（「整合」「结论」）丢弃，同义重复条目去重。
    与 out/html/community.html 的 splitConcl 同口径，两处改动需同步。"""
    t = re.sub(r"\s+", " ", str(text or "")).strip()
    if not t:
        return []
    raw = []
    for chunk in _CONCL_SEP.split(t):
        if not chunk.strip():
            continue
        items = [x for x in _CONCL_ENUM.split(chunk) if x.strip()]
        if len(items) > 1:
            raw.append((_c_cat(chunk), _c_clean(items[0] + items[1]), True))
            for it in items[2:]:
                raw.append((None, _c_clean(it), True))
        else:
            raw.append((_c_cat(chunk), _c_clean(chunk), False))

    out, seen = [], {}
    for cat, txt, is_enum in raw:
        if not txt:
            continue
        if is_enum:
            out.append({"cat": cat, "text": txt})
            continue
        if cat and cat in seen:
            i = seen[cat]
            out[i]["text"] = _c_join(out[i]["text"], txt)
        else:
            out.append({"cat": cat, "text": txt})
            if cat:
                seen[cat] = len(out) - 1

    fixed, pend = [], ""
    for it in out:
        txt = _c_clean(it["text"])
        if not txt:
            continue
        if pend:
            txt, pend = _c_join(pend, txt), ""
        if _c_short(txt) and not it["cat"]:
            if _CONCL_LABEL.match(txt) or len(txt) <= 3:
                continue
            if fixed:
                fixed[-1]["text"] = _c_join(fixed[-1]["text"], txt)
            else:
                pend = _c_join(pend, txt)
            continue
        fixed.append({"cat": it["cat"], "text": txt})
    if pend and fixed:
        fixed[-1]["text"] = _c_join(fixed[-1]["text"], pend)

    texts = [x["text"] for x in fixed if x["text"]]
    return [s for i, s in enumerate(texts)
            if not (len(s) >= 10 and any(j != i and s in o for j, o in enumerate(texts)))]


def merge_points(points):
    """AI 已给多点时只做同义归并（互为包含的近似重复），不重排、不再拆。"""
    out = []
    for p in (points or []):
        p = _c_clean(p)
        if not p:
            continue
        for i, q in enumerate(out):
            if p in q or q in p:
                if len(p) > len(q):
                    out[i] = p
                break
        else:
            out.append(p)
    return out


# ---- 去掉 AI 文案里的内部字段名 ----------------------------------------------
# 模型看到喂进去的 logs 键名（stageAlign / nonBusiness / business / scopeSummary /
# logConclusion）后，常把键名原样抄进结论，如「无阶段重试（stageAlign 为空）」
# 「（nonBusiness、stageAlign 均为空）」。这些是程序字段，读看板的人不该看到，
# 统一洗成「未见阶段重试 / 无非业务耗时」这类人话。
_TERM_FIELDS = r"(?:stageAlign|nonBusiness|business|scopeSummary|logConclusion)"
_TERM_ANY = re.compile(r"stageAlign|nonBusiness|business|scopeSummary|logConclusion")
_TERM_PAREN = re.compile(r"[（(]([^（）()]{0,160})[）)]")
_TERM_EMPTY_INLINE = re.compile(
    r"(?:日志侧|日志取证|日志中|日志)?\s*" + _TERM_FIELDS
    + r"(?:\s*[、与和/]\s*" + _TERM_FIELDS + r")*\s*(?:均|都)?\s*(?:为|是)?\s*空\s*[，,、；;]?\s*")
_TERM_EMPTY_WITH_NOTE = re.compile(
    r"(?:日志侧|日志取证|日志中|日志)?\s*" + _TERM_FIELDS
    + r"(?:\s*[、与和/]\s*" + _TERM_FIELDS + r")*\s*(?:均|都)?\s*(?:为|是)?\s*空\s*([（(][^（）()]*[）)])")
_TERM_MAP = [("scopeSummary", "用例与改动范围"), ("logConclusion", "日志结论"),
             ("nonBusiness", "非业务耗时"), ("stageAlign", "阶段重试"),
             ("business", "用例与改动范围")]
_LEAD_WORDS = ("日志取证", "日志侧", "日志中", "日志")
# 「（日志取证、无重试…）」：字段名删掉后只剩引导词，前面这个顿号也要一并去掉
_LEAD_CLEAN = re.compile(r"[（(]\s*(?:日志取证|日志侧|日志中|日志)\s*[、，,]\s*")


def _term_fix_paren(m):
    inner = m.group(1)
    if not _TERM_ANY.search(inner):
        return m.group(0)
    keep = []
    for part in re.split(r"[，,、；;]", inner):
        if not part.strip():
            continue
        q = re.sub(_TERM_FIELDS + r"(?:\s*[、与和/]\s*" + _TERM_FIELDS + r")*", "", part).strip()
        q = re.sub(r"^(?:均|都)\s*(?:为|是)?\s*", "", q).strip()
        if not q or re.fullmatch(r"[为是空\s、，,]+", q):
            continue
        if q in _LEAD_WORDS:        # 只剩引导词的残段（「日志取证」）直接丢
            continue
        keep.append(q)
    return ("（" + "、".join(keep) + "）") if keep else ""


def sanitize_terms(text):
    """把结论/汇总文案里的内部字段名洗成人话；整句只剩字段的括号直接去掉。"""
    s = str(text or "")
    s2 = _LEAD_CLEAN.sub("（", s)     # 已洗过的历史文案里可能残留「（日志取证、」
    if not _TERM_ANY.search(s) and s2 == s:
        return s
    s = s2
    s = _TERM_PAREN.sub(_term_fix_paren, s)                   # ① 括号里只讲字段的去掉
    s = _TERM_EMPTY_WITH_NOTE.sub(lambda m: m.group(1), s)    # ② 「stageAlign 为空（未见阶段重试）」→ 保留人话
    s = _TERM_EMPTY_INLINE.sub("", s)                         # ③ 内联「stageAlign 为空、」删掉
    for k, v in _TERM_MAP:                                    # ④ 残留键名换中文
        s = s.replace(k, v)
    s = re.sub(r"[（(]\s*[）)]", "", s)
    s = re.sub(r"[，,、；;]\s*[，,、；;]+", lambda m: m.group(0)[0], s)
    s = re.sub(r"[，,、；;]\s*([。；;])", r"\1", s)
    s = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", s)
    s = re.sub(r"\s{2,}", " ", s)
    return s.strip()


def sanitize_summary(blk):
    """对 aiSummary（commons / specials / advice）逐条洗字段名，返回改动条数。"""
    n = 0
    for it in (blk.get("commons") or []):
        t = sanitize_terms(it.get("text"))
        if t != (it.get("text") or ""):
            it["text"] = t
            n += 1
    for it in (blk.get("specials") or []):
        for k in ("title", "text"):
            t = sanitize_terms(it.get(k))
            if t != (it.get(k) or ""):
                it[k] = t
                n += 1
    t = sanitize_terms(blk.get("advice"))
    if t != (blk.get("advice") or ""):
        blk["advice"] = t
        n += 1
    return n


def _apply_into(r, res):
    """把单仓 AI 结论应用到该仓节点（不改文件），返回覆盖样本数。"""
    ai = res.get("aiSummary")
    # 跨样本共性（分点）/ 个别问题（带加粗标题）/ 建议
    if ai:
        r["aiSummary"] = normalize_summary(ai)
        sanitize_summary(r["aiSummary"])
        _align_fix(r["aiSummary"], r)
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
            # 早期只写单段 conclusion 的，按「同一件事归并、不相干拆开」重建逐点
            pts = [a["conclusion"]]
        pts = [sanitize_terms(p) for p in (pts or []) if p]
        if len(pts) == 1:
            sp = split_conclusion(pts[0])
            pts = sp if len(sp) > 1 else pts
        elif len(pts) > 1:
            pts = merge_points(pts)
            if len(pts) == 1:
                # 归并后若只剩一条（原本互为重复），再按结构拆一次
                sp = split_conclusion(pts[0])
                if len(sp) > 1:
                    pts = sp
        c["ai"] = {"points": pts, "confidence": a.get("confidence") or "中"}
        n_ok += 1
    return n_ok


def _write_doc(day, community, doc):
    """原子写回社区分析文件（先写 .tmp 再 replace）。"""
    f = analysis_file(day, community)
    tmp = f.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(str(tmp), str(f))
    return f


def repo_needs_ai(r):
    return any((s.get("cls") or {}).get("needAi") for s in (r.get("samples") or []))


def apply_result(day, community, repo, res):
    doc, rid, r = load_repo(day, community, repo)
    n_ok = _apply_into(r, res)
    _write_doc(day, community, doc)
    return n_ok


def apply_community(day, community):
    """社区级一次性写回：把该社区所有已产出的 result.json 应用到 analysis，一次性原子写回。

    返回 (applied[{repo,samples}], missing[repo], failed[{repo,err}])。
    单仓失败/缺失不影响同社区其它仓写回，并显式列出，避免「整个社区无感知」。
    """
    f = analysis_file(day, community)
    if not f.exists():
        sys.exit("!! 分析文件不存在：%s" % f)
    doc = json.loads(f.read_text(encoding="utf-8"))
    applied, missing, failed = [], [], []
    for rid, r in (doc.get("repos") or {}).items():
        repo = r.get("repo")
        if not repo_needs_ai(r):
            continue
        rf = result_file(day, community, repo)
        if not rf.exists():
            missing.append(repo)
            continue
        try:
            res = json.loads(rf.read_text(encoding="utf-8"))
            n = _apply_into(r, res)
            applied.append({"repo": repo, "samples": n})
        except (ValueError, OSError) as e:
            failed.append({"repo": repo, "err": str(e)})
    if applied:
        _write_doc(day, community, doc)
    return applied, missing, failed


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", required=True)
    ap.add_argument("--community", required=True)
    ap.add_argument("--repo-name")
    ap.add_argument("--input", action="store_true", help="装配 AI 输入")
    ap.add_argument("--apply", action="store_true", help="写回单仓 AI 结论")
    ap.add_argument("--apply-community", action="store_true",
                    help="社区级一次性写回：应用该社区全部已产出的 result.json")
    ap.add_argument("--file", help="AI 结论文件（--apply 时；默认按约定路径找）")
    a = ap.parse_args()
    if not (a.input or a.apply or a.apply_community):
        sys.exit("用法：--input / --apply / --apply-community 三者其一")
    if (a.input or a.apply) and not a.repo_name:
        sys.exit("!! --input / --apply 需要 --repo-name")

    if a.apply_community:
        applied, missing, failed = apply_community(a.date, a.community)
        print("== 社区级写回：%s → %s" % (a.community, analysis_file(a.date, a.community)))
        for x in applied:
            print("   ✓ %-26s 覆盖样本 %d 条" % (x["repo"], x["samples"]))
            if ai_queue:
                ai_queue.set_state(a.date, a.community, x["repo"], "done")
        for rp in missing:
            print("   … %-26s 无 result.json，待 AI 分析" % rp)
        for x in failed:
            print("   ✗ %-26s 应用失败：%s" % (x["repo"], x["err"]))
            if ai_queue:
                ai_queue.set_state(a.date, a.community, x["repo"], "failed")
        print("-- 已写回 %d 仓 / 待分析 %d 仓 / 失败 %d 仓" % (len(applied), len(missing), len(failed)))
        return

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
    if ai_queue:
        ai_queue.set_state(a.date, a.community, a.repo_name, "done")
    print("== AI 结论已写回：%s → %s（覆盖样本 %d 条）"
          % (f, analysis_file(a.date, a.community), n))


if __name__ == "__main__":
    main()

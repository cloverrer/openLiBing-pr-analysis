# -*- coding: utf-8 -*-
"""把 AI 层重试结论文案补上「重试多耗时」增量。

背景：规则层（tools/log_rca.py 的 stage_alignment）已为 GitCode 重试阶段算好增量
`deltaMin = 阶段真实跨度 − 依赖 DAG 关键路径`，并写进了 analysis 文件的
`samples[].cls.logRca.stageAlign`。但页面「结论蓝框」读的是 `cls.ai.points`、「个别问题」
读的是 `aiSummary.specials`、「共性成因」读的是 `aiSummary.commons`——这些是 AI 侧历史生成的
文本，仍是旧版「X 阶段被平台重试 N 次，属非业务耗时。」，没有增量，导致页面展示与规则层口径
不一致。

本脚本以规则层的 `deltaMin` 为唯一增量来源，按 runNumber 精确定位后回填到 AI 文案：
  · samples[].cls.ai.points[] / cls.ai.conclusion / cls.points[] / cls.text（按 runNumber 精确匹配）
  · aiSummary.specials[].text（个别问题；按 runNumber 精确匹配）
  · aiSummary.commons[].text / aiSummary.common（共性；见下）
「建议」模块只输出可落地行动项，不做增量回填；`*.title` 属条目标签，保持原样不加增量。

共性成因的回填口径（多 run 共用一条文案）：
  1. 若正文在阶段名之前写了执行号（如「8589 测试阶段被重试 3 次」），按该执行号自身的
     阶段增量逐条回填（构建/测试分别取各自 delta）；
  2. 否则对各 run 取公共阶段的增量区间给出「约 A ~ B」；
  3. 无法定位（run 缺失或阶段未命中）则跳过，不硬塞。

幂等：命中后已带「重试多耗时 / 增量约」的片段不再重复插入。

「排队导致的重试」（stageAlign.queueCaused=true，如 #9685 四个 UT_inductor 并行任务首轮排队超时被重试）：
规则层已给出时间线文案 `queueNarr`，本脚本把 AI 侧旧的「X 阶段被平台重试 N 次[，重试多耗时约 D]，属非业务耗时」
整段替换为该时间线，页面上不再出现增量数字。

用法：
  python tools/fix_ai_retry_delta.py --dry-run
  python tools/fix_ai_retry_delta.py
"""
import argparse
import glob
import io
import json
import os
import re
import sys

sys.stdout.reconfigure(encoding="utf-8")
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
ANALYSIS = os.path.join(ROOT, "out", "analysis")

NAME2KEY = {"构建": "build", "测试": "dt", "UT": "dt", "检查": "check", "其他": "oth"}
# 阶段名与「阶段」之间可夹一个括号注释（如「测试（UT）阶段」）或空白（如「UT 阶段」）
RETRY_RE = re.compile(
    r"(构建|测试|检查|其他|UT)([（(][^）)]{0,12}[）)]|\s*)阶段(被平台重试 \d+ 次|被重试 \d+ 次)(?!，重试多耗时)")
# 「排队导致的重试」整段替换：把 AI 侧旧的「X 阶段被平台重试 N 次[（…）][，重试多耗时约 D][，属非业务耗时]」
# 整段换成规则层的时间线文案（排队超时→重试→重新入队排队→执行），页面上不再出现增量数字。
QCLAUSE = re.compile(
    r"(构建|测试|检查|其他|UT)([（(][^）)]{0,12}[）)]|\s*)阶段"
    r"(?:被平台重试 \d+ 次|被重试 \d+ 次|发生重试)"
    r"(?:[（(][^）)]*[）)])?"
    r"(?:，重试多耗时约 [^；;。]+)?"
    r"(?:，属非业务耗时)?")
# 已写过时间线文案的刷新：措辞/口径调整后（如「排队超时」→「资源排队」）同步更新，避免残留旧文案。
QNARR = re.compile(
    r"(构建|测试|检查|其他|UT)阶段\s[^：]{0,300}?因(?:排队超时|资源排队)被平台重试：[^；;。]*，属非业务耗时")


def dur_text(mins):
    s = int(round(abs(mins) * 60))
    h, r = divmod(s, 3600)
    m, sec = divmod(r, 60)
    if h:
        return "%dh %02dm %02ds" % (h, m, sec)
    if m:
        return "%dm %02ds" % (m, sec)
    return "%ds" % sec


def dur_plain(d):
    """增量的时长文本；多 run 区间给「A ~ B」。"""
    if isinstance(d, (tuple, list)):
        lo, hi = d[0], d[1]
        if abs(hi - lo) < 1e-9:
            return dur_text(lo)
        return "%s ~ %s" % (dur_text(lo), dur_text(hi))
    return dur_text(d)


def dur_phrase(d):
    return "重试多耗时约 %s" % dur_plain(d)


# 已有增量的刷新：口径调整后（并行阶段基线由 max(等待+执行) 改为 max(纯执行)）AI 历史文案里
# 已写入的增量数值需要同步改掉，否则页面展示与规则层不一致。
_DUR = r"(?:[0-9]+\s*h\s*)?(?:[0-9]+\s*m\s*)?[0-9]+\s*s"
_DUR_ALT = r"[0-9]+(?:\.[0-9]+)?\s*min"
DELTA_RE = re.compile(
    r"(重试多耗时约|本次重试带来的增量约)\s*(" + _DUR + r"\s*~\s*" + _DUR
    + r"|" + _DUR + r"|" + _DUR_ALT + r")")
STAGE_BACK = re.compile(r"(构建|测试|检查|其他|UT)")


def _stage_key_before(text, pos, window=44):
    """增量前最近出现的阶段名（如「构建阶段被重试 …，重试多耗时约 …」定位到 build）。"""
    st = None
    for mm in STAGE_BACK.finditer(text[max(0, pos - window):pos]):
        st = mm.group(1)
    return NAME2KEY.get(st)


def _swap(m, d, log, where):
    new = dur_plain(d)
    if m.group(2).strip() == new:
        return m.group(0)
    log.append((where, "%s %s" % (m.group(1), m.group(2).strip()), new))
    return "%s %s" % (m.group(1), new)


def refresh_str(text, deltas, log, where):
    """单 run 文案：把已有的增量数值刷新为规则层新值。"""
    if not isinstance(text, str) or not deltas:
        return text
    def repl(m):
        d = _delta_for(deltas, _stage_key_before(text, m.start()))
        if d is None or (not isinstance(d, (tuple, list)) and d <= 0):
            return m.group(0)
        return _swap(m, d, log, where)
    return DELTA_RE.sub(repl, text)


def refresh_common_str(text, by_run, runs, log, where):
    """多 run 共用文案：按文内前置执行号定位单 run 增量，否则取公共阶段增量区间。"""
    if not isinstance(text, str):
        return text
    runs = list(runs or [])
    rng = stage_ranges(by_run, runs) if runs else {}
    def repl(m):
        key = _stage_key_before(text, m.start())
        rn = run_before(text, m.start(), by_run)
        d = None
        if rn is not None and rn in runs:
            d = _delta_for(by_run[rn], key)
        if d is None and rng:
            d = rng.get(key)
            if d is None:
                d = rng.get(None)
        if d is None or (not isinstance(d, (tuple, list)) and d <= 0):
            return m.group(0)
        return _swap(m, d, log, where)
    return DELTA_RE.sub(repl, text)


def collect_by_run(repo):
    """runNumber -> {stageKey: deltaMin}，取所有有重试且算出正增量的阶段（不限 deviating）。

    增量 `deltaMin` 仅 GitCode 阶段会被算成数值（阶段真实跨度 − 依赖 DAG 关键路径），
    GitHub / CodeArts 恒为 None，因此这里天然只覆盖 GitCode；非 deviating 的重试同样给出
    增量，与「凡重试即给出拉长量」的口径一致。

    注意：只要求 deltaMin > 0，**不**再要求 retries 非空——「入队时间错开」判定的重试没有
    日志记号，retries 为 None 但增量照算；若按 retries 过滤，这类 run 的历史文案就会漏刷新。
    """
    out = {}
    for s in repo.get("samples") or []:
        rn = s.get("runNumber")
        if rn is None:
            continue
        aligns = ((s.get("cls") or {}).get("logRca") or {}).get("stageAlign") or []
        d = {}
        for a in aligns:
            if a.get("deltaMin") is not None and a["deltaMin"] > 0:
                d[a.get("key")] = a["deltaMin"]
        if d:
            out[rn] = d
    return out


def collect_queue_caused(repo):
    """runNumber -> {stageKey: 时间线文案}，取所有「排队导致的重试」阶段（stageAlign.queueNarr）。"""
    out = {}
    for s in repo.get("samples") or []:
        rn = s.get("runNumber")
        if rn is None:
            continue
        aligns = ((s.get("cls") or {}).get("logRca") or {}).get("stageAlign") or []
        for a in aligns:
            if a.get("queueNarr"):
                out.setdefault(rn, {})[a.get("key")] = a["queueNarr"]
    return out


def repl_queue(text, narrs, log, where):
    """把「排队导致的重试」整段替换为规则层时间线文案（含已写文案的刷新；只动命中 run+阶段的片段）。"""
    if not isinstance(text, str) or not narrs:
        return text
    def one(m):
        narr = narrs.get(NAME2KEY.get(m.group(1)))
        if not narr or narr == m.group(0):
            return m.group(0)
        log.append((where, m.group(0), narr))
        return narr
    return QNARR.sub(one, QCLAUSE.sub(one, text))


def fix_queue_repo(repo, log):
    """排队导致的重试：AI 侧旧文案整段换成时间线（样本级 + 个别问题；建议不回填）。"""
    q = collect_queue_caused(repo)
    if not q:
        return 0
    n = 0
    for s in repo.get("samples") or []:
        rn = s.get("runNumber")
        narrs = q.get(rn)
        if not narrs:
            continue
        cls = s.get("cls") or {}
        ai = cls.get("ai")
        if isinstance(ai, dict):
            if isinstance(ai.get("points"), list):
                for i, p in enumerate(ai["points"]):
                    new = repl_queue(p, narrs, log, "samples[%s].cls.ai.points[%d]" % (rn, i))
                    if new != p:
                        ai["points"][i] = new
                        n += 1
            if isinstance(ai.get("conclusion"), str):
                new = repl_queue(ai["conclusion"], narrs, log, "samples[%s].cls.ai.conclusion" % rn)
                if new != ai["conclusion"]:
                    ai["conclusion"] = new
                    n += 1
        for key in ("points", "text"):
            v = cls.get(key)
            if isinstance(v, list):
                for i, p in enumerate(v):
                    new = repl_queue(p, narrs, log, "samples[%s].cls.%s[%d]" % (rn, key, i))
                    if new != p:
                        v[i] = new
                        n += 1
            elif isinstance(v, str):
                new = repl_queue(v, narrs, log, "samples[%s].cls.%s" % (rn, key))
                if new != v:
                    cls[key] = new
                    n += 1
    for skey in ("aiSummary", "summary"):
        blk = repo.get(skey)
        if not isinstance(blk, dict):
            continue
        for sp in blk.get("specials") or []:
            narrs = q.get(sp.get("runNumber"))
            if not narrs:
                continue
            new = repl_queue(sp.get("text"), narrs, log,
                             "%s.specials[%s].text" % (skey, sp.get("runNumber")))
            if new != sp.get("text"):
                sp["text"] = new
                n += 1
    return n


def stage_ranges(by_run, runs):
    """多 run 共用文案：仅当这些 run 都命中同一阶段时，给出各样本增量的 (lo, hi) 区间。"""
    runs = list(runs or [])
    if not runs or any(r not in by_run for r in runs):
        return {}
    maps = [by_run[r] for r in runs]
    keys = set(maps[0])
    for m in maps[1:]:
        keys &= set(m)
    out = {}
    for k in keys:
        vals = [m[k] for m in maps]
        out[k] = (min(vals), max(vals))
    return out


def run_before(text, pos, by_run, window=30):
    """在阶段名之前的窗口内找最近的执行号（如「8589 测试阶段…」），命中 by_run 才采用。"""
    seg = text[max(0, pos - window):pos]
    for t in reversed(re.findall(r"\d{3,7}", seg)):
        rn = int(t)
        if rn in by_run:
            return rn
    return None


def _delta_for(deltas, key):
    d = deltas.get(key)
    if d is None:
        # 原生阶段名无法归一到 build/dt/check（如 openUBMC 的「CI门禁」，key=None）：
        # 若该 run 仅此一个重试增量，则 AI 文案描述的重试即它
        d = deltas.get(None)
    return d


def _inject(text, m, d, log, where):
    """在命中片段的「N 次」之后插入增量，后接标点则顺读、后接正文则括号包裹。"""
    txt = dur_phrase(d)
    nxt = text[m.end():m.end() + 1]
    if nxt and nxt not in "，,；;。.）)（(”——":
        ins = "（%s）" % txt
    else:
        ins = "，%s" % txt
    log.append((where, m.group(0), dur_plain(d)))
    return ins


def fix_str(text, deltas, log, where):
    """单 run 文案：deltas 为 {stageKey: deltaMin}。"""
    if not isinstance(text, str) or not deltas:
        return text
    if "重试多耗时" in text or "增量约" in text:
        return text
    def repl(m):
        d = _delta_for(deltas, NAME2KEY.get(m.group(1)))
        if d is None or (not isinstance(d, (tuple, list)) and d <= 0):
            return m.group(0)
        ins = _inject(text, m, d, log, where)
        return "%s%s阶段%s%s" % (m.group(1), m.group(2), m.group(3), ins)
    return RETRY_RE.sub(repl, text)


def fix_common_str(text, by_run, runs, log, where):
    """多 run 共用文案：优先按文内前置执行号逐条定位，否则取公共阶段增量区间。"""
    if not isinstance(text, str) or not text:
        return text
    if "重试多耗时" in text or "增量约" in text:
        return text
    runs = list(runs or [])
    if not runs or any(r not in by_run for r in runs):
        return text
    rng = stage_ranges(by_run, runs)
    parts, last, changed = [], 0, False
    for m in RETRY_RE.finditer(text):
        key = NAME2KEY.get(m.group(1))
        d = None
        rn = run_before(text, m.start(), by_run)
        if rn is not None and rn in runs:
            d = _delta_for(by_run[rn], key)
        if d is None and rng:
            d = rng.get(key)
            if d is None:
                d = rng.get(None)
        if d is None or (not isinstance(d, (tuple, list)) and d <= 0):
            continue
        parts.append(text[last:m.end()])
        parts.append(_inject(text, m, d, log, where))
        last = m.end()
        changed = True
    if not changed:
        return text
    parts.append(text[last:])
    return "".join(parts)


def fix_repo(repo, log):
    by_run = collect_by_run(repo)
    if not by_run:
        return 0
    n = 0

    def one(text, deltas, where):
        """先补增量（缺失时插入），再把已存在的旧增量刷新为规则层新值。"""
        return refresh_str(fix_str(text, deltas, log, where), deltas, log, where)

    # 样本级：cls.ai.points / cls.ai.conclusion / cls.points（规则）/ cls.text
    for s in repo.get("samples") or []:
        rn = s.get("runNumber")
        deltas = by_run.get(rn)
        if not deltas:
            continue
        cls = s.get("cls") or {}
        ai = cls.get("ai")
        if isinstance(ai, dict):
            if isinstance(ai.get("points"), list):
                for i, p in enumerate(ai["points"]):
                    new = one(p, deltas, "samples[%s].cls.ai.points[%d]" % (rn, i))
                    if new != p:
                        ai["points"][i] = new
                        n += 1
            if isinstance(ai.get("conclusion"), str):
                new = one(ai["conclusion"], deltas, "samples[%s].cls.ai.conclusion" % rn)
                if new != ai["conclusion"]:
                    ai["conclusion"] = new
                    n += 1
        for key in ("points", "text"):
            v = cls.get(key)
            if isinstance(v, list):
                for i, p in enumerate(v):
                    new = one(p, deltas, "samples[%s].cls.%s[%d]" % (rn, key, i))
                    if new != p:
                        v[i] = new
                        n += 1
            elif isinstance(v, str):
                new = one(v, deltas, "samples[%s].cls.%s" % (rn, key))
                if new != v:
                    cls[key] = new
                    n += 1
    # 汇总级：aiSummary / summary（共性 + 个别问题；建议不回填）
    for skey in ("aiSummary", "summary"):
        blk = repo.get(skey)
        if not isinstance(blk, dict):
            continue
        for sp in blk.get("specials") or []:
            rn = sp.get("runNumber")
            deltas = by_run.get(rn)
            if not deltas:
                continue
            new = one(sp.get("text"), deltas, "%s.specials[%s].text" % (skey, rn))
            if new != sp.get("text"):
                sp["text"] = new
                n += 1
        for j, cm in enumerate(blk.get("commons") or []):
            where = "%s.commons[%d].text" % (skey, j)
            runs = cm.get("runs")
            new = refresh_common_str(
                fix_common_str(cm.get("text"), by_run, runs, log, where),
                by_run, runs, log, where)
            if new != cm.get("text"):
                cm["text"] = new
                n += 1
        if isinstance(blk.get("common"), str):
            where = "%s.common" % skey
            runs = blk.get("commonRuns")
            new = refresh_common_str(
                fix_common_str(blk["common"], by_run, runs, log, where),
                by_run, runs, log, where)
            if new != blk["common"]:
                blk["common"] = new
                n += 1
    return n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    files = sorted(glob.glob(os.path.join(ANALYSIS, "*", "*.json")))
    total_files, total_hits = 0, 0
    for fp in files:
        with io.open(fp, "r", encoding="utf-8") as f:
            data = json.load(f)
        log = []
        n = 0
        for repo in (data.get("repos") or {}).values():
            n += fix_queue_repo(repo, log)
            n += fix_repo(repo, log)
        if not n:
            continue
        total_files += 1
        total_hits += n
        rel = os.path.relpath(fp, ROOT)
        print("[%s] %s  命中 %d 处" % ("dry" if a.dry_run else "write", rel, n))
        for where, old, new in log:
            if isinstance(new, str) and not new.replace(".", "").isdigit():
                print("    [%s] %s  ->  %s" % (where, old, new))
            else:
                print("    [%s] %s  ->  +重试多耗时约 %s" % (where, old, new))
        if not a.dry_run:
            with io.open(fp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=1)
    print("\n合计：文件 %d 个，命中 %d 处%s" %
          (total_files, total_hits, "（未落盘）" if a.dry_run else "（已写回）"))


if __name__ == "__main__":
    main()

# -*- coding: utf-8 -*-
"""历史回填：用已缓存日志重算各样本的 stageAlign / 结论，并把「空档」类文案改成重试叙说。

背景：早期口径把「原生阶段里任务被平台重试」记成「流水线中段空档」（如 #707 的
「11/23 22:40 → 11/24 09:06 出现 626.4 min 空档…把执行时长从 -548.2 min 拉长到 78.2 min」），
既有负数的算术 bug，也在语义上把平台重试说成了流水线空闲。现已改为：凡 stage_alignment
检出重试（入队错开 / 单任务跨度错配 / 日志记号 / pause_time 记账），一律按重试叙说。

本脚本对历史归档做的事（离线，不触发抓取）：
  1. 用已缓存日志重算 samples[] 的 cls.logRca.stageAlign + conclusion（结论每次都按重算结果覆盖，
     它完全由文件里的 nonBusiness / stageAlign / business 决定，不引入外部状态）；
  2. 步骤内静默类证据（gap_slow / long_gap）措辞：「编译空档 12m」→「编译停顿 12m」——
     这类是同一动作上日志长时间无输出，与「阶段之间平台没派任务」不是一回事；
  3. 「空档」类文案：含空档的整句剔除；整段都围绕空档时改用替代措辞（不把结论清空）；
     有重试取证时补一条「日志取证显示，<重试叙说>」，同一组 bullet 只补一次：
     · samples[].cls.text / cls.points[] / cls.ai.points[] / cls.ai.conclusion
     · aiSummary / summary 的 specials[] / commons[] / common / advice[] 等任意层级字符串
     （页面「结论」蓝框读 cls.ai.points，AI 文案会整体覆盖规则文案，故必须一起改。）

用法：
  python tools/refresh_retry.py --dry-run      # 只打印将要变化的样本与文案改动
  python tools/refresh_retry.py                # 就地写回 out/analysis/<date>/<community>.json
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
sys.path.insert(0, HERE)
import log_rca as L  # noqa: E402

# 旧口径的「空档」类措辞（整句剔除）
GAP_WORDS = ("空档", "中段空闲", "拉长到")
SENT_SPLIT = re.compile(r"(?<=[；;。])")
# 已写过重试叙说的识别（避免重复追加）
RETRY_SEEN = re.compile(r"被平台重试|因平台重试被暂停|发生重试|被重试 \d+ 次")
# specials[] 里需要改写的文本字段（runNumber 等其它字段不动）
SP_TEXT_KEYS = ("title", "text", "conclusion", "desc", "detail", "body")
# 整段都围绕「空档」时的替代措辞（保住其余语义，别把结论清空）。
# 直接换成重试叙说：旧版先换成中性替身「平台未派发任务的时段」，还要靠后续 ALIGN_FIX / RESTATE
# 再改一遍，中间态会被别的脚本读到（曾把「平台侧重试」这种硬造词写进产物）。
SUBST = (("流水线中段空档", "平台重试等待"),
         ("中段空档", "平台重试等待"),
         ("中段空闲", "平台重试等待"),
         ("等待空档", "等待耗时"),
         ("静默空档", "静默停顿"),
         ("长空档", "长停顿"),
         ("空档", "重试等待"))
# 通用替换拼出的长串再收敛成人话：步骤内静默＝停顿；弱否定句不许带「无任务运行时段」
# 注意顺序：长的、具体的规则在前，最后一条兜底把「无任务运行时段」收敛成「停顿」。
POST_FIX = (("未见明显无任务运行时段", "未见明显停顿"),
            ("未见无任务运行时段", "未见明显停顿"),
            ("无明显无任务运行时段", "未见明显停顿"),
            ("无任务执行的无任务运行时段", "无任务执行时段"),
            ("长时间无任务执行的无任务运行时段", "长时间无任务执行的时段"),
            ("产物上传/归档无任务运行时段", "产物上传/归档停顿"),
            ("归档无任务运行时段", "归档停顿"),
            ("编译无任务运行时段", "编译停顿"),
            ("静默无任务运行时段", "静默停顿"),
            ("非业务无任务运行时段", "非业务停顿"),
            ("流水线调度无任务运行时段", "平台调度延迟"),
            ("无任务运行时段成因", "停顿成因"),
            ("无任务运行时段起点", "停顿起点"),
            ("该无任务运行时段", "该停顿时段"),
            ("段无任务运行时段", "段停顿"),
            ("平台未派发任务的时段叠加", "平台重试叠加"),
            ("无任务运行时段", "停顿"))


# 「平台未派发任务的时段」只是旧「中段空档」的中性替身：没有重试取证时它是个事实描述，
# 但该样本一旦已有 stageAlign 重试证据，标题/建议里再写「未派发任务的时段」就与正文的
# 「发生重试」自相矛盾（AI 标题是早期按空档口径生成的，只换词不判定就会留下这种矛盾）。
# 故按「长的、具体的在前」排列，命中重试证据时改回重试叙说。
ALIGN_FIX = (("各阶段达标但存在平台未派发任务的时段", "各阶段达标但发生平台重试"),
             ("但存在平台未派发任务的时段", "但发生平台重试"))
# 这两句本身就是重试取证的叙述（「入队显著偏晚」只可能由 stageAlign 的 wave 触发得出），
# 无须再看该条样本/该仓是否命中，直接收敛成重试叙说。
ALIGN_FIX_EVIDENT = (("入队显著偏晚导致的平台未派发任务的时段", "入队显著偏晚导致的平台重试"),
                     ("平台未派发任务的时段叠加", "平台重试叠加"))
ALIGN_FIX_BARE = ("平台未派发任务的时段", "平台重试")
# 归档里还留着旧版规则句（与 analyze_repo_day 现在的措辞不一致），统一收敛到现行规则句，
# 这样重出 work / report 时不会新旧两种说法并存。
LEGACY_FIX = (("或平台未派发任务的时段", "或平台重试造成的非执行时段"),)
# 整句被剔除后残留的断句标点（「…均在自身基线内；。日志取证显示…」）
PUNCT_FIX = (("；。", "。"), ("。；", "。"), ("；；", "；"), ("。。", "。"), ("，。", "。"))
# 断句粘连：早期回填时把「日志取证显示，…」直接拼在上一句后面，读成
# 「（超 5 min 红线 16.1 min）日志取证显示…」。补句号，已有句末标点的不动。
GLUE_RE = re.compile(r"([^\s。；;！？，])(?=日志取证显示)")


def glue_fix(text):
    """给粘在上一句后面的「日志取证显示，…」补句号。"""
    if not isinstance(text, str) or "日志取证显示" not in text:
        return text
    return GLUE_RE.sub(r"\1。", text)

# 整句改写：句子本身把「任务没在跑」当成待查成因，而同一仓的取证结论已是平台重试
# （如 TransformerEngineNPU #405/#406 已写明「测试阶段发生重试，重试多耗时约 10h」）。
# 只换词会读成「核查重试的时段成因」，故按句重写。
SENT_FIX = (("① 核查测试阶段（仓库路由任务 UT/UT）执行前后长时间无任务执行的时段成因，"
             "确认是否为调度等待或测试任务未正常下发。",
             "① 核查测试阶段（仓库路由任务 UT/UT）被平台重试的原因（两条样本重试多耗时约 "
             "10h 08m ~ 10h 53m），确认是队列重投、任务失败重跑还是任务未正常下发。"),)
# 旧口径残留（out/work、out/report、out/state/ai 这些派生/缓存产物里）：把「未派发任务的时段 /
# 无任务执行 / 空闲」改成重试叙说。按「长的、具体的在前」排列，避免长句被短规则拆碎。
RESTATE = ((r"（平台重试 / 未派发任务的时段）", "（平台重试 / 其他桶任务）"),
           (r"（平台侧重试 / 其他桶任务）", "（平台重试 / 其他桶任务）"),
           (r"平台侧重试/未派发任务造成的非执行时段", "平台重试造成的非执行时段"),
           (r"无任务执行的平台未派发任务的时段", "平台重试等待"),
           (r"平台未派发任务的时段叠加", "平台重试叠加"),
           (r"平台未派发任务的时段", "平台重试"),
           (r"平台侧重试", "平台重试"),
           (r"无任务执行的 (\d+(?:\.\d+)?) min 停顿", r"平台重试等待 \1 min"),
           (r"长时间无任务执行的等待耗时", "长时间的重试等待"),
           (r"长时间无任务执行的时段", "长时间的重试等待"),
           (r"大段无任务执行", "大段重试等待"),
           (r"无任务执行时段", "重试等待时段"),
           (r"无任务执行停顿", "重试等待停顿"),
           (r"该空闲", "该重试等待"),
           (r"（(\d+/\d+\s+\d+:\d+\s*[→-]\s*\d+:\d+) 无任务执行）", r"（\1 任务未运行）"))


def restate(text):
    """把「流水线空档 / 平台没派任务 / 没任务在跑」口径的句子收敛成重试叙说（无需取证）。"""
    if not isinstance(text, str) or not text:
        return text
    out = text
    for a, b in LEGACY_FIX:
        out = out.replace(a, b)
    for a, b in SENT_FIX:
        out = out.replace(a, b)
    for pat, rep in RESTATE:
        out = re.sub(pat, rep, out)
    for a, b in PUNCT_FIX:
        out = out.replace(a, b)
    return glue_fix(out)


def _subst(text):
    for a, b in SUBST:
        text = text.replace(a, b)
    for a, b in POST_FIX:
        text = text.replace(a, b)
    for a, b in LEGACY_FIX:
        text = text.replace(a, b)
    for a, b in SENT_FIX:
        text = text.replace(a, b)
    for a, b in PUNCT_FIX:
        text = text.replace(a, b)
    return glue_fix(text)


def align_text(text, has_align, allow_bare=True):
    """有重试证据时把「平台未派发任务的时段」改回重试叙说；顺带收敛残留断句标点。
    allow_bare=False 用于 commons / advice 这类跨样本汇总：只改本身已含重试语义的长句，
    不动单独出现的「未派发任务的时段」（它可能确实指没有重试证据的那条样本）。"""
    if not isinstance(text, str):
        return text
    out = text
    for a, b in LEGACY_FIX:
        out = out.replace(a, b)
    for a, b in SENT_FIX:
        out = out.replace(a, b)
    for a, b in ALIGN_FIX_EVIDENT:
        out = out.replace(a, b)
    if has_align:
        for a, b in ALIGN_FIX:
            out = out.replace(a, b)
        if allow_bare:
            out = out.replace(*ALIGN_FIX_BARE)
    for a, b in PUNCT_FIX:
        out = out.replace(a, b)
    return glue_fix(out)


def retext_summary_align(blk, aligns_by_run, repo_align=False):
    """汇总级二校：specials 按执行号（无执行号时按仓）判是否有重试证据，有则改回重试叙说；
    commons / advice / common 等其余字段只处理长句与标点。返回改动处数。"""
    n = 0
    for sp in blk.get("specials") or []:
        run = sp.get("runNumber")
        has = bool(aligns_by_run.get(run)) or (run is None and repo_align)
        for k in SP_TEXT_KEYS:
            v = sp.get(k)
            if isinstance(v, str):
                new = align_text(v, has)
                if new != v:
                    sp[k] = new
                    n += 1
    # 其余字段逐个就地处理：不能 pop("specials") 再塞回，否则 key 顺序被重排，
    # 下次比对 before/after 时会被误判成「改了 0 处却内容不同」。
    # commons / common / advice 是跨样本汇总，只有在全仓样本都有重试证据时才允许替换
    # 单独出现的「未派发任务的时段」。
    all_align = bool(aligns_by_run) and all(bool(v) for v in aligns_by_run.values())
    for k, v in list(blk.items()):
        if k == "specials":
            continue
        if isinstance(v, str):
            new = align_text(v, all_align)
            if new != v:
                blk[k] = new
                n += 1
        else:
            n += _align_deep(v, all_align)
    return n


def special_fallback(cls, sents):
    """「个别问题」条目正文：有重试取证时按重试叙说写，否则退回该样本的类型说明
    （宁可写类型，也不要留一条只有执行号的空行）。"""
    name = (cls.get("name") or "").strip()
    if sents:
        return "属%s：%s。" % (name, "；".join(sents))
    short = (cls.get("short") or "").strip()
    return ("属%s：%s" % (name, short)) if short else ""


def fill_empty_specials(blk, texts_by_run):
    """specials 条目被整句剔除后只剩执行号（text 为空）时，把该样本的叙说填回去，
    别在页面上留下「#66058」这样没有内容的空行，也别丢掉执行号这条定位线索。"""
    n = 0
    for sp in blk.get("specials") or []:
        # 只看正文：title（如「指标外型」）只是标签，有 title 不代表这条有话可说，
        # 早先按 title 跳过会留下「#95 指标外型：」这种半截条目。
        if str(sp.get("text") or "").strip():
            continue
        t = (texts_by_run.get(sp.get("runNumber")) or "").strip()
        if t:
            sp["text"] = t
            n += 1
    return n


def _align_deep(o, has_align):
    n = 0
    if isinstance(o, list):
        for i, v in enumerate(o):
            if isinstance(v, str):
                new = align_text(v, has_align, allow_bare=False)
                if new != v:
                    o[i] = new
                    n += 1
            else:
                n += _align_deep(v, has_align)
    elif isinstance(o, dict):
        for k, v in list(o.items()):
            if isinstance(v, str):
                new = align_text(v, has_align, allow_bare=False)
                if new != v:
                    o[k] = new
                    n += 1
            else:
                n += _align_deep(v, has_align)
    return n


def drop_empty(blk):
    """整句被剔除后留下的空 commons / 空 specials 条目直接删掉，别在页面上留空行。"""
    n = 0
    for key in ("commons", "specials"):
        lst = blk.get(key)
        if not isinstance(lst, list):
            continue
        keep = []
        for it in lst:
            if isinstance(it, dict) and not str(it.get("text") or "").strip() \
                    and not str(it.get("title") or "").strip():
                n += 1
                continue
            keep.append(it)
        if len(keep) != len(lst):
            blk[key] = keep
    return n


def clean_gap_clauses(text):
    """剔除含「空档 / 中段空闲 / 拉长到」的整句；整段都在说空档时改用替代措辞。"""
    if not isinstance(text, str) or not any(w in text for w in GAP_WORDS):
        return text
    keep = "".join(c for c in SENT_SPLIT.split(text) if not any(w in c for w in GAP_WORDS)).strip()
    if len(keep) >= 8:                     # 还有别的句子留下：丢掉空档句即可
        return keep if keep.endswith(("。", "；", ";")) else keep + "。"
    if "拉长到" in text:                    # 「把执行时长从 X 拉长到 Y」是负数算术 bug 的句子，整段丢
        return keep
    return _subst(text)                    # 整段都围绕空档：换措辞，别清空


def insert_retry(text, sents):
    """补上「日志取证显示，<重试叙说>」，插在「结论：」之前；已叙说过则不重复。"""
    if not sents:
        return text
    sent = "日志取证显示，" + "；".join(sents) + "。"
    if not isinstance(text, str) or not text.strip():
        return sent
    if RETRY_SEEN.search(text):
        return text
    i = text.find("结论：")
    if i > 0:
        return text[:i] + sent + text[i:]
    base = text.rstrip()
    return base + ("" if base.endswith(("。", "；", ";")) else "。") + sent


def retext(text, sents):
    return insert_retry(clean_gap_clauses(text), sents)


def dedupe_sents(points):
    """同一句重试叙说被写进多条 bullet 时只留第一条（早期回填曾逐条追加，读起来是复读机）；
    清空后的空 bullet 一并删掉。"""
    seen = set()
    n = 0
    out = []
    for p in points:
        if not isinstance(p, str):
            out.append(p)
            continue
        keep = []
        for s in SENT_SPLIT.split(p):
            t = s.strip()
            if not t:
                continue
            hit = RETRY_SEEN.search(t)
            if hit:
                key = t.rstrip("。；;")
                if key in seen:
                    n += 1
                    continue
                seen.add(key)
            keep.append(s)
        new = "".join(keep).strip()
        if new != p:
            n += 1
        out.append(new)
    points[:] = [p for p in out if not (isinstance(p, str) and not p.strip())]
    return n


def retext_list(points, sents):
    """列表型结论（逐条 bullet）：只清空档句；重试叙说整组只补一条——补到因清洗丢掉内容的那条，
    没有就单列一条，避免同一句话在每条 bullet 里重复。"""
    n = dedupe_sents(points)
    hit = -1
    for i, p in enumerate(points):
        if not isinstance(p, str):
            continue
        new = clean_gap_clauses(p)
        if new != p:
            points[i] = new
            n += 1
            if hit < 0:
                hit = i
    if not sents or any(isinstance(p, str) and RETRY_SEEN.search(p) for p in points):
        return n
    sent = "日志取证显示，" + "；".join(sents) + "。"
    if hit >= 0:
        base = (points[hit] or "").rstrip()
        points[hit] = (base + ("" if base.endswith(("。", "；", ";")) else "。") + sent) if base else sent
    else:
        points.append(sent)
    return n + 1


def clean_deep(o):
    """就地清理任意层级里的空档句，返回改动计数。"""
    n = 0
    if isinstance(o, list):
        for i, v in enumerate(o):
            if isinstance(v, str):
                new = clean_gap_clauses(v)
                if new != v:
                    o[i] = new
                    n += 1
            else:
                n += clean_deep(v)
    elif isinstance(o, dict):
        for k, v in list(o.items()):
            if isinstance(v, str):
                new = clean_gap_clauses(v)
                if new != v:
                    o[k] = new
                    n += 1
            else:
                n += clean_deep(v)
    return n


def retext_nb(lr):
    """步骤内静默类证据（gap_slow / long_gap）的措辞：「编译空档 12m」→「编译停顿 12m」。
    这些信号同时挂在 logRca.jobs[].signals 与 logRca.nonBusiness 上，两处都要改。"""
    n = 0
    boxes = [lr.get("nonBusiness"), [j.get("signals") for j in (lr.get("jobs") or [])]]
    for box in boxes:
        for x in (box or []):
            if isinstance(x, list):
                for y in x:
                    n += _nb_words(y)
            else:
                n += _nb_words(x)
    return n


def _nb_words(x):
    n = 0
    if not isinstance(x, dict):
        return 0
    for k in ("label", "detail"):
        v = x.get(k)
        if isinstance(v, str) and "空档" in v:
            x[k] = v.replace("空档", "停顿")
            n += 1
    return n


def retext_cls(cls, sents):
    """样本级：cls.text / cls.points / cls.ai.points / cls.ai.conclusion。"""
    n = 0
    if isinstance(cls.get("text"), str):
        new = retext(cls["text"], sents)
        if new != cls["text"]:
            cls["text"] = new
            n += 1
    if isinstance(cls.get("points"), list):
        n += retext_list(cls["points"], sents)
    ai = cls.get("ai")
    if isinstance(ai, dict):
        if isinstance(ai.get("points"), list):
            n += retext_list(ai["points"], sents)
        if isinstance(ai.get("conclusion"), str):
            new = retext(ai["conclusion"], sents)
            if new != ai["conclusion"]:
                ai["conclusion"] = new
                n += 1
    return n


def retext_summary(blk, aligns_by_run):
    """汇总级：specials 按执行号补重试叙说（标题只换措辞，不追加长句）；
    其余字段（commons / common / advice / …）任意层级只清空档措辞。"""
    n = 0
    for sp in blk.get("specials") or []:
        sents = aligns_by_run.get(sp.get("runNumber")) or []
        for k, v in list(sp.items()):
            if not isinstance(v, str) or k not in SP_TEXT_KEYS:
                continue
            new = clean_gap_clauses(v) if k == "title" else retext(v, sents)
            if new != v:
                sp[k] = new
                n += 1
    # 其余字段（commons / common / advice / …）：任意层级只清空档措辞。
    # 注意：clean_deep 靠「父容器重新赋值」落地，必须传 blk 本身，不能传它的副本（顶层字符串会丢改动）。
    sps = blk.pop("specials", None)
    n += clean_deep(blk)
    if sps is not None:
        blk["specials"] = sps
    return n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    n_files = n_hit = n_skip = n_text = 0
    for f in sorted(glob.glob(os.path.join(ROOT, "out", "analysis", "*", "*.json"))):
        date = os.path.basename(os.path.dirname(f))
        doc = json.load(io.open(f, encoding="utf-8"))
        changed = False
        for _rid, r in (doc.get("repos") or {}).items():
            aligns_by_run = {}                      # runNumber -> 重试叙说句
            texts_by_run = {}                       # runNumber -> 「属X型：<重试叙说>」
            for s in r.get("samples") or []:
                cls = s.get("cls") or {}
                lr = cls.get("logRca")
                sents = []
                if lr and lr.get("jobs"):
                    proj = (lr.get("project") or "").replace("/", "_")
                    run_dir = os.path.join(ROOT, "out", "logs", proj, str(lr.get("runNumber")))
                    if not os.path.isfile(os.path.join(run_dir, "run.json")):
                        n_skip += 1
                    else:
                        run = json.load(io.open(os.path.join(run_dir, "run.json"), encoding="utf-8"))
                        align = L.stage_alignment(run, set(L.deviating(s)[0]), s.get("jobs"),
                                                  L.retry_ids_in(run_dir), L.queue_timeout_ids(run_dir))
                        sents = L.retry_texts(align)
                        n_text += retext_nb(lr)          # 先改证据措辞，结论随之重算
                        concl = L.conclude(lr.get("jobs") or [], lr.get("nonBusiness") or [], align,
                                           lr.get("business"), lr.get("runRetry"))
                        aligns_by_run[s.get("runNumber")] = sents
                        if align != (lr.get("stageAlign") or []):
                            old = [a.get("stage") for a in (lr.get("stageAlign") or [])]
                            new = [a.get("stage") for a in align]
                            print("%s %-14s #%-8s align %s -> %s"
                                  % (date, doc.get("community"), lr.get("runNumber"), old, new))
                            for t in sents:
                                print("        重试叙说: %s" % t)
                            lr["stageAlign"] = align
                            changed = True
                            n_hit += 1
                        if concl != (lr.get("conclusion") or {}):
                            lr["conclusion"] = concl
                            changed = True
                aligns_by_run.setdefault(s.get("runNumber"), sents)
                texts_by_run[s.get("runNumber")] = special_fallback(cls, sents)
                k = retext_cls(cls, sents)              # 文案里的「空档」一并改成重试叙说
                if k:
                    n_text += k
                    changed = True
            for skey in ("aiSummary", "summary"):
                blk = r.get(skey)
                if isinstance(blk, dict):
                    k = retext_summary(blk, aligns_by_run)
                    k += retext_summary_align(blk, aligns_by_run,
                                              repo_align=any(aligns_by_run.values()))
                    k += fill_empty_specials(blk, texts_by_run)
                    k += drop_empty(blk)
                    if k:
                        n_text += k
                        changed = True
        n_files += 1
        if changed and not args.dry_run:
            io.open(f, "w", encoding="utf-8").write(json.dumps(doc, ensure_ascii=False, indent=1))
    print("\n扫描 %d 个分析文件，命中 stageAlign/结论变更 %d 个样本、文案改写 %d 处，"
          "跳过（无缓存日志）%d 个%s"
          % (n_files, n_hit, n_text, n_skip, "  [dry-run 未写回]" if args.dry_run else ""))


if __name__ == "__main__":
    main()

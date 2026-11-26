# -*- coding: utf-8 -*-
"""路径与归档约定 —— PR 执行时长分析（采集侧）的唯一路径出口。

归档按「<日期>/<开源组件名>.json」组织：一天一个目录，一天内一个开源组件一份明细文件
（该组件当日全部仓的逐条流水线执行）；页面弹窗与基线计算都直读该结构。

目录布局::

  out/
  ├─ archive/                              归档区：按天保留、按开源组件分文件
  │  ├─ _range.json                        本次采集的区间级汇总（仓级条数、跳过/失败清单）
  │  └─ <yyyy-mm-dd>/
  │     └─ <开源组件名>.json                 该组件当日全部仓的流水线执行明细（按流水线开始时间归属）
  ├─ analysis/                             归因分析产物：<yyyy-mm-dd>/<开源组件名>.json
  │                                        该组件当日各仓的规则定性结果（主看板行点击内联展示）
  ├─ work/                                 中间产物（每一步的原始响应），每次重跑覆盖
  ├─ state/                                run_pipeline.log、cache/collection.json
  ├─ html/                                 展示层（静态页；弹窗明细运行时直读 archive）
  └─ publish/                              公网发布产物（分片 JSON，后续 P3 生成）

口径：本 skill 只做「采集」，日期字段与看板「PR 执行时长」页一致 —— 取
【流水线开始时间 startTime】（category=ops-pr-pipeline-run-detail）。
"""
import datetime
import re
from pathlib import Path

SKILL_ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = SKILL_ROOT / "out"

ARCHIVE_ROOT = OUT_DIR / "archive"
ANALYSIS_ROOT = OUT_DIR / "analysis"
WORK_DIR = OUT_DIR / "work"
STATE_DIR = OUT_DIR / "state"
HTML_DIR = OUT_DIR / "html"
PUBLISH_DIR = OUT_DIR / "publish"

CACHE_DIR = STATE_DIR / "cache"
GEN_DIR = WORK_DIR / "_gen"
TPL_DIR = SKILL_ROOT / "tpl"
LIB_DIR = SKILL_ROOT / "lib"
CONFIG_DIR = SKILL_ROOT / "config"

# 全局口径：数据按流水线开始时间归属日期（与看板「PR 执行时长」页一致）
DATE_FIELD = "startTime"
DATE_RULE = "按【流水线开始时间 startTime】归属日期（开始时间在 [start 00:00:00, end 23:59:59] 内的流水线执行计入该日期）"

ILLEGAL = re.compile(r'[\\/:*?"<>|\r\n\t]+')


def safe_name(s, fallback="unknown"):
    """把社区名/仓名规整为可用作目录名的安全串（保留中文与常见符号）。"""
    s = str(s or "").strip()
    s = ILLEGAL.sub("_", s).strip(" .")
    s = re.sub(r"_{2,}", "_", s)
    return s[:120] or fallback


def date_of(value):
    """从 'yyyy-mm-dd' / 'yyyy-mm-dd HH:MM:SS' / ISO 串取日期部分；无效返回 None。"""
    s = str(value or "").strip()
    if len(s) < 10:
        return None
    s = s[:10]
    try:
        datetime.date.fromisoformat(s)
    except ValueError:
        return None
    return s


def archive_day_dir(date):
    """某归档日目录：archive/<yyyy-mm-dd>/（内含各开源组件的 <组件名>.json）。"""
    d = date_of(date)
    if not d:
        raise ValueError("非法日期: %r" % (date,))
    return ARCHIVE_ROOT / d


def archive_comp_file(date, community):
    """某归档日某开源组件的明细文件：archive/<yyyy-mm-dd>/<组件名>.json。"""
    return archive_day_dir(date) / (safe_name(community, "unknown_community") + ".json")


def rel(p):
    """相对 out/ 的 POSIX 路径（写入 JSON，便于移动 out 整体）。"""
    p = Path(p).resolve()
    try:
        return p.relative_to(OUT_DIR.resolve()).as_posix()
    except ValueError:
        return p.as_posix()


def iter_archive_days():
    """遍历已有归档日目录，返回 [(date_str, Path)]，按日期升序。"""
    out = []
    if not ARCHIVE_ROOT.exists():
        return out
    for d in sorted(ARCHIVE_ROOT.iterdir()):
        if d.is_dir() and date_of(d.name):
            out.append((d.name, d))
    return out


def iter_archive_comp_files(day_dir):
    """某归档日下的组件明细文件（<组件名>.json，跳过 _ 前缀），按文件名升序。"""
    day_dir = Path(day_dir)
    if not day_dir.exists():
        return []
    return [f for f in sorted(day_dir.glob("*.json")) if not f.name.startswith("_")]


# ---------------------------------------------------------------- 步骤文档信封
STEP_DOCS = {
    "step_1_scope": {
        "title": "第 1 步 采集范围圈定（产品 + 仓清单）",
        "source": "openLiBing 一级汇总（ops-overview/main）+ 仓明细（common/detail → category=ops-repo-detail）",
        "criteria": "取 config.target 指定的产品/社区，发现其下纳入运营统计的全部仓；"
                    "输出「社区 → 仓」注册表供首页展示与后续逐仓取流水线执行汇总",
        "date_field": "不涉及（范围发现）",
    },
    "step_2_repo_runs": {
        "title": "第 2 步 逐仓流水线执行明细",
        "source": "openLiBing 流水线执行明细（common/detail category=ops-pr-pipeline-run-detail，需传 projectId + repoId）",
        "criteria": DATE_RULE + "；按第 1 步看板仓清单的 projectId/repoId，拉取该仓在区间内的全部"
                                "流水线执行（含执行时长 durationMinutes、编译/测试/检查的时间与排队分钟数、NPU 卡时）；"
                                "pipelineStatus 默认 'true'（= 成功执行 COMPLETED），与看板默认口径一致",
        "date_field": DATE_FIELD,
    },
    "step_3_run_evidence": {
        "title": "第 3 步 单次流水线执行取证（证据层，预留）",
        "source": "openLiBing 流水线详情（pipeline/info，github/gitcode 走 workflow）",
        "criteria": "对采样出的异常流水线执行，按其 pipelineRunId/repoUrl 拉取 job 级逐次明细"
                    "（各任务 time / pendingTime、日志原文）；"
                    "本阶段默认不采集，供后续接 AI 根因分析时按需取证",
        "date_field": DATE_FIELD,
    },
    "step_4_archive": {
        "title": "第 4 步 逐层归档",
        "source": "第 1~2 步中间产物（out/work/）",
        "criteria": "按【流水线开始日】把区间内的流水线执行逐日拆开，落到「<日期>/<开源组件名>.json」，"
                    "一个开源组件一天一份（该组件当日全部仓的逐条执行，字段完整保留；"
                    "当天无执行的组件不建文件）；"
                    "区间级汇总（仓级条数、失败/未归属清单）落归档根 _range.json",
        "date_field": DATE_FIELD,
    },
}


def doc(step, **kw):
    """生成步骤文档信封的 _doc 字段。"""
    base = dict(STEP_DOCS.get(step) or {})
    d = {
        "step": step,
        "title": base.get("title") or step,
        "source": base.get("source") or "",
        "criteria": base.get("criteria") or "",
        "dateField": base.get("date_field") or DATE_FIELD,
        "generatedAt": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    for k, v in kw.items():
        if v is not None:
            d[k] = v
    return d


def ensure_dirs():
    for p in (ARCHIVE_ROOT, WORK_DIR, STATE_DIR, CACHE_DIR, HTML_DIR, GEN_DIR, PUBLISH_DIR):
        p.mkdir(parents=True, exist_ok=True)


ensure_dirs()

# -*- coding: utf-8 -*-
"""openLiBing PR 执行时长分析：采集段入口（step_1 圈范围 → step_2 拉流水线执行 → step_3 归档）。

本阶段只做【数据采集】，不做 AI 根因分析（AI 根因由第 2 段的取证 + AI 队列完成）。

用法:
  python run_pipeline.py                                    # 默认取「前一个自然日」单日、全部目标产品（不区分工作日）
  python run_pipeline.py --start 2026-11-06 --end 2026-11-12
  python run_pipeline.py --products mindSpeed
  python run_pipeline.py --from step2                       # 从指定步骤续跑
  python run_pipeline.py --only step2                       # 只跑单步
  python run_pipeline.py --only step6b                      # 只补当日 Top 问题榜
  python run_pipeline.py --only step6c                      # 只补共性环境归纳
  python run_pipeline.py --fresh                            # 跳过增量，全量重取
  python run_pipeline.py --no-launch-browser                # 不自动拉起 Chrome

产物:
  out/archive/<日期>/<社区名>.json        ← 采集交付物（一社区一天一份，含该社区当日全部仓的逐条执行）
  out/archive/_range.json                 ← 归档整体区间级汇总（含本次采集区间与模式）
  out/work/    第 1~2 步中间产物（原始响应，每次重跑覆盖）
  out/state/   run_pipeline.log、cache/collection.json（增量采集游标 collectedEnd）

口径: 日期一律取【流水线开始时间 startTime】，与看板「PR 执行时长」页一致
      （category=ops-pr-pipeline-run-detail，粒度=流水线执行，非 PR）；不区分工作日，
      周末与法定节假日同样统计，无执行的日按「已采集、0 条」记录。
输出纪律: 各步完整输出落 out/state/run_pipeline.log，终端只透传关键行。
"""
import argparse
import collections
import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from lib.paths import ANALYSIS_ROOT, ARCHIVE_ROOT, STATE_DIR, WORK_DIR  # noqa: E402
from lib.browser import ensure_browser  # noqa: E402
from lib.cdp_exec import (date_range_source, load_config,  # noqa: E402
                          normalize_date_range)

STEPS = [
    ("step_1_scope", "第 1 步 采集范围圈定（产品 + 仓清单）"),
    ("step_2_repo_runs", "第 2 步 逐仓流水线执行明细"),
    ("step_2b_upstream_p90", "第 2b 步 上游看板口径 P90（逐日·社区级 + 仓级）"),
    ("step_3_archive", "第 3 步 逐层归档"),
    ("step_4_analysis", "第 4 步 归因分析产物（前一日·规则定性）"),
    ("step_5_job_detail", "第 5 步 采样样本任务级明细取证（job 级等待/执行）"),
    ("step_6_baseline", "第 6 步 滚动基线（取归档末日，保证日期组件含最新一天）"),
    ("step_6b_top_problems", "第 6b 步 当日 Top 问题榜（取归档末日，供首页 Top 5）"),
    ("step_6c_common_env", "第 6c 步 跨社区共性环境问题（取归档末日，装配/合并）"),
    ("step_7_view_index", "第 7 步 重出首页 + 详情页（归档/基线/归因产物 → out/html）"),
]
NEEDS_BROWSER = {"step_1_scope", "step_2_repo_runs", "step_2b_upstream_p90",
                 "step_5_job_detail"}
KEY_LINE_MAX = 40
TAIL_LINES_ON_FAIL = 30
LOG_NAME = "run_pipeline.log"


def step_key(name):
    m = re.match(r"step_(\d+[a-z]?)", name)
    return m.group(1).lower() if m else name.lower()


def find_steps(arg):
    a = re.sub(r"^step[_-]?", "", (arg or "").strip().lower())
    if not a:
        return []
    exact = [(n, d) for n, d in STEPS if step_key(n) == a or n.lower() == arg.strip().lower()]
    if exact:
        return exact
    return [(n, d) for n, d in STEPS if step_key(n).startswith(a) or a in n.lower()]


def is_key_line(line):
    s = line.strip()
    if not s:
        return False
    if set(s) == {"="}:
        return False
    return s.startswith("==") or s.startswith("!!") or "Traceback (most recent call last)" in s


def run_step(name, desc, log_f):
    log_f.write("\n" + "=" * 60 + "\n[%s] %s\n" % (time.strftime("%H:%M:%S"), desc)
                + "=" * 60 + "\n")
    log_f.flush()
    tail = collections.deque(maxlen=TAIL_LINES_ON_FAIL)
    n_key, n_total = 0, 0
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "steps" / (name + ".py"))],
        cwd=str(ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", bufsize=1)
    for line in proc.stdout:
        line = line.rstrip("\n")
        n_total += 1
        log_f.write(line + "\n")
        log_f.flush()
        tail.append(line)
        if is_key_line(line):
            n_key += 1
            if n_key <= KEY_LINE_MAX:
                print("  | " + line, flush=True)
    proc.wait()
    if n_total > n_key:
        log_f.write("[%s] 本步共输出 %d 行（终端仅透传关键 %d 行）\n"
                    % (name, n_total, min(n_key, KEY_LINE_MAX)))
        log_f.flush()
    return proc.returncode, tail


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", help="覆盖 config 的起始日期 yyyy-mm-dd")
    ap.add_argument("--end", help="覆盖 config 的结束日期 yyyy-mm-dd")
    ap.add_argument("--products", help="覆盖 config 的目标产品，逗号分隔；all 表示全部")
    ap.add_argument("--fresh", action="store_true", help="跳过增量缓存（预留）")
    ap.add_argument("--from", dest="from_step", help="从指定步骤开始（含），如 step3")
    ap.add_argument("--only", help="只执行单个步骤，如 step3")
    ap.add_argument("--retries", type=int, default=1, help="每步失败后的自动重试次数（默认 1）")
    ap.add_argument("--no-launch-browser", action="store_true", help="采集前不自动拉起 Chrome")
    args = ap.parse_args()

    if args.start:
        os.environ["PR_START"] = args.start
    if args.end:
        os.environ["PR_END"] = args.end
    if args.products:
        os.environ["PR_PRODUCTS"] = "" if args.products.strip().lower() == "all" else args.products
    if args.fresh:
        os.environ["PR_FRESH"] = "1"

    if args.only:
        todo = find_steps(args.only)
        if not todo:
            print("未知步骤: %s（可选: %s）" % (args.only, ", ".join(n for n, _ in STEPS)))
            sys.exit(1)
    else:
        todo = STEPS
        if args.from_step:
            hit = find_steps(args.from_step)
            if not hit:
                print("未知起始步骤: %s" % args.from_step)
                sys.exit(1)
            idx = next(i for i, (n, _) in enumerate(STEPS) if n == hit[0][0])
            todo = STEPS[idx:]

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    log_path = STATE_DIR / LOG_NAME
    log_f = open(log_path, "w", encoding="utf-8", buffering=1)
    log_f.write("run_pipeline 启动 %s  参数: start=%s end=%s products=%s fresh=%s retries=%d\n"
                % (time.strftime("%Y-%m-%d %H:%M:%S"), args.start or "(config)",
                   args.end or "(config)", args.products or "(config)", args.fresh, args.retries))
    print("完整日志: out/state/%s（终端只显示关键行）" % LOG_NAME, flush=True)
    print("中间产物: out/work/  |  归档交付: out/archive/", flush=True)

    cfg_now = load_config()
    d_start, d_end = normalize_date_range(cfg_now)
    line = "目标区间: %s ~ %s（%s）" % (d_start, d_end, date_range_source(cfg_now))
    print("== " + line, flush=True)
    log_f.write(line + "\n")
    log_f.flush()

    if any(name in NEEDS_BROWSER for name, _ in todo) and not args.no_launch_browser:
        if not ensure_browser(cfg_now):
            print("!! 浏览器未就绪：采集步骤大概率失败", flush=True)
            log_f.write("浏览器未就绪，继续尝试执行（步骤内会再次报错）\n")
            log_f.flush()

    t_all = time.time()
    for name, desc in todo:
        print("\n>>> %s（%s）" % (desc, name), flush=True)
        t0 = time.time()
        attempt, rc, tail = 0, None, None
        while True:
            attempt += 1
            rc, tail = run_step(name, desc, log_f)
            if rc == 0:
                break
            if attempt <= args.retries:
                print(">>> %s 第 %d 次失败（退出码 %d），5s 后重试..." % (name, attempt, rc), flush=True)
                log_f.write("[%s] 第 %d 次尝试失败（退出码 %d），自动重试\n" % (name, attempt, rc))
                time.sleep(5)
                continue
            break
        print(">>> %s 完成，耗时 %.1fs" % (name, time.time() - t0), flush=True)
        if rc != 0:
            print("\n!! %s 最终失败（已尝试 %d 次，退出码 %d）。日志末尾 %d 行："
                  % (desc, attempt, rc, len(tail)), flush=True)
            for line in tail:
                print("  | " + line, flush=True)
            print("!! 修复后从该步骤续跑: python run_pipeline.py --from %s" % name)
            print("!! 完整日志: %s" % log_path)
            log_f.close()
            sys.exit(rc)

    print("\n" + "=" * 60)
    print("采集段完成，总耗时 %.1fs。" % (time.time() - t_all))
    print("  归档目录: %s" % ARCHIVE_ROOT)
    print("  单仓正文: <日期>/<社区名>.json（按流水线开始日逐日拆分，含该社区当日全部仓的逐条执行）")
    print("  区间汇总: _range.json（归档整体区间 + 本次采集区间）")
    print("  增量游标: out/state/cache/collection.json（collectedEnd）")
    print("  归因产物: %s/<前一日>/（详情页点击代码仓行内联展示）" % ANALYSIS_ROOT)
    print("  任务级明细: 已挂到 samples[].jobs（来源 ops-pr-pipeline-job-detail，按 pipelineRunId 逐条取）")
    print("  页面交付: out/html/（第 6 步重建基线、6b/6c 补 Top 榜与共性归纳、第 7 步重出首页与详情页；日期组件末项 = 归档末日）")
    print("  完整采集日志: %s" % log_path)
    print("-" * 60)
    print("说明: 采集 + 归档 + 归因产物 + 采样样本任务级明细 + 基线/页面重出；AI 根因分析为预留（config.analysis.enabled）。")
    print("=" * 60)
    log_f.close()


if __name__ == "__main__":
    main()

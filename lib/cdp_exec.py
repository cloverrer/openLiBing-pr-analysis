# -*- coding: utf-8 -*-
"""步骤脚本公共基础设施：配置加载、页面 JS 渲染执行、JSON 读写、日期区间归一化。

与 nightly-rca 的 cdp_exec 同构：所有取数都在真实浏览器里跑页面脚本（复用登录态），
Python 侧只负责传参、落盘与解析。
"""
import datetime
import json
import os
import subprocess
import sys
from pathlib import Path

from lib.paths import (ARCHIVE_ROOT, CACHE_DIR, GEN_DIR, HTML_DIR, LIB_DIR,
                       OUT_DIR as OUT_ROOT, PUBLISH_DIR, SKILL_ROOT, STATE_DIR,
                       TPL_DIR, WORK_DIR)

# 各步骤的落盘根目录 = 中间产物区 out/work/（第 7 步归档时才分发到 out/archive/）。
OUT_DIR = WORK_DIR

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def _deep_merge(base, over):
    """递归合并：over 的 dict 逐键合并，其余直接覆盖。用于本地私有配置叠加到 config.json。"""
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _deep_merge(base[k], v)
        else:
            base[k] = v
    return base


def load_config():
    """读取 config.json；环境变量 PR_START / PR_END / PR_PRODUCTS / PR_FRESH 可临时覆盖。

    私有覆盖走 config.local.json（已在 .gitignore 中，不进仓库）：任意字段递归覆盖 config.json。
    """
    with open(SKILL_ROOT / "config.json", encoding="utf-8") as f:
        cfg = json.load(f)
    local_path = SKILL_ROOT / "config.local.json"
    if local_path.exists():
        with open(local_path, encoding="utf-8") as f:
            _deep_merge(cfg, json.load(f))
    env = os.environ
    if env.get("PR_START"):
        cfg.setdefault("date_range", {})["start"] = env["PR_START"]
    if env.get("PR_END"):
        cfg.setdefault("date_range", {})["end"] = env["PR_END"]
    if env.get("PR_PRODUCTS"):
        cfg.setdefault("target", {})["products"] = [
            x.strip() for x in env["PR_PRODUCTS"].split(",") if x.strip()]
    if env.get("PR_FRESH"):
        cfg.setdefault("cache", {})["enabled"] = False
    return cfg


def load_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)


def normalize_date_range(cfg):
    """返回 (start, end)。每日跑数：config 留空则取「前一个自然日」单日区间。

    PR 按创建时间统计，**不区分工作日**：周末与法定节假日同样会有 PR、同样要纳入统计，
    因此默认区间就是自然日回溯一天（不做工作日回溯）。
    """
    dr = cfg.get("date_range") or {}
    start = str(dr.get("start") or "").strip()
    end = str(dr.get("end") or "").strip()
    if not start or not end:
        day = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
        start, end = day, day
    return start, end


def date_range_source(cfg):
    """默认区间的来源说明，供各步骤日志打印。"""
    dr = cfg.get("date_range") or {}
    explicit = str(dr.get("start") or "").strip() and str(dr.get("end") or "").strip()
    return "config.date_range 显式指定" if explicit else "默认：前一个自然日（含周末与法定节假日）"


def unwrap_records(resp):
    """响应包装层剥壳：{code, data:{records:[...]}} -> records 列表。"""
    data = resp
    while isinstance(data, dict) and "records" not in data:
        if not isinstance(data.get("data"), (dict, list)):
            raise RuntimeError("响应无 records，可能未登录或接口报错："
                               + json.dumps(resp, ensure_ascii=False)[:400])
        data = data["data"]
    return data["records"] if isinstance(data, dict) else data


def is_blank(v):
    """空值判定：None / 空串 / 纯空白 / '--' / '-' / 'null' / 'NaN' 视为无数据。

    用于「整仓 PR 执行时长为空则跳过」的空仓筛除（数值 0 不算空）。
    """
    if v is None:
        return True
    if isinstance(v, str):
        s = v.strip()
        return s == "" or s in ("--", "-", "null", "NULL", "None", "NaN", "nan", "/")
    if isinstance(v, float):
        return v != v  # NaN
    return False


def run_page_js(tpl_name, params, out_name, cfg, label=""):
    """渲染页面模板（注入 const PARAMS）→ node cdp_run.js 执行 → 返回解析后的 JSON。

    模板内部业务失败（未登录等）通过 {"ok": false, "error": ...} 上抛。

    标签页定位：cfg.chrome.target_id 给了就按标签页 id 精确定位（页面跳转、改 URL 都
    不影响，登录引导用）；否则退回 cfg.chrome.tab_url_substring 的 URL 子串匹配。
    """
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    GEN_DIR.mkdir(parents=True, exist_ok=True)
    tpl = (TPL_DIR / tpl_name).read_text(encoding="utf-8")
    gen_js = GEN_DIR / (out_name.replace(".json", "") + ".gen.js")
    out_file = OUT_DIR / out_name
    gen_js.write_text(
        "(async () => {\nconst PARAMS = " + json.dumps(params, ensure_ascii=False)
        + ";\nreturn " + tpl + "\n})()",
        encoding="utf-8")

    ch = cfg.get("chrome", {})
    port = str(ch.get("debug_port", 9222))
    timeout = int(ch.get("request_timeout_ms", 300000))
    tab = str(ch.get("tab_url_substring", "openlibing"))
    target = str(ch.get("target_id") or "")
    cmd = ["node", str(LIB_DIR / "cdp_run.js"), str(gen_js),
           "--out", str(out_file), "--tab", tab, "--port", port, "--timeout", str(timeout)]
    if target:
        cmd += ["--target", target]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", cwd=str(SKILL_ROOT),
                              timeout=timeout // 1000 + 60)
    except subprocess.TimeoutExpired:
        raise RuntimeError("[%s] node 进程超时被杀" % (label or tpl_name))
    summary = {}
    for line in reversed((proc.stdout or "").strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                summary = json.loads(line)
                break
            except ValueError:
                pass
    if proc.returncode != 0 or not summary.get("ok"):
        detail = summary.get("error") or (proc.stderr or "")[:600] or ("exit=" + str(proc.returncode))
        raise RuntimeError("[%s] 页面脚本执行失败: %s" % (label or tpl_name, detail))
    result = load_json(out_file)
    if isinstance(result, dict) and result.get("ok") is False:
        raise RuntimeError("[%s] %s" % (label or tpl_name, result.get("error")))
    return result


def chunks(items, size):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def parse_rate(v, hundred_scale=False):
    """比率字段解析。hundred_scale=True 时 0-100 分制归一化为 0-1；空串/None 返回 None。"""
    if v is None:
        return None
    if isinstance(v, str):
        v = v.strip()
        if v == "":
            return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if hundred_scale and f > 1.5:
        f = f / 100.0
    return f


def pct(v):
    return "{:.2%}".format(v) if v is not None else "--"

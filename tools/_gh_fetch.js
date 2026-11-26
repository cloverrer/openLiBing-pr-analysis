// GitHub Actions 日志抓取器（job 级）。
// 与 _gc_fetch.js 的落盘布局完全对齐：out/logs/<owner_repo>/<runNumber>/{run.json,manifest.json,logs/<name>__<jobId>.job.log}，
// 下游（log_rca.collect_files / stage_alignment）无需区分平台。
//
// 与 GitCode 的差异：
//   1. 鉴权走 token（环境变量 GITHUB_TOKEN 优先，其次 config.local.json 的 github.token），不需要调试 Chrome。
//   2. GitHub 只提供 **job 级** 日志（/actions/jobs/{id}/logs → 302 → 纯文本），无 step 级下载接口，故仅落 job 日志。
//   3. 无 stage 概念：按 job 名 `父 / 子` 的前缀合成 stage，供 stage_alignment 复用。
//
// 用法:
//   node tools/_gh_fetch.js --repo triton-lang/triton-ascend --run <runId> [--jobs id1,id2] [--top 3]
//        [--out out/logs] [--max-mb 30] [--timeout 90]
const fs = require('fs');
const path = require('path');

const args = process.argv.slice(2);
function argOf(f, d) { const i = args.indexOf(f); return i >= 0 ? args[i + 1] : d; }
const repo = argOf('--repo');
const runId = argOf('--run');
const jobsSel = argOf('--jobs', '');
const topN = parseInt(argOf('--top', '3'), 10);
const outRoot = argOf('--out', 'out/logs');
const maxMb = parseFloat(argOf('--max-mb', '30'));
const TIMEOUT_MS = parseInt(argOf('--timeout', '90'), 10) * 1000;

const sleep = ms => new Promise(r => setTimeout(r, ms));

function loadToken() {
  if (process.env.GITHUB_TOKEN) return process.env.GITHUB_TOKEN;
  try {
    const cfg = JSON.parse(fs.readFileSync('config.local.json', 'utf-8'));
    return (cfg.github && cfg.github.token) || '';
  } catch (e) { return ''; }
}
const TOKEN = loadToken();
const H = {
  'User-Agent': 'openlibing-pr-rca',
  'Accept': 'application/vnd.github+json',
  'Authorization': 'Bearer ' + TOKEN,
  'X-GitHub-Api-Version': '2022-11-28',
};

// 超时覆盖「读完整 body」；404/408/429/5xx 视为间歇性错误重试（GitHub 侧 404 也偶发）。
async function fetchT(url, opts, retry404) {
  let lastErr;
  for (let a = 0; a < 4; a++) {
    const ctl = new AbortController();
    const t = setTimeout(() => ctl.abort(), TIMEOUT_MS);
    try {
      const r = await fetch(url, Object.assign({ signal: ctl.signal, redirect: 'follow', headers: H }, opts));
      const txt = await r.text();
      const retryable = (r.status === 408 || r.status === 429 || r.status >= 500 || (retry404 && r.status === 404));
      if (retryable) { lastErr = new Error('http=' + r.status); await sleep(800 * (a + 1)); continue; }
      return { status: r.status, text: txt };
    } catch (e) { lastErr = e; await sleep(800 * (a + 1)); }
    finally { clearTimeout(t); }
  }
  throw lastErr;
}

const ep = s => (s ? Date.parse(s) : null);
// `A / B` 形式的 job 名取 `A` 作合成 stage；无 ` / ` 则整名即 stage。
const grpOf = n => { const s = String(n || ''); const i = s.indexOf(' / '); return i >= 0 ? s.slice(0, i) : s; };

(async () => {
  if (!repo || !runId) throw new Error('缺少 --repo 或 --run');
  if (!TOKEN) throw new Error('未配置 GitHub token（环境变量 GITHUB_TOKEN 或 config.local.json github.token）');
  const api = 'https://api.github.com/repos/' + repo + '/actions';

  const rr = await fetchT(api + '/runs/' + runId, {}, false);
  if (rr.status !== 200) throw new Error('run http=' + rr.status + ' ' + rr.text.slice(0, 150));
  const run = JSON.parse(rr.text);
  const runNumber = run.run_number || runId;

  let all = [], page = 1;
  while (true) {
    const jr = await fetchT(api + '/runs/' + runId + '/jobs?per_page=100&page=' + page, {}, false);
    if (jr.status !== 200) throw new Error('jobs http=' + jr.status + ' ' + jr.text.slice(0, 150));
    const j = JSON.parse(jr.text);
    all = all.concat(j.jobs || []);
    if (all.length >= (j.total_count || 0) || (j.jobs || []).length === 0) break;
    page++;
  }

  const stages = new Map();
  for (const b of all) {
    const g = grpOf(b.name);
    if (!stages.has(g)) stages.set(g, []);
    const st = ep(b.started_at), en = ep(b.completed_at);
    stages.get(g).push({
      id: String(b.id), name: b.name, status: b.status, conclusion: b.conclusion,
      attempt: b.run_attempt,
      start_time: st, end_time: en, cost: (st != null && en != null) ? (en - st) : 0,
      steps: (b.steps || []).map(s => ({ seq: s.number, id: s.number, name: s.name, status: s.status,
        start_time: ep(s.started_at), end_time: ep(s.completed_at) })),
    });
  }
  const stageArr = [...stages.entries()].map(([name, jobs]) => {
    const starts = jobs.map(j => j.start_time).filter(x => x != null);
    const ends = jobs.map(j => j.end_time).filter(x => x != null);
    return {
      name, identifier: name, status: '',
      start_time: starts.length ? Math.min.apply(null, starts) : null,
      end_time: ends.length ? Math.max.apply(null, ends) : null,
      jobs,
    };
  });

  const runDir = path.join(outRoot, repo.replace('/', '_'), String(runNumber));
  const logDir = path.join(runDir, 'logs');
  fs.mkdirSync(logDir, { recursive: true });
  fs.writeFileSync(path.join(runDir, 'run.json'), JSON.stringify({
    project: repo, platform: 'github', runId, runNumber, title: run.name,
    status: run.status, conclusion: run.conclusion, runAttempt: run.run_attempt,
    start: ep(run.created_at), end: ep(run.updated_at),
    stages: stageArr,
  }, null, 1), 'utf8');

  const flat = [].concat.apply([], stageArr.map(s => s.jobs));
  let picked;
  if (jobsSel) {
    const ids = jobsSel.split(',').map(s => s.trim()).filter(Boolean);
    picked = flat.filter(b => ids.includes(b.id) || ids.includes(b.name));
  } else {
    picked = flat.slice().sort((a, b) => b.cost - a.cost).slice(0, topN);
  }

  const safeName = s => String(s || 'x').replace(/[\\/:*?"<>|]+/g, '_');
  const manifest = { project: repo, platform: 'github', runId, runNumber, jobs: [] };
  for (const b of picked) {
    let r, err = null;
    try { r = await fetchT(api + '/jobs/' + b.id + '/logs', {}, true); }
    catch (e) { r = { status: 0, text: '' }; err = String(e && e.message || e); }
    let text = r.text || '';
    if (Buffer.byteLength(text) > maxMb * 1024 * 1024) {
      text = text.slice(0, Math.floor(maxMb * 1024 * 1024));   // 粗截断，避免超大日志拖垮落盘
    }
    if (r.status !== 200) err = err || ('http=' + r.status);
    const f = path.join(logDir, safeName(b.name) + '__' + b.id + '.job.log');
    fs.writeFileSync(f, text, 'utf8');
    manifest.jobs.push({ jobId: b.id, jobName: b.name, pages: 1, bytes: Buffer.byteLength(text),
      lines: text.split('\n').length, error: err, file: path.relative(outRoot, f).replace(/\\/g, '/') });
    console.log('[joblog] ' + b.name + ' bytes=' + Buffer.byteLength(text) + (err ? ' ERR ' + err : ''));
  }
  fs.writeFileSync(path.join(runDir, 'manifest.json'), JSON.stringify(manifest, null, 1), 'utf8');
  console.log(JSON.stringify({ ok: true, runDir: runDir, nJobs: picked.length }));
  process.exit(0);
})().catch(e => { console.log(JSON.stringify({ ok: false, error: String(e && e.message || e) })); process.exit(1); });

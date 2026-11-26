// CodeArts（华为云 CodeArts / openLiBing 托管）日志抓取器（job 级）。
// 与 _gc_fetch.js / _gh_fetch.js 的落盘布局完全对齐：
//   out/logs/<owner_repo>/<runNumber>/{run.json,manifest.json,logs/<name>__<jobId>.job.log}
// 下游（log_rca.collect_files / flat_jobs / stage_alignment）无需区分平台。
//
// 与 GitCode/GitHub 的差异：
//   1. CodeArts 日志**不走原生平台接口**，统一走 openLiBing 已鉴权的网关
//      /gateway/openlibing-cicd/project/pipeline/*，必须复用调试 Chrome 的登录态
//      （Cookie + csrf-token-open-li-bing），因此整段取数在 **openLiBing 页面上下文**执行。
//   2. projectId 必须是 openLiBing 的数字项目号（如 300057），传详情接口返回的 UUID 会被拒 403。
//   3. 先拉 pipeline-run/detail 拿 stages→jobs→steps（jobRunId/stepRunId），再按
//      (jobRunId, stepRunId) 拉 exec-log 分页日志；一个 CodeArts job 只有一个 step，
//      该 step 日志即整 job 的完整生命周期流（含 PRE_ENV/代码检出/编译等内部阶段）。
//
// 用法:
//   node tools/_ca_fetch.js --repo Ascend/AscendNPU-IR --project 300057 --pipeline <pipeId> --run <runId>
//        [--jobs id1,id2] [--top 3] [--out out/logs] [--port 9222] [--max-mb 20] [--timeout 120]
const fs = require('fs');
const path = require('path');
const http = require('http');

const args = process.argv.slice(2);
function argOf(f, d) { const i = args.indexOf(f); return i >= 0 ? args[i + 1] : d; }
const repo = argOf('--repo');
const runId = argOf('--run');
const pipelineId = argOf('--pipeline');
const projectId = argOf('--project');
const jobsSel = argOf('--jobs', '');
const topN = parseInt(argOf('--top', '3'), 10);
const outRoot = argOf('--out', 'out/logs');
const port = parseInt(argOf('--port', '9222'), 10);
const maxMb = parseFloat(argOf('--max-mb', '20'));
const TIMEOUT_MS = parseInt(argOf('--timeout', '120'), 10) * 1000;
const sleep = ms => new Promise(r => setTimeout(r, ms));

function httpJSON(method, p) {
  return new Promise((resolve, reject) => {
    const req = http.request({ host: '127.0.0.1', port, path: p, method }, r => {
      let d = ''; r.on('data', c => d += c);
      r.on('end', () => { try { resolve(JSON.parse(d)); } catch (e) { reject(e); } });
    });
    req.on('error', reject);
    req.setTimeout(8000, () => req.destroy(new Error('CDP 请求超时: ' + p)));
    req.end();
  });
}

// 在 openLiBing 页面上下文里执行：拉详情 + 分页拉日志。返回可 JSON 序列化的结构。
function PAGE(P) {
  return (async () => {
    const csrf = (document.cookie.split('; ').find(c => c.startsWith('csrf-token-open-li-bing=')) || '').split('=').slice(1).join('=');
    if (!csrf) return { ok: false, error: 'NOT_LOGGED_IN：请先在调试 Chrome 中登录 openLiBing' };
    const HJ = { 'Content-Type': 'application/json', 'Csrf-Token-Open-Li-Bing': csrf };
    const HG = { 'Csrf-Token-Open-Li-Bing': csrf };
    const G = '/gateway/openlibing-cicd';
    const slp = ms => new Promise(r => setTimeout(r, ms));

    const du = G + '/project/pipeline/pipeline-run/detail?projectId=' + P.projectId
      + '&pipelineId=' + encodeURIComponent(P.pipelineId)
      + '&pipelineRunId=' + encodeURIComponent(P.runId);
    let dj;
    try {
      const r = await fetch(du, { headers: HG, credentials: 'include' });
      dj = await r.json();
    } catch (e) { return { ok: false, error: 'detail 请求异常: ' + String(e && e.message || e) }; }
    if (!dj || dj.code !== 200) {
      return { ok: false, error: 'detail code=' + (dj && dj.code) + ' ' + ((dj && (dj.msg || dj.messageCn)) || '') };
    }
    const d = dj.data || {};
    const stages = (d.stages || []).map(s => ({
      name: s.name, status: s.status, sequence: s.sequence,
      jobs: (s.jobs || s.job_list || []).map(b => ({
        id: b.id || b.job_id, name: b.name, status: b.status,
        start_time: b.start_time, end_time: b.end_time,
        last_dispatch_id: b.last_dispatch_id || '',
        steps: (b.steps || []).map(t => ({ id: t.id || t.step_id, name: t.name, status: t.status,
          last_dispatch_id: t.last_dispatch_id || '' })),
      })),
    }));

    const flat = [];
    for (const s of stages) for (const b of s.jobs) flat.push({ stage: s.name, job: b });

    let picked;
    if (P.jobs && P.jobs.length) {
      const ids = P.jobs.map(String);
      picked = flat.filter(x => ids.includes(String(x.job.id)) || ids.includes(String(x.job.name)));
    } else {
      picked = flat.filter(x => (x.job.start_time && x.job.end_time && (x.job.steps || []).length))
        .sort((a, b) => (b.job.end_time - b.job.start_time) - (a.job.end_time - a.job.start_time))
        .slice(0, P.top);
    }

    const maxBytes = P.maxMb * 1024 * 1024;
    const logs = {}, metas = {};
    for (const sel of picked) {
      const job = sel.job;
      if (!(job.steps || []).length) { logs[job.id] = ''; metas[job.id] = { error: 'no-step' }; continue; }
      const step = job.steps.find(t => String(t.name) === String(job.name)) || job.steps[0];
      const parts = [];
      let bytes = 0, pages = 0, start = 0, end = 0, err = null, truncated = false;
      const t0 = Date.now();
      while (pages < P.maxPages) {
        if (Date.now() - t0 > P.maxMs) { truncated = true; break; }
        if (bytes >= maxBytes) { truncated = true; break; }
        let j;
        try {
          const r = await fetch(G + '/project/pipeline/exec-log', {
            method: 'POST', headers: HJ, credentials: 'include',
            body: JSON.stringify({ projectId: P.projectId, pipelineId: P.pipelineId, pipelineRunId: P.runId,
              jobRunId: job.id, stepRunId: step.id, sort: 'asc', limit: P.limit,
              startOffset: Number(start), endOffset: Number(end) }),
          });
          j = await r.json();
        } catch (e) { err = 'exec-log 异常: ' + String(e && e.message || e); break; }
        if (!j || j.code !== 200) {
          err = 'exec-log code=' + (j && j.code) + ' ' + ((j && (j.msg || j.messageCn)) || '');
          break;
        }
        const dd = j.data || {};
        const txt = (typeof dd.log === 'string') ? dd.log : '';
        if (!txt) break;
        parts.push(txt); bytes += txt.length; pages += 1;
        if (!dd.has_more) break;
        const next = Number(dd.end_offset);
        if (!isFinite(next) || next <= start) break;
        start = next; end = start + P.limit;
        await slp(30);
      }
      logs[job.id] = parts.join('');
      metas[job.id] = { pages: pages, bytes: bytes, truncated: truncated, error: err,
        stepId: step.id, stepName: step.name };
    }

    return {
      ok: true,
      run: { id: d.id, run_number: d.run_number, status: d.status, start_time: d.start_time,
        end_time: d.end_time, pipeline_id: d.pipeline_id, name: d.name || d.pipeline_name || '' },
      stages: stages, logs: logs, metas: metas,
    };
  })();
}

(async () => {
  if (!repo || !runId || !pipelineId || !projectId) {
    throw new Error('缺少 --repo / --run / --pipeline / --project');
  }
  const list = await httpJSON('GET', '/json/list');
  const pg = (list || []).find(t => t.type === 'page' && (t.url || '').includes('openlibing'));
  if (!pg || !pg.webSocketDebuggerUrl) {
    throw new Error('未找到 openLiBing 标签页，请先启动带 --remote-debugging-port 的 Chrome 并登录');
  }

  const ws = new WebSocket(pg.webSocketDebuggerUrl);
  let id = 0;
  const pending = new Map();
  ws.addEventListener('message', ev => {
    const m = JSON.parse(ev.data);
    if (m.id && pending.has(m.id)) {
      const p = pending.get(m.id); pending.delete(m.id);
      m.error ? p.rej(new Error(JSON.stringify(m.error))) : p.res(m.result);
    }
  });
  await new Promise((res, rej) => { ws.addEventListener('open', res, { once: true }); ws.addEventListener('error', rej, { once: true }); });
  const send = (method, params = {}) => new Promise((res, rej) => {
    const mid = ++id; pending.set(mid, { res, rej });
    ws.send(JSON.stringify({ id: mid, method, params }));
  });

  const params = {
    projectId: Number(projectId) || projectId, pipelineId: pipelineId, runId: runId,
    jobs: jobsSel ? jobsSel.split(',').map(s => s.trim()).filter(Boolean) : [],
    top: topN, maxMb: maxMb, maxPages: 500, maxMs: TIMEOUT_MS - 5000, limit: 2000,
  };
  const expr = '(' + PAGE.toString() + ')(' + JSON.stringify(params) + ')';
  let res, err = null;
  try {
    const r = await send('Runtime.evaluate', { expression: expr, awaitPromise: true, returnByValue: true, userGesture: true });
    if (r.exceptionDetails) err = 'EXC: ' + JSON.stringify(r.exceptionDetails).slice(0, 800);
    res = r.result && ('value' in r.result) ? r.result.value : undefined;
  } catch (e) { err = 'EVAL_ERR: ' + e.message; }
  ws.close();
  if (err) throw new Error(err);
  if (!res || !res.ok) throw new Error((res && res.error) || '页面执行返回空');

  const d = res.run || {};
  const runNumber = d.run_number || runId;
  const stages = (res.stages || []).map(s => ({
    name: s.name, identifier: s.name, status: s.status,
    start_time: (s.jobs || []).reduce((m, b) => { const v = b.start_time; return (v && (m === null || v < m)) ? v : m; }, null),
    end_time: (s.jobs || []).reduce((m, b) => { const v = b.end_time; return (v && (m === null || v > m)) ? v : m; }, null),
    jobs: (s.jobs || []).map(b => ({
      id: b.id, name: b.name, status: b.status, start_time: b.start_time, end_time: b.end_time,
      cost: (b.start_time && b.end_time) ? (b.end_time - b.start_time) : 0,
      last_dispatch_id: b.last_dispatch_id || '',
      steps: (b.steps || []).map((t, i) => ({ seq: i + 1, id: t.id, name: t.name, status: t.status,
        start_time: b.start_time, end_time: b.end_time })),
    })),
  }));

  const runDir = path.join(outRoot, repo.replace('/', '_'), String(runNumber));
  const logDir = path.join(runDir, 'logs');
  fs.mkdirSync(logDir, { recursive: true });
  fs.writeFileSync(path.join(runDir, 'run.json'), JSON.stringify({
    project: repo, platform: 'codearts', runId, runNumber, title: d.name || '', status: d.status,
    start: d.start_time, end: d.end_time, stages: stages,
  }, null, 1), 'utf8');

  const safeName = s => String(s || 'x').replace(/[\\/:*?"<>|]+/g, '_');
  const manifest = { project: repo, platform: 'codearts', runId, runNumber, jobs: [] };
  const selectedIds = new Set(Object.keys(res.logs || {}));
  for (const st of stages) for (const b of st.jobs) {
    if (!selectedIds.has(String(b.id))) continue;
    const text = res.logs[b.id] || '';
    const meta = (res.metas || {})[b.id] || {};
    const f = path.join(logDir, safeName(b.name) + '__' + b.id + '.job.log');
    fs.writeFileSync(f, text, 'utf8');
    manifest.jobs.push({ jobId: b.id, jobName: b.name, stepId: meta.stepId || '',
      pages: meta.pages || 0, bytes: Buffer.byteLength(text),
      lines: text.split('\n').length, truncated: !!meta.truncated, error: meta.error || null,
      file: path.relative(outRoot, f).replace(/\\/g, '/') });
    console.log('[joblog] ' + b.name + ' bytes=' + Buffer.byteLength(text)
      + ' pages=' + (meta.pages || 0) + (meta.error ? ' ERR ' + meta.error : ''));
  }
  fs.writeFileSync(path.join(runDir, 'manifest.json'), JSON.stringify(manifest, null, 1), 'utf8');
  console.log(JSON.stringify({ ok: true, runDir: runDir, nJobs: manifest.jobs.length }));
  process.exit(0);
})().catch(e => { console.log(JSON.stringify({ ok: false, error: String(e && e.message || e) })); process.exit(1); });

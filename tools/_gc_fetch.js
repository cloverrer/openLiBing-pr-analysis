// GitCode Actions 日志抓取器（job 级 + step 级）。
// 复用调试 Chrome 登录 cookie，Node 侧直连 GitCode API。
// 用法:
//   node tools/_gc_fetch.js --project Ascend/pytorch --run <runId> [--stage UT] [--top 3] [--jobs id1,id2]
//        [--job-log] [--steps] [--out out/logs] [--port 9222] [--max-mb 30]
// 说明: 默认仅抓 step 级日志（分析用）；--job-log 额外抓 job(运行器)级日志。
const fs = require('fs');
const path = require('path');
const http = require('http');

const args = process.argv.slice(2);
function argOf(f, d) { const i = args.indexOf(f); return i >= 0 ? args[i + 1] : d; }
const project = argOf('--project');
const runId = argOf('--run');
const stageFilter = argOf('--stage', '');
const topN = parseInt(argOf('--top', '3'), 10);
const jobsSel = argOf('--jobs', '');
const wantJobLog = args.includes('--job-log');
// --meta-only：只刷新 run.json（含平台重试暂停时长），不抓任何日志；用于回填阶段显示时长口径
const metaOnly = args.includes('--meta-only');
const wantSteps = args.includes('--steps') || (!wantJobLog && !metaOnly);
const outRoot = argOf('--out', 'out/logs');
const port = parseInt(argOf('--port', '9222'), 10);
const maxMb = parseFloat(argOf('--max-mb', '30'));
const maxSteps = parseInt(argOf('--max-steps', '2'), 10);
// 强制纳入的步骤名（正则）：短步骤（checkout/初始化）里才有 git 拉取、依赖下载等非业务信号，
// 按耗时 Top-N 会漏掉它们，所以额外按名字补齐。
const stepsNameRe = argOf('--steps-name', '');
const apiBase = 'https://web-api.gitcode.com/api/v2/projects/' + encodeURIComponent(project) + '/actions';
const sleep = ms => new Promise(r => setTimeout(r, ms));
const PAGE_DELAY = 0;
const TIMEOUT_MS = parseInt(argOf('--timeout', '45'), 10) * 1000;
// GitCode 日志接口每页固定约 2.5KB 且不接受 limit/page_size，字节上限会退化成上千次请求；
// 叠加偶发卡页（每次 40s×4 重试）会让单个日志抓取拉到十几分钟。故再加一道「页数硬上限」，
// 保证单次 pullAll 请求次数有界（信号集中在日志头部，截断尾部业务流水无碍证据提取）。
const MAX_PAGES = parseInt(argOf('--max-pages', '200'), 10);

// GitCode 单个请求会偶发挂死（响应头很快返回但 body 长时间不结束，即网络抖动），
// 超时必须覆盖「读完整 body」，否则会在 r.text() 上无限等待，导致整批卡住。
// 另外 GitCode 会间歇性返回 404(NOT_PATH)/429/5xx（报错原文「接口错误，稍后重试」），
// 同一个合法请求可能上一秒成功、下一秒 404，因此这些状态码也必须重试。
async function fetchT(url, opts) {
  let lastErr;
  for (let a = 0; a < 3; a++) {
    const ctl = new AbortController();
    const t = setTimeout(() => ctl.abort(), TIMEOUT_MS);
    try {
      const r = await fetch(url, Object.assign({ signal: ctl.signal }, opts));
      const txt = await r.text();
      if (r.status === 404 || r.status === 408 || r.status === 429 || r.status >= 500) {
        lastErr = new Error('http=' + r.status);
        await sleep(700 * (a + 1));
        continue;
      }
      return { status: r.status, text: txt };
    } catch (e) { lastErr = e; await sleep(700 * (a + 1)); }
    finally { clearTimeout(t); }
  }
  throw lastErr;
}

function httpJSON(method, p) {
  return new Promise((resolve, reject) => {
    const req = http.request({ host: '127.0.0.1', port, path: p, method }, r => {
      let d = ''; r.on('data', c => d += c); r.on('end', () => { try { resolve(JSON.parse(d)); } catch (e) { reject(e); } });
    });
    req.on('error', reject);
    req.setTimeout(8000, () => { req.destroy(new Error('CDP 请求超时: ' + p)); });
    req.end();
  });
}

(async () => {
  if (!project || !runId) throw new Error('缺少 --project 或 --run');
  const ver = await httpJSON('GET', '/json/version');
  const ws = new WebSocket(ver.webSocketDebuggerUrl);
  let id = 0; const pending = new Map();
  ws.addEventListener('message', ev => { const m = JSON.parse(ev.data); if (m.id && pending.has(m.id)) { const p = pending.get(m.id); pending.delete(m.id); m.error ? p.rej(new Error(JSON.stringify(m.error))) : p.res(m.result); } });
  await new Promise((res, rej) => { ws.addEventListener('open', res, { once: true }); ws.addEventListener('error', rej, { once: true }); });
  const send = (method, params = {}) => new Promise((res, rej) => { const mid = ++id; pending.set(mid, { res, rej }); ws.send(JSON.stringify({ id: mid, method, params })); });

  const all = await (async () => {
    try { return await send('Storage.getCookies'); } catch (e) {}
    const ts = await send('Target.getTargets');
    const pg = (ts.targetInfos || []).find(t => t.type === 'page' && !/^(devtools|chrome)/.test(t.url));
    if (!pg) throw new Error('未找到可用标签页');
    const att = await send('Target.attachToTarget', { targetId: pg.targetId, flatten: true });
    return await new Promise((res, rej) => { const mid = ++id; pending.set(mid, { res, rej }); ws.send(JSON.stringify({ id: mid, method: 'Network.getAllCookies', params: {}, sessionId: att.sessionId })); });
  })();
  const cookieHeader = (all.cookies || []).filter(c => (c.domain || '').includes('gitcode.com')).map(c => c.name + '=' + c.value).join('; ');
  ws.close();
  if (!cookieHeader) throw new Error('未取到 gitcode cookie，请先登录调试 Chrome');

  const H = {
    'Cookie': cookieHeader, 'Accept': 'application/json, text/plain, */*',
    'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8', 'Origin': 'https://gitcode.com', 'Referer': 'https://gitcode.com/',
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36',
    'sec-ch-ua': '"Chromium";v="157", "Not_A Brand";v="24"', 'sec-ch-ua-mobile': '?0', 'sec-ch-ua-platform': '"Windows"',
    'sec-fetch-dest': 'empty', 'sec-fetch-mode': 'cors', 'sec-fetch-site': 'same-site',
  };
  const getRun = async () => { let r; try { r = await fetchT(apiBase + '/workflow-runs/' + runId + '?attempt=1', { headers: H }); } catch (e) { throw new Error('run 请求超时/失败: ' + String(e && e.message || e)); } if (r.status !== 200) throw new Error('run http=' + r.status + ' ' + r.text.slice(0, 150)); return JSON.parse(r.text); };
  const postLogs = async (jobId, query, offset) => {
    let r;
    try { r = await fetchT(apiBase + '/workflow-runs/' + runId + '/jobs/' + jobId + '/logs' + (query || ''), { method: 'POST', headers: Object.assign({ 'Content-Type': 'application/json' }, H), body: JSON.stringify({ offset: offset }) }); }
    catch (e) { return { error: 'timeout', body: String(e && e.message || e) }; }
    if (r.status !== 200) return { error: 'http=' + r.status, body: r.text.slice(0, 150) };
    try { return JSON.parse(r.text); } catch (e) { return { error: 'parse' }; }
  };
  const pullAll = async (jobId, query) => {
    let off = 0, more = true, parts = [], pages = 0, bytes = 0;
    const cap = maxMb * 1024 * 1024;
    while (more && bytes < cap && pages < MAX_PAGES) {
      const j = await postLogs(jobId, query, off);
      if (j.error) return { error: j.error, body: j.body, text: parts.join('') };
      const chunk = j.log || '';
      parts.push(chunk); bytes += Buffer.byteLength(chunk); off = j.end_offset; more = !!j.has_more; pages++;
      if (!chunk) break;
      await sleep(PAGE_DELAY);
    }
    return { text: parts.join(''), pages: pages, bytes: bytes, truncated: bytes >= cap };
  };

  const run = await getRun();
  const runNumber = run.run_number || runId;
  const jobs = [];
  for (const st of (run.stages || [])) for (const b of (st.jobs || [])) {
    jobs.push({ stageName: st.name, stageId: st.identifier, id: b.id, name: b.name, status: b.status,
                start: b.start_time, end: b.end_time, cost: b.execute_cost_time || 0,
                steps: (b.steps || []).map(s => ({ seq: s.sequence, id: s.id, name: s.name, status: s.status, start: s.start_time, end: s.end_time, dur: (s.start_time && s.end_time) ? (s.end_time - s.start_time) : null })) });
  }
  let picked;
  if (jobsSel) { const ids = jobsSel.split(',').map(s => s.trim()).filter(Boolean); picked = jobs.filter(b => ids.includes(b.id) || ids.includes(b.name)); }
  else {
    let pool = jobs.filter(b => (b.status || '') === 'COMPLETED' && (b.end || 0) > 0);
    if (stageFilter) pool = pool.filter(b => (b.stageName || '').includes(stageFilter) || (b.stageId || '').includes(stageFilter));
    picked = pool.sort((a, b) => b.cost - a.cost).slice(0, topN);
  }

  const runDir = path.join(outRoot, project.replace('/', '_'), String(runNumber));
  const logDir = path.join(runDir, 'logs');
  fs.mkdirSync(logDir, { recursive: true });
  // pause_time = 平台重试导致的暂停（挂起）时长；阶段/流水线的「显示时长」= span − pause。
  // 页面按 pause 对齐 GitCode 展示口径，故一并落盘（run 级 pause + 逐阶段 pause_time）。
  // depends_on = 该任务显式声明的上游依赖（同一原生阶段内的串行编排依据）；
  // inherited_from_job_run_id = 任务承接自前一次执行的 id（平台重试继承标记，非空即被重试过）；
  // apply_time = 平台下发时刻。三者与 pause_time 一起构成「区分正常串行 vs 平台重试」的原生证据。
  fs.writeFileSync(path.join(runDir, 'run.json'), JSON.stringify({ project, runId, runNumber, title: run.title, status: run.status, start: run.start_time, end: run.end_time, pause: run.pause_time || 0, stages: (run.stages || []).map(st => ({ name: st.name, identifier: st.identifier, status: st.status, start_time: st.start_time, end_time: st.end_time, pause_time: st.pause_time || 0, jobs: (st.jobs || []).map(b => ({ id: b.id, name: b.name, status: b.status, start_time: b.start_time, end_time: b.end_time, cost: b.execute_cost_time, depends_on: b.depends_on || [], inherited_from_job_run_id: b.inherited_from_job_run_id || null, apply_time: b.apply_time, steps: (b.steps || []).map(s => ({ seq: s.sequence, id: s.id, name: s.name, status: s.status, start_time: s.start_time, end_time: s.end_time })) })) })) }, null, 1), 'utf8');
  if (metaOnly) { console.log(JSON.stringify({ ok: true, runDir: runDir, metaOnly: true })); process.exit(0); }

  const safeName = s => String(s || 'x').replace(/[\\/:*?"<>|]+/g, '_');
  const manifest = { project, runId, runNumber, jobs: [] };
  for (const b of picked) {
    const rec = { stageName: b.stageName, jobId: b.id, jobName: b.name, costMs: b.cost, steps: [], files: [] };
    if (wantJobLog) {
      const r = await pullAll(b.id, '');
      const f = path.join(logDir, safeName(b.name) + '__' + b.id + '.job.log');
      fs.writeFileSync(f, r.text || '', 'utf8');
      rec.jobLog = { error: r.error, pages: r.pages, bytes: r.bytes, lines: (r.text || '').split('\n').length, file: path.relative(outRoot, f).replace(/\\/g, '/') };
      console.log('[joblog] ' + b.name + ' bytes=' + (r.bytes || 0) + (r.error ? ' ERR ' + r.error : ''));
    }
    if (wantSteps) {
      let steps = b.steps.slice().sort((a, c) => (c.dur || 0) - (a.dur || 0)).slice(0, maxSteps);
      if (stepsNameRe) {
        const extra = b.steps.filter(s => new RegExp(stepsNameRe, 'i').test(String(s.name || '')) && !steps.some(x => x.id === s.id));
        steps = steps.concat(extra);
      }
      for (const s of steps) {
        const r = await pullAll(b.id, '?step_run_id=' + s.id);
        const f = path.join(logDir, safeName(b.name) + '__' + b.id + '__s' + s.seq + '_' + safeName(s.name) + '.step.log');
        fs.writeFileSync(f, r.text || '', 'utf8');
        rec.steps.push({ seq: s.seq, name: s.name, durMs: s.dur, pages: r.pages, bytes: r.bytes, lines: (r.text || '').split('\n').length, truncated: r.truncated, error: r.error, file: path.relative(outRoot, f).replace(/\\/g, '/') });
        console.log('[steplog] ' + b.name + ' / ' + s.name + ' dur=' + Math.round((s.dur || 0) / 1000) + 's bytes=' + (r.bytes || 0) + (r.error ? ' ERR ' + r.error : ''));
      }
    }
    manifest.jobs.push(rec);
  }
  fs.writeFileSync(path.join(runDir, 'manifest.json'), JSON.stringify(manifest, null, 1), 'utf8');
  console.log(JSON.stringify({ ok: true, runDir: runDir, nJobs: picked.length }));
  process.exit(0);
})().catch(e => { console.log(JSON.stringify({ ok: false, error: String(e && e.message || e) })); process.exit(1); });

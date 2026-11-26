(async () => {
  // 上游看板口径 P90 采集（逐日，社区级 + 仓级）。
  // ① POST /manage/ops-overview/main        → 每行一个社区(产品)：prDurationP90 / buildQueueP90 / dtQueueP90
  // ② POST /manage/common/detail (ops-repo-detail) → 每行一个仓：prDuration / buildQueueP90 / dtQueueP90
  // 逐日调用（接口按 statDate 返回当日口径），上游排队 P90 与我们逐条明细口径不同，必须以它为准。
  const csrf = (document.cookie.split('; ').find(c => c.startsWith('csrf-token-open-li-bing=')) || '').split('=').slice(1).join('=');
  if (!csrf) return JSON.stringify({ ok: false, error: 'NOT_LOGGED_IN：请先在调试 Chrome 中登录 openLiBing' });
  const H = { 'Content-Type': 'application/json', 'Csrf-Token-Open-Li-Bing': csrf };
  const BASE = '/gateway/openlibing-ops/manage';
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const MAX_TRY = Math.max(1, Number(PARAMS.maxTry) || 3);
  const BACKOFF = (Array.isArray(PARAMS.retryBackoffMs) && PARAMS.retryBackoffMs.length)
    ? PARAMS.retryBackoffMs : [1000, 2000];
  const DELAY = Math.max(0, Number(PARAMS.delay) || 200);
  const PAGE = Math.min(100, Math.max(1, Number(PARAMS.pageSize) || 100));

  function last_error(r) {
    const x = (r && r.resp) || {};
    return x.error || x.messageCn || x.msg || ('code=' + x.code) || 'unknown';
  }
  async function jsonCall(method, url, body) {
    let last = { code: -1, error: 'UNKNOWN' };
    for (let i = 1; i <= MAX_TRY; i++) {
      try {
        const opt = { method, headers: H };
        if (body !== undefined) opt.body = JSON.stringify(body);
        const res = await fetch(url, opt);
        const text = (await res.text()) || '';
        let json = null;
        if (text.trim()) {
          try { json = JSON.parse(text); } catch (e) {
            last = { code: -1, error: 'JSON_PARSE_FAIL: ' + String(e && e.message || e), http: res.status, attempt: i };
          }
        } else {
          last = { code: -1, error: 'EMPTY_BODY：响应体为空', http: res.status, attempt: i };
        }
        if (json) {
          if (json.code === 200 && json.data != null) return { ok: true, resp: json, attempts: i };
          last = Object.assign({}, json, { error: json.messageCn || json.msg || ('code=' + json.code), http: res.status, attempt: i });
        }
      } catch (e) {
        last = { code: -1, error: String(e && e.message || e), attempt: i };
      }
      if (i < MAX_TRY) await sleep(Number(BACKOFF[Math.min(i - 1, BACKOFF.length - 1)]) || 1000);
    }
    return { ok: false, resp: last, attempts: MAX_TRY };
  }
  const num = v => (v === null || v === undefined || v === '' || v === '--' || v === '-') ? null : Number(v);

  const days = PARAMS.days || [];
  const targets = PARAMS.targets || [];
  const out = { ok: true, community: {}, repo: {}, failures: [], calls: 0 };

  for (const d of days) {
    // ① 社区级（一次拉全量社区）
    for (let page = 1; page <= 50; page++) {
      const r = await jsonCall('POST', BASE + '/ops-overview/main',
        { startDate: d, endDate: d, page: page, pageSize: PAGE });
      out.calls++;
      if (!r.ok) { out.failures.push({ day: d, level: 'community', error: last_error(r) }); break; }
      const data = r.resp.data || {};
      const recs = data.records || [];
      for (const x of recs) {
        const nm = x.projectName;
        if (!nm) continue;
        (out.community[nm] = out.community[nm] || {})[d] = {
          runP90: num(x.prDurationP90), buildPendP90: num(x.buildQueueP90),
          dtPendP90: num(x.dtQueueP90), targetMinutes: num(x.targetMinutes), statDate: x.statDate,
        };
      }
      const total = (data.total != null) ? data.total : recs.length;
      if (!recs.length || page * PAGE >= total) break;
      if (DELAY) await sleep(DELAY);
    }
    // ② 仓级（逐社区）
    for (const t of targets) {
      for (let p = 1; p <= 50; p++) {
        const r = await jsonCall('POST', BASE + '/common/detail',
          { category: 'ops-repo-detail', projectId: t.projectId, startDate: d, endDate: d, page: p, pageSize: PAGE });
        out.calls++;
        if (!r.ok) { out.failures.push({ day: d, level: 'repo', community: t.name, error: last_error(r) }); break; }
        const data = r.resp.data || {};
        const recs = data.records || [];
        for (const x of recs) {
          if (!x || !x.repoId) continue;
          const key = t.name + '|' + x.repoId;
          (out.repo[key] = out.repo[key] || {})[d] = {
            runP90: num(x.prDuration), buildPendP90: num(x.buildQueueP90), dtPendP90: num(x.dtQueueP90),
          };
        }
        const total = (data.total != null) ? data.total : recs.length;
        if (!recs.length || p * PAGE >= total) break;
        if (DELAY) await sleep(DELAY);
      }
      if (DELAY) await sleep(DELAY);
    }
    if (DELAY) await sleep(DELAY);
  }
  return JSON.stringify(out);
})()

(async () => {
  // 第 2 步：逐仓流水线执行明细（看板口径）
  // POST /gateway/openlibing-ops/manage/common/detail
  //   {category:'ops-pr-pipeline-run-detail', projectId, repoId, repoUrl, startDate, endDate,
  //    page, pageSize, pipelineStatus:'true', filterByShowConfig:true}
  // 关键：① 粒度为「流水线执行」而非 PR（同一 PR 可重跑多次）；② projectId 必填（缺失返回 40001）；
  //       ③ 按【流水线开始时间 startTime】归属日期，与看板「PR 执行时长」页一致。
  const csrf = (document.cookie.split('; ').find(c => c.startsWith('csrf-token-open-li-bing=')) || '').split('=').slice(1).join('=');
  if (!csrf) return JSON.stringify({ ok: false, error: 'NOT_LOGGED_IN：请先在调试 Chrome 中登录 openLiBing' });
  const H = { 'Content-Type': 'application/json', 'Csrf-Token-Open-Li-Bing': csrf };
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const MAX_TRY = Math.max(1, Number(PARAMS.maxTry) || 3);
  const BACKOFF = (Array.isArray(PARAMS.retryBackoffMs) && PARAMS.retryBackoffMs.length)
    ? PARAMS.retryBackoffMs : [1000, 2000];
  const CONC = Math.max(1, Number(PARAMS.conc) || 1);
  const out = {};

  function last_error(r) {
    const x = (r && r.resp) || {};
    return x.error || x.messageCn || x.msg || ('code=' + x.code) || 'unknown';
  }

  async function fetchRepo(rep) {
    const recs = [];
    let page = 1, total = 0, last = null, lastErr = null;
    for (let t = 1; t <= MAX_TRY; t++) {
      try {
        let done = false;
        for (; !done;) {
          const body = {
            category: 'ops-pr-pipeline-run-detail',
            projectId: rep.projectId, repoId: rep.repoId, repoUrl: rep.repoUrl || '',
            startDate: PARAMS.startDate, endDate: PARAMS.endDate,
            page: page, pageSize: PARAMS.pageSize,
            filterByShowConfig: true,
            pipelineStatus: PARAMS.pipelineStatus,
          };
          const res = await fetch('/gateway/openlibing-ops/manage/common/detail',
            { method: 'POST', headers: H, body: JSON.stringify(body) });
          const text = (await res.text()) || '';
          if (!text.trim()) { lastErr = 'EMPTY_BODY：响应体为空（http ' + res.status + '）'; break; }
          try { last = JSON.parse(text); } catch (e) { lastErr = 'JSON_PARSE_FAIL: ' + String(e && e.message || e); break; }
          if (last.code !== 200) { lastErr = last.messageCn || last.msg || ('code=' + last.code); break; }
          const d = (last && last.data) || {};
          const list = d.records || [];
          recs.push(...list);
          total = d.total || recs.length;
          if (!list.length || recs.length >= total) { lastErr = null; done = true; }
          else { page += 1; await sleep(PARAMS.delay); }
        }
      } catch (e) { lastErr = String(e && e.message || e); }
      if (!lastErr) break;
      if (t < MAX_TRY) await sleep(Number(BACKOFF[Math.min(t - 1, BACKOFF.length - 1)]) || 1000);
    }
    if (lastErr) out[rep.key] = { code: -1, error: lastErr + '（已重试 ' + MAX_TRY + ' 次）' };
    else out[rep.key] = Object.assign({}, last, { data: { records: recs, total: total } });
  }

  for (let i = 0; i < PARAMS.repos.length; i += CONC) {
    await Promise.all(PARAMS.repos.slice(i, i + CONC).map(fetchRepo));
    if (i + CONC < PARAMS.repos.length) await sleep(PARAMS.delay);
  }
  return JSON.stringify({ ok: true, startDate: PARAMS.startDate, endDate: PARAMS.endDate, runs: out });
})()

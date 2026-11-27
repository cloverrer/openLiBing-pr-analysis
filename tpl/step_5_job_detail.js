(async () => {
  // 第 5 步：采样样本的任务级明细（job 级等待 / 执行时长）
  // POST /gateway/openlibing-ops/manage/common/detail
  //   {category:'ops-pr-pipeline-job-detail', projectId, startDate, endDate,
  //    page, pageSize, sortField:'jobType', sortRule:'asc',
  //    pipelineRunId, repoId, repoUrl}
  // 关键：① pipelineRunId 必填，接口只支持按【单个 pipelineRunId】取，无法批量；
  //       ② 不传 pipelineRunId / 只传 repoId 一律返回 code=40001 请求参数异常；
  //       ③ 同一 PR 可能重跑多次，一次执行 = 一个 pipelineRunId = 一份任务清单。
  const csrf = (document.cookie.split('; ').find(c => c.startsWith('csrf-token-open-li-bing=')) || '').split('=').slice(1).join('=');
  if (!csrf) return JSON.stringify({ ok: false, error: 'NOT_LOGGED_IN：请先在调试 Chrome 中登录 openLiBing' });
  const H = { 'Content-Type': 'application/json', 'Csrf-Token-Open-Li-Bing': csrf };
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const MAX_TRY = Math.max(1, Number(PARAMS.maxTry) || 3);
  const BACKOFF = (Array.isArray(PARAMS.retryBackoffMs) && PARAMS.retryBackoffMs.length)
    ? PARAMS.retryBackoffMs : [1000, 2000];
  const CONC = Math.max(1, Number(PARAMS.conc) || 1);
  const out = {};

  async function fetchRun(r) {
    const recs = [];
    let page = 1, total = 0, last = null, lastErr = null;
    for (let t = 1; t <= MAX_TRY; t++) {
      try {
        let done = false;
        for (; !done;) {
          const body = {
            category: 'ops-pr-pipeline-job-detail',
            projectId: r.projectId,
            startDate: PARAMS.startDate, endDate: PARAMS.endDate,
            page: page, pageSize: PARAMS.pageSize,
            sortField: 'jobType', sortRule: 'asc',
            pipelineRunId: r.pipelineRunId,
            repoId: r.repoId, repoUrl: r.repoUrl || '',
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
    if (lastErr) out[r.key] = { code: -1, error: lastErr + '（已重试 ' + MAX_TRY + ' 次）' };
    else out[r.key] = Object.assign({}, last, { data: { records: recs, total: total } });
  }

  for (let i = 0; i < PARAMS.runs.length; i += CONC) {
    await Promise.all(PARAMS.runs.slice(i, i + CONC).map(fetchRun));
    if (i + CONC < PARAMS.runs.length) await sleep(PARAMS.delay);
  }
  return JSON.stringify({ ok: true, date: PARAMS.startDate, runs: out });
})()

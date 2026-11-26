(async () => {
  // 第 1 步：采集范围圈定 = 社区（产品）清单 + 各社区仓明细
  // ① POST /gateway/openlibing-ops/manage/ops-overview/main   → 产品名 -> projectId
  // ② POST /gateway/openlibing-ops/manage/common/detail        → category=ops-repo-detail，该社区【仓明细】
  //    口径与工程运营看板一致（只含纳入运营统计的仓，非平台全量仓），字段含 repoId/repoName/repoUrl/platform/branch
  // 目的：产出「社区 -> 仓」注册表，供首页展示与后续逐仓取 PR 汇总
  const csrf = (document.cookie.split('; ').find(c => c.startsWith('csrf-token-open-li-bing=')) || '').split('=').slice(1).join('=');
  if (!csrf) return JSON.stringify({ ok: false, error: 'NOT_LOGGED_IN：请先在调试 Chrome 中登录 openLiBing' });
  const H = { 'Content-Type': 'application/json', 'Csrf-Token-Open-Li-Bing': csrf };
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const MAX_TRY = Math.max(1, Number(PARAMS.maxTry) || 3);
  const BACKOFF = (Array.isArray(PARAMS.retryBackoffMs) && PARAMS.retryBackoffMs.length)
    ? PARAMS.retryBackoffMs : [1000, 2000];
  const BASE = '/gateway/openlibing-ops/manage';
  const DELAY = Math.max(0, Number(PARAMS.delay) || 200);
  const PAGE_SIZE = Math.min(100, Math.max(1, Number(PARAMS.repoPageSize) || 100));
  const MAX_PAGES = Math.max(1, Number(PARAMS.maxRepoPages) || 50);

  function last_error(r) {
    const x = (r && r.resp) || {};
    return x.error || x.messageCn || x.msg || ('code=' + x.code) || 'unknown';
  }

  async function jsonCall(method, url, body) {
    let last = { code: -1, error: 'UNKNOWN' };
    for (let i = 1; i <= MAX_TRY; i++) {
      try {
        const opt = { method: method, headers: H };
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
          if (json.code === 200) last = { code: 200, error: 'EMPTY_DATA：code=200 但 data 为空', http: res.status, attempt: i };
          else last = Object.assign({}, json, { error: json.messageCn || json.msg || ('code=' + json.code), http: res.status, attempt: i });
        }
      } catch (e) {
        last = { code: -1, error: String(e && e.message || e), attempt: i };
      }
      if (i < MAX_TRY) await sleep(Number(BACKOFF[Math.min(i - 1, BACKOFF.length - 1)]) || 1000);
    }
    return { ok: false, resp: last, attempts: MAX_TRY };
  }

  // ① 产品清单
  const r = await jsonCall('POST', BASE + '/ops-overview/main',
    { startDate: PARAMS.startDate, endDate: PARAMS.endDate, page: 1, pageSize: PARAMS.t1PageSize });
  if (!r.ok) return JSON.stringify({ ok: false, error: '产品清单(ops-overview/main)拉取失败: ' + last_error(r) });

  const records = (r.resp.data && r.resp.data.records) || [];
  const products = records
    .map(x => ({ name: x.projectName, projectId: x.projectId,
                 targetMinutes: x.targetMinutes, passStatus: x.passStatus }))
    .filter(p => p.name && p.projectId);
  if (!products.length) {
    return JSON.stringify({ ok: false, error: '产品清单为空：' + PARAMS.startDate + ' ~ ' + PARAMS.endDate + ' 看板未返回任何产品' });
  }

  const want = Array.isArray(PARAMS.onlyProducts) ? PARAMS.onlyProducts : [];
  const skip = Array.isArray(PARAMS.excludeProducts) ? PARAMS.excludeProducts : [];
  let targets = want.length ? products.filter(p => want.includes(p.name)) : products;
  if (skip.length) targets = targets.filter(p => !skip.includes(p.name));

  // ② 逐社区取仓明细（ops-repo-detail，分页拉全）
  const reposByCommunity = {};
  const repoFailures = [];
  const seen = {};
  for (const p of targets) {
    const list = [];
    let page = 1, total = null, failed = null;
    while (page <= MAX_PAGES) {
      const rr = await jsonCall('POST', BASE + '/common/detail', {
        category: 'ops-repo-detail', projectId: p.projectId,
        startDate: PARAMS.startDate, endDate: PARAMS.endDate,
        page: page, pageSize: PAGE_SIZE,
      });
      if (!rr.ok) { failed = last_error(rr); break; }
      const d = rr.resp.data || {};
      const recs = d.records || [];
      total = (d.total != null) ? d.total : recs.length;
      for (const x of recs) {
        if (!x || !x.repoId || seen[x.repoId]) continue;
        seen[x.repoId] = 1;
        list.push({
          repoId: x.repoId, repo: x.repoName, repoUrl: x.repoUrl,
          platform: x.platform, branch: x.branch,
        });
      }
      if (!recs.length || list.length >= (total || 0)) break;
      page++;
      if (DELAY) await sleep(DELAY);
    }
    reposByCommunity[p.name] = list;
    if (failed) repoFailures.push({ community: p.name, projectId: p.projectId, error: failed, got: list.length, expect: total });
    if (DELAY) await sleep(DELAY);
  }

  return JSON.stringify({
    ok: true, startDate: PARAMS.startDate, endDate: PARAMS.endDate,
    allProducts: products, targets, reposByCommunity, repoFailures,
  });
})()

'use strict';
// compliance.js - Compliance: policies (a benchmark profile applied to a target), assessments and remediation with
// OpenSCAP through Salt, per-check and per-minion results, exemptions, activity, and the benchmark content library.
// Talks to the console service (server/compliance.py) under /console-api/compliance/.
const CMP_STATUS = {
  compliant: ['Compliant', 'ok'], noncompliant: ['Not compliant', 'bad'], error: ['Error', 'warn'], unknown: ['Unknown', 'unk'],
  na: ['Not applicable', 'unk'], exempt: ['Exempt', 'info']
};
const CMP_ORDER = ['noncompliant', 'compliant', 'exempt', 'error', 'unknown', 'na'];
const SEV = { high: ['High', 'bad'], medium: ['Medium', 'warn'], low: ['Low', 'info'], unknown: ['Unknown', 'unk'] };
const cmpPill = k => `<span class="pill ${(CMP_STATUS[k] || CMP_STATUS.unknown)[1]}">${(CMP_STATUS[k] || CMP_STATUS.unknown)[0]}</span>`;
const sevPill = s => `<span class="pill ${(SEV[s] || SEV.unknown)[1]}">${(SEV[s] || SEV.unknown)[0]}</span>`;
const scoreTxt = s => s == null ? '<span class="muted">not assessed</span>' : `<span class="score"><i style="width:${Math.max(0, Math.min(100, s))}%"></i></span> ${s}%`;
const runKind = k => k === 'remediate' ? 'Remediation' : 'Assessment';
const runStatus = s => ({ running: '<span class="pill info">Running</span>', done: '<span class="pill ok">Completed</span>', partial: '<span class="pill warn">Partly failed</span>', failed: '<span class="pill bad">Failed</span>' }[s] || esc(s));
const osTxt = o => o ? esc((o.name || (o.id + ' ' + o.version)).trim()) : '';
let CMP = { policies: [], policy: null, checks: null, bench: null, act: null };

addNav(null, '#/compliance', 'Compliance', 'Config');
const cmpHead = tab => '<h1>Compliance</h1>' + tabs([['#/compliance', 'Policies', tab === 'policies'], ['#/compliance/benchmarks', 'Benchmarks', tab === 'benchmarks']]);

routes.compliance = async function (arg) {
  const a = (arg || '').split('/');
  if (!arg) return cmpPolicies();
  if (a[0] === 'benchmarks') return cmpBenchmarks();
  if (a[0] === 'benchmark') return cmpBenchmark(a[1], a[2] ? decodeURIComponent(a[2]) : '');
  if (a[0] === 'check') return cmpCheck(a[1], decodeURIComponent(a[2] || ''));
  if (a[0] === 'new') return cmpForm(null);
  if (a[0] === 'edit') return cmpForm(a[1]);
  if (a[0] === 'policy') return cmpPolicy(a[1], a[2] || 'report');
  return '<div class="alert">Page not found. <a href="#/compliance">Back to Compliance</a></div>';
};

// ---------- policies ----------
async function cmpPolicies() {
  CMP.policies = (await capi('GET', '/compliance/policies')).items;
  const p = CMP.policies, assessed = p.filter(x => x.score != null);
  const tot = k => p.reduce((n, x) => n + ((x.counts || {})[k] || 0), 0);
  const nc = tot('noncompliant'), ok = tot('compliant');
  const intro = `<p class="muted">A policy applies one profile of a benchmark (for example CIS Level 1 Server) to a target. <b>Run Assessment</b> checks the minions with OpenSCAP; <b>Remediate</b> runs the benchmark's fix for chosen checks. Benchmarks come from the ComplianceAsCode project (<a href="#/compliance/benchmarks">Benchmarks</a>).</p>`;
  return cmpHead('policies') + intro +
    `<div class="stats">${tile(p.length, 'Policies')}${tile(assessed.length, 'Assessed')}${tile(ok + nc ? Math.round(ok * 1000 / (ok + nc)) / 10 + '%' : '-', 'Overall compliance')}${tile(nc, 'Not compliant results')}</div>` +
    `<div class="bar"><a class="btn btn-primary" href="#/compliance/new">Create Policy</a><button class="btn" data-act="refresh">Refresh</button></div>` +
    table([
      { t: 'Name', f: x => `<a href="#/compliance/policy/${esc(x.id)}">${esc(x.name)}</a>` },
      { t: 'Benchmark', f: x => esc(x.benchmark) + ' <span class="muted">' + esc(x.contentVersion) + '</span>' },
      { t: 'Profile', f: x => esc(x.profile) + ' <span class="muted">(' + plural(x.checks, 'check') + ')</span>' },
      { t: 'Target', f: x => esc(x.tt + ': ' + x.tgt) },
      { t: 'Minions', f: x => esc(x.minionCount), v: x => x.minionCount },
      { t: 'Score', f: x => scoreTxt(x.score), v: x => x.score == null ? -1 : x.score },
      { t: 'Not compliant', f: x => x.counts && x.counts.noncompliant ? `<span class="pill bad">${x.counts.noncompliant}</span>` : '0', v: x => (x.counts || {}).noncompliant || 0 },
      { t: 'Last run', f: x => x.lastRun ? runKind(x.lastRun.kind) + ' ' + runStatus(x.lastRun.status) + ' <span class="muted">' + esc(ago(x.lastRun.ts)) + '</span>' : '<span class="muted">never</span>', v: x => x.lastRun ? x.lastRun.ts : 0 }
    ], p, 'No compliance policies yet. Download benchmark content under Benchmarks, then create a policy.', { key: 'cmppol', menu: x => `<button data-act="cmpassess" data-id="${esc(x.id)}">Run Assessment</button><button data-act="go" data-href="#/compliance/policy/${esc(x.id)}/checks">Checks</button><button data-act="go" data-href="#/compliance/edit/${esc(x.id)}">Edit</button><button data-act="cmpdel" data-id="${esc(x.id)}">Delete</button>` });
}

async function cmpForm(id) {
  const b = await capi('GET', '/compliance/benchmarks');
  const p = id ? await capi('GET', '/compliance/policies/' + id) : null;
  if (!b.items.length) return cmpHead('policies') + '<div class="note">There is no benchmark content yet. <a href="#/compliance/benchmarks">Download or import benchmarks</a> first.</div>';
  CMP.bench = b.items;
  const d = p || { name: '', description: '', benchmarkId: b.items[0].id, profileId: '', tgt: '*', tt: 'glob' };
  const opt = (v, cur, label) => `<option value="${esc(v)}"${v === cur ? ' selected' : ''}>${label}</option>`;
  return `<p class="crumb"><a href="#/compliance">Compliance</a> / ${p ? 'Edit Policy' : 'Create Policy'}</p><h1>${p ? esc(p.name) : 'Create Policy'}</h1>` +
    `<div id="cmpForm" style="max-width:720px"><label>Name<input name="name" value="${esc(d.name)}"></label><label>Description (optional)<input name="description" value="${esc(d.description || '')}"></label>` +
    `<label>Benchmark<select name="benchmarkId" data-change="cmpbench">${b.items.map(x => opt(x.id, d.benchmarkId, esc(x.title) + ' (' + esc(x.product) + ', ' + esc(x.version) + ')')).join('')}</select></label>` +
    `<label>Profile<select name="profileId">${cmpProfileOpts(d.benchmarkId, d.profileId)}</select></label>` +
    tgtFields(d.tgt, d.tt) +
    `<p class="muted">Choose the benchmark that matches the operating system of the targeted minions: checks of another system report Not applicable. Each targeted minion installs the OpenSCAP scanner (apt or dnf) the first time it is assessed.</p>` +
    `<div class="bar"><button class="btn btn-primary" data-act="cmpsave" data-id="${esc(id || '')}">Save</button><a class="btn" href="${p ? '#/compliance/policy/' + esc(id) : '#/compliance'}">Cancel</a></div></div>`;
}
function cmpProfileOpts(bid, cur) {
  const bm = (CMP.bench || []).find(x => x.id === bid);
  if (!bm) return '';
  const def = cur || (bm.profiles.find(x => /cis.*(level1|l1).*server|cis_server_l1/.test(x.id)) || bm.profiles[0] || {}).id;
  return bm.profiles.map(x => `<option value="${esc(x.id)}"${x.id === def ? ' selected' : ''}>${esc(x.title)} (${plural(x.checks, 'check')})</option>`).join('');
}
acts.cmpbench = v => { $('#cmpForm [name=profileId]').innerHTML = cmpProfileOpts(v, ''); };
acts.cmpsave = async d => {
  const f = $('#cmpForm');
  const b = { name: val(f, 'name'), description: val(f, 'description'), benchmarkId: val(f, 'benchmarkId'), profileId: val(f, 'profileId'), tgt: val(f, 'tgt'), tt: val(f, 'tt') };
  const r = d.id ? await capi('PUT', '/compliance/policies/' + d.id, b) : await capi('POST', '/compliance/policies', b);
  toast('Policy ' + r.name + ' saved.');
  location.hash = '#/compliance/policy/' + r.id;
};
acts.cmpdel = d => {
  const p = CMP.policies.find(x => x.id === d.id) || CMP.policy;
  if (!p) return;
  modal('Delete Policy', `<p>Delete policy <b>${esc(p.name)}</b> with its results, activity and exemptions? Changes that remediation made on the minions stay.</p>`, [{ label: 'Delete', danger: true, fn: async () => { await capi('DELETE', '/compliance/policies/' + p.id); toast('Policy ' + p.name + ' deleted.'); location.hash = '#/compliance'; route(); } }]);
};
acts.cmpassess = async d => {
  const r = await capi('POST', '/compliance/policies/' + d.id + '/assess', {});
  toast('Assessment started on ' + plural(r.minions.length, 'minion') + '. Results appear when the minions finish (a few minutes the first time).');
  location.hash = '#/compliance/policy/' + d.id + '/activity';
  route();
};

// ---------- one policy ----------
async function cmpPolicy(id, tab) {
  const p = CMP.policy = await capi('GET', '/compliance/policies/' + id);
  const s = p.summary, base = '#/compliance/policy/' + id;
  const t = tabs([[base, 'Report', tab === 'report'], [base + '/checks', 'Checks', tab === 'checks'], [base + '/minions', 'Minions', tab === 'minions'], [base + '/exemptions', 'Exemptions (' + s.exemptions + ')', tab === 'exemptions'], [base + '/activity', 'Activity', tab === 'activity']]);
  const running = p.running ? `<div class="note">${runKind(p.running.kind)} started ${esc(ago(p.running.ts))} is still running. This page refreshes every 15 seconds.</div>` : '';
  if (p.running) { const h = location.hash; pollTimer = setTimeout(() => { if (location.hash === h) route(); }, 15000); }
  const bm = p.benchmark;
  const head = `<p class="crumb"><a href="#/compliance">Compliance</a> / ${esc(p.name)}</p><h1>${esc(p.name)}</h1>` +
    (p.description ? `<p>${esc(p.description)}</p>` : '') +
    `<dl class="dl"><dt>Benchmark</dt><dd>${bm ? `<a href="#/compliance/benchmark/${esc(bm.id)}/${enc(p.profileId)}">${esc(bm.title)}</a> <span class="muted">${esc(bm.product)} ${esc(bm.version)}</span>` : '<span class="pill bad">benchmark removed</span>'}</dd><dt>Profile</dt><dd>${esc(p.profile || p.profileId)} <span class="muted">(${plural(p.checks || 0, 'check')})</span></dd><dt>Target</dt><dd>${esc(p.tt + ': ' + p.tgt)}</dd></dl>` +
    `<div class="bar"><button class="btn btn-primary" data-act="cmpassess" data-id="${esc(id)}"${p.running ? ' disabled' : ''}>Run Assessment</button><a class="btn" href="#/compliance/edit/${esc(id)}">Edit</a><button class="btn" data-act="cmpdel" data-id="${esc(id)}">Delete</button><span class="spacer"></span><button class="btn" data-act="cmpdl" data-fmt="csv">Download CSV</button><button class="btn" data-act="cmpdl" data-fmt="json">Download JSON</button></div>` + running + t;
  if (tab === 'checks') return head + await cmpChecksTab(id);
  if (tab === 'minions') return head + cmpMinionsTab(s);
  if (tab === 'exemptions') return head + await cmpExemptTab(id);
  if (tab === 'activity') return head + await cmpActivityTab(id);
  return head + await cmpReportTab(id, s);
}

async function cmpReportTab(id, s) {
  if (!s.minions.length) return '<div class="empty">No results yet. Click <b>Run Assessment</b> to check the targeted minions.</div>';
  const c = s.counts, tot = CMP_ORDER.reduce((n, k) => n + c[k], 0);
  const color = s.score == null ? '#8c8c8c' : s.score >= 80 ? '#5eb715' : s.score >= 50 ? '#c27b00' : '#e12200';
  const rings = `<div class="rings"><div class="ringbox">${ring(s.score || 0, color)}<b>${s.score == null ? '-' : s.score + '%'}</b><span>compliant</span></div>${kv(c.compliant, 'Compliant', tot, '#5eb715')}${kv(c.noncompliant, 'Not compliant', tot, '#e12200')}${kv(c.exempt, 'Exempt', tot, '#49afd9')}${kv(c.error + c.unknown, 'Error or unknown', tot, '#c27b00')}${kv(c.na, 'Not applicable', tot, '#b3b3b3')}</div>`;
  const ch = CMP.checks = await capi('GET', '/compliance/policies/' + id + '/checks');
  const sevRank = { high: 0, medium: 1, low: 2, unknown: 3 };
  const failing = ch.checks.filter(x => x.counts.noncompliant).sort((a, b) => (sevRank[a.severity] - sevRank[b.severity]) || (b.counts.noncompliant - a.counts.noncompliant)).slice(0, 10);
  const bySev = ['high', 'medium', 'low', 'unknown'].map(sv => { const xs = ch.checks.filter(x => x.severity === sv); return { sv: sv, n: xs.length, nc: xs.filter(x => x.counts.noncompliant).length }; }).filter(x => x.n);
  return `<p class="muted">Latest result of each check on each minion: the last assessment, with any later remediation results applied. Exempt checks do not count towards the score; Not applicable, Error and Unknown do not count either.</p>` + rings +
    `<div class="cards2">${ccard('MINIONS', table([{ t: 'Minion', f: m => `<a href="#/minions/${esc(m.minion)}">${esc(m.minion)}</a>` }, { t: 'Score', f: m => scoreTxt(m.score), v: m => m.score == null ? -1 : m.score }, { t: 'Not compliant', f: m => esc(m.counts.noncompliant), v: m => m.counts.noncompliant }, { t: 'Assessed', f: m => esc(ago(m.ts)), v: m => m.ts }], s.minions, 'No minions.', { key: 'cmprepm' }))}` +
    `${ccard('NOT COMPLIANT BY SEVERITY', table([{ t: 'Severity', f: x => sevPill(x.sv) }, { t: 'Checks', f: x => esc(x.n), v: x => x.n }, { t: 'Failing on a minion', f: x => x.nc ? `<span class="pill bad">${x.nc}</span>` : '0', v: x => x.nc }], bySev, '', { key: 'cmpreps' }))}</div>` +
    ccard('TOP FAILING CHECKS', table([{ t: 'Check', f: x => `<a href="#/compliance/check/${esc(ch.policy.benchmarkId)}/${enc(x.rule)}">${esc(x.title)}</a>` }, { t: 'Severity', f: x => sevPill(x.severity), v: x => sevRank[x.severity] }, { t: 'CIS', f: x => esc(x.cis || '') }, { t: 'Minions not compliant', f: x => esc(x.counts.noncompliant), v: x => x.counts.noncompliant }], failing, 'No failing checks.', { key: 'cmprepf' }), `<a href="#/compliance/policy/${esc(id)}/checks">ALL CHECKS</a>`);
}

async function cmpChecksTab(id) {
  const ch = CMP.checks = await capi('GET', '/compliance/policies/' + id + '/checks');
  const show = store.get('cmpShow', 'all');
  let rows = ch.checks;
  if (show === 'noncompliant') rows = rows.filter(x => x.counts.noncompliant);
  else if (show === 'fixable') rows = rows.filter(x => x.counts.noncompliant && x.fixable);
  else if (show === 'other') rows = rows.filter(x => x.counts.error || x.counts.unknown);
  const filt = `<label class="inl">Show: <select data-change="cmpshow" aria-label="Show">${[['all', 'All checks'], ['noncompliant', 'Not compliant on a minion'], ['fixable', 'Not compliant, with a fix'], ['other', 'Error or unknown']].map(o => `<option value="${o[0]}"${o[0] === show ? ' selected' : ''}>${o[1]}</option>`).join('')}</select></label>`;
  const cnt = (k, x) => x.counts[k] ? (k === 'noncompliant' ? `<span class="pill bad">${x.counts[k]}</span>` : esc(x.counts[k])) : '<span class="muted">0</span>';
  const expand = x => `<div class="cmpx"><p>${esc(x.section)}</p>${ch.minions.length ? `<table class="mini"><tbody>${ch.minions.map(m => `<tr><td>${esc(m)}</td><td>${x.minions[m] ? cmpPill(x.minions[m]) : '<span class="muted">not checked</span>'}</td></tr>`).join('')}</tbody></table>` : ''}${x.exempt.length ? `<p class="muted">Exempt on ${x.exempt.map(e => esc(e.minion === '*' ? 'all minions' : e.minion) + ' (' + esc(e.reason) + ')').join(', ')}</p>` : ''}<p><a href="#/compliance/check/${esc(ch.policy.benchmarkId)}/${enc(x.rule)}">Description, rationale and fix</a></p></div>`;
  return `<div class="bar"><button class="btn btn-primary needs-sel" disabled data-act="cmpfix">Remediate</button><button class="btn needs-sel" disabled data-act="cmpexempt">Exempt</button><span class="spacer"></span>${filt}</div>` +
    `<p class="muted">Select checks to remediate or exempt. Counts are minions per result. ${ch.minions.length ? '' : 'Run an assessment to see results.'}</p>` +
    table([
      { t: 'Check', f: x => `<a href="#/compliance/check/${esc(ch.policy.benchmarkId)}/${enc(x.rule)}">${esc(x.title)}</a>` },
      { t: 'Severity', f: x => sevPill(x.severity), v: x => ({ high: 0, medium: 1, low: 2 }[x.severity] == null ? 3 : { high: 0, medium: 1, low: 2 }[x.severity]) },
      { t: 'CIS', f: x => esc(x.cis || ''), v: x => (x.cis || '').split('.').map(n => ('000' + n).slice(-3)).join('.') },
      { t: 'Not compliant', f: x => cnt('noncompliant', x), v: x => x.counts.noncompliant },
      { t: 'Compliant', f: x => cnt('compliant', x), v: x => x.counts.compliant },
      { t: 'Exempt', f: x => cnt('exempt', x), v: x => x.counts.exempt },
      { t: 'Error / unknown', f: x => x.counts.error + x.counts.unknown ? esc(x.counts.error + x.counts.unknown) : '<span class="muted">0</span>', v: x => x.counts.error + x.counts.unknown },
      { t: 'Not applicable', f: x => cnt('na', x), v: x => x.counts.na },
      { t: 'Fix', f: x => x.fixable ? 'Yes' : '<span class="muted">No</span>' },
      { t: 'Rule ID', f: x => `<code>${esc(x.rule)}</code>` }
    ], rows, 'No checks to show.', { key: 'cmpchk', select: x => x.rule, expand: expand, sort: 3, dir: -1 });
}
acts.cmpshow = v => { store.set('cmpShow', v); route(); };
const selRules = () => $$('.sel:checked').map(s => s.value);
acts.cmpfix = () => {
  const rules = selRules(), ch = CMP.checks, p = CMP.policy;
  if (!rules.length || !ch) return;
  const picked = ch.checks.filter(x => rules.indexOf(x.rule) >= 0);
  const noFix = picked.filter(x => !x.fixable).length;
  const mins = ch.minions.filter(m => picked.some(x => x.minions[m] === 'noncompliant'));
  modal('Remediate', `<p>Run the benchmark's fix for <b>${plural(rules.length, 'check')}</b> on the minions where they are not compliant, then check them again.</p>` +
    `<p class="muted">OpenSCAP runs each fix as root (oscap --remediate). Fixes change the system configuration, for example SSH, PAM, kernel parameters or file permissions, and some take effect only after a reboot. Try them on a test minion first.${noFix ? ' ' + plural(noFix, 'selected check') + ' has no fix in the benchmark and will only be checked again.' : ''}</p>` +
    `<label>Minions<select name="scope"><option value="nc">Where a selected check is not compliant (${mins.length})</option><option value="all">Every minion of the policy target</option></select></label>`,
    [{ label: 'Remediate', primary: true, fn: async m => {
      const scope = val(m, 'scope');
      if (scope === 'nc' && !mins.length) throw new Error('None of the selected checks is Not compliant on a minion.');
      const r = await capi('POST', '/compliance/policies/' + p.id + '/remediate', { rules: rules, minions: scope === 'nc' ? mins : null });
      toast('Remediation of ' + plural(rules.length, 'check') + ' started on ' + plural(r.minions.length, 'minion') + '.');
      location.hash = '#/compliance/policy/' + p.id + '/activity';
    } }]);
};
acts.cmpexempt = () => {
  const rules = selRules(), ch = CMP.checks, p = CMP.policy;
  if (!rules.length || !ch) return;
  modal('Exempt Checks', `<p>Exempt <b>${plural(rules.length, 'check')}</b> from policy ${esc(p.name)}. Exempt results still show, but do not count towards the score.</p>` +
    `<label>Minion<select name="minion"><option value="*">All minions</option>${ch.minions.map(m => `<option>${esc(m)}</option>`).join('')}</select></label><label>Reason<input name="reason" placeholder="for example: accepted risk, approved by the security team"></label>`,
    [{ label: 'Exempt', primary: true, fn: async m => {
      const r = await capi('POST', '/compliance/policies/' + p.id + '/exemptions', { rules: rules, minion: val(m, 'minion'), reason: val(m, 'reason') });
      toast(plural(r.added, 'exemption') + ' added.');
      route();
    } }]);
};

function cmpMinionsTab(s) {
  return `<p class="muted">Result of the last assessment on each minion, with later remediation applied. A minion whose last assessment failed keeps its previous results and shows the error.</p>` +
    table([
      { t: 'Minion', f: m => `<a href="#/minions/${esc(m.minion)}">${esc(m.minion)}</a>` },
      { t: 'Operating system', f: m => osTxt(m.os) },
      { t: 'Score', f: m => scoreTxt(m.score), v: m => m.score == null ? -1 : m.score },
      { t: 'Compliant', f: m => esc(m.counts.compliant), v: m => m.counts.compliant },
      { t: 'Not compliant', f: m => m.counts.noncompliant ? `<span class="pill bad">${m.counts.noncompliant}</span>` : '0', v: m => m.counts.noncompliant },
      { t: 'Exempt', f: m => esc(m.counts.exempt), v: m => m.counts.exempt },
      { t: 'Error / unknown', f: m => esc(m.counts.error + m.counts.unknown), v: m => m.counts.error + m.counts.unknown },
      { t: 'Not applicable', f: m => esc(m.counts.na), v: m => m.counts.na },
      { t: 'Assessed', f: m => esc(when(m.ts)) + (m.seconds != null ? ' <span class="muted">(' + m.seconds + ' s)</span>' : ''), v: m => m.ts },
      { t: 'Remediated', f: m => m.remediated ? esc(when(m.remediated)) : '', v: m => m.remediated || 0 },
      { t: 'OpenSCAP', f: m => esc(m.oscap || '') },
      { t: 'Problem', f: m => !m.ok ? `<span class="pill bad" title="${esc(m.error)}">Failed</span> ${esc(m.error || '')}` : m.lastError ? `<span class="pill warn">Last assessment failed</span> ${esc(m.lastError)}` : '' }
    ], s.minions, 'No results yet. Run an assessment.', { key: 'cmpmin' });
}

async function cmpExemptTab(id) {
  const r = await capi('GET', '/compliance/policies/' + id + '/exemptions');
  const ch = CMP.checks && CMP.checks.policy.id === id ? CMP.checks : (CMP.checks = await capi('GET', '/compliance/policies/' + id + '/checks'));
  const title = rule => { const c = ch.checks.find(x => x.rule === rule); return c ? c.title : rule; };
  return `<p class="muted">Exempt checks keep their result but do not count towards the score. Add exemptions on the Checks tab.</p>` +
    table([
      { t: 'Check', f: e => `<a href="#/compliance/check/${esc(ch.policy.benchmarkId)}/${enc(e.rule)}">${esc(title(e.rule))}</a>` },
      { t: 'Minion', f: e => e.minion === '*' ? 'All minions' : esc(e.minion) },
      { t: 'Reason', f: e => esc(e.reason) },
      { t: 'Added by', f: e => esc(e.user) },
      { t: 'Added', f: e => esc(when(e.ts)), v: e => e.ts },
      { t: '', f: e => `<button class="btn btn-sm" data-act="cmpunexempt" data-id="${e.id}">Remove</button>` }
    ], r.items, 'No exemptions.', { key: 'cmpex' });
}
acts.cmpunexempt = async d => {
  await capi('DELETE', '/compliance/policies/' + CMP.policy.id + '/exemptions/' + d.id);
  toast('Exemption removed.');
  route();
};

async function cmpActivityTab(id) {
  const r = CMP.act = (await capi('GET', '/compliance/policies/' + id + '/activity')).items;
  const expand = x => `<div class="cmpx">${x.rules.length ? `<p>Checks: ${x.rules.map(c => `<code>${esc(c)}</code>`).join(' ')}</p>` : ''}${x.failed.length ? `<p>Failed:</p><ul>${x.failed.map(f => `<li><b>${esc(f.minion)}</b>: ${esc(f.error)}</li>`).join('')}</ul>` : ''}<p><a href="#/job/${esc(x.jid)}">Salt job ${esc(x.jid)}</a></p></div>`;
  return table([
    { t: 'Started', f: x => esc(when(x.ts)), v: x => x.ts },
    { t: 'Type', f: x => runKind(x.kind) + (x.kind === 'remediate' ? ' <span class="muted">(' + plural(x.rules.length, 'check') + ')</span>' : '') },
    { t: 'Status', f: x => runStatus(x.status) },
    { t: 'Minions', f: x => esc(x.returned + ' of ' + x.minions.length + ' returned'), v: x => x.minions.length },
    { t: 'Failed', f: x => x.failed.length ? `<span class="pill bad">${x.failed.length}</span>` : '0', v: x => x.failed.length },
    { t: 'Duration', f: x => x.done_ts ? esc(Math.round(x.done_ts - x.ts) + ' s') : '', v: x => x.done_ts ? x.done_ts - x.ts : 0 },
    { t: 'User', f: x => esc(x.user) },
    { t: 'JID', f: x => `<a href="#/job/${esc(x.jid)}">${esc(x.jid)}</a>` }
  ], r, 'No assessments yet.', { key: 'cmpact', expand: expand });
}

acts.cmpdl = async d => {
  const p = CMP.policy;
  if (!p) return;
  const ch = CMP.checks && CMP.checks.policy.id === p.id ? CMP.checks : await capi('GET', '/compliance/policies/' + p.id + '/checks');
  const fname = 'compliance-' + p.name.replace(/[^A-Za-z0-9._-]+/g, '_');
  if (d.fmt === 'json') { download(fname + '.json', JSON.stringify({ policy: p, minions: p.summary.minions, checks: ch.checks }, null, 2)); return; }
  const q = v => '"' + String(v == null ? '' : v).replace(/"/g, '""') + '"';
  const rows = [];
  ch.checks.forEach(x => ch.minions.forEach(m => { if (x.minions[m]) rows.push([m, x.rule, x.title, x.severity, x.cis, CMP_STATUS[x.minions[m]][0]].map(q).join(',')); }));
  download(fname + '.csv', ['minion,rule,title,severity,cis,result'].concat(rows).join('\r\n'), 'text/csv');
};

// ---------- benchmarks (content library) ----------
async function cmpBenchmarks() {
  const r = await capi('GET', '/compliance/benchmarks'), c = r.content, st = r.settings;
  CMP.bench = r.items;
  if (c.state === 'running') { const h = location.hash; pollTimer = setTimeout(() => { if (location.hash === h) route(); }, 3000); }
  const status = c.state === 'running' ? `<div class="note">${esc(c.message)}${c.progress ? ' (' + c.progress + '%)' : ''}</div>` : c.state === 'failed' ? `<div class="alert">${esc(c.message)}</div>` : c.state === 'done' ? `<div class="note">${esc(c.message)}</div>` : '';
  return cmpHead('benchmarks') +
    `<p class="muted">SCAP benchmarks from the <a href="https://github.com/ComplianceAsCode/content" target="_blank" rel="noopener">ComplianceAsCode</a> project (CIS, STIG, PCI-DSS, ANSSI and other profiles). <b>Download Content</b> fetches a release from GitHub to the master and checks its SHA-512. <b>Import from Minion</b> copies the content of the scap-security-guide package installed on a minion, for systems the release does not cover (for example Rocky Linux: ssg-rl9-ds.xml). Without internet access, copy ssg-*-ds.xml files to ${esc(r.contentDir)} on the master and click <b>Rescan Folder</b>.</p>` + status +
    `<div class="bar"><button class="btn btn-primary" data-act="cmpdownload"${c.state === 'running' ? ' disabled' : ''}>Download Content</button><button class="btn" data-act="cmpimport">Import from Minion</button><button class="btn" data-act="cmprescan">Rescan Folder</button><span class="spacer"></span><button class="btn" data-act="cmpsettings">Content URL</button></div>` +
    table([
      { t: 'Benchmark', f: x => `<a href="#/compliance/benchmark/${esc(x.id)}">${esc(x.title)}</a>` },
      { t: 'Product', f: x => `<code>${esc(x.product)}</code>` },
      { t: 'Version', f: x => esc(x.version) },
      { t: 'Profiles', f: x => esc(x.profiles.length), v: x => x.profiles.length },
      { t: 'Checks', f: x => esc(x.rules), v: x => x.rules },
      { t: 'Platform', f: x => x.platforms.map(p => `<code>${esc(p)}</code>`).join(' ') },
      { t: 'Source', f: x => esc(x.source) },
      { t: 'Added', f: x => esc(when(x.added)), v: x => x.added },
      { t: 'Used by', f: x => plural(x.policies, 'policy').replace('policys', 'policies'), v: x => x.policies }
    ], r.items, 'No benchmarks yet. Click Download Content.', { key: 'cmpbm', menu: x => `<button data-act="go" data-href="#/compliance/benchmark/${esc(x.id)}">View Checks</button><button data-act="cmpbmdel" data-id="${esc(x.id)}">Delete</button>` }) +
    `<p class="muted">Minions download the benchmark from ${st.contentBaseUrl ? esc(st.contentBaseUrl) : 'this console\'s address (as your browser reaches it)'}/console-content/ and check its SHA-256 before use.</p>`;
}
acts.cmpdownload = async () => {
  const st = (await capi('GET', '/compliance/benchmarks')).settings;
  modal('Download Content', `<p>Downloads the ComplianceAsCode release zip (about 200 MB) from GitHub to the master, checks it, and keeps the benchmarks of the chosen products.</p><label>Release version<input name="version" value="${esc(st.contentVersion)}"></label><label>Products (space separated)<input name="products" value="${esc(st.products.join(' '))}"></label><p class="muted">Product names as in the release: ubuntu2404, ubuntu2204, rhel9, rhel8, almalinux9, ol9, debian12, sle15, cs9 and others. See the <a href="https://github.com/ComplianceAsCode/content/releases" target="_blank" rel="noopener">releases page</a>.</p>`,
    [{ label: 'Download', primary: true, fn: async m => { await capi('POST', '/compliance/content/download', { version: val(m, 'version'), products: val(m, 'products').split(/[\s,]+/).filter(Boolean) }); toast('Content download started.'); route(); } }]);
};
acts.cmpimport = async () => {
  const keys = await wheel('key.list_all');
  modal('Import from Minion', `<p>Copies a datastream of the scap-security-guide package installed on a minion (${esc('/usr/share/xml/scap/ssg/content')}) to the master. Install the package on the minion first (dnf install scap-security-guide).</p><label>Minion<select name="minion" data-change="cmpimportminion"><option value="">Choose a minion</option>${keys.minions.map(m => `<option>${esc(m)}</option>`).join('')}</select></label><label>Datastream<select name="file" id="cmpImpFile"><option value="">Choose a minion first</option></select></label>`,
    [{ label: 'Import', primary: true, fn: async m => { const r = await capi('POST', '/compliance/content/minion', { minion: val(m, 'minion'), file: val(m, 'file') }); toast(r.new ? 'Benchmark imported.' : 'That benchmark is already in the library.'); route(); } }]);
};
acts.cmpimportminion = async v => {
  const s = $('#cmpImpFile');
  if (!v) { s.innerHTML = '<option value="">Choose a minion first</option>'; return; }
  s.innerHTML = '<option value="">Looking...</option>';
  try {
    const r = await capi('GET', '/compliance/content/minion?minion=' + enc(v));
    s.innerHTML = r.files.length ? r.files.map(f => `<option>${esc(f)}</option>`).join('') : '<option value="">None: install scap-security-guide on the minion</option>';
  } catch (e) { s.innerHTML = '<option value="">' + esc(e.message) + '</option>'; }
};
acts.cmprescan = async () => {
  const r = await capi('POST', '/compliance/content/rescan');
  toast(r.added.length ? 'Added ' + r.added.join(', ') + '.' : 'No new datastreams in the folder.', r.failed.length ? 'error' : '');
  if (r.failed.length) toast('Could not read: ' + r.failed.join('; '), 'error');
  route();
};
acts.cmpsettings = async () => {
  const st = (await capi('GET', '/compliance/benchmarks')).settings;
  modal('Content URL', `<p>The address of this master as the minions reach it. Minions download benchmarks from it over HTTPS. Leave empty to use the address your browser uses for the console.</p><label>Content URL<input name="url" value="${esc(st.contentBaseUrl)}" placeholder="https://${esc(location.hostname)}"></label>`,
    [{ label: 'Save', primary: true, fn: async m => { await capi('PUT', '/compliance/settings', { contentBaseUrl: val(m, 'url') }); toast('Content URL saved.'); route(); } }]);
};
acts.cmpbmdel = d => {
  const b = (CMP.bench || []).find(x => x.id === d.id);
  if (!b) return;
  modal('Delete Benchmark', `<p>Delete <b>${esc(b.title)}</b> (${esc(b.product)} ${esc(b.version)}) from the library?</p>`, [{ label: 'Delete', danger: true, fn: async () => { await capi('DELETE', '/compliance/benchmarks/' + d.id); toast('Benchmark deleted.'); route(); } }]);
};

async function cmpBenchmark(id, profile) {
  const r = await capi('GET', '/compliance/benchmarks/' + id + '/checks' + (profile ? '?profile=' + enc(profile) : ''));
  const b = r.benchmark, prof = b.profiles.find(p => p.id === profile);
  const sel = `<label class="inl">Profile: <select data-change="cmpbmprof" data-id="${esc(id)}" aria-label="Profile"><option value="">All checks in the benchmark (${b.rules})</option>${b.profiles.map(p => `<option value="${esc(p.id)}"${p.id === profile ? ' selected' : ''}>${esc(p.title)} (${p.checks})</option>`).join('')}</select></label>`;
  return `<p class="crumb"><a href="#/compliance/benchmarks">Benchmarks</a> / ${esc(b.title)}</p><h1>${esc(b.title)}</h1><dl class="dl"><dt>Product</dt><dd><code>${esc(b.product)}</code></dd><dt>Version</dt><dd>${esc(b.version)}</dd><dt>Source</dt><dd>${esc(b.source)}</dd><dt>SHA-256</dt><dd><code>${esc(b.id)}</code></dd></dl>` +
    `<div class="bar">${sel}</div>` + (prof && prof.description ? `<p class="muted">${esc(prof.description)}</p>` : '') +
    table([
      { t: 'Check', f: x => `<a href="#/compliance/check/${esc(id)}/${enc(x.rule)}">${esc(x.title)}</a>` },
      { t: 'Severity', f: x => sevPill(x.severity) },
      { t: 'CIS', f: x => esc(x.cis || ''), v: x => (x.cis || '').split('.').map(n => ('000' + n).slice(-3)).join('.') },
      { t: 'Section', f: x => esc(x.section) },
      { t: 'Fix', f: x => x.fixable ? 'Yes' : '<span class="muted">No</span>' },
      { t: 'Rule ID', f: x => `<code>${esc(x.rule)}</code>` }
    ], r.items, 'No checks.', { key: 'cmpbmchk' });
}
acts.cmpbmprof = (v, el) => { location.hash = '#/compliance/benchmark/' + el.dataset.id + (v ? '/' + enc(v) : ''); };

async function cmpCheck(bid, rule) {
  const r = await capi('GET', '/compliance/benchmarks/' + bid + '/checks/' + enc(rule));
  const refs = r.refs.filter(x => x[1]).map(x => /^https?:/.test(x[0]) ? `<a href="${esc(x[0])}" target="_blank" rel="noopener">${esc(x[1])}</a>` : `<span title="${esc(x[0])}">${esc(x[1])}</span>`);
  return `<p class="crumb"><a href="#/compliance/benchmark/${esc(bid)}">Benchmark</a> / Check</p><h1>${esc(r.title)}</h1>` +
    `<dl class="dl"><dt>Severity</dt><dd>${sevPill(r.severity)}</dd><dt>Rule ID</dt><dd><code>${esc(r.rule)}</code></dd>${r.cis ? `<dt>CIS section</dt><dd>${esc(r.cis)}</dd>` : ''}<dt>Section</dt><dd>${esc(r.section)}</dd><dt>Profiles</dt><dd>${r.profiles.map(esc).join('<br>') || '<span class="muted">none</span>'}</dd></dl>` +
    `<h2>Description</h2><p>${esc(r.description)}</p>` + (r.rationale ? `<h2>Rationale</h2><p>${esc(r.rationale)}</p>` : '') +
    `<h2>Remediation</h2>${r.fix ? `<p class="muted">The shell fix that Remediate runs as root on the minion (from the benchmark).</p><pre class="code">${esc(r.fix.trim())}</pre>` : '<p class="muted">The benchmark has no automated fix for this check; fix it by hand or with a Salt state.</p>'}` +
    (refs.length ? `<h2>References</h2><p class="refs">${refs.join(' &middot; ')}</p>` : '');
}

// ---------- sample data mode ----------
if (DEMO) (function () {
  const base = demoCapi;
  const now = Date.now() / 1000, BID = 'a'.repeat(64);
  const R = [['package_telnet_removed', 'Uninstall the telnet client', 'low', '2.2.4', 1], ['sshd_disable_root_login', 'Disable SSH root login', 'medium', '5.1.20', 1], ['sshd_set_max_auth_tries', 'Set SSH MaxAuthTries to 4 or less', 'medium', '5.1.16', 1], ['accounts_password_pam_minlen', 'Ensure PAM enforces a minimum password length', 'medium', '5.3.3.2.2', 1], ['file_permissions_etc_shadow', 'Verify permissions on /etc/shadow', 'medium', '7.1.5', 1], ['kernel_module_cramfs_disabled', 'Disable mounting of cramfs', 'low', '1.1.1.1', 1], ['grub2_password', 'Set the boot loader password', 'high', '1.4.1', 0], ['service_auditd_enabled', 'Enable the auditd service', 'medium', '6.3.2.1', 1], ['sysctl_net_ipv4_ip_forward', 'Disable IPv4 forwarding', 'medium', '3.3.1', 1], ['aide_build_database', 'Build and test the AIDE database', 'medium', '6.1.1', 1], ['partition_for_tmp', 'Ensure /tmp is a separate partition', 'low', '1.1.2.1.1', 0], ['no_empty_passwords', 'Prevent login to accounts with empty passwords', 'high', '7.2.2', 1]];
  const bench = { id: BID, product: 'ubuntu2404', title: 'Guide to the Secure Configuration of Ubuntu 24.04', version: '0.1.83', benchmarkId: 'xccdf_org.ssgproject.content_benchmark_UBUNTU_24-04', platforms: ['cpe:/o:canonical:ubuntu_linux:24.04::~~lts~~~'], rules: R.length, size: 13039934, source: 'ComplianceAsCode 0.1.83', added: now - 86400 * 2, file: BID + '.xml', policies: 1, profiles: [{ id: 'xccdf_org.ssgproject.content_profile_cis_level1_server', title: 'CIS Ubuntu Linux 24.04 LTS Benchmark for Level 1 - Server', description: 'CIS Level 1 Server profile.', checks: R.length }] };
  const MIN = ['app-01', 'lab-salt01', 'web-01', 'web-02'];
  const res = (m, i) => (i === 10 ? 'notapplicable' : i === 9 && m === 'web-02' ? 'error' : ((i * 7 + m.length * 3 + m.charCodeAt(m.length - 1)) % 5 < 2) ? 'fail' : 'pass');
  const S = { exemptions: [{ id: 1, rule: 'grub2_password', minion: '*', reason: 'Console access is controlled by vSphere', user: 'saltapi', ts: now - 86400 }], next: 2 };
  const ST = { pass: 'compliant', fail: 'noncompliant', error: 'error', notapplicable: 'na' };
  const isEx = (rule, m) => S.exemptions.some(e => e.rule === rule && (e.minion === '*' || e.minion === m));
  const stat = (rule, i, m) => { let k = ST[res(m, i)]; if ((k === 'compliant' || k === 'noncompliant') && isEx(rule, m)) k = 'exempt'; return k; };
  const zero = () => ({ compliant: 0, noncompliant: 0, error: 0, unknown: 0, na: 0, exempt: 0 });
  function summary() {
    const c = zero();
    const mins = MIN.map(m => { const x = zero(); R.forEach((r, i) => { x[stat(r[0], i, m)]++; }); Object.keys(c).forEach(k => { c[k] += x[k]; }); const sc = x.compliant + x.noncompliant; return { minion: m, ts: now - 3600, ok: true, error: null, lastError: null, os: { id: 'ubuntu', version: '24.04', name: 'Ubuntu 24.04.3 LTS' }, oscap: '1.3.9', seconds: 51, remediated: null, counts: x, score: Math.round(1000 * x.compliant / sc) / 10 }; });
    const sc = c.compliant + c.noncompliant;
    return { counts: c, score: Math.round(1000 * c.compliant / sc) / 10, minions: mins, lastRun: { id: 'r1', kind: 'assess', ts: now - 3700, done_ts: now - 3600, status: 'done', user: 'saltapi', jid: '20261130093500000001' }, exemptions: S.exemptions.length };
  }
  const pol = () => ({ id: 'd'.repeat(32), name: 'Ubuntu 24.04 - CIS Level 1 Server', description: 'Baseline for the Ubuntu servers', benchmarkId: BID, profileId: bench.profiles[0].id, tgt: 'G@os:Ubuntu', tt: 'compound', created: now - 86400, updated: now - 86400 });
  demoCapi = function (method, path, body) {
    const p = path.split('?')[0];
    if (p.indexOf('/compliance') !== 0) return base(method, path, body);
    const s = summary();
    if (p === '/compliance/policies') return { items: [Object.assign(pol(), { benchmark: bench.title, product: bench.product, contentVersion: bench.version, profile: bench.profiles[0].title, checks: R.length, score: s.score, counts: s.counts, minionCount: MIN.length, lastRun: s.lastRun })] };
    if (/^\/compliance\/policies\/d+$/.test(p)) return Object.assign(pol(), { benchmark: bench, profile: bench.profiles[0].title, checks: R.length, summary: s, running: null });
    if (/\/checks$/.test(p) && p.indexOf('/policies/') > 0) return { policy: pol(), minions: MIN, checks: R.map((r, i) => { const per = {}, c = zero(); MIN.forEach(m => { per[m] = stat(r[0], i, m); c[per[m]]++; }); return { rule: r[0], title: r[1], severity: r[2], section: 'System Settings', cis: r[3], fixable: !!r[4], counts: c, minions: per, exempt: S.exemptions.filter(e => e.rule === r[0]) }; }) };
    if (/\/exemptions$/.test(p)) {
      if (method === 'POST') { (body.rules || []).forEach(r => { S.exemptions.push({ id: S.next++, rule: r, minion: body.minion, reason: body.reason, user: 'demo', ts: Date.now() / 1000 }); }); return { added: (body.rules || []).length, items: S.exemptions }; }
      return { items: S.exemptions };
    }
    if (/\/exemptions\/\d+$/.test(p)) { const id = +p.split('/').pop(); S.exemptions = S.exemptions.filter(e => e.id !== id); return { deleted: id, items: S.exemptions }; }
    if (/\/activity$/.test(p)) return { items: [{ id: 'r2', kind: 'remediate', jid: '20261130100100000002', user: 'saltapi', ts: now - 1800, done_ts: now - 1770, status: 'done', minions: ['web-01'], rules: ['sshd_set_max_auth_tries'], returned: 1, failed: [] }, { id: 'r1', kind: 'assess', jid: '20261130093500000001', user: 'saltapi', ts: now - 3700, done_ts: now - 3600, status: 'partial', minions: MIN.concat(['win-01']), rules: [], returned: 5, failed: [{ minion: 'win-01', error: 'no apt-get, dnf or yum to install the OpenSCAP scanner' }] }] };
    if (/\/(assess|remediate)$/.test(p)) return { runId: 'r3', jid: '20261130120000000003', minions: body && body.minions ? body.minions : MIN };
    if (p === '/compliance/benchmarks') return { items: [bench], content: { state: 'idle', message: '', progress: 0 }, settings: { contentVersion: '0.1.83', products: ['ubuntu2404', 'ubuntu2204', 'rhel9', 'almalinux9'], contentBaseUrl: '' }, contentDir: '/var/lib/salt-console-content' };
    if (/^\/compliance\/benchmarks\/a+$/.test(p)) return bench;
    if (/^\/compliance\/benchmarks\/a+\/checks$/.test(p)) return { benchmark: bench, profile: null, items: R.map(r => ({ rule: r[0], title: r[1], severity: r[2], section: 'System Settings', cis: r[3], fixable: !!r[4] })) };
    const m = /^\/compliance\/benchmarks\/a+\/checks\/(.+)$/.exec(p);
    if (m) { const r = R.find(x => x[0] === decodeURIComponent(m[1])) || R[0]; return { bench: BID, rule: r[0], title: r[1], severity: r[2], section: 'System Settings', cis: r[3], description: 'Sample description of the check ' + r[1] + '.', rationale: 'Sample rationale.', refs: [['https://www.cisecurity.org/benchmark/ubuntu_linux/', r[3]]], fix: r[4] ? '# sample fix\necho fixed' : '', profiles: [bench.profiles[0].title] }; }
    if (p === '/compliance/content/minion') return method === 'POST' ? { id: BID, new: false } : { minion: 'db-01', dir: '/usr/share/xml/scap/ssg/content', files: ['ssg-rl9-ds.xml'] };
    if (p === '/compliance/content/download') return { state: 'running', message: 'Not available with sample data' };
    if (p === '/compliance/content/rescan') return { added: [], failed: [] };
    if (p === '/compliance/settings') return Object.assign({ contentVersion: '0.1.83', products: [] }, body);
    throw new Error('Not available in sample data mode: ' + method + ' ' + path);
  };
})();

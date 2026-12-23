import {badge, button, details, dimensions, empty, escape, nameOf, pre, shortId} from './platform-fields.js';

export function card(title, glyph, body, actions = '', footer = '', style = '') {
  return `<section class="card ${style}"><header class="card-head"><h2>${glyph}${title}</h2>${actions}</header>${body}${footer ? `<footer class="card-foot">${footer}</footer>` : ''}</section>`;
}

export function stats(items) {
  return `<dl class="stat-row">${items.map(([key, value]) => `<div><dt>${escape(key)}</dt><dd>${escape(value ?? '—')}</dd></div>`).join('')}</dl>`;
}

export function diffView(changes, limit = 36) {
  if (!changes?.length) return '<p class="hint">No structural differences.</p>';
  const render = change => `<details class="difference"><summary>${escape(nameOf(change.op))} <code>${escape(change.path || '/')}</code></summary><div class="control-pair"><div><h3>Before</h3><div class="before">${Object.hasOwn(change, 'before') ? pre(change.before) : '<p>Absent</p>'}</div></div><div><h3>After</h3><div class="after">${Object.hasOwn(change, 'after') ? pre(change.after) : '<p>Absent</p>'}</div></div></div></details>`;
  return `<p class="hint">${changes.length} changed ${changes.length === 1 ? 'path' : 'paths'}</p>${changes.slice(0, limit).map(render).join('')}${changes.length > limit ? `<details class="details"><summary>Show ${changes.length - limit} more paths</summary>${changes.slice(limit).map(render).join('')}</details>` : ''}`;
}

const partPageSize = 12;

function partEvidence(parts) {
  if (!Array.isArray(parts) || !parts.length) return '';
  const fields = ['dimension','key','message','offset','role','part','revision','digest','estimated_tokens','selected','reason','transform'];
  const rows = parts.map(part => Object.fromEntries(fields.map(field => [field,part[field]])));
  const included = rows.filter(part => part.selected === true).length;
  const data = JSON.stringify(rows).replaceAll('<','\\u003c');
  return `<details class="details part-evidence"><summary>Content part provenance</summary>
    <p class="hint">${included} included · ${rows.length - included} dropped</p>
    <script type="application/json">${data}</script>
    <ol class="part-list"></ol>
    <div class="part-navigation"${rows.length <= partPageSize ? ' hidden' : ''}>
      <button type="button" class="btn quiet" data-part-page="-1">Previous parts</button>
      <span role="status"></span>
      <button type="button" class="btn quiet" data-part-page="1">Next parts</button>
    </div>
  </details>`;
}

function showPartPage(inspector, rows, page) {
  const start = page * partPageSize;
  const end = Math.min(start + partPageSize, rows.length);
  const list = inspector.querySelector('.part-list');
  list.start = start + 1;
  list.innerHTML = rows.slice(start,end).map(part => `<li class="part-record">
    <div class="item-row"><strong>${escape(nameOf(part.dimension))} <code>${escape(part.key)}</code></strong>
      ${badge(part.selected === true ? 'Included' : 'Dropped',part.selected === true ? 'good' : '')}</div>
    <dl>${[['Role',nameOf(part.role)],['Message index',part.message ?? '—'],['Group offset',part.offset],
      ['Part index',part.part],['Estimated tokens',part.estimated_tokens],['Reason',nameOf(part.reason)],
      ['Revision',part.revision],['Transform',part.transform],['Digest',part.digest]].map(([key,value]) =>
      `<div><dt>${key}</dt><dd>${escape(value ?? '—')}</dd></div>`).join('')}</dl>
  </li>`).join('');
  inspector.querySelector('[data-part-page="-1"]').disabled = start === 0;
  inspector.querySelector('[data-part-page="1"]').disabled = end === rows.length;
  inspector.querySelector('[role="status"]').textContent = `${start + 1}–${end} of ${rows.length}`;
}

document.addEventListener('toggle', event => {
  const inspector = event.target;
  if (!inspector.matches?.('.part-evidence[open]') || inspector.dataset.loaded) return;
  inspector.dataset.loaded = 'true';
  const rows = JSON.parse(inspector.querySelector('script').textContent);
  let page = 0;
  showPartPage(inspector,rows,page);
  inspector.addEventListener('click', event => {
    const move = event.target.closest('button[data-part-page]');
    if (!move || move.disabled) return;
    page += Number(move.dataset.partPage);
    showPartPage(inspector,rows,page);
  });
}, true);

export function callResults(arm, side, focusedId, editable) {
  if (!arm?.calls?.length) return empty('No observed calls', arm?.status ? nameOf(arm.status) : 'Run a workflow or isolated scope to capture its model request.');
  return arm.calls.map((call, index) => {
    const {parts, ...provenance} = call.provenance ?? {};
    const request = call.request ?? {};
    const usage = call.response?.usage ?? {};
    const origins = new Map((provenance.retained ?? []).flatMap(source => (source.messages ?? []).map(index => [index, source])));
    return `<details class="details result-item"${focusedId === call.id ? ' open' : ''}><summary>${index + 1} · ${escape(nameOf(call.agent))} / ${escape(nameOf(call.call))}${call.visit ? ` · visit ${escape(call.visit)}` : ''} · ${escape(nameOf(call.status))}${call.targeted === true ? ' · Draft applied' : call.targeted === false ? ' · Base version' : ''}</summary>
      ${stats([['Requested model',request.requested_model || request.model?.id],['Observed model',call.response?.observed_model],['Attempt',call.attempt],['Fidelity',provenance.fidelity],['Latency',call.latency_ms == null ? null : call.latency_ms + ' ms']])}
      <div class="meta"><code>${escape(call.id ?? side + '-' + index)}</code></div>
      <details class="details" open><summary>Ordered messages</summary><ol class="messages">${(request.messages ?? []).map((message,index) => {
        const source = origins.get(index);
        const edit = editable && call.id && Object.hasOwn(dimensions, source?.dimension)
          ? button('edit-source','Edit source','edit','quiet',
            `data-value="${escape(call.id)}" data-side="${escape(side)}" data-dimension="${escape(source.dimension)}" data-index="${index}"`) : '';
        return `<li><div class="item-row"><strong>${escape(nameOf(message.role))}</strong>
          ${source ? badge(`${nameOf(source.dimension)} · ${source.key}`) : ''}${edit}</div>${pre(message.content)}
          ${source ? details('Message source',source) : ''}
          ${Object.keys(message).some(key => !['role','content'].includes(key)) ? details('Message metadata', Object.fromEntries(Object.entries(message).filter(([key]) => !['role','content'].includes(key)))) : ''}</li>`;
      }).join('')}</ol></details>
      ${details('Full assembled request', request)}
      ${call.transport != null ? details('Provider transport', call.transport) : ''}
      ${details('Consumed sources and reads', {retained:provenance.retained, reads:provenance.reads, retained_order:provenance.retained_order, request_digest:provenance.request_digest})}
      ${details('Retrieval candidates, ranks and selections', provenance.retrieval)}
      ${details('Token budget and dropped context', {token_budget:provenance.token_budget, dropped:provenance.dropped, usage})}
      ${partEvidence(parts)}
      ${details('Invocation provenance', provenance)}
      ${details('Response and tool proposals', call.response)}
    </details>`;
  }).join('');
}

const usageDigits = metric => metric === 'cost_usd' ? 6 : 3;

function usageValue(value, metric) {
  const number = value?.[metric];
  if (number == null) return '—';
  return Number(number).toLocaleString('en-US',{maximumFractionDigits:usageDigits(metric)});
}

export function armOverview(arm, side, focusedId, editable) {
  const output = arm.output ?? arm.result;
  const usage = arm.metrics;
  return `<section class="result-item field-stack"><div class="item-row"><h3>${escape(nameOf(side))} output</h3>${badge(nameOf(arm.status), ['success','completed'].includes(arm.status) ? 'good' : 'bad')}</div>
    ${stats([['Model calls',arm.counts?.model ?? arm.calls?.length],['Tokens',usageValue(usage,'tokens')],['Latency (ms)',usageValue(usage,'latency_ms')],['Cost (USD)',usageValue(usage,'cost_usd')]])}
    ${arm.error ? `<p class="notice error" role="alert">${escape(arm.error.code)} · ${escape(arm.error.message)}</p>` : ''}
    ${output == null ? '<p class="hint">No final output.</p>' : pre(output)}
    ${details('Observed route and intermediate outputs', {trace:arm.trace, steps:arm.steps, outputs:arm.outputs})}
    ${details('Staged effects', arm.effects ?? [])}
    <section aria-label="${escape(nameOf(side))} model calls"><h3>Model calls</h3>${callResults(arm, side, focusedId, editable)}</section>
  </section>`;
}

export function runBody(run, agent, call, {inspect = false} = {}) {
  const focus = run.candidate?.calls?.find(item => item.agent === agent && item.call === call)?.id;
  const firstChange = run.first_divergence
    ? [nameOf(run.first_divergence.agent), nameOf(run.first_divergence.call), run.first_divergence.visit ? 'visit ' + run.first_divergence.visit : ''].filter(Boolean).join(' / ')
    : run.diff?.find(change => /\/(request|reads|output|trace|steps|effects)(\/|$)/.test(change.path))?.path;
  return `<div class="card-body field-stack" id="run-result" data-run="${escape(run.id)}">
     ${run.baseline ? `<div class="compound field-stack"><div class="item-row"><h3>Fresh baseline comparison</h3>${badge(`${run.diff?.length ?? 0} differences`)}</div>${firstChange ? `<p>First visible divergence <code>${escape(typeof firstChange === 'string' ? firstChange : JSON.stringify(firstChange))}</code></p>` : ''}${details('Usage delta', Object.fromEntries(['tokens','latency_ms','cost_usd'].flatMap(key => typeof run.candidate.metrics?.[key] === 'number' && typeof run.baseline.metrics?.[key] === 'number' ? [[key, Number((run.candidate.metrics[key] - run.baseline.metrics[key]).toFixed(usageDigits(key)))]] : [])))}<details class="details"><summary>Structural comparison</summary>${diffView(run.diff)}</details></div>` : ''}
     ${armOverview(run.candidate, 'candidate', focus, inspect && Boolean(run.candidate_version))}
     ${run.baseline ? `<details class="details"><summary>Baseline output and exact calls</summary>${armOverview(run.baseline, 'baseline', undefined, inspect && Boolean(run.baseline_version))}</details>` : ''}
  </div>`;
}

export function guidedResult(run, agent, call, traceOpen, stale, scope) {
  const describe = (arm, label) => {
    const output = arm.output ?? arm.result;
    const display = output?.report ?? output?.analysis ?? output;
    return `<article class="comparison-arm"><h3>${label}</h3>
      ${arm.error ? `<p class="notice error" role="alert">${escape(arm.error.code)} · ${escape(arm.error.message)}</p>` : ''}
      ${display == null ? '<p class="hint">No output was returned.</p>' : pre(display)}</article>`;
  };
  const before = run.baseline.output ?? run.baseline.result;
  const after = run.candidate.output ?? run.candidate.result;
  const incomplete = run.call_count_complete === false || [run.baseline,run.candidate].some(arm =>
    arm.error || !['success','completed'].includes(arm.status));
  const steady = JSON.stringify(before) === JSON.stringify(after);
  const outcome = incomplete ? badge('Comparison incomplete','bad')
    : badge(steady ? 'Same output' : 'Output changed',steady ? '' : 'good');
  return `<section class="card guided-result" id="comparison-result" tabindex="-1" aria-labelledby="comparison-title">
    <header class="card-head"><h2 id="comparison-title">What changed?</h2>
      <div class="meta"><span id="comparison-status" class="badge draft"${stale ? '' : ' hidden'}>Earlier comparison</span>${outcome}</div></header>
    <div class="card-body field-stack">
      <div class="comparison-arms">${describe(run.baseline,'Before')}${describe(run.candidate,'After')}</div>
      ${incomplete ? '<p class="hint">Some execution evidence is unavailable. Check the trace before retrying.</p>'
        : `<p class="hint">${escape(run.actual_calls ?? (run.baseline.calls?.length ?? 0) + (run.candidate.calls?.length ?? 0))} model calls · both versions received the same ${scope === 'workflow' ? 'starting input' : 'input'}.</p>`}
      <details class="disclosure" data-panel="trace"${traceOpen ? ' open' : ''}><summary>Inspect trace</summary>
        ${runBody(run,agent,call)}${button('open-run','Open in Runs','arrow','quiet',`data-value="${escape(run.id)}"`)}</details>
    </div>
    <footer class="card-foot comparison-next">
      ${scope === 'workflow' ? button('save-version',stale ? 'Save current draft' : 'Save version','save','primary') +
        button('guided-compare','Compare this call','play','','data-value="prompt"')
        : button('guided-compare','Test full workflow','play','primary','data-value="workflow"') +
          button('save-version',stale ? 'Save current draft' : 'Save version','save')}
    </footer>
  </section>`;
}

function pairedQuality(title, report) {
  if (!report) return '';
  const percent = value => value == null ? 'Unavailable' : (value * 100).toLocaleString('en-US', {maximumFractionDigits:2}) + '%';
  const unavailable = {
    MISSING_SOURCE_GROUPS: 'Some cases are missing source groups.',
    INSUFFICIENT_SOURCE_GROUPS: 'Too few independent source groups.',
    SOURCE_GROUP_LIMIT: 'Too many independent source groups for the configured analysis.',
    UNLABELED_CASES: 'Some cases have no quality labels.',
    INCOMPLETE_PAIRED_CASES: 'Some paired cases did not complete all repeats.',
  };
  const verdict = report.passes === false
    ? badge(report.lower_bound == null ? 'Confidence bound unavailable' : 'Below or equal to release floor', 'bad')
    : report.passes === true ? badge('Above release floor', 'good') : '';
  return `<section class="compound field-stack" aria-label="${escape(title)}">
    <div class="item-row"><h3>${escape(title)}</h3>${verdict}</div>
    ${stats([['Independent source groups',report.independent_groups],['Required groups',report.minimum_groups],
      ['Scored cases',report.scored_cases + ' / ' + report.case_count],['Paired difference',percent(report.estimate)],
      [percent(report.confidence) + ' lower bound',percent(report.lower_bound)],
      ...(report.floor == null ? [] : [['Release floor',percent(report.floor)]])])}
    ${report.unavailable_reason ? `<p class="hint">${escape(unavailable[report.unavailable_reason] ?? nameOf(report.unavailable_reason.toLowerCase()))}</p>` : ''}
  </section>`;
}

export function experimentResult(experiment) {
  const evidence = experiment.evidence;
  const decision = experiment.release_decision;
  const variants = experiment.variants ?? [];
  const metrics = [['quality','Quality'],['latency_ms','Latency (ms)'],['tokens','Tokens'],['cost_usd','Cost (USD)']];
  return `<div class="card-body field-stack" id="experiment-result" data-experiment="${escape(experiment.id)}">
    ${stats([['Variants',variants.length],['Model calls',experiment.actual_calls],['Winner',experiment.winner || 'None'],['Evidence',evidence ? 'Ready for review' : 'Unavailable']])}
    ${decision ? `<section class="compound field-stack" aria-label="Release decision">
      <div class="item-row"><h3>Release decision</h3>${badge(nameOf(decision.status),decision.status === 'eligible' ? 'good' : decision.status === 'rejected' ? 'bad' : 'draft')}</div>
      ${decision.reasons?.length ? `<ul class="release-reasons">${decision.reasons.map(reason => `<li>${escape(nameOf(reason.toLowerCase()))}</li>`).join('')}</ul>` : ''}
    </section>` : ''}
    ${variants.length ? `<div class="table-wrap" tabindex="0" role="region" aria-label="Variant rankings"><table><thead><tr><th scope="col">Variant</th>${metrics.map(([,label]) => `<th scope="col">${label}</th>`).join('')}<th scope="col">Completed</th></tr></thead><tbody>${variants.map(variant => `<tr><th scope="row">${escape(nameOf(variant.id))}${experiment.winner === variant.id ? ' ' + badge('Winner','good') : ''}</th>${metrics.map(([metric]) => `<td>${escape(usageValue(variant.metrics, metric))}</td>`).join('')}<td>${escape(variant.completed_pairs ?? 0)} / ${escape(variant.attempted_pairs ?? 0)}${variant.eligible === false ? '<br>Ineligible' : ''}</td></tr>`).join('')}</tbody></table></div>` : ''}
    ${variants.map(variant => `<details class="details"><summary>${escape(nameOf(variant.id))} · ${escape(shortId(variant.version))} · configuration and paired trials</summary>
      ${details('Context overrides', variant.context)}
      ${details('Paired deltas and uncertainty', {delta:variant.delta, baseline:variant.baseline_metrics, uncertainty:variant.uncertainty, failures:variant.failures})}
      ${pairedQuality('Ranking paired quality', variant.paired_quality)}
      ${pairedQuality('Selection paired quality', variant.selection?.paired_quality)}
      ${details('Case and repeat results', variant.trials)}
      ${variant.eligible ? button('load-version','Open variant in playground','edit','quiet',`data-value="${escape(variant.version)}"`) : ''}
    </details>`).join('')}
    ${pairedQuality('Holdout paired quality', experiment.holdout?.paired_quality)}
    ${experiment.holdout ? details('Independent holdout summary', experiment.holdout) : ''}
    ${evidence ? details('Exact release evidence', evidence) : '<p class="hint">A passing matched holdout with release-eligible workflow evidence is required for approval.</p>'}
  </div>`;
}

import {componentPanel} from './platform-components.js';
import {bindingChoices, bindingPanel} from './platform-bindings.js';
import {icon} from './icons.js';
import {map, observationGraphs} from './platform-graph.js';
import {area, badge, button, details, dimensions, editor, empty, escape, input, json, nameOf, option, select, shortId} from './platform-fields.js';
import {card, diffView, experimentResult, guidedResult, runBody, stats} from './platform-results.js';

export const tabs = {
  playground:['dashboard','Playground'], runs:['activity','Runs'], datasets:['database','Datasets'],
  experiments:['flask','Experiments'], versions:['branch','Versions'], releases:['upload','Releases'],
  operations:['activity','Operations'],
};
export const scopes = {
  prompt:['Run prompt','message','One selected model call. Tool proposals are captured.'],
  agent:['Run agent','layers','All calls in the chosen agent.'],
  downstream:['Run downstream','arrow','The selected agent and reachable descendants.'],
  workflow:['Run workflow','play','Execute from entry with fresh upstream state.'],
};
const heading = (title, subtitle, actions = '', eyebrow = '') =>
  `<header class="page-head"><div>${eyebrow ? `<div class="section-label">${eyebrow}</div>` : ''}<h1>${title}</h1><p>${subtitle}</p></div><div class="actions">${actions}</div></header>`;
const body = content => `<div class="card-body field-stack">${content}</div>`;
const renderCard = (title, glyph, content, actions = '', style = '') => card(title, icon(glyph, 16), body(content), actions, '', style);
const getName = workflow => workflow?.id === 'research' && workflow?.name === 'research' ? 'Research assistant' : workflow?.name ?? workflow?.id;
const basename = version => version?.id ? shortId(version.id) : '';
export const labelOfVersion = (version, workflow) =>
  version.id === workflow.default_version ? `Default · ${basename(version)}` : `${basename(version)}${version.parent_version ? ' · from ' + shortId(version.parent_version) : ''}`;
const panel = (state,id,label,content) =>
  `<details class="disclosure" data-panel="${id}"${state.panels[id] ? ' open' : ''}>
    <summary>${label}</summary><div class="disclosure-body">${content}</div></details>`;

export function demoSample(state) {
  return state.simpleEntry && state.agent === 'analysis' && state.call === 'analyze' && state.visit === 1
    && state.workflow?.discovery?.models?.offline?.provider === 'offline';
}

function contextOptions(state) {
  const overrides = state.draft[state.agent]?.[state.call] ?? {};
  const fields = Object.entries(dimensions).map(([key,[name,iconName]]) =>
    `<button type="button" data-action="dimension" data-value="${key}" aria-pressed="${state.dimension === key}">${icon(iconName, 12)}${escape(name)}${Object.hasOwn(overrides,key) ? '<i aria-label="Override"></i>' : ''}</button>`).join('');
  return `<div class="dimension-tabs" role="group" aria-label="Context dimensions">${fields}</div>
    <div class="actions">${button('inherit','Reset field','', 'quiet', Object.hasOwn(overrides,state.dimension) ? '' : 'disabled')}</div>`;
}

function context(state) {
  const agent = state.workflow.discovery.agents.find(item => item.id === state.agent);
  const call = agent.calls.find(item => item.id === state.call);
  const overrides = state.draft[state.agent]?.[state.call] ?? {};
  const [title, glyph] = dimensions[state.dimension];
  const selected = Object.hasOwn(overrides, state.dimension);
  const value = selected ? overrides[state.dimension] : call.context[state.dimension];
  const agents = state.workflow.discovery.agents.map(item => [item.id,nameOf(item.id)]);
  const calls = agent.calls.map(item => [item.id,nameOf(item.id)]);
  return `<section class="card experiment-editor" aria-label="Prompt experiment">
    <div class="experiment-pickers">
      ${select('workflow-picker','Workflow',state.workflows.map(item => [item.id,getName(item)]),state.workflow.id)}
      ${select('agent-picker','Agent',agents,state.agent)}
      ${select('selected-call','Model call',calls,state.call)}
    </div>
    <div class="experiment-input">
      ${state.simpleEntry ? input('query','Sample input',state.query,'type="text" maxlength="160"') :
        area('entry','Workflow input (JSON)',state.entryText,4)}
    </div>
    <section class="experiment-prompt" aria-label="Selected context field">
      <div class="value-source">
        <h2 id="dimension-title">${icon(glyph,15)} ${escape(title)}</h2>
        <div class="meta"><span id="field-source" class="sr-only">${badge(selected ? 'Override' : 'Inherited', selected ? 'draft' : '')}</span>
        <span id="draft-state">${badge(state.dirty ? 'Unsaved draft' : 'Synced', state.dirty ? 'draft' : 'good')}</span></div>
      </div>
      <div class="field-stack" id="dimension-fields">${editor(state.dimension, value, state.workflow.discovery.models ?? {})}</div>
    </section>
    ${guidedControls(state)}
  </section>`;
}

function guidedControls(state) {
  const workflow = state.guidedScope === 'workflow';
  const compareLabel = workflow ? 'Compare workflows' : 'Compare prompts';
  return `<footer class="experiment-controls">
    <div class="experiment-consent"><div class="scope-switch" role="group" aria-label="Comparison scope">
      <button type="button" data-action="guided-scope" data-value="prompt" aria-pressed="${!workflow}">This call</button>
      <button type="button" data-action="guided-scope" data-value="workflow" aria-pressed="${workflow}">Full workflow</button>
    </div>
    <p class="hint">${workflow ? 'Review the model-call estimate before starting.' : '2 model calls · same input for both versions'}</p>
    ${!workflow && state.boundary === 'sample' ? '<p class="hint">Uses synthetic upstream context.</p>' : ''}</div>
    <div class="experiment-next">
      ${demoSample(state) && state.dimension === 'system_prompt' ?
        button('example-edit',state.exampleUndo ? 'Undo example edit' : 'Try an example edit','sparkle','quiet') : ''}
      ${button('guided-compare',compareLabel,'play','primary',`data-value="${workflow ? 'workflow' : 'prompt'}"`)}
    </div>
  </footer>`;
}

function execution(state) {
  const data = state.inventory;
  const names = bindingChoices(state);
  const baselines = [['','Candidate only'], ...(data.versions ?? []).map(version => [version.id,labelOfVersion(version,state.workflow)])];
  const matching = (data.runs ?? []).filter(run =>
    run.status === 'completed' && data.plans?.some(plan => plan.id === run.plan && plan.scope === 'workflow'));
  const visits = state.workflow.discovery.agents.find(item => item.id === state.agent)?.calls.find(item => item.id === state.call)?.visits ?? 1;
  const boundaries = [['','No recorded boundary'], ...matching.map(run => [run.id, `Run ${shortId(run.id)}`])];
  return `<div class="field-stack">
    <div class="run-actions">${Object.entries(scopes).map(([key,[name,glyph,description]]) =>
      button('plan',name,glyph,'', `data-value="${key}" title="${escape(description)}"`)).join('')}</div>
    <div class="control-pair">${select('baseline', 'Comparison', baselines, state.baseline)}
      ${input('budget', 'Model-call limit', state.budget, 'type="number" min="1" step="1" required')}</div>
    ${names.length ? select('prompt-binding','Public name for Run prompt',
      [['','Use selected agent and call'],...names.map(item => [item.name,item.status === 'deprecated' ? item.name + ' (deprecated)' : item.name])],
      names.some(item => item.name === state.bindingChoice) ? state.bindingChoice : '') : ''}
    ${select('boundary', 'Scoped upstream input', [...(demoSample(state) ? [boundaries[0],['sample','Synthetic Analysis sample'],['direct','Direct upstream outputs'],...boundaries.slice(1)] : [boundaries[0],['direct','Direct upstream outputs'],...boundaries.slice(1)])], state.boundary, 'Full workflows start from the sample input above.')}
    ${state.boundary === 'direct' ? area('direct-text','Direct upstream outputs (JSON)',state.directText,5,'Supply the named predecessor outputs needed by the selected scope. This input is recorded on the plan.') : ''}
    ${state.boundary === 'sample' ? '<p class="hint">The synthetic sample supplies Research and Source Review output. Later isolated visits need a saved workflow boundary.</p>' : ''}
    ${visits > 1 ? `<div class="control-pair">${input('visit','Visit',state.visit,`type="number" min="1" max="${visits}" required`,'Run prompt uses this visit. Later visits need a saved workflow.')}
      ${select('edit-visits','Apply draft to',[['all','All visits'],['one','Selected visit only']],state.singleVisit ? 'one' : 'all','For a single visit, other calls keep the open base version.')}</div>` : ''}
    ${details('Workflow input contract',state.workflow.discovery.entry_schema)}
    <div class="actions">${button('study','Run experiment','flask','','data-value="experiments"')}
    ${button('study','Optimize','sparkle','','data-value="optimize"')}</div>
  </div>`;
}

function playground(state) {
  const run = state.run;
  const result = !run ? '' : state.guidedResult && run.baseline ?
    guidedResult(run,state.agent,state.call,state.panels.trace,state.resultEpoch !== state.epoch,state.resultScope) :
    card('Latest run',icon('activity',16),runBody(run,state.agent,state.call),button('open-run','Open in Runs','arrow','quiet',`data-value="${escape(run.id)}"`));
  return `<div class="experiment-lane">
    ${heading('What changes if I edit <em>this prompt?</em>', 'Compare the original and your edit on the same input.')}
    ${context(state)}
    ${result}
    <div class="optional-tools">
      ${panel(state,'context','Other context settings',contextOptions(state))}
      ${panel(state,'graph','Explore workflow',map(state))}
      ${panel(state,'execution','Run options',execution(state))}
      ${run && state.guidedResult && run.baseline ? '' : `<div class="quiet-actions">${button('save-version','Save version','save','quiet')}</div>`}
    </div>
  </div>`;
}

function runs(state) {
  const list = state.inventory.runs ?? [];
  const plans = state.inventory.plans ?? [];
  const fullRun = state.runView?.status === 'completed' && plans.some(plan => plan.id === state.runView.plan && plan.scope === 'workflow');
  return heading('Runs', 'Inspect persisted requests, compare fresh arms and reuse complete workflow boundaries.',
    button('compare','Compare runs','diff','',list.length < 2 ? 'disabled' : '')) +
    `<div class="split run-layout">${state.runView ? card('Run details', icon('activity',16),
      `<div class="card-foot"><code>${escape(state.runView.id)}</code>${badge(nameOf(state.runView.status),state.runView.status === 'completed' ? 'good' : 'bad')}</div>` +
      runBody(state.runView, state.agent, state.call, {inspect:true}), fullRun ?
        `<div class="actions">${button('use-boundary','Use as boundary','branch','quiet',`data-value="${escape(state.runView.id)}"`)}
        ${button('regression-case','Save regression case','database','quiet',`data-value="${escape(state.runView.id)}"`)}</div>` : '') :
      state.diff?.resource === 'runs' ? renderCard('Run comparison','diff',diffView(state.diff.changes)) :
      renderCard('Run details','activity',empty('Select a run','Open a run from history to see its recorded outputs.','terminal'))}
      ${renderCard('Run history','clock',list.length ? `<div class="rows">${list.map(run => {
        const plan = plans.find(item => item.id === run.plan);
        return `<article class="item-row"><div><h3>${escape(nameOf(plan?.scope ?? 'Run'))}${plan?.target ? ' · ' + escape(nameOf(plan.target)) : ''}</h3><code>${escape(shortId(run.id))}</code></div>${button('open-run','Inspect','arrow','quiet',`data-value="${escape(run.id)}"`)}</article>`;
      }).join('')}</div>` : empty('No runs yet','Start in the playground and execute a previewed plan.'))}</div>`;
}

function versions(state) {
  const list = state.inventory.versions ?? [];
  const branches = state.inventory.branches ?? [];
  return heading('Versions', 'Branch an immutable context revision or compare saved overrides.',
    `${button('new-branch','Create branch','branch')}${button('merge','Merge branches','layers','',branches.length < 2 ? 'disabled' : '')}${button('compare','Compare versions','diff','primary',list.length < 2 ? 'disabled' : '')}`) +
    componentPanel(state) + bindingPanel(state) +
    `<div class="split"><div class="content-stack">${renderCard('Context versions','layers',list.length ?
      `<div class="rows">${list.map(version => `<article class="item-row"><div><h3>${escape(labelOfVersion(version,state.workflow))}</h3><code>${escape(version.id)}</code></div>${button('load-version','Open','edit','quiet',`data-value="${escape(version.id)}"`)}</article>`).join('')}</div>` :
      empty('No versions available','Save context in the playground to add a version.'))}
      ${state.diff?.resource === 'versions' ? renderCard('Version comparison','diff',diffView(state.diff.changes)) : ''}</div>
      ${renderCard('Branches','branch',branches.length ? `<div class="rows">${branches.map(branch =>
        `<article class="item-row"><div><h3>${escape(branch.id)}</h3><p class="hint">Generation ${escape(branch.generation)} · <code>${escape(shortId(branch.version))}</code></p></div>${button('load-branch','Switch','arrow','quiet',`data-value="${escape(branch.id)}"`)}</article>`).join('')}</div>` :
        empty('No branches available','Create a branch from a saved version.'))}</div>`;
}

function datasets(state) {
  const list = state.inventory.datasets ?? [];
  return heading('Datasets', 'Version case inputs and assertions for experiments and independent holdout validation.',
    button('import-dataset','Import dataset','upload','primary')) + renderCard('Dataset catalog','database',list.length ?
      `<div class="rows">${list.map(dataset => `<article><div class="item-row"><div><h3>${escape(dataset.name)}</h3><code>${escape(dataset.id)}</code></div><div class="meta">${badge(nameOf(dataset.split))}${badge(`${dataset.case_count} cases`)}</div></div>
        ${dataset.cases ? details('Cases and output checks',dataset.cases) : '<p class="hint">Independent holdout case bodies are private.</p>'}</article>`).join('')}</div>` :
      empty('No datasets yet','Import synthetic cases with inputs and expected output paths.','database'));
}

function experiments(state) {
  const list = state.inventory.experiments ?? [];
  return heading('Experiments', 'Evaluate a matrix of context changes or rank candidates against quality, latency, tokens and cost.',
    `${button('study','New matrix','flask','', 'data-value="experiments"')}${button('study','Optimize','sparkle','primary','data-value="optimize"')}`) +
    `<div class="split">${state.experiment ? card('Experiment results',icon('flask',16),experimentResult(state.experiment),
      state.experiment.evidence ? button('review','Review for release','shield','quiet',`data-value="${escape(state.experiment.id)}"`) : '') :
      renderCard('Experiment results','flask',empty('Select an experiment','Start a matrix or optimization using a versioned dataset.','flask'))}
      ${renderCard('Experiment history','clock',list.length ? `<div class="rows">${list.map(experiment =>
        `<article class="item-row"><div><h3>${experiment.winner ? escape(nameOf(experiment.winner)) + ' selected' : 'No eligible winner'}</h3><p class="hint"><code>${escape(shortId(experiment.id))}</code> · ${experiment.variants?.length ?? 0} variants</p></div>${button('open-study','Inspect','arrow','quiet',`data-value="${escape(experiment.id)}"`)}</article>`).join('')}</div>` :
        empty('No experiments yet','Import a development dataset and create a matrix.'))}</div>`;
}

function releases(state) {
  const environments = [...new Set(['staging','production',...(state.inventory.environments ?? []).map(item => item.id)])];
  const approved = (state.inventory.reviews ?? []).filter(item => item.decision === 'approve');
  const current = env => state.inventory.environments?.find(item => item.id === env);
  const rollouts = state.inventory.rollouts ?? [];
  const revocations = state.inventory.revocations ?? [];
  const governance = state.inventory.governance;
  const incidents = state.inventory.incidents ?? [];
  const followups = state.inventory.followups ?? [];
  const signoffs = state.inventory.signoffs ?? [];
  const canPublish = !governance || governance.publisher;
  return heading('Releases', 'Review the evidence, stage a candidate and manage the version used by future runs.',
    `${button('resolve','Resolve pin','shield')}${!governance || governance.reviewer ? button('review','Review evidence','check','primary') : ''}${governance?.signoff_duties.length ? button('signoff','Record signoff','shield') : ''}`) +
    `<div class="split"><div class="content-stack">
    ${environments.map(env => {
      const item = current(env);
      const generation = item?.generation ?? 0;
      const transitions = env === 'staging' ? [['stage','Stage']] : [['canary','Canary'],['promote','Promote']];
      return renderCard(escape(nameOf(env)), 'upload',
        `${stats([['Generation',generation],['Stable version',item && !item.version ? 'Blocked' : shortId(item?.version ?? state.workflow.default_version)],['Canary allocation',item?.canary ? item.canary.percent + '%' : '—']])}
          ${item?.canary ? details('Canary candidate',item.canary) : ''}
          ${rollouts.filter(window => window.environment === env).map(window => details(`Rollout generation ${window.generation} · ${nameOf(window.status)}`,window)).join('')}
          ${revocations.filter(record => record.environment === env).map(record => details(`Revoked ${shortId(record.version)}`,record)).join('')}
          <div class="actions">${transitions.map(([action,label]) => button('transition',label,'arrow',action !== 'canary' ? 'primary' : '',
            `data-environment="${escape(env)}" data-value="${action}" ${canPublish && approved.some(review => review.environment === env && (review.expected_generation === generation || item?.canary?.review === review.id)) ? '' : 'disabled'}`)).join('')}
            ${button('transition','Roll back','clock','danger',`data-environment="${escape(env)}" data-value="rollback" ${generation && (!governance || governance.on_call) ? '' : 'disabled'}`)}
            ${button('revoke','Revoke version','shield','danger',`data-environment="${escape(env)}" aria-label="Revoke version in ${escape(nameOf(env))}" ${!governance || governance.emergency ? '' : 'disabled'}`)}</div>`, badge(`Generation ${generation}`));
    }).join('')}</div>
    <div class="content-stack">${renderCard('Reviews','shield', state.inventory.reviews?.length ?
      `<div class="rows">${state.inventory.reviews.map(review => `<article><div class="item-row"><h3>${escape(nameOf(review.environment))}</h3>${badge(nameOf(review.decision), review.decision === 'approve' ? 'good' : 'bad')}</div><p class="hint">Version <code>${escape(shortId(review.version))}</code> · held at generation ${escape(review.expected_generation)}</p>${details('Review details',review)}</article>`).join('')}</div>` :
      empty('No reviews yet','Review evidence from a completed eligible experiment.'))}
    ${governance ? renderCard('Specialist signoffs','shield',signoffs.length ?
      signoffs.map(item => details(`${nameOf(item.duty)} · ${nameOf(item.decision)} · generation ${item.expected_generation}`,item)).join('') :
      empty('No signoffs yet','Specialist decisions appear here.')) : ''}
    ${governance ? renderCard('Incidents','clock',incidents.length ? incidents.map(item => {
      const followup = followups.find(record => record.incident_id === item.id);
      return `<article>${details(`${item.incident} · ${nameOf(item.environment)} · ${followup ? 'Closed' : 'Follow-up required'}`,item)}
        ${followup ? details('Follow-up',followup) : governance.reviewer && item.actor !== governance.actor
          ? button('followup','Record follow-up','check','quiet',`data-value="${escape(item.id)}"`) : ''}</article>`;
    }).join('') : empty('No incidents','Emergency actions appear here.')) : ''}
    ${state.workflow.origin || state.workflow.lock?.length ? renderCard('Workflow provenance','branch',
      details('Source origin and dependency lock',{origin:state.workflow.origin,lock:state.workflow.lock})) : ''}
    ${renderCard('Audit log','clock',state.inventory.audit?.length ?
      state.inventory.audit.map(event => details(`${nameOf(event.environment)} · ${nameOf(event.action)} · generation ${event.generation}`,event)).join('') :
      empty('No transitions yet','Release actions appear here.'))}</div></div>`;
}

const number = value => typeof value === 'number' && Number.isFinite(value);
const count = value => number(value) ? value.toLocaleString('en-US') : '—';
const percent = value => number(value) && value >= 0 && value <= 1
  ? value.toLocaleString('en-US',{style:'percent',maximumFractionDigits:2}) : '—';
const milliseconds = value => !number(value) ? '—' : value < 1000 ? count(value) + ' ms'
  : (value / 1000).toLocaleString('en-US',{maximumFractionDigits:2}) + ' s';
const upper = value => number(value) ? '≤ ' + milliseconds(value) : '—';
const fraction = (numerator, denominator) => number(numerator) && number(denominator) && denominator > 0
  ? percent(numerator / denominator) : '—';
const utc = value => number(value) && value >= 0 && value < 8.64e12
  ? new Intl.DateTimeFormat('en-US',{month:'short',day:'numeric',hour:'numeric',minute:'2-digit',timeZone:'UTC'}).format(value * 1000) + ' UTC' : '';

function objectiveMetrics(values) {
  return `<dl class="objective-metrics">${values.map(([label,value]) =>
    `<div><dt>${label}</dt><dd>${value}</dd></div>`).join('')}</dl>`;
}

function objectiveCard(title,glyph,headline,body,signal = '') {
  return `<section class="objective-card">
    <header><h3><span aria-hidden="true">${icon(glyph,15)}</span>${title}</h3>${signal}</header>
    ${headline ? `<div class="objective-headline">${headline}</div>` : ''}
    ${body}
  </section>`;
}

function objectiveBurn(value) {
  const states = {
    alert:['Elevated error-budget burn','bad'],
    below_threshold:['Burn below alert threshold','good'],
    incomplete:['Burn sample incomplete','draft'],
    insufficient_data:['Insufficient burn samples',''],
  };
  const [text,tone] = states[value?.status] ?? ['Burn unmeasured',''];
  const windows = [value?.short,value?.long].filter(period => number(period?.minutes));
  return `<div class="objective-burn">${badge(text,tone)}
    ${windows.length ? `<dl>${windows.map(period =>
      `<div><dt>${count(period.minutes)} min</dt><dd>${number(period.multiple) ? count(period.multiple) + '×' : '—'}</dd></div>`).join('')}</dl>` : ''}
    ${value?.status === 'alert' && number(value.threshold) ? `<p>Both windows reached the ${count(value.threshold)}× alert threshold.</p>` : ''}
  </div>`;
}

function objectiveDistribution(value) {
  const updates = Array.isArray(value?.updates) ? value.updates : [];
  const coverage = value?.cohort_may_be_partial
    ? '<p class="objective-state" role="status">Measurement capacity reached. Some healthy processes may be missing from these counts.</p>' : '';
  if (!updates.length) return objectiveCard('Release propagation','upload','',
    `${coverage}<p class="objective-empty">${value?.enabled ? 'No recent release updates measured.' : 'Release propagation is unmeasured.'}</p>`);
  return objectiveCard('Release propagation','upload','',
    `${coverage}<div class="objective-updates">${updates.map(update => {
      const region = typeof update.region === 'string' && /^[a-zA-Z0-9_.-]{1,48}$/.test(update.region)
        ? escape(update.region) : '';
      const measured = number(update.eligible) && update.eligible > 0 && number(update.acknowledged);
      return `<article>
        <div class="objective-update-title"><strong>Generation ${count(update.generation)}</strong><small>${[region,utc(update.published_at)].filter(Boolean).join(' · ')}</small></div>
        ${measured ? `<progress max="${update.eligible}" value="${update.acknowledged}" aria-label="On-time release acknowledgements"></progress>` : ''}
        <p>${measured ? `${count(update.acknowledged)} of ${count(update.eligible)} acknowledged on time` : 'No eligible healthy processes'}</p>
        ${objectiveMetrics([['Pending',count(update.pending)],['Late',count(update.late)],['Unconfirmed',count(update.unconfirmed)]])}
      </article>`;
    }).join('')}</div>`, number(value.target_percent) ? badge(count(value.target_percent) + '% goal') : '');
}

function objectives(value) {
  if (!value || typeof value !== 'object') return '';
  const stamp = utc(value.as_of_minute_unix);
  const queue = value.queue;
  const registry = value.registry;
  const capture = value.capture_requests;
  const empty = ![registry,value.plan,capture].some(row => number(row?.eligible) && row.eligible > 0)
    && !(number(queue?.admitted) && queue.admitted > 0) && !value.distribution?.updates?.length;
  const [status,tone] = value.status === 'partial' ? ['Partial observations','draft']
    : value.status === 'unavailable' ? ['Unavailable','bad']
    : empty ? ['No samples yet',''] : ['Observed samples',''];
  const head = `<header class="objective-board-head"><div><h2 id="objectives-title">Service objectives</h2>
    <p>${number(value.window_minutes) ? `Last ${count(value.window_minutes / 1440)} days · ` : ''}Project aggregates${stamp ? ' · Updated ' + stamp : ''}</p></div>
    ${badge(status,tone)}</header>`;
  if (value.status === 'unavailable') return `<section class="objective-board" aria-labelledby="objectives-title">${head}
    <p class="objective-state" role="status">The service could not load objectives. Operational counters are still available below.</p></section>`;
  const plan = value.plan;
  const queueStates = {met:['Meeting goal','good'],missed:['Below goal','bad'],pending:['Awaiting outcomes','draft'],no_data:['No queue samples','']};
  const queueBadge = queueStates[queue?.status];
  const partial = value.status === 'partial' ?
    `<div class="objective-state" role="status"><strong>Some measurements are missing.</strong>
      <p>Metrics reflect observed samples. Export queue depth ${count(value.local_export?.pending)} · dropped ${count(value.local_export?.dropped)} · unconfirmed ${count(value.local_export?.unconfirmed)}.</p></div>` : '';
  return `<section class="objective-board" aria-labelledby="objectives-title">${head}${partial}<div class="objective-grid">
    ${objectiveCard('Registry and preview','activity',
      `<strong>${percent(registry?.success_fraction)}</strong><span>successful registry requests${number(value.goals?.registry_success) ? ' · ' + percent(value.goals.registry_success) + ' goal' : ''}</span>`,
      objectiveMetrics([['Eligible registry requests',count(registry?.eligible)],['Registry p95',upper(registry?.p95_upper_ms)],
        ['Registry read p95',upper(value.registry_read?.p95_upper_ms)],['Registry write p95',upper(value.registry_write?.p95_upper_ms)],
        ['Preview p95',upper(plan?.p95_upper_ms)],['Previews within target',percent(plan?.within_target_fraction)]]) + objectiveBurn(value.registry_burn))}
    ${objectiveCard('Capture intake','layers',
      `<strong>${percent(capture?.success_fraction)}</strong><span>successful capture requests</span>`,
      objectiveMetrics([['Eligible requests',count(capture?.eligible)],['Capture p95',upper(capture?.p95_upper_ms)],
        ['Accepted summaries',count(value.summary?.success)],['Accepted trace events',count(value.trace?.success)],
        ['Summaries within target',percent(value.summary?.within_target_fraction)],['Summary p95',upper(value.summary?.p95_upper_ms)],
        ['Dropped exporter measurements',count(value.local_export?.dropped)],['Unconfirmed exports',count(value.local_export?.unconfirmed)]]) +
      '<p class="objective-note">Server intake timings cover observed requests.</p>')}
    ${objectiveCard('Interactive queue','clock',
      `<strong>${number(queue?.p95_ms) ? (queue.pending > 0 || queue.overdue > 0 ? '≥ ' : '') + milliseconds(queue.p95_ms) : '—'}</strong><span>first-claim p95${number(queue?.target_ms) ? ' · ' + milliseconds(queue.target_ms) + ' goal' : ''}</span>`,
      objectiveMetrics([['Within target',fraction(queue?.on_time,queue?.admitted)],['Awaiting first claim',count(queue?.pending)],
        ['Overdue first claims',count(queue?.overdue)],['Quota-blocked jobs',count(queue?.quota?.blocked_jobs)],
        ['Quota episodes',count(queue?.quota?.episodes)],['Observed quota wait',milliseconds(queue?.quota?.observed_wait_ms)]]) +
      (number(queue?.unclaimed_older_than_window) && queue.unclaimed_older_than_window > 0 ?
        `<p class="objective-note">Unclaimed outside this window: ${count(queue.unclaimed_older_than_window)}.</p>` : ''),
      queueBadge ? badge(...queueBadge) : '')}
    ${objectiveDistribution(value.distribution)}
  </div></section>`;
}

function collectorUsage(intake) {
  if (!intake?.enabled) return '';
  const limit = intake.limits ?? {};
  const bytes = n => {
    if (!number(n)) return '—';
    const units = ['B','KiB','MiB','GiB','TiB'];
    let i = 0;
    while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
    return count(Math.round(n * 100) / 100) + ' ' + units[i];
  };
  const resources = [
    ['Batches',intake.batches_60s,limit.batches_per_minute,count],
    ['Submitted events',intake.events_60s,limit.events_per_minute,count],
    ['Request bytes',intake.bytes_60s,limit.bytes_per_minute,bytes],
    ['Encrypted storage',number(intake.snapshot_bytes) && number(intake.receipt_bytes)
      ? intake.snapshot_bytes + intake.receipt_bytes : null,limit.snapshot_bytes,bytes],
  ];
  if (number(intake.registry_bytes)) {
    resources.push(['Registry copies', intake.registry_bytes, limit.snapshot_bytes, bytes]);
  }
  const rows = resources.map(([name,used,max,format]) => {
    const known = number(used) && number(max) && max > 0;
    const exhausted = known && used >= max;
    return `<div class="collector-resource">
      <div>${name}${exhausted ? badge('At limit','bad') : ''}</div>
      <strong>${known ? format(used) + ' / ' + format(max) : 'Unavailable'}</strong>
      ${known ? `<progress aria-label="${name}" max="${max}" value="${Math.min(used,max)}"></progress>` : ''}
    </div>`;
  }).join('');
  return `<section class="objective-board" aria-labelledby="collector-heading">
    <header class="objective-board-head"><div><h2 id="collector-heading">Collector capacity</h2>
      <p>Shared across replicas · Rolling minute with a timing allowance</p></div>
      ${badge('Policy epoch ' + count(intake.epoch))}</header>
    <div class="collector-resources">${rows}</div>
    <p class="hint">${number(intake.available_bytes)
      ? bytes(intake.available_bytes) + ' remaining for captures. The current snapshot and saved receipts count toward storage.'
      : 'Storage usage is unavailable.'}</p>
    ${number(intake.registry_rows)
      ? `<p class="hint">The registry stores ${count(intake.registry_rows)} encrypted copies under a separate limit. New reads use the project snapshot when that limit is reached.</p>` : ''}
  </section>`;
}

function operations(state) {
  const data = state.operations;
  const refresh = state.connection.token ? button('refresh-operations','Refresh metrics','activity','',
    state.operationsLoading ? 'disabled' : '') : button('connect','Connection','plug','primary');
  const header = heading('Operations','Monitor queue activity, capture coverage and release controls for this project.',refresh);
  if (!state.connection.token) return header + renderCard('Team operations','activity',
    empty('Team connection required','Connect with an operator credential to view the project’s operational metrics.'));
  if (state.operationsError) return header + renderCard('Team operations','activity',
    `<p role="alert">${escape(state.operationsError)}</p>`);
  if (!data) return header + renderCard('Team operations','activity','<p role="status">Loading metrics…</p>');
  const metric = value => typeof value === 'number' && Number.isFinite(value) ?
    value.toLocaleString('en-US') : 'Unmeasured';
  const oldest = data.jobs?.queued === 0 ? 'Queue empty' : typeof data.oldest_queued_seconds === 'number'
    ? metric(data.oldest_queued_seconds) + ' s' : 'Unmeasured';
  const coverage = Array.isArray(data.coverage) && data.coverage.length
    ? `<div class="table-wrap" tabindex="0" role="region" aria-label="Framework capture coverage"><table>
        <thead><tr><th scope="col">Framework</th><th scope="col">Events</th><th scope="col">Complete</th><th scope="col">Incomplete</th></tr></thead>
        <tbody>${data.coverage.map(row => `<tr><th scope="row">${escape(row.framework)}</th><td>${metric(row.events)}</td>
          <td>${metric(row.complete)}</td><td>${metric(row.incomplete)}</td></tr>`).join('')}</tbody></table></div>`
    : `<p class="hint">${Array.isArray(data.coverage) ? 'No framework observations recorded.' : 'Framework coverage is unmeasured.'}</p>`;
  return header + `<div class="content-stack">${objectives(data.objectives)}${collectorUsage(data.collector)}${renderCard('Job queue','activity',
    stats([['Queued',metric(data.jobs?.queued)],['Running',metric(data.jobs?.running)],['Complete',metric(data.jobs?.complete)],
      ['Failed',metric(data.jobs?.failed)],['Cancelled',metric(data.jobs?.cancelled)],['Oldest queued job',oldest],['Lease recoveries',metric(data.lease_recoveries)],
      ['Paid retries',metric(data.paid_retries)]]))}
    <div class="split">${renderCard('Capture coverage','layers',stats([['Capture batches',metric(data.capture_batches)],
      ['Reconstruction mismatches',metric(data.reconstruction_mismatches)],['Missing inputs',metric(data.missing_inputs)]]) + coverage)}
    ${renderCard('Release and policy activity','shield',stats([['Transitions',metric(data.transitions)],
      ['Blocked effects',metric(data.blocked_effects)],['Stale pins',metric(data.stale_pins)],
      ['Promotion failures',metric(data.promotion_failures)],['Revocations',metric(data.revocations)],['Rollbacks',metric(data.rollbacks)],
      ['Rollback propagation',typeof data.rollback_propagation_ms === 'number' ? metric(data.rollback_propagation_ms) + ' ms' : 'Unmeasured']]))}</div>
    <p class="hint" role="status">${state.operationsLoading ? 'Refreshing metrics…' : 'Project aggregates. Unmeasured indicates the service has no value for that metric.'}</p></div>`;
}

const workflowPicker = (state, first = []) => select('workflow-picker','<span class="sr-only">Workflow</span>',
  [...first,...state.workflows.map(workflow => [workflow.id,getName(workflow)])],state.workflow?.id ?? '');

function metadataWorkspace(state) {
  const {branches, graphs, environments, audit} = state.inventory;
  const title = escape(getName(state.workflow) ?? 'Workflow catalog');
  return heading(title,'Browse workflow and release metadata available to this credential.',workflowPicker(state),badge('Metadata access')) +
    `<div class="content-stack"><p class="notice">Workflow details unavailable</p>
      ${renderCard('Integration observations','layers',observationGraphs(graphs) || empty('No observations yet','Imported observation metadata appears here.'))}
      <div class="split">${renderCard('Branches','branch',branches?.length ?
        `<div class="rows">${branches.map(branch => `<article class="item-row"><h3>${escape(branch.id)}</h3><span>Generation ${escape(branch.generation)} · <code>${escape(shortId(branch.version))}</code></span></article>`).join('')}</div>`
        : empty('No branches available','Branch metadata appears here when accessible.'))}
      ${renderCard('Environment history','shield',environments?.length || audit?.length ?
        `<div class="rows">${(environments ?? []).map(env => `<article class="item-row"><h3>${escape(nameOf(env.id))}</h3><span>Generation ${escape(env.generation)} · <code>${escape(shortId(env.version))}</code></span></article>`).join('')}
          ${(audit ?? []).map(event => `<article class="item-row"><h3>${escape(nameOf(event.environment))} · ${escape(nameOf(event.action))}</h3><span>Generation ${escape(event.generation)}</span></article>`).join('')}</div>`
        : empty('No release activity','Environment generations and transition names appear here.'))}</div></div>`;
}

export function shell(state) {
  const [glyph, label] = tabs[state.route];
  const content = {
    playground, runs, datasets, experiments, versions, releases, operations,
  };
  const unloaded = !state.workflow && state.workflows.length > 0;
  const metadataOnly = !state.loading && state.workflow && !state.workflow.discovery;
  const links = Object.entries(tabs).filter(([key]) => !metadataOnly || key === 'playground' || key === 'operations');
  const mainLinks = links.filter(([key]) => ['playground','runs'].includes(key));
  const toolLinks = links.filter(([key]) => !['playground','runs'].includes(key));
  const routeLink = ([key,[routeIcon,name]]) =>
    `<a id="nav-${key}" href="#${key}"${(state.route === key || (metadataOnly && state.route !== 'operations' && key === 'playground')) ? ' aria-current="page"' : ''}>${icon(routeIcon,17)}${escape(metadataOnly && key === 'playground' ? 'Workflow metadata' : name)}</a>`;
  return `<div class="site-shell">
    ${state.menu ? button('menu-close','','','nav-backdrop','aria-label="Close navigation"') : ''}
    <aside id="navigation" class="sidebar${state.menu ? ' open' : ''}">
      <a class="brand" id="nav-home" href="#playground"><img src="/mark.svg" width="26" height="26" alt="">ContextPlay</a>
      <nav aria-label="Workspace">${mainLinks.map(routeLink).join('')}${toolLinks.length ?
        `<details class="nav-tools" data-panel="tools"${state.panels.tools || toolLinks.some(([key]) => key === state.route) ? ' open' : ''}>
          <summary id="nav-tools-toggle">${icon('layers',17)} Tools</summary><div>${toolLinks.map(routeLink).join('')}</div>
        </details>` : ''}</nav>
      <footer>${metadataOnly ? '' : button('import-workflow','Import workflow','upload')}${button('connect',state.connection.federated ? 'Sign out' : 'Connection','plug')}
        <a id="nav-slides" href="/slides.html">${icon('dashboard',17)} Slides Studio ${icon('arrow',13)}</a>
        <div class="profile"><span>${icon('terminal',16)}</span><div><strong>${state.connection.token ? escape(state.connection.actor || 'Connected workspace') : 'Local workspace'}</strong><small>${state.connection.token ? 'Authenticated' : 'Developer session'}</small></div></div>
      </footer>
    </aside>
    <div class="main-shell">
      <header class="topbar"><div class="breadcrumb">${button('menu','', 'menu', 'menu icon-only',`aria-label="Toggle navigation" aria-controls="navigation" aria-expanded="${state.menu}"`)}
        <img class="mobile-mark" src="/mark.svg" width="23" height="23" alt=""><span class="workspace-crumb">Workspace</span><span class="workspace-crumb">${icon('chevron',11)}</span>${icon(glyph,14)}<strong>${label}</strong></div>
        <div class="meta">${state.connection.token ? badge('Connected','good') : badge('Local workspace','good')}${state.route !== 'operations' ? button('reload','', 'activity','icon-only', 'aria-label="Refresh workspace" title="Refresh workspace"') : ''}</div>
      </header>
      <main id="workspace" tabindex="-1" data-screen="${state.route}">
        ${state.error ? `<div class="notice error" role="alert">${icon('warning',16)}<span>${escape(state.error)}</span>${button('dismiss','','close','icon-only quiet','aria-label="Dismiss error"')}</div>` : ''}
        ${state.route === 'operations' ? operations(state) : state.loading ? '<p class="notice" role="status">Loading project…</p>' :
          state.workflow?.discovery?.agents?.length ? content[state.route](state) :
          metadataOnly ? metadataWorkspace(state) :
          unloaded ? heading('Workflow workspace','Choose a workflow or refresh the workspace to try again.',workflowPicker(state,[['','Choose a workflow']])) :
          heading('Workflow workspace',state.listed ? 'Connect to a project or register a workflow manifest.' : 'The workflow list did not load. Check the connection or refresh the workspace.',
            button('import-workflow','Import workflow','upload','primary') + ' ' + button('connect',state.connection.federated ? 'Sign out' : 'Connection','plug')) +
            (state.listed ? renderCard('Workflows','layers',empty('No workflows available','Register an approved manifest to inspect its graph, calls and context.')) : '')}
      </main>
    </div></div>`;
}

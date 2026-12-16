import {connectWorkspace, signOut} from './auth.js';
import {icon} from './icons.js';
import {request, sourceWasSent, experimentInput, replayScope, resultTitle, instructions} from './api.js';

const app = document.querySelector('#app');
const dialog = document.querySelector('#dialog');
const live = document.querySelector('#announcement');
const routes = {
  workbench: ['dashboard', 'Workbench'], scenarios: ['layers', 'Scenarios'],
  evaluations: ['flask', 'Evaluations'], versions: ['branch', 'Versions'],
};
const scopes = {
  workflow: 'Full workflow', prompt: 'Title prompt', call: 'Title prompt',
  rebuild: 'Rebuild context', inspect: 'Inspect captured call',
};
const defaults = {
  entry: {brief:'Keyboard shortcuts: Use the keys to navigate faster.', audience:'beginners'},
  inputs: {topic:'Keyboard shortcuts', audience:'beginners'},
};
const state = {
  connection: await connectWorkspace(app,'studio'), route:'workbench', node:'title', tab:'messages',
  selection:'', inputMode:'captured', instruction:instructions.short, include:true, compare:true, openSections:{},
  targetVisit:0, entry:{...defaults.entry}, inputs:{...defaults.inputs}, recordedAudience:true, preview:'recorded',
  epoch:0, busy:false, nav:false, progress:'',
};
const escape = value => String(value ?? '').replace(/[&<>"']/g, char =>
  ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'})[char]);
const shorten = value => String(value ?? '').replace(/^sha256:/,'').slice(0, 8);
const list = value => Array.isArray(value) ? value : [];
const human = value => String(value ?? '').replaceAll('_',' ').replaceAll('-',' ');
const pretty = value => escape(JSON.stringify(value ?? null, null, 2));
const channel = () => state.workspace?.channel ?? {};
const active = () => list(state.workspace?.invocations).find(item => item.id === state.selection) ?? state.workspace?.invocation;
const datasets = () => list(state.workspace?.datasets);
const versions = () => list(state.workspace?.versions);
const announce = message => { live.textContent = message; };
const send = (path, options) => request(state.connection, path, options);
const signature = () => JSON.stringify([state.selection, state.inputMode, state.instruction, state.include, state.compare, state.entry, state.targetVisit, state.inputs,
  channel().revision, channel().generation]);
const pill = (value, color = 'neutral') => '<span class="pill ' + color + '"><i></i>' + escape(value) + '</span>';
const button = (action, label, glyph, variant = '', attrs = '') =>
  `<button type="button" class="button ${variant}" data-action="${action}" ${attrs}>${glyph ? icon(glyph, 16) : ''}<span>${label}</span></button>`;
const disabled = () => state.busy ? 'disabled' : '';
const options = (items, selected) => items.map(([id,label]) =>
  `<option value="${escape(id)}" ${id === selected ? 'selected' : ''}>${escape(label)}</option>`).join('');
const empty = (title, body) => `<div class="empty"><strong>${title}</strong><p>${body}</p></div>`;

let animatedRun;

function render(restore) {
  for (const id of ['workflow-map', 'exact-context', 'routing-controls']) {
    const details = app.querySelector('#' + id);
    if (details) state.openSections[id] = details.open;
  }
  const focused = restore ?? (document.activeElement?.id ? '#' + document.activeElement.id : null);
  app.innerHTML = `
    ${state.nav ? '<button type="button" class="nav-backdrop" aria-label="Close navigation" data-action="menu-close"></button>' : ''}
    <aside class="sidebar ${state.nav ? 'open' : ''}" id="navigation">
      <a class="brand" href="#workbench"><img src="/mark.svg" alt="" width="26" height="26">ContextPlay</a>
      <div class="project"><span class="project-icon">${icon('layers', 19)}</span><span><strong>Slides Studio</strong><small>Workspace</small></span></div>
      <p class="nav-label">Workspace</p>
      <nav aria-label="Workspace">${Object.entries(routes).map(([id,[glyph,label]]) =>
        `<a href="#${id}" ${state.route === id ? 'aria-current="page"' : ''}>${icon(glyph,18)}<span>${label}</span></a>`).join('')}</nav>
      <div class="sidebar-bottom">
        <a href="/" class="platform-link">${icon('dashboard',18)} Workflow Playground</a>
        <button data-action="guide">${icon('book',18)} Workbench guide</button>
        <button data-action="connect">${icon('plug',18)} ${state.connection.federated ? 'Sign out' : 'Connection'}</button>
        <div class="profile"><span class="avatar">${escape(state.workspace?.team?.actor?.slice(0,2)?.toUpperCase() || 'S')}</span>
          <span><strong>${escape(state.workspace?.team?.actor || 'Slides Studio')}</strong><small>${state.workspace?.team ? 'Team workspace' : 'Local workspace'}</small></span></div>
      </div>
    </aside>
    <div class="shell">
      <header class="topbar">
        <div class="breadcrumb"><button class="menu icon-button" type="button" data-action="menu" aria-label="Toggle navigation" aria-controls="navigation" aria-expanded="${state.nav}">${icon('menu')}</button><img class="mobile-mark" src="/mark.svg" width="23" height="23" alt=""><span>Slides Studio</span>${icon('chevron',13)}<strong>${routes[state.route][1]}</strong></div>
        <div class="environment">${pill(state.workspace?.team ? 'Team workspace' : active()?.id === 'demo-title' ? 'Synthetic data' : 'Offline', 'green')}${channel().generation !== undefined ? `<a class="pin" href="#versions" title="${escape(channel().revision)}">${icon('branch',15)} <span>Production</span> <code>${escape(shorten(channel().revision))}</code></a>` : ''}</div>
      </header>
      <main id="workspace" tabindex="-1" data-screen="${state.route}">${state.error ? `<div id="workspace-error" class="alert" role="alert">${icon('warning',17)}<span id="workspace-error-message">${escape(state.error)}</span><button type="button" class="icon-button" data-action="dismiss" aria-label="Dismiss error">${icon('close',15)}</button></div>` : ''}
        ${state.progress ? `<p class="progress" role="status">${escape(state.progress)}</p>` : ''}
        ${state.workspace ? ({workbench,scenarios,evaluations,releasePage})[state.route === 'versions' ? 'releasePage' : state.route]() :
          empty(state.error ? 'Workspace unavailable' : 'Opening workspace…', state.error ? button('reload','Reconnect','plug') : 'Loading the Slides Studio project.')}
      </main>
    </div>`;
  const candidate = state.result?.data?.candidate;
  if (state.route === 'workbench' && candidate?.run_id && candidate.run_id !== animatedRun) {
    animatedRun = candidate.run_id;
    if (!matchMedia('(prefers-reduced-motion: reduce)').matches) {
      const nodes = new Map([...app.querySelectorAll('.flow-node')].map(node => [node.dataset.node, node]));
      for (const [index, step] of [...new Set(candidate.trace ?? [])].entries()) {
        nodes.get(step)?.animate([{outline:'2px solid #d0baff',outlineOffset:'2px'},
          {outline:'2px solid #d0baff00',outlineOffset:'2px'}],
        {duration:200,delay:index * 110,easing:'ease-out'});
      }
    }
  }
  if (focused) app.querySelector(focused)?.focus({preventScroll:true});
}

function heading(title, text, action = '') {
  return `<header class="page-head"><div><h1>${title}</h1><p>${text}</p></div>${action}</header>`;
}

function cardHeader(glyph, title, context = '') {
  return `<div class="card-head"><h2>${icon(glyph,17)}${title}</h2>${context}</div>`;
}

function workflowMap() {
  const nodes = [
    ['brief','inbox','Slide brief','Workflow input'],
    ['outline','layers','Outline','Model step'],
    ['title','sparkle','Title','Model step'],
    ['layout','dashboard','Layout','Function step'],
  ];
  const detail = {
    brief:['Workflow entry',state.entry.brief],
    outline:['Output to Title', active()?.inputs?.topic ?? state.inputs.topic],
    title:['Selected binding','slides.title'],
    layout:['Title budget',(state.workspace.layout_limit ?? 36) + ' characters per line'],
  };
  return `<details class="card flow workspace-details" id="workflow-map" ${state.openSections['workflow-map'] ? 'open' : ''}>
    <summary>${icon('branch',17)} <strong>Workflow map</strong><span class="quiet">Outline → Title → Layout</span></summary>
    <div class="flow-body"><div class="flow-track">${nodes.map(([id,glyph,name,sub],i) =>
      `${i ? '<span class="flow-link" aria-hidden="true"><i></i></span>' : ''}<button type="button" class="flow-node ${id} ${state.node === id ? 'selected' : ''}" data-node="${id}" aria-pressed="${state.node === id}">
      <span class="node-icon">${icon(glyph,19)}</span><span class="node-label"><strong>${name}</strong><small>${sub}</small></span>${id === 'title' ? '<span class="binding-dot" aria-hidden="true"></span>' : ''}</button>`).join('')}</div>
    <p class="flow-detail">${icon('code',14)} <strong>${detail[state.node][0]}</strong> <code>${escape(detail[state.node][1])}</code></p></div>
  </details>`;
}

function workflowCallLabel() {
  const calls = (1 + (state.entry.skip_title ? 0 : state.entry.title_visits ?? 1)) * (state.compare ? 2 : 1);
  return calls + (calls === 1 ? ' model call' : ' model calls');
}

function draftPanel(invocation) {
  const captured = state.inputMode === 'captured' && invocation;
  const inputs = captured ? invocation.inputs ?? {} : state.inputs;
  const writable = !state.workspace.team || list(state.workspace.team.roles).includes('editor');
  return `<section class="card draft" id="title-editor" aria-labelledby="title-editor-heading">
    <div class="card-head"><h2 id="title-editor-heading" tabindex="-1">${icon('edit',17)}Edit slide title</h2>
      ${writable ? '<span class="draft-tag"><i></i>Draft</span>' : ''}</div>
    <div class="draft-body">
      <div class="input-summary">
        <span class="input-label">${captured ? 'Recorded input' : 'Direct test input'}</span>
        ${invocation ? button(captured ? 'edit-inputs' : 'recorded-inputs', captured ? 'Edit inputs' : 'Use recorded inputs', '', 'link-button') : ''}
        ${captured ? `<dl><div><dt>Topic</dt><dd>${escape(inputs.topic || 'Unavailable')}</dd></div>
          <div><dt>Audience</dt><dd>${escape(inputs.audience || 'Unavailable')}</dd></div></dl>` :
          `<div class="input-pair">${field('input-topic','Topic',inputs.topic)}${field('input-audience','Audience',inputs.audience)}</div>`}
      </div>
      <div class="field-head"><label for="instruction">Title instruction</label>
        ${button('short-title','Try a shorter title','sparkle','compact preset-action')}</div>
      <textarea id="instruction" spellcheck="false" rows="3">${escape(state.instruction)}</textarea>
      <div class="editor-footer">${button('reset',invocation ? 'Reset to recorded' : 'Reset to production','','link-button')}</div>
      <div class="switches">
        <label class="switch"><span><strong>Include audience</strong></span><input id="audience-toggle" type="checkbox" role="switch" ${state.include ? 'checked' : ''}><i></i></label>
        <label class="switch"><span><strong>Compare with baseline</strong></span><input id="compare-toggle" type="checkbox" role="switch" ${state.compare ? 'checked' : ''}><i></i></label>
      </div>
    </div>
    <div class="run-footer">${button('plan-prompt',state.compare ? 'Compare titles' : 'Test title','play','primary', `aria-describedby="title-budget" ${disabled()}`)}<small id="title-budget">${state.compare ? '2 model calls' : '1 model call'}</small></div>
  </section>`;
}

function keyboard() {
  return `<div class="keyboard-scene" aria-hidden="true"><div class="orbit one"></div><div class="orbit two"></div><div class="keyboard">
    ${[1,2,3,4].map((row) => `<div class="key-row row-${row}">${Array.from({length:row === 4 ? 7 : 11}, (_,n) =>
      `<i class="${row===3 && n===3 ? 'highlight' : row===4 && n===3 ? 'space' : ''}">${row===3 && n===3 ? 'K' : row===4 && n===2 ? '⌘' : ''}</i>`).join('')}</div>`).join('')}
    </div><span class="keyboard-key cmd">⌘</span><span class="keyboard-key k">K</span></div>`;
}

function slide(title, layout, topic) {
  const art = /keyboard|shortcut/i.test(title || topic);
  return `<div class="slide ${art ? 'has-art' : ''} ${layout === 'single line' ? 'single-line' : ''}"><div class="slide-grid" aria-hidden="true"></div>
    <div class="slide-copy"><span>SLIDES STUDIO</span><strong>${escape(title || 'No title generated')}</strong></div>
    ${art ? keyboard() : '<div class="slide-shape" aria-hidden="true"></div>'}
    <small class="slide-num" aria-hidden="true">01</small></div>`;
}

function readableResponse(invocation) {
  const response = invocation?.response;
  return typeof response === 'string' ? response : response?.title ?? response?.content ?? response?.text ?? response?.output ?? '';
}

function previewPanel(invocation) {
  const result = state.result?.data;
  const tested = result && !['inspect','workflow'].includes(result.scope);
  const stale = state.result && state.result.signature !== signature();
  if (tested) {
    return `<section class="card preview" id="title-preview" aria-labelledby="title-preview-heading">
      <div class="card-head"><h2 id="title-preview-heading" tabindex="-1">${icon('dashboard',17)}${result.baseline ? 'Title comparison' : 'Title result'}</h2>
        ${stale ? pill('Draft changed','amber') : pill('Title only')}</div>
      <div class="preview-body title-outputs">
        ${[['Baseline replay',result.baseline],['Candidate',result.candidate]].filter(([,arm]) => arm).map(([label,arm]) => {
          const title = resultTitle(arm);
          return `<article class="text-result"><span>${escape(label)}</span><strong>${escape(title || arm.error?.message || human(arm.status) || 'No title generated')}</strong>
            ${title ? `<small>${[...title].length} characters</small>` : ''}</article>`;
        }).join('')}
      </div>
      <footer class="preview-footer">${icon('activity',15)}<span>Outline and layout were skipped. Test the full workflow to measure layout.</span>${button('back-to-title','Edit title','','link-button')}</footer>
    </section>`;
  }
  const recorded = state.preview === 'recorded';
  const arm = result?.[state.preview];
  const title = recorded ? readableResponse(invocation) : resultTitle(arm);
  const measured = recorded ? invocation?.layout ?? invocation?.response?.layout : arm?.result?.layout;
  const demo = recorded && Boolean(title) && invocation?.id === 'demo-title' && !state.workspace.team;
  const limit = state.workspace.layout_limit ?? 36;
  const layout = measured ?? (demo ? ([...title].length <= limit ? 'single line' : 'wrap') : null);
  const sources = [
    ...(invocation ? [['recorded','Recorded']] : []),
    ...(result?.baseline ? [['baseline','Baseline']] : []),
    ['candidate','Candidate'],
  ];
  return `<section class="card preview" id="title-preview" aria-labelledby="title-preview-heading">
    <div class="card-head"><h2 id="title-preview-heading" tabindex="-1">${icon('dashboard',17)}${recorded ? 'Recorded preview' : 'Workflow preview'}</h2>
      ${stale ? pill('Draft changed','amber') : recorded && invocation ? pill('Recorded') : ''}</div>
    <div class="preview-body">
      ${result?.scope === 'workflow' && sources.length > 1 ? `<div class="segmented" aria-label="Preview source">${sources.map(([id,label]) =>
        `<button type="button" data-preview="${id}" aria-pressed="${state.preview === id}">${label}</button>`).join('')}</div>` : ''}
      ${layout && title ? slide(title,layout,invocation?.inputs?.topic) :
        title ? `<div class="text-result"><span>${recorded ? 'Recorded title' : 'Workflow output'}</span><strong>${escape(title)}</strong></div>` :
        recorded ? empty('No recorded title','Test a title with the available inputs to see its output.') :
        `<div class="text-result"><strong>${escape(arm?.error?.message || (arm?.visited === false || arm?.result?.title === null ? 'The workflow did not reach the title step.' : 'No title generated'))}</strong></div>`}
      ${layout ? `<div class="preview-meta"><div><span>Title length</span><strong>${[...title].length} characters</strong></div>
        <div><span>${demo && !measured ? 'Demo layout' : 'Layout outcome'}</span><strong class="${layout === 'wrap' ? 'wrap-state' : ''}">${layout === 'wrap' ? 'Wraps' : 'Single line'}</strong></div>
        <div><span>Line budget</span><strong>${escape(limit)} characters</strong></div></div>` : ''}
    </div>
    ${title || !recorded ? `<footer class="preview-footer">${icon('activity',15)}<span>${demo && !measured ? 'Demo layout uses the configured character budget.' : recorded ? (measured ? 'Title and layout from the selected capture.' : 'This capture contains no layout measurement.') : measured ? 'Outline and layout regenerated by the full workflow.' : 'The workflow recorded no layout measurement.'}</span>
      ${!recorded ? button('back-to-title','Edit title','','link-button') : ''}</footer>` : ''}
  </section>`;
}

function field(id,label,value) {
  return `<label class="field">${label}<input id="${id}" value="${escape(value)}" required${state.invalidField === id ? ' aria-invalid="true" aria-describedby="workspace-error-message"' : ''}></label>`;
}

const sourceOrigins = {
  'outline.topic': ['Outline step output', 'Outline'],
  'entry.audience': ['Workflow entry input', 'Entry input'],
  'entry.brief': ['Workflow entry input', 'Entry input'],
  'input.topic': ['Direct test input', 'Direct input'],
  'input.audience': ['Direct test input', 'Direct input'],
  'recorded.input.topic': ['Recorded invocation input', 'Recorded input'],
  'recorded.input.audience': ['Recorded invocation input', 'Recorded input'],
};
const isOutline = invocation => invocation?.step === 'outline' || invocation?.path === 'slides/outline';

function describeSource(invocation, id) {
  const messages = list(invocation?.request?.messages);
  const read = list(invocation?.reads).find(item => typeof item.source === 'string' && item.source.endsWith('.' + id));
  const observed = id === 'instruction'
    ? messages.find(message => message.role === 'system')
    : id === 'audience'
      ? messages.slice(1,-1).find(message => message.role === 'user' &&
        typeof message.content === 'string' && message.content.toLowerCase().startsWith('audience:'))
      : messages.at(-1)?.role === 'user' ? messages.at(-1) : undefined;
  const origin = id === 'instruction' && observed && list(invocation?.slots).length
    ? ['Versioned title recipe', 'Recipe']
    : sourceOrigins[read?.source] ?? (read?.source ? [read.source, 'Source'] : ['Origin unavailable', 'Source']);
  const status = observed ? 'Sent' :
    id === 'audience' && invocation?.fidelity === 'exact' && messages.at(-1)?.role === 'user' ? 'Omitted' : 'Unavailable';
  const value = read?.value ?? invocation?.inputs?.[id] ?? observed?.content;
  return {origin, status, value, observed};
}

function messageContents(invocation) {
  const messages = list(invocation.request?.messages);
  if (!messages.length) return empty('Request messages unavailable','This capture has no observed request messages.');
  const keys = isOutline(invocation) ? ['instruction','brief'] : ['instruction','audience','topic'];
  const sources = keys.map(id => ({id, ...describeSource(invocation,id)}));
  return `<ol class="message-list">${messages.map((message,i) => {
    const source = sources.find(item => item.observed === message);
    return `<li><span class="message-index">${String(i+1).padStart(2,'0')}</span>
      <div><span class="role ${escape(message.role)}">${escape(message.role)}</span><p>${escape(typeof message.content === 'string' ? message.content : JSON.stringify(message.content))}</p></div>
      ${source ? `<button class="source-link" type="button" data-source="${source.id}">${icon('arrow',13)} ${escape(source.origin[1])}</button>` : ''}</li>`;
  }).join('')}</ol>`;
}

function inputsPanel(invocation) {
  const entry = state.entry;
  const tabs = invocation ? [['messages','Captured messages'],['sources','Source provenance'],['inputs','Workflow entry']] : [];
  return `<details class="card context workspace-details" id="exact-context" ${state.openSections['exact-context'] ? 'open' : ''}>
    <summary>${icon('layers',17)} <strong>Exact context</strong><span class="quiet">Messages, sources and workflow inputs</span></summary>
    ${invocation ? `<div class="context-actions">${button('inspect','Inspect call','code','compact',disabled())}</div>` : ''}
    ${tabs.length ? `<div class="tabs" aria-label="Inputs and context views">${tabs.map(([id,label]) =>
      `<button type="button" data-tab="${id}" aria-pressed="${state.tab === id}">${label}</button>`).join('')}</div>` : ''}
    <div class="context-body">${state.tab === 'messages' ? (invocation ?
      `<div class="capture-select"><label for="invocation">Recorded invocation</label><select id="invocation">${options(list(state.workspace.invocations).map(item =>
        [item.id, item.label || item.inputs?.topic || item.id]), state.selection)}</select>
        ${pill(human(invocation.fidelity || invocation.capture?.fidelity || 'Fidelity unavailable'), 'green')}</div>
      ${messageContents(invocation)}
      ${readableResponse(invocation) ? `<details><summary>Recorded output</summary><pre>${escape(readableResponse(invocation))}</pre></details>` : ''}` :
      empty('No captured invocation','Edit the topic and audience to test a title directly.')) :
      state.tab === 'sources' ? provenance(invocation) :
      `<div class="input-settings">
        ${field('entry-brief','Brief',entry.brief)}${field('entry-audience','Audience',entry.audience)}
        <details id="routing-controls" ${state.openSections['routing-controls'] ? 'open' : ''}><summary>Routing controls</summary><label class="check-row"><input id="skip-title" type="checkbox" ${entry.skip_title ? 'checked' : ''}>Skip the title binding</label><label class="field">Title visits<input type="number" min="1" max="8" id="title-visits" value="${escape(entry.title_visits ?? 1)}"></label>
        <label class="field">Apply draft to<select id="target-visit">${options([[0,'Every title visit'], ...Array.from({length:8},(_,i) => [i+1,'Title visit ' + (i+1) + ' only'])],state.targetVisit)}</select></label>
        <p class="quiet">The last title sets the layout. Other visits use the current release.</p></details></div>`}
    </div></details>`;
}

function provenance(invocation) {
  const sources = [['instruction','System instruction'], ...(isOutline(invocation) ? [['brief','Brief']] : [
    ['audience','Audience'], ['topic','Topic'],
  ])];
  return invocation ? `<div class="source-list">${sources.map(([id,label]) => {
    const {origin,value,status} = describeSource(invocation,id);
    return `<article class="source-item ${state.source === id ? 'source-selected' : ''}" id="source-${id}"><div><strong>${label}</strong><small>${escape(origin[0])}</small><code>${escape(value ?? 'Unavailable')}</code></div>${pill(status,status === 'Sent' ? 'green' : 'amber')}</article>`;
  }).join('')}
    <details><summary>Invocation and release metadata</summary><pre>${pretty({id:invocation.id, revision:invocation.release ?? invocation.revision, boundary:invocation.boundary, fidelity:invocation.fidelity, slots:invocation.slots, reads:invocation.reads})}</pre></details></div>` :
    empty('Source context unavailable','Choose a captured invocation.');
}

function runArm(label, arm) {
  if (!arm) return '';
  const calls = arm.counts?.model ?? (Array.isArray(arm.calls) ? arm.calls.length : arm.calls ?? 0);
  return `<article class="run-arm"><div class="arm-head"><h3>${label}</h3>${pill(human(arm.status), arm.status === 'success' || arm.status === 'ok' ? 'green' : 'neutral')}</div>
    ${arm.error || arm.visited === false ? `<p>${escape(arm.error?.message || arm.error || 'Target not reached.')}</p>` : ''}
    ${arm.target_visit ? `<p>Title visit ${escape(arm.target_visit)} · ${arm.visited ? escape(arm.target_attempts) + (arm.target_attempts === 1 ? ' matching attempt' : ' matching attempts') : 'Target not reached'}</p>` : ''}
    <div class="arm-stats"><span>${escape(calls)} model calls</span><span>${escape(arm.latency_ms === undefined ? '–' : Math.round(arm.latency_ms))} ms</span><span>${arm.cost_usd === undefined ? 'Cost unavailable' : '$' + Number(arm.cost_usd).toFixed(2)}</span></div>
    ${arm.result?.layout ? `<p>Layout · ${escape(arm.result.layout)}</p>` : ''}
    <details><summary>Trace and staged effects</summary><pre>${pretty({trace:arm.trace, attempts:list(arm.calls).map(({step,visit,attempt,targeted,dispatch,release}) => ({step,visit,attempt,targeted,dispatch,release})), counts:arm.counts, staged_effects:arm.staged_effects, release:arm.release})}</pre></details>
  </article>`;
}

function runResult() {
  if (!state.result) return '';
  const {data} = state.result;
  const stale = state.result.signature !== signature();
  return `<section class="card outcome" id="run-result" data-run="${escape(data.id)}" tabindex="-1" aria-label="Experiment result">
    ${cardHeader('activity', data.scope === 'inspect' ? 'Capture inspection' : 'Execution details', stale ? pill('Inputs or draft changed','amber') : pill(scopes[data.scope] || human(data.scope),'purple'))}
    <div class="outcome-body">
      ${data.first_divergence ? `<p class="divergence"><strong>First divergence</strong> ${escape(human(data.first_divergence))}</p>` : ''}
      <div class="arm-grid">${runArm('Baseline replay',data.baseline)}${runArm(data.scope === 'inspect' ? 'Recorded output' : 'Candidate',data.candidate)}</div>
      <details><summary>Execution plan and request diff</summary><pre>${pretty(data.plan)}</pre></details>
    </div></section>`;
}

function workbench() {
  const invocation = active();
  const canSave = !state.workspace.team || list(state.workspace.team.roles).includes('editor');
  return heading('Slides <em>Studio</em>','Edit the title instruction, compare the titles, then replay the full slide workflow.',
    list(state.workspace.drafts).length ? button('load-draft','Open draft','layers') : '') +
    `<div class="work-grid">${draftPanel(invocation)}${previewPanel(invocation)}</div>
    <section class="card next-step" aria-label="Full workflow test">
      <div><h2>Test the full slide</h2><p>Regenerate the outline, title and layout from the workflow brief.</p></div>
      <div class="next-actions">${button('workflow-inputs','Edit workflow brief','','link-button')}<span class="next-run">${button('plan-workflow','Test full workflow','branch','',`aria-describedby="workflow-budget" ${disabled()}`)}
        <span class="quiet" id="workflow-budget">${workflowCallLabel()}</span></span>${canSave ? button('save-draft','Save draft','save','',disabled()) : ''}</div>
    </section>` + runResult() + workflowMap() + inputsPanel(invocation);

}

function scenarios() {
  const catalog = datasets();
  const invocation = active();
  return heading('Scenarios','Organize slide cases for development and holdout evaluation.',
    invocation ? button('save-case','Save captured case','save','primary',disabled()) : '') +
    (catalog.length ? `<div class="list-stack">${catalog.map(dataset => `<section class="card">
      ${cardHeader('layers',escape(dataset.label || human(dataset.id)),pill(human(dataset.split),'purple'))}
      <div class="table-scroll"><table><thead><tr><th scope="col">Case</th><th scope="col">Audience</th><th scope="col">Actions</th></tr></thead><tbody>
      ${list(dataset.cases).map(item => `<tr><td><strong>${escape(item.label || (item.entry?.brief || '').split(':')[0] || item.id)}</strong><small>${escape(item.entry?.brief || '')}</small></td>
        <td>${escape(item.entry?.audience || '—')}</td><td>${item.entry ? button('open-case','Open in workbench','arrow','compact',`data-dataset="${escape(dataset.id)}" data-case="${escape(item.id)}"`) : ''}</td></tr>`).join('') || '<tr><td colspan="3">No cases in this dataset.</td></tr>'}
      </tbody></table></div><div class="card-footer">${escape(shorten(dataset.version))} · ${list(dataset.cases).length} cases</div></section>`).join('')}</div>` :
      empty('No datasets found','The service has no scenario datasets.'));
}

function evaluationCard(data) {
  const rows = list(data.rows);
  return `<section class="card result-table">${cardHeader('activity','Evaluation results',pill(`${data.passed ?? 0}/${data.cases ?? rows.length} passed`, data.passed === data.cases && data.cases > 0 ? 'green' : 'amber'))}
    <div class="table-scroll"><table><thead><tr><th scope="col">Case</th><th scope="col">Title</th><th scope="col">Fit</th><th scope="col">Topic</th><th scope="col">Audience</th></tr></thead><tbody>
    ${rows.map(row => `<tr><td><strong>${escape(row.topic || row.id)}</strong></td><td>${escape(row.title ?? resultTitle(row.result) ?? '—')}${row.baseline ? `<small>Baseline · ${escape(row.baseline.title || resultTitle(row.baseline))}</small>` : ''}</td>
      ${[row.fits,row.topic_kept,row.audience_kept].map(pass => `<td>${pill(pass ? 'Pass' : 'Fail',pass ? 'green' : 'amber')}</td>`).join('')}</tr>`).join('')}</tbody></table></div>
    <div class="card-footer">Candidate <code>${escape(shorten(data.revision))}</code> · Evidence <code>${escape(shorten(data.id))}</code></div></section>`;
}

function searchCard(data) {
  const trials = list(data.trials);
  return `<section class="card result-table">${cardHeader('search','Search results',data.winner ? pill('Candidate found','green') : pill('No eligible recipe','amber'))}
    <div class="table-scroll"><table><thead><tr><th scope="col">Instruction</th><th scope="col">Audience included</th><th scope="col">Cases passed</th></tr></thead><tbody>
    ${trials.map(item => {
      const recipe = item.bundle?.title || item.effective?.title || item.title || item;
      return `<tr><td>${escape(recipe.instruction || item.revision)}</td><td>${recipe.include_audience === undefined ? '—' : recipe.include_audience ? 'Yes' : 'No'}</td><td>${escape(item.passed ?? '—')}${item.cases !== undefined ? '/' + escape(item.cases) : ''}</td></tr>`;
    }).join('')}</tbody></table></div>
    ${data.winner?.bundle?.title ? `<div class="card-footer">${button('use-winner','Use winner in draft','arrow','compact')}</div>` : ''}</section>`;
}

function evaluations() {
  const sets = datasets();
  const versionOptions = versions().map(item => [item.revision || item.id, shorten(item.revision || item.id)]);
  return heading('Evaluations','Check title fit, topic retention and audience retention across a dataset.') +
    `<section class="card">${cardHeader('flask','Regression evaluation')}
      <div class="form-grid">
        <label class="field">Dataset<select id="eval-dataset">${options(sets.map(set => [set.id, human(set.id) + ' · ' + human(set.split)]),state.evalDataset || sets.find(set=>set.split === 'holdout')?.id)}</select></label>
        <label class="field">Candidate<select id="eval-version">${options([['','Version current workbench draft'],...versionOptions],state.evalVersion || '')}</select></label>
        <label class="check-row"><input type="checkbox" id="eval-compare" ${state.evalCompare ? 'checked' : ''}>Compare with production</label>
        ${button('evaluate','Run evaluation','play','primary',sets.length ? disabled() : 'disabled')}
      </div></section>
      <section class="card separated">${cardHeader('search','Recipe search')}
      <div class="inline-card"><p>Try descriptive and short instructions, each with and without audience context, on the development dataset.</p>
        ${button('search','Run recipe search','search','',disabled())}</div></section>
      ${state.search ? searchCard(state.search) : ''}${state.evaluation ? evaluationCard(state.evaluation) : ''}`;
}

function evidenceCandidates() {
  const server = list(state.workspace?.evidence ?? state.workspace?.evaluations);
  const evidence = new Map();
  for (const item of [...server, ...list(state.workspace?.pending_reviews), state.evaluation].filter(Boolean)) {
    const id = item.evidence_id ?? item.id;
    if (id) evidence.set(id,{...evidence.get(id),...item,evidence_id:id});
  }
  return [...evidence.values()];
}

function releasePage() {
  const current = channel();
  const team = state.workspace.team;
  const roles = list(team?.roles);
  const evidence = evidenceCandidates();
  const reviews = list(state.workspace.pending_reviews);
  return heading('Versions','Review evaluated recipes and manage the production pointer.',
    button('create-version','Create version from draft','upload','primary',disabled())) +
    `<section class="card production">
      ${cardHeader('shield','Production',pill('Active','green'))}
      <div class="production-body">
        <div><span>Current revision</span><code title="${escape(current.revision)}">${escape(shorten(current.revision))}</code></div>
        <div><span>Generation</span><strong>${escape(current.generation)}</strong></div>
        <div><span>Title instruction</span><strong>${escape(current.bundle?.title?.instruction || '—')}</strong></div>
        ${button('rollback','Roll back','clock','',state.busy || Number(current.generation) <= 1 || (team && !roles.includes('publisher')) ? 'disabled' : '')}
      </div></section>
    <section class="card separated">${cardHeader('branch','Recipe versions')}
      ${versions().length ? `<div class="table-scroll"><table><thead><tr><th scope="col">Revision</th><th scope="col">Instruction</th><th scope="col">Audience</th></tr></thead><tbody>${versions().map(version =>
        `<tr><td><code>${escape(shorten(version.revision || version.id))}</code></td><td>${escape(version.bundle?.title?.instruction || version.instruction || '—')}</td><td>${version.bundle?.title?.include_audience === undefined ? '—' : version.bundle.title.include_audience ? 'Included' : 'Omitted'}</td></tr>`).join('')}</tbody></table></div>` : empty('No saved versions','Create an immutable version from the current draft.')}
    </section>
    <section class="card separated">${cardHeader('check','Release evidence')}
      ${evidence.length ? `<div class="table-scroll"><table><thead><tr><th scope="col">Candidate</th><th scope="col">Cases passed</th><th scope="col">Review</th><th scope="col">Actions</th></tr></thead><tbody>
        ${evidence.map(item => {
          const holdout = item.split === 'holdout' || datasets().some(set => set.id === item.dataset_id && set.split === 'holdout');
          const good = holdout && item.cases > 0 && item.passed === item.cases;
          const currentGeneration = item.expected_generation ?? item.baseline_generation ?? item.generation;
          const stale = currentGeneration !== undefined && currentGeneration !== current.generation;
          const review = reviews.find(record => record.evidence_id === item.evidence_id);
          const canReview = team && roles.includes('reviewer') && review && review.can_approve !== false && review.author !== team.actor;
          const canPublish = !team || roles.includes('publisher');
          const ready = good && !stale && (!team || Boolean(review?.approved ?? item.approved));
          return `<tr><td><code>${escape(shorten(item.revision))}</code></td><td>${escape(item.passed ?? 0)}/${escape(item.cases ?? 0)}</td>
          <td>${pill(stale ? 'Stale' : item.approved || review?.approved ? 'Approved' : team ? 'Pending review' : 'Local evaluation',stale ? 'amber' : 'neutral')}</td>
          <td class="table-actions">${canReview && !review.approved ? button('approve','Approve','check','compact', `data-evidence="${escape(item.evidence_id)}" ${good && !stale ? disabled() : 'disabled'}`) : ''}
          ${canPublish ? button('publish','Publish','upload','compact',`data-evidence="${escape(item.evidence_id)}" ${ready && item.revision !== current.revision ? disabled() : 'disabled'}`) : ''}</td></tr>`;
        }).join('')}</tbody></table></div>` : empty('No evaluation evidence','Evaluate a candidate on the holdout dataset to prepare it for release.')}
    </section>
    <section class="card separated">${cardHeader('clock','Channel history')}
      ${list(state.workspace.audit).length ? `<div class="source-list">${list(state.workspace.audit).map(item => `<article class="source-item"><div><strong>${escape(human(item.action || item.kind || 'Transition'))}</strong><small>${escape(shorten(item.revision || item.to_revision || item.to))}</small></div><span class="quiet">Generation ${escape(item.generation ?? item.new_generation ?? '—')}</span></article>`).join('')}</div>` : empty('No channel transitions','Publish or roll back a revision to create an audit entry.')}
    </section>`;
}

async function refresh() {
  const connection = {...state.connection};
  const next = await request(connection,'/workspace');
  if (connection.token !== state.connection.token) return;
  const opening = !state.workspace;
  state.workspace = next;
  if (!list(next.invocations).some(item => item.id === state.selection)) state.selection = next.invocation?.id || next.invocations?.[0]?.id || '';
  const invocation = active();
  if (opening) {
    state.targetVisit = 0;
    state.entry = {...defaults.entry,...next.entry};
    state.inputs = {topic:state.entry.brief.split(':',1)[0], audience:state.entry.audience, ...invocation?.inputs};
    const recordedInstruction = describeSource(invocation,'instruction').observed?.content;
    state.instruction = typeof recordedInstruction === 'string' ? recordedInstruction :
      next.default_draft?.instruction ?? state.instruction;
    state.include = invocation?.fidelity === 'exact' ? sourceWasSent(invocation,'audience') :
      next.channel?.bundle?.title?.include_audience ?? true;
    state.inputMode = invocation ? 'captured' : 'direct';
    state.tab = invocation ? 'messages' : 'inputs';
    state.preview = 'recorded';
  }
  if (!invocation) {
    state.inputMode = 'direct';
    state.tab = 'inputs';
  }
  state.recordedAudience = sourceWasSent(invocation,'audience');
  render();
}

function dismissDialog() {
  dialog.close();
  dialog.innerHTML = '';
}

function openDialog(title, body, label, action) {
  dialog.innerHTML = `<form method="dialog" class="modal-form"><header><h2>${title}</h2><button class="icon-button" aria-label="Close" value="cancel" formnovalidate>${icon('close')}</button></header>
    <div class="modal-body">${body}</div><footer><button class="button" value="cancel" formnovalidate>Cancel</button>${label ? `<button class="button primary" value="accept">${label}</button>` : ''}</footer></form>`;
  dialog.querySelector('form').addEventListener('submit', event => {
    event.preventDefault();
    if (event.submitter?.value !== 'accept') return dismissDialog();
    const data = new FormData(event.currentTarget);
    dismissDialog();
    action?.(data);
  });
  if (!dialog.open) dialog.showModal();
}

function connect() {
  if (state.connection.federated) return signOut(state.connection);
  openDialog('Workspace connection', '<p>Enter a team bearer token to access a configured team workspace. Local mode works with an empty token.</p><label class="field">Bearer token<input name="token" type="password" autocapitalize="off" autocomplete="off"></label>', 'Connect', data => {
    state.connection.token = String(data.get('token') || '').trim();
    state.workspace = null;
    state.result = null;
    state.evaluation = null;
    state.search = null;
    state.epoch++;
    perform(refresh);
  });
}

async function perform(operation, progress = '') {
  if (state.busy) return;
  state.busy = true;
  state.progress = progress;
  state.error = '';
  state.invalidField = '';
  render();
  try {
    await operation();
  } catch (error) {
    state.error = error.message;
    if (error.status === 401) connect();
    if (error.status === 409 || error.status === 412) {
      try {
        await refresh();
      } catch {
        state.error += ' The workspace could not be refreshed.';
      }
    }
    announce(state.error);
  } finally {
    state.busy = false;
    state.progress = '';
    render();
    if (state.showPreview) {
      state.showPreview = false;
      if (state.route === 'workbench') {
        const heading = document.getElementById('title-preview-heading');
        heading?.focus({preventScroll:true});
        if (matchMedia('(max-width: 650px)').matches) heading?.scrollIntoView({block:'start'});
      }
    }
  }
}

function clearFieldError() {
  if (!state.invalidField) return;
  state.invalidField = '';
  state.error = '';
}

function runPlan(scope) {
  const input = experimentInput(state,scope);
  if (input.inputs && !input.inputs.topic.trim()) {
    state.invalidField = 'input-topic';
    state.error = 'Enter a topic to test the title.';
    render();
    document.getElementById(state.invalidField)?.focus();
    return;
  }
  const snapshot = signature();
  const epoch = state.epoch;
  perform(async () => {
    const plan = await send('/replays:plan',{body:input});
    if (epoch !== state.epoch || snapshot !== signature()) return;
    const blockers = list(plan.blockers);
    const maxCalls = plan.inferences ?? plan.max_calls ?? plan.maximum_calls ?? plan.budget?.max_calls ??
      (scope === 'inspect' ? 0 : (scope === 'workflow' ? 1 + (input.entry.skip_title ? 0 : input.entry.title_visits ?? 1) : 1) * (input.compare ? 2 : 1));
    const destination = plan.destination ?? plan.provider ?? plan.profile ?? 'Offline scripted provider';
    const blocking = blockers.length || plan.allowed === false;
    openDialog(blocking ? 'Replay blocked' : 'Review execution plan',
      `<p>${escape(scopes[scope])} using ${input.invocation_id ? 'the selected capture' : scope === 'workflow' ? 'a fresh workflow entry' : 'direct test inputs'}.</p>
      ${input.target_visit ? `<p>Apply the draft only to title visit ${escape(input.target_visit)}. ${input.entry.skip_title || input.target_visit > (input.entry.title_visits ?? 1) ? 'This entry will skip the selected visit.' : 'All other visits use the current release.'}</p>` : ''}
      ${plan.max_attempts > maxCalls ? `<p>Up to ${escape(plan.max_attempts)} attempts including pre-dispatch retries.</p>` : ''}
      <div class="plan-facts"><div><span>Maximum model calls</span><strong>${escape(maxCalls)}</strong></div>
      <div><span>Destination</span><strong>${escape(typeof destination === 'string' ? destination : JSON.stringify(destination))}</strong></div>
      <div><span>Cost ceiling</span><strong>${plan.cost_ceiling_usd === undefined ? 'Unavailable' : '$' + Number(plan.cost_ceiling_usd).toFixed(2)}</strong></div>
      <div><span>Input fidelity</span><strong>${escape(human(plan.fidelity || 'direct'))}</strong></div>
      <div><span>Tool executions</span><strong>${escape(plan.tool_executions ?? 0)}</strong></div>
      <div><span>External writes</span><strong>${escape(plan.live_writes ?? 0)}</strong></div></div>
      ${blockers.length ? `<ul>${blockers.map(item => `<li>${escape(item.message || item.code || item)}</li>`).join('')}</ul>` : ''}
      <details ${scope === 'rebuild' ? 'open' : ''}><summary>Request and field changes</summary><pre>${pretty(plan.changes ?? plan.diff ?? plan)}</pre></details>`,
      blocking ? '' : 'Execute', () => {
        if (epoch !== state.epoch || snapshot !== signature()) {
          announce('The inputs or channel changed. Review a fresh plan.');
          return;
        }
        perform(async () => {
          const data = await send('/experiments',{body:{...input, ...(plan.plan_digest ? {expected_plan_digest:plan.plan_digest} : {})}});
          if (epoch !== state.epoch) return;
          state.result = {data, signature:snapshot};
          state.preview = scope === 'inspect' ? 'recorded' : 'candidate';
          announce((scopes[data.scope] || 'Experiment') + ' finished.');
          state.showPreview = true;
        }, 'Running replay…');
      });
  });
}

const draftBody = () => ({instruction:state.instruction, include_audience:state.include});

async function saveDraft() {
  return send('/drafts',{body:draftBody()});
}

function confirmTransition(action,item) {
  const generation = channel().generation;
  const revision = item?.revision;
  openDialog(action === 'promote' ? 'Publish candidate' : 'Roll back production',
    `<p>${action === 'promote' ? 'Move production to revision ' + escape(shorten(revision)) + '.' : 'Restore the previous audited revision as a new production generation.'}</p>
      <p>Production generation ${escape(generation)} will advance only if the service accepts the transition.</p>`,
    action === 'promote' ? 'Publish' : 'Roll back', () => perform(async () => {
      await send('/channels/production/transitions',{generation,body:{action,expected_generation:generation,
        ...(item ? {revision,evidence_id:item.evidence_id} : {})}});
      await refresh();
      announce(action === 'promote' ? 'Candidate published.' : 'Production rolled back.');
    }));
}

const fields = {
  instruction: value => {state.instruction = value;},
  'input-topic': value => {state.inputs.topic = value;},
  'input-audience': value => {state.inputs.audience = value;},
  'entry-brief': value => {state.entry.brief = value;},
  'entry-audience': value => {state.entry.audience = value;},
};
app.addEventListener('input', ({target}) => {
  const update = fields[target.id];
  if (!update) return;
  update(target.value);
  if (target.id === state.invalidField && target.value.trim()) {
    clearFieldError();
    target.removeAttribute('aria-invalid');
    target.removeAttribute('aria-describedby');
    app.querySelector('#workspace-error')?.remove();
  }
  if (state.result) {
    app.querySelector('.preview').outerHTML = previewPanel(active());
    app.querySelector('.outcome').outerHTML = runResult();
  }
});
app.addEventListener('change', ({target}) => {
  switch (target.id) {
    case 'audience-toggle': state.include = target.checked; break;
    case 'compare-toggle': state.compare = target.checked; break;
    case 'skip-title': state.entry.skip_title = target.checked; break;
    case 'target-visit': state.targetVisit = Number(target.value); break;
    case 'title-visits': state.entry.title_visits = target.valueAsNumber || 1; break;
    case 'eval-dataset': state.evalDataset = target.value; return;
    case 'eval-version': state.evalVersion = target.value; return;
    case 'eval-compare': state.evalCompare = target.checked; return;
    case 'invocation':
      clearFieldError();
      state.selection = target.value;
      state.recordedAudience = sourceWasSent(active(),'audience');
      state.inputMode = 'captured';
      state.preview = 'recorded';
      state.result = undefined;
      state.epoch++;
      break;
    default: return;
  }
  render();
});
app.addEventListener('click', event => {
  const target = event.target.closest('button');
  if (!target) return;
  const {action,node,tab,preview,source,dataset,evidence:evidenceId} = target.dataset;
  if (node) { state.node = node; render(`[data-node="${node}"]`); return; }
  if (tab) { state.tab = tab; render(`[data-tab="${tab}"]`); return; }
  if (preview) { state.preview = preview; render(`[data-preview="${preview}"]`); return; }
  if (source) {
    state.tab = 'sources';
    state.source = source;
    render();
    document.getElementById('source-' + source)?.scrollIntoView({block:'nearest'});
    return;
  }
  const evidence = evidenceId ? evidenceCandidates().find(item => item.evidence_id === evidenceId) : null;
  switch (action) {
    case 'menu':
    case 'menu-close':
      state.nav = action === 'menu' ? !state.nav : false;
      render(state.nav ? '#navigation nav a[aria-current="page"]' : '.menu');
      break;
    case 'dismiss': state.error = ''; state.invalidField = ''; render(); break;
    case 'reload': perform(refresh); break;
    case 'connect': connect(); break;
    case 'guide':
      openDialog('Workbench guide','<ol class="guide-list"><li>Inspect the title call and follow each message to its source.</li><li>Edit an instruction or switch the audience context. The offline model recognizes short, descriptive and question titles.</li><li>Run the title alone to read its text, or run the full slide workflow to measure layout.</li><li>Evaluate a version on the holdout dataset, then review its release evidence in Versions.</li></ol>');
      break;
    case 'short-title':
      state.instruction = instructions.short;
      render('#instruction');
      break;
    case 'edit-inputs':
      clearFieldError();
      state.inputs = {topic:active()?.inputs?.topic ?? '', audience:active()?.inputs?.audience ?? ''};
      state.inputMode = 'direct';
      render('#input-topic');
      break;
    case 'recorded-inputs':
      clearFieldError();
      state.inputMode = 'captured';
      render('#title-editor-heading');
      break;
    case 'back-to-title':
      document.getElementById('title-editor-heading')?.focus();
      break;
    case 'workflow-inputs':
      app.querySelector('#exact-context').open = true;
      state.tab = 'inputs';
      render('#entry-brief');
      break;
    case 'reset':
      state.instruction = active()?.request?.messages?.[0]?.content ?? channel().bundle?.title?.instruction ?? instructions.descriptive;
      state.include = active() ? state.recordedAudience : (channel().bundle?.title?.include_audience ?? true);
      render('#instruction');
      break;
    case 'plan-prompt': runPlan(replayScope(state)); break;
    case 'plan-workflow': runPlan('workflow'); break;
    case 'inspect': runPlan('inspect'); break;
    case 'save-draft':
      perform(async () => {
        const draft = await saveDraft();
        await refresh();
        announce('Draft saved.');
        openDialog('Draft saved',`<p>Your title recipe draft is saved${draft.id ? ' as <code>' + escape(shorten(draft.id)) + '</code>' : ''}.</p>`);
      });
      break;
    case 'load-draft':
      openDialog('Open saved draft', `<label class="field">Draft<select name="id">${options(list(state.workspace.drafts).map(item => [item.id, item.instruction + ' · ' + shorten(item.id)]),'')}</select></label>`, 'Open draft', data => {
        const draft = list(state.workspace.drafts).find(item => item.id === data.get('id'));
        if (!draft) return;
        state.instruction = draft.instruction;
        state.include = draft.include_audience;
        announce('Saved draft opened.');
        render('#instruction');
      });
      break;
    case 'save-case':
      openDialog('Save captured case', `<label class="field">Development dataset<select name="dataset_id">${options(datasets().filter(set => set.split !== 'holdout').map(set => [set.id,human(set.id)]),'')}</select></label>
        <label class="field">Case label<input name="label" placeholder="Keyboard shortcuts"></label>`, 'Save case', data =>
        perform(async () => {
          await send('/cases',{body:{invocation_id:active().id,dataset_id:data.get('dataset_id'),...(data.get('label') ? {label:data.get('label')} : {})}});
          await refresh();
          announce('Scenario saved.');
        }));
      break;
    case 'open-case': {
      const item = datasets().find(set => set.id === dataset)?.cases.find(candidate => candidate.id === target.dataset.case);
      if (!item?.entry) break;
      clearFieldError();
      state.targetVisit = 0;
      state.entry = {...item.entry};
      state.inputs = {topic:item.entry.brief.split(':',1)[0], audience:item.entry.audience};
      state.inputMode = 'direct';
      state.tab = 'inputs';
      state.preview = 'recorded';
      state.result = undefined;
      state.epoch++;
      location.hash = 'workbench';
      announce('Scenario loaded into the workbench.');
      break;
    }
    case 'evaluate': {
      const body = {dataset_id:document.querySelector('#eval-dataset').value, compare:Boolean(state.evalCompare)};
      const revision = state.evalVersion;
      perform(async () => {
        if (revision) body.revision = revision;
        else {
          const draft = await saveDraft();
          const version = await send('/versions',{body:{draft_id:draft.id ?? draft.draft_id}});
          body.revision = version.revision ?? version.id;
        }
        state.evaluation = await send('/evaluations',{body});
        await refresh();
        announce('Evaluation finished.');
      }, 'Evaluating candidate…');
      break;
    }
    case 'search':
      perform(async () => {
        const dataset_id = datasets().find(set => set.split === 'development')?.id;
        state.search = await send('/search',{body:dataset_id ? {dataset_id} : {}});
        announce('Recipe search finished.');
      }, 'Running recipe search…');
      break;
    case 'use-winner':
      state.instruction = state.search.winner.bundle.title.instruction;
      state.include = state.search.winner.bundle.title.include_audience;
      location.hash = 'workbench';
      announce('Search winner loaded as the workbench draft.');
      break;
    case 'create-version':
      perform(async () => {
        const draft = await saveDraft();
        const version = await send('/versions',{body:{draft_id:draft.id ?? draft.draft_id}});
        await refresh();
        announce('Candidate version created.');
        openDialog('Version created',`<p>Candidate revision <code>${escape(shorten(version.revision || version.id))}</code> is ready for evaluation.</p>`);
      });
      break;
    case 'approve':
      if (evidence) perform(async () => {
        await send('/approvals',{body:{evidence_id:evidence.evidence_id,revision:evidence.revision,
          expected_generation:evidence.expected_generation ?? channel().generation}});
        await refresh();
        announce('Evidence approved.');
      });
      break;
    case 'publish': if (evidence) confirmTransition('promote',evidence); break;
    case 'rollback': confirmTransition('rollback'); break;
  }
});

function syncRoute() {
  const hash = location.hash.slice(1);
  if (hash === 'workspace') return;
  state.route = Object.hasOwn(routes,hash) ? hash : 'workbench';
  if (state.route !== 'workbench') clearFieldError();
  state.nav = false;
  state.epoch++;
  render();
  window.scrollTo(0,0);
}
window.addEventListener('keydown', event => {
  if (state.nav && !document.querySelector('dialog[open]') && event.key === 'Escape') {
    state.nav = false;
    render('.menu');
  }
});
window.addEventListener('hashchange',syncRoute);
syncRoute();
perform(refresh);

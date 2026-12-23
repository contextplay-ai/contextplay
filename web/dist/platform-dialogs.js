import {componentForm} from './platform-components.js';
import {icon} from './icons.js';
import {area, badge, button, details, dimensions, empty, escape, input, json, nameOf, select, shortId} from './platform-fields.js';
import {diffView, stats} from './platform-results.js';
import {labelOfVersion, scopes} from './platform-views.js';

const versions = state => (state.inventory.versions ?? []).map(item => [item.id,labelOfVersion(item,state.workflow)]);
const splitOption = dataset => [dataset.id,`${dataset.name} · ${nameOf(dataset.split)} · ${dataset.case_count} cases`];
const file = (id, label) => input(id, label, '', 'type="file" accept="application/json,.json"');
const workflowExample = {
  format:1, id:'summary', entry_schema:{type:'object', properties:{text:{type:'string'}}, required:['text']},
  output_agent:'summarize', models:{offline:{provider:'offline',name:'offline-standard:1'}},
  agents:[{id:'summarize', calls:[{id:'respond', context:{system_prompt:'Summarize the input.',
    user_prompt:'{{ entry.text }}', model:{id:'offline'}},offline_output:'Summary: {{ context.user_prompt }}'}]}],
};

// The server's rule for branch names and case IDs. Browsers add the title to their own message.
const identifierRule = 'Use letters, digits, dots, hyphens or underscores, up to 100 characters.';
const identifier = `required pattern="(?!\\.{1,2}$)[A-Za-z0-9_.\\-]{1,100}" title="${identifierRule}"`;

export function dialogForm(model, state) {
  const {type} = model;
  switch (type) {
    case 'component':
      return componentForm(model);
    case 'connect':
      return {title:'Connect to a workspace', submit:'Connect', body:
        input('connection-project','Project ID',state.connection.project,'required') +
        input('connection-token','Bearer token','','type="password" autocomplete="off"','Leave blank for the local service. The token stays in this tab’s memory.')};
    case 'import-workflow':
      return {title:'Import workflow', submit:'Register workflow', body:
        input('workflow-name','Display name','', 'placeholder="Summary assistant"') + file('workflow-file','JSON manifest file (optional)') +
        area('workflow-manifest','Workflow manifest (JSON)',json(model.example ?? workflowExample),10,model.example ? 'Register this synthetic workflow, then inspect headline-style under Versions. You can change the workflow ID here.' : 'Use a valid registered workflow manifest with declared agents, calls and model profiles.') +
        `<details class="details"><summary>Git source (optional)</summary><div class="control-pair">${input('origin-commit','Commit hash','')}${input('origin-path','Relative manifest path','')}</div></details>`};
    case 'import-observations':
      return {title:'Import observation metadata', submit:'Import observations', body:
        file('observation-file','Observation JSON file (optional)') + area('observation-events','Observation events (JSON)',json([{
          format:1,id:'event-research-1',run_id:'observed-research',invocation_id:'research-agent',attempt:0,
          framework:'langgraph',kind:'agent',boundary:'framework_hook',fidelity:'metadata',
          path:['research','agent'],status:'complete',
        }]),9,'Upload a versioned batch of approved event metadata. Include call identities and paths without message content.')};
    case 'import-dataset': {
      // The case is an editable starting point, so unfinished workflow input does not keep the dialog closed.
      let entry = {};
      try {
        entry = JSON.parse(state.entryText);
      } catch {}
      const example = model.case ? [model.case] : state.simpleEntry ? [{id:'battery', input:{query:'battery storage'},
        checks:[{path:'/report',contains:'battery storage'}]}] :
        [{id:'first',input:entry,checks:[{path:'',exists:true}]}];
      const splits = [['development','Development'],['selection','Selection']];
      if (!model.study) splits.push(['holdout','Holdout']);
      return {title:'Import dataset', submit:'Save dataset version', body:
        `<div class="control-pair">${input('dataset-name','Dataset name','', 'required placeholder="Research validation"')}
        ${select('dataset-split','Split',splits,'development')}</div>` +
        file('dataset-file','JSON dataset file (optional)') + area('dataset-cases','Cases (JSON array)',json(example),9,
          'Each case accepts an ID, workflow input and output checks using JSON Pointer paths and equals, contains or exists.')};
    }
    case 'regression-case':
      return {title:'Save regression case', submit:'Save dataset version', body:
        `<p>Create a development dataset for run <code>${escape(shortId(model.run))}</code>.</p>` +
        details('Recorded workflow input', model.input, true) +
        input('dataset-name','Dataset name','', 'required placeholder="Research regressions"') +
        input('regression-id','Case ID',`run-${shortId(model.run)}`,identifier,identifierRule) +
        area('regression-checks','Output checks (JSON array)','[]',5,
          'Write the expected behavior using JSON Pointer paths and equals, contains, excludes or exists.')};
    case 'save-version':
      return {title:'Save context version', submit:'Save version', body:
        `<p>Save this draft from parent <code>${escape(shortId(state.base))}</code>.</p>` +
        select('save-branch','Destination branch',[['','Detached version'],...(state.inventory.branches ?? []).filter(branch => branch.version === state.base)
          .map(branch => [branch.id,`${branch.id} · generation ${branch.generation}`])],state.branch) +
        details('Draft overrides',state.draft)};
    case 'new-branch':
      return {title:'Create branch', submit:'Create branch', body:
        input('branch-name','Branch name','',identifier + ' placeholder="concise-analysis"',identifierRule) +
        select('fork-version','Base version',versions(state),state.base)};
    case 'merge':
      return {title:'Preview branch merge', submit:'Preview merge', body:
        select('merge-branch','Target branch',(state.inventory.branches ?? []).map(branch => [branch.id,
          `${branch.id} · generation ${branch.generation}`]),state.branch) +
        select('merge-source','Source version',versions(state),state.base) +
        select('merge-base','Common ancestor',versions(state),state.workflow.default_version)};
    case 'merge-confirm':
      return {title:'Review branch merge', submit:'Merge into branch', body:
        `<p>Target <strong>${escape(model.request.branch)}</strong> · generation ${escape(model.request.expected_generation)}</p>` +
        diffView(model.preview.changes)};
    case 'compare': {
      const runs = state.route === 'runs';
      const list = runs ? (state.inventory.runs ?? []).map(run => [run.id,`Run ${shortId(run.id)}`]) : versions(state);
      return {title:runs ? 'Compare recorded runs' : 'Compare context versions', submit:'Compare', body:
        select('diff-before','Before',list,list.at(-1)?.[0]) + select('diff-after','After',list,list[0]?.[0])};
    }
    case 'plan': {
      const plan = model.plan;
      const preview = plan.preview?.candidate;
      return {title:'Review execution plan', submit:'Execute run', body:
        (model.guided
          ? `<p><strong>${plan.scope === 'workflow' ? 'Full workflow' : 'This call'}</strong> · The saved baseline and your edit run on the same input.</p>`
          : `<p><strong>${escape(scopes[plan.scope][0])}</strong> · ${escape(scopes[plan.scope][2])}</p>`) +
        (model.guided && plan.candidate === plan.baseline
          ? '<p class="hint">Both arms use the same version. Edit the prompt or try the example to see a difference.</p>' : '') +
        stats([['Estimated calls',plan.estimated_calls],['Model-call limit',plan.max_calls],
          ['Comparison', plan.baseline ? 'Fresh baseline' : 'Candidate only']]) +
        `<p class="hint">Candidate <code>${escape(shortId(plan.candidate))}</code>${plan.baseline ? ' · Baseline <code>' + escape(shortId(plan.baseline)) + '</code>' : ''}${plan.boundary_run ? ' · Boundary <code>' + escape(shortId(plan.boundary_run)) + '</code>' : ''}</p>` +
        (plan.edit_scope ? `<p>Apply the draft only to <strong>${escape(plan.edit_scope.agent)} / ${escape(plan.edit_scope.call)} · visit ${escape(plan.edit_scope.visit)}</strong>. Other calls use <code>${escape(shortId(plan.edit_scope.base))}</code>.</p>` : '') +
        details('Execution path, model policy and fidelity',preview,!model.guided) +
        details('Approved workflow input',plan.input) +
        (plan.direct_upstream ? details('Direct upstream inputs',plan.direct_upstream) : '') +
        `<details class="details"><summary>Context changes</summary>${diffView(plan.diff)}</details>` +
        queueOption(state)};
    }
    case 'study': {
      const data = state.inventory.datasets ?? [];
      const rankings = data.filter(item => item.split !== 'holdout').map(splitOption);
      if (!rankings.length) return {title:'Create a dataset first',body:empty('No ranking dataset','Save cases to a development or selection dataset to continue this study.','database') +
        button('create-study-dataset','Create dataset','database','primary')};
      const optimize = model.operation === 'optimize';
      const cap = optimize ? 'Find Pareto-efficient variants across a bounded set of permitted values. Objective order breaks ties.' :
        'Cross the values in each dimension, execute matched baseline and candidate arms, and keep every paired outcome.';
      return {title:optimize ? 'Optimize context' : 'Create experiment matrix', submit:optimize ? 'Run optimization' : 'Run matrix',
        body:`<p>${cap}</p>` +
        select('study-baseline','Baseline version',versions(state),state.workflow.default_version) +
        `<div class="control-grid">${select('study-dataset','Ranking dataset',rankings,model.dataset ?? rankings[0][0])}
        ${select('study-selection','Selection split',[['','None'],...data.filter(item => item.split === 'selection').map(splitOption)],'')}
        ${select('study-holdout','Independent holdout',[['','None'],...data.filter(item => item.split === 'holdout').map(splitOption)],'')}</div>
        <div class="control-grid">${select('study-scope','Scope',Object.entries(scopes).map(([id,[label]]) => [id,label.slice(4)]),'workflow')}
        ${input('study-repeats','Repeats','1','type="number" min="1" max="10" required')}
        ${input('study-budget','Model-call limit','100','type="number" min="1" required')}</div>
        <p class="hint">Full workflow scope starts at each case input. Scoped studies that need upstream state require matching <code>run</code> or <code>direct_upstream</code> case data. An isolated later call or visit requires a verified prior call state.</p>
        <p class="hint">Selected target ${escape(nameOf(state.agent))} / ${escape(nameOf(state.call))}. The open draft can be carried into all variants.</p>
        <label class="inline"><input id="include-draft" type="checkbox" ${model.fromPlayground || state.dirty ? 'checked' : ''}> Include open draft overrides</label>
        <section class="compound"><header><h3>Search dimensions</h3>${button('add-dimension','Add dimension','','quiet')}</header>
          <div class="field-stack" id="study-dimensions">${dimensionRow(state,0,model.dimension)}</div>
        </section>
        <section class="compound"><header><h3>Objectives</h3>${button('add-objective','Add objective','','quiet')}</header><div class="field-stack" id="study-objectives">
        ${objectiveRow(0,'quality', 'maximize', '')}${optimize ? objectiveRow(1,'tokens','minimize','') : ''}</div></section>
        <p class="hint" id="study-reservation" role="status"></p>${queueOption(state)}`};
    }
    case 'review':
    case 'signoff': {
      const signoff = model.type === 'signoff';
      const choices = (state.inventory.experiments ?? []).map(experiment => [experiment.id,
        `${shortId(experiment.id)} · ${experiment.evidence ? 'Evidence ready' : 'No release evidence'}`]);
      if (!choices.length) return {title:'Review evidence',body:empty('No experiments','A completed matrix or optimization with matching holdout evidence supports release approval.','flask')};
      const experiment = model.value || choices[0][0];
      const generation = model.generations.staging ?? 0;
      const governed = state.inventory.governance;
      const environments = [...new Set(['staging','production',...Object.keys(model.generations)])];
      return {title:signoff ? 'Record specialist signoff' : 'Review release evidence', submit:signoff ? 'Record signoff' : 'Record review', body:
        select('review-experiment','Experiment',choices,experiment) +
        `<div class="control-pair">${select('review-env','Environment',environments.map(env => [env,nameOf(env)]),'staging')}
        ${select('review-decision','Decision',[['approve','Approve'],['reject','Reject']],'approve')}</div>
        <p class="hint">Destination generation <strong id="review-generation">${escape(generation)}</strong></p>` +
        (signoff
          ? select('signoff-duty','Signoff duty',governed.signoff_duties.map(duty => [duty,nameOf(duty)]),governed.signoff_duties[0])
          : area('review-notes','Review notes','',3,'Record why this exact candidate should or should not advance.',false)) +
        (governed ? releasePlan(state,experiment,generation) : '') +
        `<div id="review-summary">${evidenceSummary(state,experiment)}</div>`};
    }
    case 'followup': {
      const incident = state.inventory.incidents.find(item => item.id === model.value);
      return {title:'Record incident follow-up',submit:'Record follow-up',body:
        `<p>${escape(incident.incident)} · ${escape(nameOf(incident.environment))}</p>` +
        area('followup-notes','Follow-up notes','',4,'Record the cause and the result of the recovery checks.',false,'required maxlength="2048"')};
    }
    case 'transition': {
      const env = model.environment;
      const record = (state.inventory.environments ?? []).find(item => item.id === env);
      const generation = record?.generation ?? 0;
      const action = model.value;
      const label = action === 'rollback' ? 'Roll back' : nameOf(action);
      const list = (state.inventory.reviews ?? []).filter(item => item.environment === env && item.decision === 'approve' && (item.expected_generation === generation || record?.canary?.review === item.id))
        .map(item => [item.id,`${shortId(item.id)} · ${shortId(item.version)} · generation ${item.expected_generation}`]);
      const rollbackVersions = [...new Set([record?.previous, state.workflow.default_version,
        ...(state.inventory.audit ?? []).filter(event => event.environment === env && !event.state.canary).map(event => event.state.version)])]
        .filter(version => version && (version !== record?.version || record?.canary));
      return {title:`${label} ${nameOf(env)}`, submit:label, body:
        `<p>Apply this transition to generation <strong>${escape(generation)}</strong>. It affects future runs.</p>` +
        (action === 'rollback' ? select('transition-version','Version',[['','Previous approved stable version'],...rollbackVersions.map(value => [value,shortId(value)])],'') :
          select('transition-review','Approved review',list,list[0]?.[0])) +
        (action === 'rollback' && state.inventory.governance ? emergencyFields() : '') +
        (action === 'canary' ? input('transition-percent','Cohort allocation (%)',Math.min(99,(record?.canary?.percent ?? 0) + 10),'type="number" min="1" max="99" required') : '')};
    }
    case 'revoke': {
      const env = model.environment;
      const record = state.inventory.environments?.find(item => item.id === env);
      const generation = record?.generation ?? 0;
      const versionsForEnvironment = [...new Set([record?.version ?? state.workflow.default_version,
        record?.canary?.version,...(state.inventory.audit ?? []).filter(item => item.environment === env)
          .map(item => item.state.version)])].filter(Boolean);
      const revoked = new Set((state.inventory.revocations ?? []).filter(item => item.environment === env).map(item => item.version));
      const choices = versionsForEnvironment.filter(version => !revoked.has(version)).map(version => [version,shortId(version)]);
      if (!choices.length) return {title:'Revoke version',body:empty('No version available','All recorded versions for this environment have been revoked.')};
      return {title:`Revoke version in ${nameOf(env)}`,submit:'Revoke version',body:
        `<p>Revocation advances generation ${escape(generation)}, clears canary allocation and can interrupt runtime leases for the selected version.</p>` +
        select('revoke-version','Version to revoke',choices,choices[0][0]) +
        input('revoke-reason','Reason','','required maxlength="500"') +
        (state.inventory.governance ? emergencyFields() : '')};
    }
    case 'resolve':
      return {title:'Resolve environment pin', submit:'Resolve pin', body:
        select('resolve-env','Environment',[['production','Production'],['staging','Staging']],'production') +
        input('resolve-cohort','Cohort key','','type="text"','Optional stable identifier for canary routing.')};
    case 'resolved':
      return {title:'Resolved environment pin', body:
        stats([['Environment',nameOf(model.result.environment)],['Generation',model.result.generation],['Version',shortId(model.result.version)],['Allocation',model.result.canary ? 'Canary' : 'Stable']]) +
        details('Pin and context overrides',model.result,true)};
    case 'discard':
      return {title:'Discard unsaved draft?', submit:'Discard and switch', body:'<p>Switching replaces the open draft with the selected saved context.</p>'};
  }
}

export const releasePlanFields = [
  ['compatibility_plan','Compatibility plan'], ['purpose','Purpose'], ['data_flow','Data flow'],
  ['destination','Destination'], ['permissions','Permissions'], ['isolation_test','Isolation test'],
  ['rollback_test','Rollback test'],
];

export function releasePlanChoices(state,experiment,environment,generation) {
  return [['','Enter plan or leave blank for a routine review'],
    ...(state.inventory.signoffs ?? []).filter(item => item.decision === 'approve' &&
      item.experiment === experiment && item.environment === environment && item.expected_generation === generation)
      .map(item => [item.id,`${nameOf(item.duty)} · ${shortId(item.plan_digest)}`])];
}

function releasePlan(state,experiment,generation) {
  const plans = select('release-signed-plan','Reuse a signed plan',releasePlanChoices(state,experiment,'staging',generation),'');
  return `<section class="compound"><h3>Release plan</h3>${plans}
    <p class="hint">Shared changes require the compatibility plan. Data-sensitive changes require all seven fields. Use identical text for every signer.</p>
    ${releasePlanFields.map(([key,label]) => area('release-' + key,label,'',2,'',false,'maxlength="1024"')).join('')}</section>`;
}

function emergencyFields() {
  return input('incident-reference','Incident reference','','required maxlength="100"') +
    input('health-observed-at','Observation time (Unix seconds)','','type="number" min="0" required','Enter the time the health readings were observed, within the last five minutes.') +
    input('health-error-rate','Observed error rate (0 to 1)','','type="number" min="0" max="1" step="any" required') +
    input('health-latency-ms','Observed latency (ms)','','type="number" min="0" max="86400000" step="any" required');
}

function queueOption(state) {
  return state.connection.token ? '<label class="inline"><input id="queue-job" type="checkbox"> Queue on team worker</label>' : '';
}

export function evidenceSummary(state,id) {
  const experiment = state.inventory.experiments?.find(item => item.id === id);
  if (!experiment?.evidence) return '<p class="hint">Approval requires matching holdout evidence for this experiment.</p>';
  return `<div class="meta">${badge('Evidence ready','good')}<code>${escape(experiment.evidence.digest)}</code></div>${details('Evidence claim',experiment.evidence.claim)}`;
}

export function dimensionRow(state, index, preferred) {
  const bindings = state.workflow.discovery.agents.flatMap(agent => agent.calls.flatMap(call =>
    Object.entries(dimensions).map(([key,[label]]) => [`/${agent.id}/${call.id}/${key}`, `${nameOf(agent.id)} / ${nameOf(call.id)} / ${label}`])));
  const path = preferred ?? `/${state.agent}/${state.call}/${state.dimension}`;
  return `<div class="study-row field-stack" data-dimension-row>${select('study-path-' + index,'Context path',bindings,path,'','data-search-path')}
     ${area('study-values-' + index,'Values (JSON array)',defaultStudyValues(state,path),4,'Each element is a complete replacement for this context field.',true,'data-search-values')}
     <div>${button('remove-study-row','Remove dimension','close','quiet')}</div></div>`;
}

export function defaultStudyValues(state,path) {
  const [agent,call,field] = path.split('/').slice(1);
  const original = state.workflow.discovery.agents.find(item => item.id === agent).calls.find(item => item.id === call).context[field];
  const overrides = state.draft[agent]?.[call] ?? {};
  if (Object.hasOwn(overrides,field) && JSON.stringify(original) !== JSON.stringify(overrides[field])) {
    return json([overrides[field],original]);
  }
  if (field === 'system_prompt') return json([original, original + ' Keep the answer concise.']);
  if (field === 'model') {
    const alternatives = Object.entries(state.workflow.discovery.models).filter(([id,profile]) => id !== original.id && profile.provider === 'offline');
    return json([original,...alternatives.map(([id]) => ({...original,id}))]);
  }
  return json([original]);
}

export function objectiveRow(index, metric = 'latency_ms', direction = 'minimize', threshold = '') {
  const metrics = [['quality','Quality'],['latency_ms','Latency (ms)'],['tokens','Tokens'],['cost_usd','Cost (USD)']];
  return `<div class="study-row field-stack" data-objective-row><div class="control-grid">
    ${select('objective-metric-' + index,'Metric',metrics,metric,'','data-objective-metric')}
    ${select('objective-direction-' + index,'Goal',[['maximize','Maximize'],['minimize','Minimize']],direction,'','data-objective-direction')}
    ${input('objective-threshold-' + index,'Hard cutoff',threshold,'type="number" step="any" min="0" data-objective-threshold')}</div>
    <div>${button('remove-study-row','Remove objective','close','quiet')}</div></div>`;
}

export function renderDialog(dialog, model, state) {
  const form = dialogForm(model, state);
  dialog.innerHTML = `<form><header class="card-head"><h2 id="dialog-title">${escape(form.title)}</h2>
    ${button('close-dialog','','close','quiet icon-only','aria-label="Close dialog"')}</header>
    <div class="card-body"><div class="notice error" role="alert" id="dialog-error" hidden></div>${form.body}<p class="hint" id="operation-status" role="status"></p></div>
    <footer class="card-foot">${button('cancel-job','Cancel job','','danger','hidden')}${button('close-dialog',form.submit ? 'Cancel' : 'Close','','quiet')}${form.submit ?
      `<button type="submit" class="btn primary">${icon(model.type === 'plan' ? 'play' : 'check',15)}${escape(form.submit)}</button>` : ''}</footer></form>`;
  if (!dialog.open) dialog.showModal();
}

import {connectWorkspace, signOut} from './auth.js';
import {componentSession, loadComponent, readManifest, sharedExample, submitComponent} from './platform-components.js';
import {
  applyBindingRefresh, bindingArchiveProposal, bindingAuthorityUnavailable, bindingChoices,
  bindingProposal, bindingProposals, bindingResources,
  bindingSession, clearBindingInventory, rememberBindingField, reviewSeats,
} from './platform-bindings.js';
import {request} from './api.js';
import {badge, dimensions, readEditor, readJson, shortId, updateRows} from './platform-fields.js';
import {demoSample, shell, tabs} from './platform-views.js';
import {attachGraph} from './platform-graph.js';
import {
  defaultStudyValues, dimensionRow, evidenceSummary, objectiveRow, releasePlanChoices, releasePlanFields, renderDialog,
} from './platform-dialogs.js';

const root = document.querySelector('#platform');
const dialog = document.querySelector('#dialog');
const live = document.querySelector('#announcement');
const params = new URLSearchParams(location.search);
const state = {
  connection:await connectWorkspace(root, params.get('project') || 'studio'),
  route:routeFromLocation(), loading:true, menu:false, workflows:[], listed:false, inventory:{}, workflow:null,
  panels:{}, guidedScope:'prompt', guidedResult:false, resultScope:null, resultEpoch:null, exampleUndo:null,
  draft:{}, saved:{}, base:'', branch:'', branchGeneration:0, dirty:false, editorDirty:false,
  simpleEntry:false, query:'battery storage', entryText:'{}', baseline:'', boundary:'', directText:'{}', budget:32, visit:1, singleVisit:false,
  agent:'', call:'', dimension:'system_prompt', epoch:0, loadEpoch:0, run:null, runView:null,
  diff:null, experiment:null, error:'', operations:null, operationsLoading:false, operationsError:'',
  bindingUI:bindingSession(), bindingChoice:'',
};
const metadataResources = ['branches','environments','audit','graphs'];
const resources = ['versions','branches','plans','runs','datasets','experiments','reviews','environments','audit','graphs','rollouts','revocations','signoffs','incidents','followups',...bindingResources];
const workflowPath = id => '/platform/workflows/' + encodeURIComponent(id);
const resourcePath = resource => workflowPath(state.workflow.id) + '/' + resource;
const same = (a,b) => JSON.stringify(a) === JSON.stringify(b);
const compactError = error => [error.code, error.message].filter(Boolean).join(' · ');
const announce = message => { live.textContent = message; };
const field = id => document.getElementById(id);
const dvalue = id => field(id).value;
const dnumber = id => field(id).valueAsNumber;
const active = token => token === state.epoch;
const invalidate = () => {
  state.epoch++;
  const status = field('comparison-status');
  if (status?.hidden) {
    status.hidden = false;
    const save = field('comparison-result').querySelector('[data-action="save-version"]');
    if (save?.lastChild) save.lastChild.textContent = 'Save current draft';
  }
};
let modal = null;
let modalSerial = 0;
let modalFocus = null;
let planning = false;
let studyIndex = 2;

function routeFromLocation() {
  const route = location.hash.slice(1);
  return Object.hasOwn(tabs,route) ? route : 'playground';
}

function snapshotFocus(element = document.activeElement) {
  if (!root.contains(element)) return null;
  if (element.id) return '#' + CSS.escape(element.id);
  if (element.dataset.action) {
    let selector = `[data-action="${CSS.escape(element.dataset.action)}"]`;
    if (element.dataset.value) selector += `[data-value="${CSS.escape(element.dataset.value)}"]`;
    if (element.dataset.index) selector += `[data-index="${CSS.escape(element.dataset.index)}"]`;
    return selector;
  }
  return null;
}

function render(focus = snapshotFocus(), openPanel) {
  if (!state.loading) {
    for (const panel of root.querySelectorAll('details[data-panel]')) {
      state.panels[panel.dataset.panel] = panel.open;
    }
  }
  if (openPanel) state.panels[openPanel] = true;
  root.innerHTML = shell(state);
  attachGraph(root);
  if (focus && !dialog.open) root.querySelector(focus)?.focus({preventScroll:true});
}

function reveal(selector) {
  const element = root.querySelector(selector);
  if (!element) return;
  if (!element.matches('a,button,input,select,textarea,summary,[tabindex]')) element.tabIndex = -1;
  element.focus({preventScroll:true});
  element.scrollIntoView({block:'nearest'});
}

function errorModal(error) {
  const element = field('dialog-error');
  if (!element) return;
  element.hidden = false;
  element.textContent = compactError(error);
}

function showModel(model, {retainFocus = false} = {}) {
  modal = {...model, serial:++modalSerial, records:new Map(), controller:new AbortController(), busy:false};
  if (['review','signoff','transition','revoke'].includes(modal.type)) {
    modal.generations = Object.fromEntries((state.inventory.environments ?? []).map(item => [item.id,item.generation]));
  }
  if (!retainFocus) modalFocus = snapshotFocus();
  renderDialog(dialog,modal,state);
  if (modal.type === 'study') reservation();
}

function closeModel() {
  modal?.controller.abort();
  modal = null;
  dialog.close();
  dialog.replaceChildren();
}

dialog.addEventListener('close',() => {
  if (dialog.open) return;
  modal?.controller.abort();
  modal = null;
  dialog.replaceChildren();
  root.querySelector(modalFocus ?? '#workspace')?.focus({preventScroll:true});
  modalFocus = null;
});

function routeTo(route, focus = false) {
  if (state.route !== route) invalidate();
  state.route = route;
  state.menu = false;
  if (location.hash !== '#' + route) history.pushState(null,'','#' + route);
  render();
  if (focus) reveal('#workspace');
  if (route === 'operations' && !state.operationsLoading) void refreshOperations();
}

async function refreshInventory(workflow, connection = state.connection) {
  const path = workflowPath(workflow.id);
  const readable = workflow.discovery ? resources : metadataResources;
  const results = await Promise.allSettled(readable.map(resource => request(connection,`${path}/${resource}`)));
  const inventory = {};
  for (const [index, result] of results.entries()) {
    const resource = readable[index];
    if (bindingResources.includes(resource)) continue;
    if (result.status === 'fulfilled') {
      inventory[resource] = result.value.items ?? [];
      if (resource === 'incidents') inventory.governance = result.value.governance;
    }
    else if (result.reason.status !== 403) throw result.reason;
  }
  if (workflow.discovery) {
    try {
      applyBindingRefresh(inventory, bindingResources.map(resource => results[readable.indexOf(resource)]));
    } catch {
      // The rest of the workflow remains available when binding reads fail.
    }
  }
  return inventory;
}

async function refresh({selectBranch = false} = {}) {
  const workflow = state.workflow;
  if (!workflow) return;
  const connection = state.connection;
  const token = state.loadEpoch;
  const stamp = state.epoch;
  const inventory = await refreshInventory(workflow, connection);
  if (token !== state.loadEpoch || !active(stamp) || state.workflow?.id !== workflow.id) return false;
  state.inventory = inventory;
  if (selectBranch && state.branch && !state.dirty && !state.editorDirty) {
    const branch = inventory.branches?.find(item => item.id === state.branch);
    const version = inventory.versions?.find(item => item.id === branch?.version);
    if (version) setVersion(version,branch);
  }
  return true;
}

async function refreshOperations() {
  const connection = state.connection;
  if (!connection.token) return;
  state.operationsLoading = true;
  state.operationsError = '';
  if (state.route === 'operations') render();
  try {
    const result = await request(connection,'/operations');
    if (connection !== state.connection) return;
    state.operations = result;
  } catch (error) {
    if (connection !== state.connection) return;
    state.operations = null;
    state.operationsError = error.status === 403 ? 'The operator role is required to view aggregate operations metrics.' : compactError(error);
  } finally {
    if (connection === state.connection) {
      state.operationsLoading = false;
      if (state.route === 'operations') render();
    }
  }
}

async function refreshBindings(connection, workflow, ui) {
  const results = await Promise.allSettled(bindingResources.map(resource =>
    request(connection,`${workflowPath(workflow)}/${resource}`)));
  if (state.bindingUI !== ui || state.connection !== connection || state.workflow?.id !== workflow) return;
  applyBindingRefresh(state.inventory,results);
}

async function bindingAction(form, submitter) {
  const ui = state.bindingUI;
  if (ui.busy) return;
  const connection = state.connection;
  const workflow = state.workflow.id;
  const current = () => state.bindingUI === ui && state.connection === connection && state.workflow?.id === workflow;
  const renderPanel = focus => { if (current() && state.route === 'versions') render(focus); };
  ui.error = '';
  ui.message = '';
  ui.busy = true;
  renderPanel();
  try {
    if (!form) {
      await refreshBindings(connection,workflow,ui);
      ui.message = 'Binding directory refreshed.';
      return;
    }
    let resource, body;
    if (form.id === 'binding-rename-form') {
      if (!state.inventory.bindings?.permissions?.propose) throw new Error('You no longer have permission to propose this rename.');
      resource = 'binding-renames';
      body = bindingProposal(state);
    } else if (form.id === 'binding-archive-form') {
      if (state.inventory.bindings?.permissions?.archive !== true) throw new Error('You no longer have permission to propose this archive.');
      resource = 'binding-archives';
      body = bindingArchiveProposal(state);
    } else {
      const proposal = bindingProposals(state).find(item => item.id === ui.proposal);
      const duty = form.elements['binding-duty']?.value;
      const decision = submitter?.value;
      if (!proposal || !reviewSeats(state,proposal).includes(duty) || !['approve','reject'].includes(decision))
        throw new Error('Choose an authorized duty and review decision.');
      resource = 'binding-decisions';
      body = {proposal:proposal.id,proposal_digest:proposal.proposal_digest,duty,decision};
    }
    const fingerprint = JSON.stringify([resource,body]);
    if (ui.receipt?.fingerprint !== fingerprint) ui.receipt = {fingerprint,key:crypto.randomUUID()};
    const response = await request(connection,`${workflowPath(workflow)}/${resource}`,{
      body,idempotencyKey:ui.receipt.key,
    });
    if (!current()) return;
    ui.receipt = null;
    if (resource === 'binding-renames') {
      ui.proposal = response.id;
      ui.draft = bindingSession().draft;
      ui.message = 'Rename proposed for independent review.';
    } else if (resource === 'binding-archives') {
      ui.proposal = response.id;
      ui.archiveDraft = bindingSession().archiveDraft;
      ui.message = 'Archive proposed for independent review.';
    } else {
      const approved = response.operation === 'archive' ? 'Binding archived.' : 'Rename scheduled.';
      ui.message = response.status === 'approved' ? `${approved} Directory generation ${response.generation}.`
        : response.status === 'rejected' ? 'Proposal closed.' : 'Approval recorded. A second independent approval is required.';
    }
    state.inventory[resource] = [response,...(state.inventory[resource] ?? []).filter(item => item.id !== response.id)];
    await refreshBindings(connection,workflow,ui).catch(() => {
      ui.message += ' Refresh the directory to confirm current status.';
    });
    if (current()) announce(ui.message);
  } catch (error) {
    if (!current()) return;
    ui.error = compactError(error);
    if (bindingAuthorityUnavailable(error)) {
      clearBindingInventory(state.inventory);
      ui.proposal = '';
      ui.seat = '';
      state.bindingChoice = '';
    } else if (['STALE_GENERATION','STALE_PLAN','CONFLICT'].includes(error.code)) {
      await refreshBindings(connection,workflow,ui).catch(() => {});
      ui.error += ' Review the latest generation and proposal before trying again.';
    }
  } finally {
    ui.busy = false;
    renderPanel(ui.proposal ? '#binding-proposal-detail' : undefined);
  }
}

function initialEntry(schema) {
  if (Object.hasOwn(schema ?? {},'default')) return schema.default;
  if (schema?.enum?.length) return schema.enum[0];
  switch (schema?.type) {
    case 'integer':
    case 'number':
      return schema.minimum ?? 0;
    case 'string':
      return schema.minLength ? 'x'.repeat(Math.min(schema.minLength, 200)) : '';
    case 'boolean':
      return false;
    case 'array':
      return [];
    case 'object':
      return Object.fromEntries((schema.required ?? []).map(id => [id, initialEntry(schema.properties?.[id])]));
    default:
      return null;
  }
}

async function loadWorkspace(preferred) {
  const loading = ++state.loadEpoch;
  const focus = snapshotFocus();
  state.requested = preferred;
  invalidate();
  state.error = '';
  state.loading = true;
  state.bindingUI = bindingSession();
  state.bindingChoice = '';
  state.workflow = null;
  state.inventory = {};
  state.workflows = [];
  state.listed = false;
  state.run = null;
  state.panels = {};
  state.guidedScope = 'prompt';
  state.runView = null;
  state.diff = null;
  state.experiment = null;
  state.draft = {};
  state.saved = {};
  state.dirty = false;
  state.editorDirty = false;
  state.menu = false;
  const connection = state.connection;
  render();
  try {
    const catalog = await request(connection,'/platform/workflows');
    if (loading !== state.loadEpoch) return;
    state.workflows = catalog.items ?? [];
    state.listed = true;
    const selection = state.workflows.find(item => item.id === preferred)
      ?? state.workflows.find(item => item.id === 'research')
      ?? state.workflows[0];
    if (!selection) return;
    state.workflow = selection;
    const workflow = selection.discovery ? selection : await request(connection,workflowPath(selection.id)).catch(error => {
      if (error.status === 403) return selection;
      throw error;
    });
    if (loading !== state.loadEpoch) return;
    state.workflow = workflow;
    const url = new URL(location.href);
    if (workflow.id === 'research') url.searchParams.delete('workflow');
    else url.searchParams.set('workflow', workflow.id);
    history.replaceState(null,'',url);
    const inventory = await refreshInventory(workflow,connection);
    if (loading !== state.loadEpoch) return;
    state.inventory = inventory;
    if (!workflow.discovery) {
      if (state.route !== 'operations') {
        state.route = 'playground';
        const metadataUrl = new URL(location.href);
        metadataUrl.hash = 'playground';
        history.replaceState(null,'',metadataUrl);
      }
      return;
    }
    const defaultBranch = inventory.branches?.find(item => item.id === 'main');
    const initial = inventory.versions?.find(version => version.id === (defaultBranch?.version ?? workflow.default_version));
    if (initial) setVersion(initial,defaultBranch);
    else {
      state.base = workflow.default_version;
      state.branch = '';
    }
    const agents = workflow.discovery.agents;
    state.agent = agents.find(agent => agent.id === 'analysis')?.id ?? agents[0]?.id;
    state.call = agents.find(agent => agent.id === state.agent)?.calls?.[0]?.id;
    state.dimension = 'system_prompt';
    state.simpleEntry = workflow.id === 'research' && workflow.discovery.entry_schema?.properties?.query?.type === 'string';
    state.entryText = JSON.stringify(initialEntry(workflow.discovery.entry_schema) ?? {},null,2);
    state.query = 'battery storage';
    state.baseline = '';
    state.visit = 1;
    state.boundary = demoSample(state) ? 'sample' : '';
    state.directText = '{}';
    state.singleVisit = false;
    state.budget = 32;
  } catch (error) {
    if (loading === state.loadEpoch) {
      state.error = compactError(error);
      // No agent is selected yet, so the workflow views cannot render.
      if (state.workflow?.discovery) state.workflow = null;
    }
  } finally {
    if (loading === state.loadEpoch) {
      state.loading = false;
      // The loading screen removed the control that started this load. If it is gone, continue from the page content.
      render(document.activeElement === document.body ? focus : undefined);
      if (focus && document.activeElement === document.body) root.querySelector('#workspace')?.focus({preventScroll:true});
      if (state.route === 'operations' && !state.operationsLoading) void refreshOperations();
    }
  }
}

function setVersion(version, branch) {
  state.exampleUndo = null;
  state.singleVisit = false;
  state.base = version.id;
  state.branch = branch?.id ?? '';
  state.branchGeneration = branch?.generation ?? 0;
  state.draft = structuredClone(version.context ?? {});
  state.saved = structuredClone(version.context ?? {});
  state.dirty = false;
  state.editorDirty = false;
}

function setOwn(object, key, value) {
  Object.defineProperty(object,key,{value,enumerable:true,writable:true,configurable:true});
  return value;
}

function owned(object,key) {
  return Object.hasOwn(object,key) ? object[key] : setOwn(object,key,{});
}

function currentCall() {
  return state.workflow.discovery.agents.find(agent => agent.id === state.agent)?.calls.find(call => call.id === state.call);
}

function setField(value) {
  const original = currentCall().context[state.dimension];
  const current = owned(owned(state.draft,state.agent),state.call);
  if (same(value,original)) delete current[state.dimension];
  else setOwn(current,state.dimension,value);
  if (!Object.keys(current).length) delete state.draft[state.agent][state.call];
  if (!Object.keys(state.draft[state.agent]).length) delete state.draft[state.agent];
  state.dirty = !same(state.draft,state.saved);
  state.editorDirty = false;
}

function syncDraft() {
  const fields = field('dimension-fields');
  if (fields && state.editorDirty) setField(readEditor(state.dimension,fields));
}

function changeDraftChoice(next) {
  syncDraft();
  if (state.dirty) showModel({type:'discard', next});
  else return next();
}

function fetchItem(resource,id) {
  return request(state.connection,`${resourcePath(resource)}/${encodeURIComponent(id)}`);
}

function transitionPost(resource, body, options = {}) {
  return request(state.connection,resourcePath(resource),{body,...options});
}

function remember(resource, item) {
  if (!item?.id) return;
  state.inventory[resource] = [item,...(state.inventory[resource] ?? []).filter(old => old.id !== item.id)];
}

async function detachedVersion(snapshot, key) {
  if (!snapshot.dirty) return snapshot.base;
  const version = await request(snapshot.connection,snapshot.path + '/versions',{
    body:{parent_version:snapshot.base,context:snapshot.draft},idempotencyKey:key,
  });
  if (active(snapshot.epoch)) remember('versions',version);
  return version.id;
}

function entry() {
  const parsed = state.simpleEntry ? {query:state.query} : readJson(state.entryText,'Workflow input');
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) throw new Error('Workflow input must be a JSON object.');
  return parsed;
}

function directUpstream() {
  if (state.boundary === 'sample') return {
    research:{finding:`Synthetic evidence for ${state.query}.`,evidence:'Evidence from the approved synthetic research example.'},
    source_review:'The sample evidence is illustrative and context-dependent.',
  };
  if (state.boundary === 'direct') return readJson(state.directText,'Direct upstream outputs');
  return undefined;
}

function studyDatasetCase() {
  const upstream = directUpstream();
  if (state.boundary && !upstream) {
    return {id:'playground-case',run:state.boundary,checks:[]};
  }
  return {id:'playground-case',input:entry(),checks:[],...(upstream ? {direct_upstream:upstream} : {})};
}

async function preview(scope, {guided = false, launcher} = {}) {
  if (planning) return;
  syncDraft();
  invalidate();
  const input = entry();
  if (!Number.isSafeInteger(state.budget) || state.budget < 1) throw new Error('Set a positive model-call limit.');
  const token = state.epoch;
  const snapshot = {
    draft:structuredClone(state.draft), epoch:token, base:state.base, dirty:state.dirty,
    path:workflowPath(state.workflow.id), connection:state.connection,
  };
  const options = {scope,target:state.agent,input,max_calls:state.budget};
  const baseline = guided ? snapshot.base : state.baseline;
  if (scope === 'prompt') {
    if (!Number.isSafeInteger(state.visit) || state.visit < 1) throw new Error('Select a valid prompt visit.');
    if (state.bindingChoice) {
      if (!bindingChoices(state).some(item => item.name === state.bindingChoice))
        throw new Error('The selected public name is unavailable for this call. Refresh or choose another name.');
      delete options.target;
      options.binding = state.bindingChoice;
    } else options.call = state.call;
    if (state.visit > 1) options.visit = state.visit;
  }
  if (state.singleVisit) {
    if (!snapshot.dirty) throw new Error('Edit the selected call before applying a draft to one visit.');
    if (!Number.isSafeInteger(state.visit) || state.visit < 1 || state.visit > currentCall().visits)
      throw new Error('Choose an available visit for the selected call.');
    if (baseline && baseline !== snapshot.base)
      throw new Error('Compare this visit against the open base version or turn off comparison.');
    options.edit_scope = {base:snapshot.base,agent:state.agent,call:state.call,visit:state.visit};
  }
  if (baseline) options.baseline = baseline;
  if (scope !== 'workflow') {
    const upstream = directUpstream();
    if (upstream) options.direct_upstream = upstream;
    else if (state.boundary) options.boundary_run = state.boundary;
  }
  planning = true;
  announce('Preparing execution plan.');
  launcher ??= root.querySelector(`[data-action="plan"][data-value="${scope}"]`);
  if (launcher) launcher.setAttribute('aria-busy','true');
  try {
    const candidate = await detachedVersion(snapshot);
    if (!active(token)) return;
    const plan = await request(snapshot.connection,snapshot.path + '/plans',{body:{...options,candidate}});
    if (!active(token)) return;
    remember('plans',plan);
    showModel({type:'plan',plan,guided});
    announce('Execution plan ready for review.');
  } catch (error) {
    if (active(token)) {
      const guidance = ['BOUNDARY_REQUIRED','STALE_BOUNDARY','INCOMPLETE_BOUNDARY','INCOMPLETE_INPUT'].includes(error.code)
        ? ' Run the full workflow first, or configure the upstream context required by this scope.' : '';
      state.error = compactError(error) + guidance;
      render(undefined,guidance && guided ? 'execution' : undefined);
    }
  } finally {
    planning = false;
    launcher?.removeAttribute('aria-busy');
  }
}

function idempotent(model, resource, body, generation) {
  const signature = JSON.stringify([resource,body,generation]);
  if (!model.records.has(signature)) model.records.set(signature,crypto.randomUUID());
  return transitionPost(resource,body,{idempotencyKey:model.records.get(signature),generation,signal:model.controller.signal});
}

function workspacePost(model, path, body) {
  const signature = JSON.stringify([path,body]);
  if (!model.records.has(signature)) model.records.set(signature,crypto.randomUUID());
  return request(state.connection,path,{body,idempotencyKey:model.records.get(signature)});
}

async function queued(model, operation, body) {
  if (!field('queue-job')?.checked) return idempotent(model,operation,body);
  const connection = state.connection;
  const signal = model.controller.signal;
  const job = await idempotent(model,'jobs',{operation,request:body});
  signal.throwIfAborted();
  model.queued = true;
  model.jobPath = '/jobs/' + encodeURIComponent(job.id);
  const cancel = dialog.querySelector('[data-action="cancel-job"]');
  cancel.hidden = false;
  cancel.disabled = false;
  for (const control of dialog.querySelectorAll('[data-action="close-dialog"]')) {
    control.disabled = false;
    if (control.textContent.trim() === 'Cancel') control.textContent = 'Close progress';
  }
  notifyOperation(`Job ${shortId(job.id)} queued. Closing this view leaves the job running.`);
  try {
    for (let attempt = 0; attempt < 240; attempt++) {
      signal.throwIfAborted();
      const current = await request(connection,model.jobPath,{signal});
      signal.throwIfAborted();
      if (['complete','completed','succeeded'].includes(current.state)) return current.result;
      if (['failed','cancelled','stale'].includes(current.state)) {
        throw Object.assign(new Error(current.result?.message || `Queued operation ${current.state}.`), {code:current.result?.code});
      }
      notifyOperation(`Job ${shortId(job.id)} · ${current.state} · attempt ${current.attempt ?? 0}. Closing this view leaves the job running.`);
      await new Promise(resolve => setTimeout(resolve,750));
    }
    throw new Error(`Job ${job.id} is still running. Retry this action to check the same job.`);
  } finally {
    cancel.hidden = true;
  }
}

async function cancelQueued(model, control) {
  control.disabled = true;
  try {
    await request(state.connection, model.jobPath + '/cancel', {body:{},signal:model.controller.signal});
    if (modal === model) {
      closeModel();
      announce('Job cancelled.');
    }
  } catch (error) {
    if (modal === model) errorModal(error);
  } finally {
    control.disabled = false;
  }
}

function notifyOperation(message) {
  field('operation-status').textContent = message;
}

function studyBody() {
  const seen = new Set();
  const search = [...dialog.querySelectorAll('[data-dimension-row]')].map(row => {
    const selectedPath = row.querySelector('[data-search-path]').value;
    const values = readJson(row.querySelector('[data-search-values]').value,'Dimension values');
    if (!Array.isArray(values) || !values.length) throw new Error('Each search dimension needs an array of one or more values.');
    if (seen.has(selectedPath)) throw new Error('Choose each dimension path only once.');
    seen.add(selectedPath);
    return {path:selectedPath, values};
  });
  if (!search.length) throw new Error('Add at least one search dimension.');
  if (field('include-draft').checked) {
    const baselineId = dvalue('study-baseline');
    const original = state.inventory.versions.find(version => version.id === baselineId)?.context ?? {};
    for (const agent of state.workflow.discovery.agents) {
      for (const call of agent.calls) {
        const current = state.draft[agent.id]?.[call.id] ?? {};
        const base = original[agent.id]?.[call.id] ?? {};
        for (const key of new Set([...Object.keys(current),...Object.keys(base)])) {
          const value = Object.hasOwn(current,key) ? current[key] : call.context[key];
          const baseline = Object.hasOwn(base,key) ? base[key] : call.context[key];
          const path = `/${agent.id}/${call.id}/${key}`;
          if (!seen.has(path) && !same(value,baseline)) search.push({path,values:[value]});
        }
      }
    }
  }
  const objectives = [...dialog.querySelectorAll('[data-objective-row]')].map(row => {
    const threshold = row.querySelector('[data-objective-threshold]').valueAsNumber;
    return {metric:row.querySelector('[data-objective-metric]').value,
      direction:row.querySelector('[data-objective-direction]').value,
      ...(Number.isFinite(threshold) ? {threshold} : {})};
  });
  if (!objectives.length || new Set(objectives.map(item => item.metric)).size !== objectives.length) {
    throw new Error('Select one or more distinct objective metrics.');
  }
  return {baseline:dvalue('study-baseline'), dataset:dvalue('study-dataset'), scope:dvalue('study-scope'),
    target:state.agent,...(dvalue('study-scope') === 'prompt' ? {call:state.call} : {}),repeats:dnumber('study-repeats'),max_calls:dnumber('study-budget'),
    dimensions:search,objectives,...(dvalue('study-holdout') ? {holdout:dvalue('study-holdout')} : {}),
    ...(dvalue('study-selection') ? {selection:dvalue('study-selection')} : {})};
}

function reservation() {
  const node = field('study-reservation');
  if (!node) return;
  try {
    const body = studyBody();
    const variants = body.dimensions.reduce((count,item) => count * item.values.length,1);
    const size = datasetId => state.inventory.datasets.find(item => item.id === datasetId)?.case_count ?? 0;
    const armCount = 2 * body.repeats * (variants * (size(body.dataset) + size(body.selection)) + size(body.holdout));
    const agents = state.workflow.discovery.agents;
    const included = new Set([state.agent]);
    if (body.scope === 'downstream') {
      let changed;
      do {
        changed = false;
        for (const edge of state.workflow.discovery.edges ?? []) {
          if (included.has(edge.from) && !included.has(edge.to)) {
            included.add(edge.to);
            changed = true;
          }
        }
      } while (changed);
    }
    const calls = body.scope === 'prompt' ? 1 : agents.filter(agent => body.scope === 'workflow' || included.has(agent.id))
      .flatMap(agent => agent.calls).reduce((sum,call) => sum + (call.visits ?? 1),0);
    node.textContent = `${variants} variants · up to ${armCount} paired arms · ${armCount * calls} model calls reserved`;
  } catch {
    node.textContent = 'Enter valid dimensions and objectives to see the reservation.';
  }
}

function redrawComponent(model) {
  if (modal !== model || !model.current() || !dialog.open || model.controller.signal.aborted) return;
  renderDialog(dialog,model,state);
  dialog.scrollTop = 0;
  const title = field('dialog-title');
  title.tabIndex = -1;
  title.focus({preventScroll:true});
}

async function inspectComponent(id) {
  invalidate();
  showModel(componentSession(state,id));
  const model = modal;
  try {
    await loadComponent(model);
  } catch (error) {
    model.failure = compactError(error);
  }
  redrawComponent(model);
}

async function submitModel(model) {
  switch (model.type) {
    case 'component': {
      let saved;
      try {
        saved = await submitComponent(model,field('component-edit')?.value);
      } catch (error) {
        if (modal !== model || !model.current()) return;
        if ([401,403,404,409,503].includes(error.status)) {
          // Do not leave source, approval or retry state accessible after an
          // authorization loss, expired placement or an obsolete branch pin.
          showModel({type:'component',component:model.component,
            failure:compactError(error) + ' Close this dialog and refresh the workspace.'},{retainFocus:true});
          model.controller.abort();
          return;
        }
        throw error;
      }
      if (modal !== model || !model.current() || !dialog.open) return;
      if (!saved) {
        redrawComponent(model);
        return;
      }
      remember('versions',saved);
      remember('branches',saved.branch);
      setVersion(saved,saved.branch);
      state.diff = null;
      state.run = null;
      // Open the field that actually changed, even for a transitive include.
      const [agent,call,dimension] = model.preview.changes[0].path.split('/').slice(1);
      if (agent && call && Object.hasOwn(dimensions,dimension)) {
        Object.assign(state,{agent,call,dimension,visit:1});
        if (state.boundary === 'sample' && agent !== 'analysis') state.boundary = '';
      }
      closeModel();
      routeTo('playground',true);
      announce('Component saved on ' + saved.branch.id + '. Releases are unchanged.');
      break;
    }
    case 'connect': {
      const project = dvalue('connection-project').trim();
      if (!project) throw new Error('Enter a project ID.');
      const token = dvalue('connection-token').trim();
      closeModel();
      state.connection = {project,token};
      state.operations = null;
      state.operationsError = '';
      state.operationsLoading = false;
      state.base = '';
      state.branch = '';
      state.branchGeneration = 0;
      state.agent = '';
      state.call = '';
      state.entryText = '{}';
      state.query = 'battery storage';
      state.boundary = '';
      state.directText = '{}';
      state.baseline = '';
      state.singleVisit = false;
      state.visit = 1;
      const url = new URL(location.href);
      if (project === 'studio') url.searchParams.delete('project');
      else url.searchParams.set('project',project);
      history.replaceState(null,'',url);
      await loadWorkspace();
      break;
    }
    case 'import-workflow': {
      const parsed = readManifest(dvalue('workflow-manifest'));
      const manifest = parsed.manifest ?? parsed;
      const name = dvalue('workflow-name').trim() || parsed.name || manifest.id;
      const commit = dvalue('origin-commit').trim();
      const path = dvalue('origin-path').trim();
      const origin = commit || path ? {kind:'git',commit,path} : parsed.origin;
      const result = await workspacePost(model,'/platform/workflows',{id:manifest.id,name,manifest,
        ...(parsed.context ? {context:parsed.context} : {}),...(origin ? {origin} : {})});
      closeModel();
      routeTo('playground');
      await loadWorkspace(result.id);
      announce('Workflow registered.');
      break;
    }
    case 'import-observations': {
      const events = readJson(dvalue('observation-events'),'Observation events');
      await idempotent(model,'observations',{events:events.events ?? events});
      closeModel();
      try {
        await refresh();
      } catch (error) {
        state.error = 'Observations imported. ' + compactError(error);
      }
      render();
      announce('Observation metadata imported.');
      break;
    }
    case 'import-dataset': {
      const dataset = await idempotent(model,'datasets',{
        name:dvalue('dataset-name').trim(),split:dvalue('dataset-split'),
        cases:readJson(dvalue('dataset-cases'),'Dataset cases'),
      });
      if (dataset.split === 'holdout') delete dataset.cases;
      remember('datasets',dataset);
      if (model.study && dataset.split !== 'holdout') {
        render();
        showModel({...model.study,dataset:dataset.id},{retainFocus:true});
        announce('Dataset saved. Study setup is ready.');
        return;
      }
      closeModel();
      render();
      announce('Dataset version saved.');
      break;
    }
    case 'regression-case': {
      const checks = readJson(dvalue('regression-checks'),'Output checks');
      if (!Array.isArray(checks) || !checks.length) throw new Error('Write at least one expected output check.');
      const dataset = await idempotent(model,'datasets',{
        name:dvalue('dataset-name').trim(),split:'development',
        cases:[{id:dvalue('regression-id').trim(),run:model.run,checks}],
      });
      remember('datasets',dataset);
      closeModel();
      routeTo('datasets',true);
      announce('Regression case saved.');
      break;
    }
    case 'save-version': {
      const id = dvalue('save-branch');
      const branch = state.inventory.branches?.find(item => item.id === id);
      const generation = branch && (branch.id === state.branch ? state.branchGeneration : branch.generation);
      const result = await idempotent(model,'versions',{parent_version:state.base,context:state.draft,
        ...(branch ? {branch:branch.id,expected_generation:generation} : {})},generation);
      remember('versions',result);
      if (result.branch) remember('branches',result.branch);
      setVersion(result,result.branch);
      closeModel();
      render();
      announce('Context version saved.');
      break;
    }
    case 'new-branch': {
      const result = await idempotent(model,'branches',{name:dvalue('branch-name').trim(),version:dvalue('fork-version')});
      remember('branches',result);
      closeModel();
      render();
      announce('Branch created.');
      break;
    }
    case 'merge': {
      const branch = state.inventory.branches.find(item => item.id === dvalue('merge-branch'));
      const body = {branch:branch.id,source:dvalue('merge-source'),base:dvalue('merge-base'),
        expected_generation:branch.generation};
      const previewResult = await idempotent(model,'merge',{...body,preview:true},branch.generation);
      showModel({type:'merge-confirm',request:body,preview:previewResult},{retainFocus:true});
      break;
    }
    case 'merge-confirm': {
      const result = await idempotent(model,'merge',{...model.request,preview:false},model.request.expected_generation);
      remember('versions',result);
      remember('branches',result.branch);
      closeModel();
      render();
      announce('Branch merged.');
      break;
    }
    case 'compare': {
      const resource = state.route === 'runs' ? 'runs' : 'versions';
      const before = dvalue('diff-before');
      const after = dvalue('diff-after');
      if (before === after) throw new Error('Choose two distinct records to compare.');
      state.diff = await idempotent(model,'diff',{resource,before,after});
      if (resource === 'runs') state.runView = null;
      closeModel();
      render();
      announce('Comparison ready.');
      break;
    }
    case 'plan': {
      const result = await queued(model,'runs',{plan:model.plan.id,expected_plan_digest:model.plan.plan_digest});
      if (modal !== model) return;
      remember('runs',result);
      state.run = result;
      state.guidedResult = model.guided;
      state.resultScope = model.plan.scope;
      state.resultEpoch = state.epoch;
      closeModel();
      render();
      reveal(model.guided && result.baseline ? '#comparison-result' : '#run-result');
      announce('Run ' + result.status + '.');
      break;
    }
    case 'study': {
      const result = await queued(model,model.operation,studyBody());
      if (modal !== model) return;
      remember('experiments',result);
      state.experiment = result;
      const next = await refreshInventory(state.workflow,state.connection).catch(() => null);
      if (modal !== model) return;
      if (next) state.inventory = next;
      closeModel();
      routeTo('experiments');
      reveal('#experiment-result');
      announce('Experiment completed.');
      break;
    }
    case 'review':
    case 'signoff': {
      const signoff = model.type === 'signoff';
      const environment = dvalue('review-env');
      const generation = model.generations[environment] ?? 0;
      const body = {experiment:dvalue('review-experiment'),environment,
        decision:dvalue('review-decision'),expected_generation:generation};
      if (!signoff) body.notes = dvalue('review-notes');
      if (signoff) body.duty = dvalue('signoff-duty');
      if (state.inventory.governance && (signoff || body.decision === 'approve')) {
        const exact = dvalue('release-signed-plan');
        const plan = exact
          ? state.inventory.signoffs.find(item => item.id === exact)?.plan
          : Object.fromEntries(releasePlanFields.map(([key]) => [key,dvalue('release-' + key).trim()]).filter(([,value]) => value));
        if (plan && Object.keys(plan).length) body.plan = plan;
      }
      const resource = signoff ? 'signoffs' : 'reviews';
      remember(resource,await idempotent(model,resource,body,generation));
      closeModel();
      routeTo('releases');
      announce(signoff ? 'Signoff recorded.' : 'Review recorded.');
      break;
    }
    case 'followup': {
      remember('followups',await idempotent(model,'followups',{
        incident_id:model.value,notes:dvalue('followup-notes').trim(),
      }));
      closeModel();
      routeTo('releases');
      announce('Incident follow-up recorded.');
      break;
    }
    case 'transition': {
      const environment = model.environment;
      const action = model.value;
      const generation = model.generations[environment] ?? 0;
      const body = {environment,expected_generation:generation,action};
      if (action === 'rollback') {
        if (dvalue('transition-version')) body.version = dvalue('transition-version');
        if (state.inventory.governance) Object.assign(body,emergencyObservation());
      } else {
        body.review = dvalue('transition-review');
        if (action === 'canary') body.percent = dnumber('transition-percent');
      }
      remember('environments',await idempotent(model,'transitions',body,generation));
      closeModel();
      try {
        await refresh();
      } catch (error) {
        state.error = 'Transition recorded. ' + compactError(error);
      }
      render();
      announce('Environment transition recorded.');
      break;
    }
    case 'revoke': {
      const environment = model.environment;
      const generation = model.generations[environment] ?? 0;
      const response = await idempotent(model,'revoke',{environment,expected_generation:generation,
        version:dvalue('revoke-version'),reason:dvalue('revoke-reason').trim(),
        ...(state.inventory.governance ? emergencyObservation() : {})},generation);
      remember('environments',response.state);
      remember('revocations',response);
      closeModel();
      try {
        await refresh();
      } catch (error) {
        state.error = 'Revocation recorded. ' + compactError(error);
      }
      render();
      announce('Version revoked for the environment.');
      break;
    }
    case 'resolve': {
      const cohort = dvalue('resolve-cohort').trim();
      const result = await idempotent(model,'resolve',{environment:dvalue('resolve-env'),
        ...(cohort ? {cohort_key:cohort} : {})});
      showModel({type:'resolved',result},{retainFocus:true});
      break;
    }
    case 'discard': {
      closeModel();
      // closeModel aborts this model, so the submit handler would drop a failure here.
      try {
        await model.next();
      } catch (error) {
        errorInWorkspace(error);
      }
      break;
    }
  }
}

function emergencyObservation() {
  return {incident:dvalue('incident-reference').trim(),health:{
    observed_at:dnumber('health-observed-at'), error_rate:dnumber('health-error-rate'),
    latency_ms:dnumber('health-latency-ms'),
  }};
}

dialog.addEventListener('submit',async event => {
  event.preventDefault();
  const model = modal;
  if (!model || model.busy || model.readingFile) return;
  model.busy = true;
  field('dialog-error').hidden = true;
  notifyOperation('Working…');
  const controls = [...dialog.querySelectorAll('button, select, input, textarea')].filter(node => !node.disabled);
  // Read form values from enabled controls for the operation, then lock the UI while it runs.
  try {
    const operation = submitModel(model);
    for (const control of controls) control.disabled = true;
    await operation;
  } catch (error) {
    if (model.controller.signal.aborted) return;
    if (modal?.serial === model.serial) errorModal(error);
    else {
      state.error = compactError(error);
      render();
    }
  } finally {
    for (const control of controls) control.disabled = false;
    model.busy = false;
    if (modal?.serial === model.serial) notifyOperation('');
  }
});

dialog.addEventListener('cancel',event => {
  if (modal?.busy && !modal.queued) event.preventDefault();
  else if (modal?.queued) {
    event.preventDefault();
    closeModel();
  }
});

dialog.addEventListener('click',event => {
  const target = event.target.closest('[data-action]');
  if (!target || (modal?.busy && !(modal.queued && ['close-dialog','cancel-job'].includes(target.dataset.action)))) return;
  switch (target.dataset.action) {
    case 'close-dialog':
      closeModel();
      break;
    case 'component-back':
      if (modal?.type === 'component' && modal.preview) {
        modal.preview = null;
        redrawComponent(modal);
        field('component-edit')?.focus();
      }
      break;
    case 'cancel-job':
      if (modal?.queued && !target.hidden) void cancelQueued(modal, target);
      break;
    case 'create-study-dataset':
      try {
        const {operation, dimension, fromPlayground} = modal;
        showModel({type:'import-dataset',case:studyDatasetCase(),
          study:{type:'study',operation,dimension,fromPlayground}},{retainFocus:true});
      } catch (error) {
        errorModal(error);
      }
      break;
    case 'add-dimension': {
      const container = field('study-dimensions');
      const used = new Set([...container.querySelectorAll('[data-search-path]')].map(select => select.value));
      const paths = [...container.querySelectorAll('[data-search-path] option')].map(option => option.value);
      const available = paths.find(path => !used.has(path)) ?? '/' + [state.agent,state.call,state.dimension].join('/');
      const index = studyIndex++;
      container.insertAdjacentHTML('beforeend',dimensionRow(state,index,available));
      field('study-path-' + index)?.focus();
      reservation();
      break;
    }
    case 'add-objective': {
      const container = field('study-objectives');
      const used = new Set([...container.querySelectorAll('[data-objective-metric]')].map(select => select.value));
      const next = ['quality','latency_ms','tokens','cost_usd'].find(metric => !used.has(metric));
      if (!next) return;
      const index = studyIndex++;
      container.insertAdjacentHTML('beforeend',objectiveRow(index,next,next === 'quality' ? 'maximize' : 'minimize'));
      field('objective-metric-' + index)?.focus();
      reservation();
      break;
    }
    case 'remove-study-row': {
      const row = target.closest('.study-row');
      const parent = row.parentElement;
      row.remove();
      parent.closest('.compound')?.querySelector('header button')?.focus();
      reservation();
      break;
    }
  }
});

dialog.addEventListener('input',event => {
  if (modal?.type === 'study') reservation();
  if (modal?.type === 'import-workflow' && event.target.id === 'workflow-manifest') {
    field('workflow-file').value = '';
    dialog.querySelector('[type="submit"]').disabled = !event.target.value.trim();
  }
  if (modal?.type === 'component' && event.target.id === 'component-edit') modal.edited = true;
});
dialog.addEventListener('change',async event => {
  const node = event.target;
  if (node.matches('[data-search-path]')) {
    node.closest('[data-dimension-row]').querySelector('[data-search-values]').value = defaultStudyValues(state,node.value);
    reservation();
  } else if (node.id === 'review-env' || node.id === 'review-experiment') {
    field('review-summary').innerHTML = evidenceSummary(state,dvalue('review-experiment'));
    field('review-generation').textContent = modal.generations[dvalue('review-env')] ?? 0;
    const select = field('release-signed-plan');
    if (select) {
      const previous = select.value;
      const choices = releasePlanChoices(state,dvalue('review-experiment'),dvalue('review-env'),Number(field('review-generation').textContent));
      select.replaceChildren(...choices.map(([id,label]) => new Option(label,id,false,id === previous)));
    }
  } else if (node.id === 'workflow-file') {
    const model = modal;
    const editor = field('workflow-manifest');
    const submit = dialog.querySelector('[type="submit"]');
    const file = node.files?.[0];
    const token = Symbol();
    model.readingFile = token;
    submit.disabled = true;
    editor.value = '';
    editor.disabled = true;
    field('dialog-error').hidden = true;
    try {
      if (!file) return;
      if (file.size > 4 * 1024 * 1024) throw new Error('The JSON file exceeds the 4 MiB import limit.');
      const text = await file.text();
      if (model !== modal || model.readingFile !== token) return;
      readManifest(text);
      editor.value = text;
      submit.disabled = false;
    } catch (error) {
      if (model === modal && model.readingFile === token) {
        node.value = '';
        errorModal(error);
      }
    } finally {
      if (model === modal && model.readingFile === token) {
        model.readingFile = null;
        editor.disabled = false;
      }
    }
  } else if (node.type === 'file' && node.files?.[0]) {
    const model = modal;
    try {
      if (node.files[0].size > 4 * 1024 * 1024) throw new Error('The JSON file exceeds the 4 MiB import limit.');
      const text = await node.files[0].text();
      if (modal !== model) return;
      const source = readJson(text,'Import file');
      if (node.id === 'observation-file') field('observation-events').value = JSON.stringify(source,null,2);
      else {
        if (source.name) field('dataset-name').value = source.name;
        if (source.split) field('dataset-split').value = source.split;
        field('dataset-cases').value = JSON.stringify(source.cases ?? source,null,2);
      }
    } catch (error) {
      if (model === modal) errorModal(error);
    }
  }
});

async function loadVersion(id, branchId) {
  return changeDraftChoice(async () => {
    invalidate();
    const token = state.epoch;
    const branch = branchId ? await fetchItem('branches',branchId) : null;
    if (!active(token)) return;
    const version = await fetchItem('versions',branch?.version ?? id);
    if (!active(token)) return;
    setVersion(version,branch);
    invalidate();
    routeTo('playground',true);
    announce(branch ? 'Branch opened.' : 'Version opened.');
  });
}

function editSource(callId, side, dimension) {
  const run = state.runView;
  const arm = side === 'baseline' ? 'baseline' : 'candidate';
  const call = run?.[arm]?.calls?.find(item => item.id === callId);
  const versionId = run?.[arm + '_version'];
  if (!call || !versionId || !Object.hasOwn(dimensions,dimension)) return;
  return changeDraftChoice(async () => {
    invalidate();
    const token = state.epoch;
    const scoped = arm === 'candidate' && typeof call.targeted === 'boolean';
    const plan = scoped ? await fetchItem('plans',run.plan) : null;
    if (!active(token)) return;
    const version = await fetchItem('versions',scoped ? plan.edit_scope.base : versionId);
    if (!active(token)) return;
    const draft = scoped && call.targeted ? await fetchItem('versions',versionId) : null;
    if (!active(token)) return;
    setVersion(version);
    if (draft) {
      state.draft = structuredClone(draft.context);
      state.dirty = true;
      state.singleVisit = true;
    }
    state.agent = call.agent;
    state.call = call.call;
    state.dimension = dimension;
    state.visit = call.visit ?? 1;
    if (state.boundary === 'sample' && state.agent !== 'analysis') state.boundary = '';
    routeTo('playground');
    reveal('#dimension-title');
    announce('Recorded context source opened.');
  });
}

async function openRun(id) {
  invalidate();
  const token = state.epoch;
  const result = await fetchItem('runs',id);
  if (!active(token)) return;
  state.runView = result;
  state.diff = null;
  routeTo('runs');
  reveal('#run-result');
}

async function openStudy(id) {
  invalidate();
  const token = state.epoch;
  const result = await fetchItem('experiments',id);
  if (!active(token)) return;
  state.experiment = result;
  routeTo('experiments');
  reveal('#experiment-result');
}

async function useBoundary(id) {
  invalidate();
  const token = state.epoch;
  const run = await fetchItem('runs',id);
  const plan = await fetchItem('plans',run.plan);
  if (!active(token)) return;
  if (plan.scope !== 'workflow' || run.status !== 'completed') throw new Error('Select a completed full workflow run.');
  state.boundary = run.id;
  remember('plans',plan);
  remember('runs',run);
  if (state.simpleEntry) state.query = plan.input.query;
  else state.entryText = JSON.stringify(plan.input,null,2);
  routeTo('playground');
  const options = root.querySelector('[data-panel="execution"]');
  if (options) options.open = true;
  reveal('#boundary');
  announce('Boundary and matching workflow input selected.');
}

function selectAgent(id) {
  const agent = state.workflow.discovery.agents.find(item => item.id === id);
  if (!agent || id === state.agent) return;
  syncDraft();
  if (state.singleVisit && state.dirty) throw new Error('Choose All visits before applying this draft to a different agent.');
  invalidate();
  state.agent = id;
  state.call = agent.calls[0]?.id ?? '';
  state.exampleUndo = null;
  state.bindingChoice = '';
  state.singleVisit = false;
  state.visit = 1;
  if (!demoSample(state) && state.boundary === 'sample') state.boundary = '';
  render();
}

async function action(target) {
  const {action, value} = target.dataset;
  switch (action) {
    case 'guided-scope':
      syncDraft();
      invalidate();
      state.guidedScope = value;
      render();
      break;
    case 'guided-compare':
      state.guidedScope = value;
      await preview(value,{guided:true,launcher:target});
      break;
    case 'example-edit': {
      syncDraft();
      if (state.dimension !== 'system_prompt' || !demoSample(state)) break;
      invalidate();
      const previous = state.draft[state.agent]?.[state.call]?.system_prompt ?? currentCall().context.system_prompt;
      const example = 'State the limitation first, then the evidence and finding.';
      const restore = state.exampleUndo;
      setField(restore?.prompt ?? (previous === example ? 'Summarize the finding, then qualify the evidence.' : example));
      state.exampleUndo = restore ? null : {prompt:previous};
      render();
      break;
    }
    case 'binding-refresh':
      await bindingAction();
      break;
    case 'binding-inspect':
      state.bindingUI.proposal = value;
      state.bindingUI.seat = '';
      state.bindingUI.error = '';
      state.bindingUI.message = '';
      render();
      reveal('#binding-proposal-detail');
      break;
    case 'dismiss':
      state.error = '';
      render();
      break;
    case 'menu':
    case 'menu-close':
      syncDraft();
      state.menu = action === 'menu' ? !state.menu : false;
      render(state.menu ? '#navigation nav a[aria-current="page"]' : '[data-action="menu"]');
      break;
    case 'refresh-operations':
      await refreshOperations();
      break;
    case 'reload':
      syncDraft();
      invalidate();
      if (state.workflow && !state.loading) {
        const connection = state.connection;
        const workflow = state.workflow;
        const stamp = state.epoch;
        const loading = state.loadEpoch;
        try {
          if (!await refresh({selectBranch:true})) return;
        } catch (error) {
          if (connection !== state.connection || workflow !== state.workflow ||
            loading !== state.loadEpoch || !active(stamp)) return;
          if (bindingAuthorityUnavailable(error)) {
            clearBindingInventory(state.inventory);
            state.bindingUI.proposal = '';
            state.bindingUI.seat = '';
            state.bindingUI.message = '';
            state.bindingChoice = '';
          }
          throw error;
        }
        render();
        announce('Workspace refreshed.');
      } else await loadWorkspace(state.requested);
      break;
    case 'agent':
      selectAgent(value);
      break;
    case 'dimension':
      syncDraft();
      invalidate();
      state.dimension = value;
      render();
      reveal('#dimension-title');
      break;
    case 'inherit':
      state.exampleUndo = null;
      setField(currentCall().context[state.dimension]);
      invalidate();
      render('#dimension-title');
      break;
    case 'add-row':
    case 'remove-row':
    case 'move-row': {
      const value = readEditor(state.dimension,field('dimension-fields'));
      setField(updateRows(state.dimension,value,action,Number(target.dataset.index),target.dataset.direction === 'later'));
      invalidate();
      render('[data-action="add-row"]');
      break;
    }
    case 'plan':
      await preview(value);
      break;
    case 'component':
      await inspectComponent(value);
      break;
    case 'component-example':
      await changeDraftChoice(() => showModel({type:'import-workflow',example:sharedExample(state.workflows)}));
      break;
    case 'load-version':
      await loadVersion(value);
      break;
    case 'load-branch':
      await loadVersion('',value);
      break;
    case 'open-run':
      syncDraft();
      await openRun(value);
      break;
    case 'edit-source':
      await editSource(value,target.dataset.side,target.dataset.dimension);
      break;
    case 'regression-case': {
      const run = state.runView;
      const plan = state.inventory.plans?.find(item => item.id === run?.plan);
      if (run?.id === value && run.status === 'completed' && plan?.scope === 'workflow') {
        showModel({type:'regression-case',run:run.id,input:plan.input});
      }
      break;
    }
    case 'use-boundary':
      syncDraft();
      await useBoundary(value);
      break;
    case 'open-study':
      await openStudy(value);
      break;
    case 'connect':
      await changeDraftChoice(() => state.connection.federated ? signOut(state.connection) : showModel({type:'connect'}));
      break;
    case 'study':
      if (state.singleVisit) throw new Error('Studies apply a version to every visit. Select all visits before creating a study.');
      syncDraft();
      showModel({type:'study',operation:value,dimension:`/${state.agent}/${state.call}/${state.dimension}`,
        fromPlayground:state.route === 'playground'});
      break;
    case 'import-workflow':
    case 'import-dataset':
    case 'import-observations':
    case 'save-version':
    case 'new-branch':
    case 'merge':
    case 'compare':
    case 'review':
    case 'signoff':
    case 'followup':
    case 'transition':
    case 'revoke':
    case 'resolve':
      if (action === 'save-version' && state.singleVisit) throw new Error('Versions apply to every visit. Select all visits before saving this draft.');
      syncDraft();
      showModel({type:action,value,operation:value,environment:target.dataset.environment});
      break;
  }
}

function errorInWorkspace(error) {
  state.error = compactError(error);
  // Preserve invalid input in the active field editor instead of replacing it.
  if (state.editorDirty) {
    let notice = root.querySelector('main > .notice.error');
    if (!notice) {
      notice = document.createElement('div');
      notice.className = 'notice error';
      notice.role = 'alert';
      field('workspace').prepend(notice);
    }
    notice.textContent = state.error;
  } else render();
}

root.addEventListener('click',async event => {
  const anchor = event.target.closest('a[href^="#"]');
  const next = anchor?.getAttribute('href')?.slice(1);
  if (Object.hasOwn(tabs,next)) {
    event.preventDefault();
    try {
      syncDraft();
      routeTo(next,true);
    } catch (error) {
      errorInWorkspace(error);
    }
    return;
  }
  const target = event.target.closest('[data-action]');
  if (!target || target.disabled) return;
  // Preserve a message during explicit refresh, but clear earlier recoverable errors on new actions.
  if (target.dataset.action !== 'dismiss') state.error = '';
  try {
    await action(target);
  } catch (error) {
    errorInWorkspace(error);
  }
});

root.addEventListener('toggle', event => {
  const panel = event.target;
  if (panel.isConnected && panel.matches('details[data-panel]')) state.panels[panel.dataset.panel] = panel.open;
},true);

root.addEventListener('input',event => {
  const node = event.target;
  rememberBindingField(state.bindingUI,node);
  if (node.closest('#dimension-fields') && node.matches('[data-field]')) {
    if (state.dimension === 'system_prompt' && state.exampleUndo) {
      state.exampleUndo = null;
      const example = root.querySelector('[data-action="example-edit"]');
      if (example?.lastChild) example.lastChild.textContent = 'Try an example edit';
    }
    invalidate();
    state.editorDirty = true;
    field('draft-state').innerHTML = badge('Unsaved draft','draft');
    field('field-source').innerHTML = badge('Edited','draft');
    root.querySelector('[data-action="inherit"]').disabled = false;
    const notice = root.querySelector('main > .notice.error');
    if (notice) {
      state.error = '';
      notice.remove();
    }
  }
  if (['query','entry','budget','visit','direct-text'].includes(node.id)) {
    invalidate();
    if (node.id === 'query') state.query = node.value;
    if (node.id === 'entry') state.entryText = node.value;
    if (node.id === 'budget') state.budget = node.valueAsNumber;
    if (node.id === 'visit') state.visit = node.valueAsNumber;
    if (node.id === 'direct-text') state.directText = node.value;
  }
});

root.addEventListener('change',async event => {
  const node = event.target;
  rememberBindingField(state.bindingUI,node);
  try {
    switch (node.id) {
      case 'workflow-picker': {
        const id = node.value;
        if (id === state.workflow?.id) break;
        await changeDraftChoice(() => loadWorkspace(id));
        if (state.workflow) node.value = state.workflow.id;
        break;
      }
      case 'agent-picker':
        selectAgent(node.value);
        break;
      case 'selected-call':
        syncDraft();
        if (state.singleVisit && state.dirty) throw new Error('Choose All visits before switching calls with this draft.');
        invalidate();
        state.call = node.value;
        state.exampleUndo = null;
        if (!demoSample(state) && state.boundary === 'sample') state.boundary = '';
        state.bindingChoice = '';
        state.singleVisit = false;
        state.visit = 1;
        render();
        break;
      case 'prompt-binding':
        invalidate();
        state.bindingChoice = node.value;
        break;
      case 'edit-visits':
        invalidate();
        state.singleVisit = node.value === 'one';
        break;
      case 'baseline':
        invalidate();
        state.baseline = node.value;
        break;
      case 'boundary':
        syncDraft();
        invalidate();
        state.boundary = node.value;
        if (node.value === 'direct' && state.directText === '{}') {
          const external = state.workflow.discovery.agents.find(agent => agent.id === state.agent).depends_on;
          state.directText = JSON.stringify(Object.fromEntries(external.map(id => [id,null])),null,2);
        }
        render();
        break;
    }
  } catch (error) {
    if (node.id === 'selected-call') node.value = state.call;
    if (node.id === 'agent-picker') node.value = state.agent;
    if (node.id === 'workflow-picker') node.value = state.workflow?.id ?? '';
    errorInWorkspace(error);
  }
});

root.addEventListener('submit',event => {
  if (!['binding-rename-form','binding-archive-form','binding-review-form'].includes(event.target.id)) return;
  event.preventDefault();
  for (const element of event.target.elements) rememberBindingField(state.bindingUI,element);
  void bindingAction(event.target,event.submitter);
});

root.addEventListener('keydown',event => {
  if (state.menu && event.key === 'Escape') {
    state.menu = false;
    render('[data-action="menu"]');
  }
});

window.addEventListener('popstate',() => {
  if (modal?.busy && !modal.queued) {
    history.pushState(null,'','#' + state.route);
    return;
  }
  try {
    syncDraft();
    if (dialog.open) closeModel();
    routeTo(routeFromLocation(),true);
  } catch (error) {
    history.replaceState(null,'','#' + state.route);
    errorInWorkspace(error);
  }
});

window.addEventListener('beforeunload',event => {
  if (!state.connection.ended && (state.editorDirty || state.dirty || modal?.type === 'component' && (modal.preview || modal.edited))) event.preventDefault();
});

loadWorkspace(params.get('workflow'));

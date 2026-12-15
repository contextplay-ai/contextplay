// Shared component editing is always pinned to the open immutable version.
import {icon} from './icons.js';
import {request} from './api.js';
import {area, badge, button, details, dimensions, escape, nameOf, pre, shortId} from './platform-fields.js';
import {card} from './platform-results.js';

export function sharedExample(workflows) {
  const used = new Set(workflows.map(item => item.id));
  let id = 'headline';
  for (let n = 2; used.has(id); n++) id = 'headline-' + n;
  return {
    format:1, id, entry_schema:{type:'object',properties:{topic:{type:'string',default:'Keyboard shortcuts'}},required:['topic']},
    output_agent:'writer',models:{offline:{provider:'offline',name:'offline-standard:1'}},
    fragments:{voice:'Write a short title.',wrapper:{$include:'voice'}},component_ids:{voice:'headline-style'},
    agents:[{id:'writer',calls:[{id:'title',context:{system_prompt:{$include:'wrapper'},
      user_prompt:'{{ entry.topic }}',model:{id:'offline'}},offline_output:'{{ context.system_prompt }} {{ context.user_prompt }}'}]}],
  };
}

function targets(item) {
  return Object.entries(item.bindings).map(([key,fields]) =>
    `<div><code>${escape(key)}</code> · ${fields.map(field => escape(dimensions[field]?.[0] ?? nameOf(field))).join(', ')}</div>`
  ).join('') || 'No registered calls';
}

export function componentPanel(state) {
  const entries = Object.entries(state.workflow.lock?.components ?? {});
  const branch = state.branch ? state.branch + ' · Generation ' + state.branchGeneration : 'Detached version';
  const description = entries.length
    ? `<div class="meta">${badge(branch,'draft')}<code>${escape(shortId(state.base))}</code></div>`
    : '<p>This workflow has no shared components. Import the offline headline example to try a shared instruction.</p>';
  const rows = entries.map(([id,item]) =>
    `<article class="item-row"><div><h3>${escape(id)}</h3><div class="hint">${targets(item)}</div></div>
    ${button('component','Inspect','arrow','',`data-value="${escape(id)}" aria-label="Inspect ${escape(id)}"`)}</article>`).join('');
  const hint = state.dirty ? 'Save or discard the open draft in Playground before revising a component.'
    : !state.branch ? 'Switch to a branch to save a revision.' : 'Inspect the current source and affected workflows before editing.';
  return card('Shared components', icon('layers',16),
    `<div class="card-body field-stack">${description}${entries.length ? `<p class="hint">${hint}</p><div class="rows">${rows}</div>` : ''}</div>`,
    button('component-example','Import example','upload','quiet'),'','component-panel');
}

// Capture the entire request origin once. A later workspace must never supply
// the token, path or generation for a request started in an earlier workspace.
export function componentSession(state, component) {
  const {connection,workflow,epoch,loadEpoch,base,branch,branchGeneration:generation,dirty} = state;
  const path = '/platform/workflows/' + encodeURIComponent(workflow.id);
  const current = () => state.connection === connection && !connection.ended && state.workflow === workflow &&
    state.epoch === epoch && state.loadEpoch === loadEpoch && state.route === 'versions' &&
    state.base === base && state.branch === branch && state.branchGeneration === generation &&
    state.dirty === dirty && !state.editorDirty;
  return {type:'component',component,connection,path,workflow:workflow.id,base,branch,generation,dirty,current};
}

export async function loadComponent(model) {
  const {connection,path,component,base,branch,controller} = model;
  const id = encodeURIComponent(component);
  const version = encodeURIComponent(base);
  const read = route => request(connection,route,{signal:controller.signal});
  const [state,impact,head] = await Promise.all([
    read(path + '/component-states/' + version),
    read('/platform/components/' + id + '/impact'),
    branch ? read(path + '/branches/' + encodeURIComponent(branch)) : null,
  ]);
  controller.signal.throwIfAborted();
  if (!model.current()) return;
  const entry = Object.hasOwn(state.components,component) && state.components[component];
  if (!entry || state.version !== base || impact.component !== component ||
      impact.scope !== 'visible_workflows' || !impact.items.some(item => item.id === model.workflow))
    throw new Error('Component registration changed. Refresh the workspace.');
  if (branch && (head.id !== branch || head.version !== base || head.generation !== model.generation))
    throw new Error('The branch changed. Refresh the workspace and inspect the new version.');
  const source = await read(path + '/component-sources/' + version + '/' + id);
  controller.signal.throwIfAborted();
  if (!model.current()) return;
  if (source.component !== component || source.version !== base || source.basis !== state.basis ||
      source.fragment !== entry.fragment || source.revision !== entry.revision || typeof source.source_json !== 'string')
    throw new Error('Component source does not match this version. Refresh the workspace.');
  const shadowed = Object.entries(entry.bindings).flatMap(([key,fields]) =>
    fields.filter(field => state.overrides[key]?.includes(field)).map(field => key + '/' + field));
  const value = JSON.parse(source.source_json);
  // Textareas normalize carriage returns. Fall back to raw JSON for such strings.
  const text = typeof value === 'string' && !/[\r\0]/.test(value);
  Object.assign(model,{entry,impact,shadowed,basis:source.basis,text,
    original:source.source_json,edit:text ? value : source.source_json});
}

function consumers(model) {
  const items = [...model.impact.items].sort((a,b) => Number(b.id === model.workflow) - Number(a.id === model.workflow));
  const rows = items.map(item => {
    const links = Object.entries(item.reverse_dependencies).flatMap(([child,parents]) =>
      parents.map(parent => escape(child) + ' → ' + escape(parent)));
    return `<article><div class="meta"><h3>${escape(item.id)}</h3><code>${escape(shortId(item.revision))}</code>
      ${item.id === model.workflow ? badge('This workflow','good') : ''}</div>
      ${targets(item)}${links.length ? '<p class="hint">Includes · ' + links.join(', ') + '</p>' : ''}
      <p class="hint">Affected agents · ${escape(item.downstream_agents.join(', ') || 'None')}</p></article>`;
  }).join('');
  return `<section class="component-impact"><h3>Visible registrations · ${items.length}</h3>
    <p class="hint">These revisions were pinned at registration. Each workflow adopts changes separately.</p>
    <div class="rows" tabindex="0" role="region" aria-label="Affected workflows">${rows}</div></section>`;
}

function changes(preview) {
  const fields = preview.changes;
  return `<section class="component-changes"><h3>Changes to ${fields.length} ${fields.length === 1 ? 'field' : 'fields'}</h3>
    ${fields.slice(0,24).map(change => `<article><code>${escape(change.path)}</code>
      <div class="control-pair">${['before','after'].map(side => `<div class="${side}"><h3>${nameOf(side)}</h3>
        ${Object.hasOwn(change,side) ? pre(change[side]) : '<p>Absent</p>'}</div>`).join('')}</div></article>`).join('')}
    ${fields.length > 24 ? '<p>Showing the first 24 changes. Review the complete diff below.</p>' : ''}
    ${details('Complete diff (JSON)',preview.changes_json,fields.length > 24)}</section>`;
}

export function componentForm(model) {
  const {branch,generation,component,entry,preview} = model;
  const title = preview ? 'Review component revision' : component;
  if (model.failure) return {title,body:`<p role="alert">${escape(model.failure)}</p>`};
  if (!entry) return {title,body:'<p role="status">Checking the branch and visible registrations…</p>'};
  const context = `<div class="meta">${badge(model.workflow)}${badge(branch ? branch + ' · Generation ' + generation : 'Detached version','draft')}</div>
    <p>Current revision <code>${escape(shortId(entry.revision))}</code> · ${model.basis === 'registration' ? 'Registration' : 'Saved component'} · Fragment <code>${escape(entry.fragment)}</code></p>`;
  if (preview) return {title,submit:'Save revision',body:context +
    `<p>Update <strong>${escape(component)}</strong> to <code>${escape(shortId(preview.revision))}</code> on <strong>${escape(branch)}</strong> only. All releases stay unchanged.</p>`
    + changes(preview) + details('Proposed source (JSON)',model.body.replacement_json)
    + details('Preview digest',preview.preview_digest) + button('component-back','Edit again','edit','quiet')};
  const locked = model.dirty || !branch || !Object.keys(entry.bindings).length;
  const warning = model.shadowed.length ? `<p class="notice">Manual overrides · ${escape(model.shadowed.join(', '))}. A change touching an overridden field will conflict.</p>` : '';
  const edit = locked ? '<p>To edit, open a clean branch with a bound component.</p>' + pre(model.edit)
    : area('component-edit',model.text ? 'Component text' : 'Component source (JSON)',model.edit,5,
      'Keep existing includes in place. Preview shows the effective changes.',!model.text,'autocomplete="off"');
  return {title,submit:locked ? null : 'Preview changes',body:context + consumers(model) + warning + edit};
}

export async function submitComponent(model, value) {
  if (!model.entry || !model.branch || model.dirty || !model.current() || !Object.keys(model.entry.bindings).length) return;
  const preview = !model.preview;
  if (preview) {
    model.edit = value;
    const raw = model.text ? JSON.stringify(value) : value;
    if (raw === model.original) throw new Error('Change the source before previewing.');
    // Structured JSON travels as source text. Rust validates keys and numeric limits.
    model.body = {component:model.component,branch:model.branch,expected_generation:model.generation,
      expected_revision:model.entry.revision,replacement_json:raw};
  }
  const body = preview ? {...model.body,preview} : {...model.body,preview,expected_preview:model.preview.preview_digest};
  const signature = JSON.stringify(body);
  if (model.last !== signature) {
    model.key = crypto.randomUUID();
    model.last = signature;
  }
  const result = await request(model.connection,model.path + '/component-revisions',{
    body,generation:model.generation,idempotencyKey:model.key,signal:model.controller.signal,
  });
  if (!model.current() || model.controller.signal.aborted) return;
  if (result.component !== model.component || result.branch !== model.branch ||
      result.generation !== model.generation + (preview ? 0 : 1))
    throw new Error('Unexpected receipt. Refresh the workspace before continuing.');
  if (preview) {
    if (!result.preview_digest || !result.changes?.length || typeof result.changes_json !== 'string')
      throw new Error('The service could not provide a complete preview.');
    model.preview = result;
    return;
  }
  const version = result.version;
  if (result.preview_digest !== model.preview.preview_digest || result.revision !== model.preview.revision ||
      version?.parent_version !== model.base || version.branch?.version !== version.id ||
      version.branch.id !== model.branch || version.branch.generation !== result.generation)
    throw new Error('The saved version could not be verified. Refresh the workspace.');
  return version;
}

// Validate before rewrapping a pasted manifest or a file as an import request.
// The built-in parser keeps only the last occurrence of a duplicate key.
export function readManifest(text) {
  let parsed;
  try {
    parsed = JSON.parse(text);
  } catch {
    throw new Error('Workflow manifest must contain valid JSON.');
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed))
    throw new Error('Workflow manifest must be a JSON object.');
  const objects = [];
  for (const [token, key] of text.matchAll(/"(?:\\.|[^"\\])*"(\s*:)?|[{}]|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?/g)) {
    if (token === '{') objects.push(new Set());
    else if (token === '}') objects.pop();
    else if (key) {
      const name = JSON.parse(token.slice(0,-key.length));
      const current = objects.at(-1);
      if (current.has(name)) throw new Error('Workflow manifest contains a duplicate object key.');
      current.add(name);
    } else if (!token.startsWith('"') && Math.abs(Number(token)) > Number.MAX_SAFE_INTEGER) {
      throw new Error('A workflow number exceeds the safe integer range.');
    }
  }
  return parsed;
}

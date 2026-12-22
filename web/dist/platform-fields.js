import {icon} from './icons.js';

export const escape = value => String(value ?? '').replace(/[&<>"']/g, character =>
  ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'})[character]);
export const nameOf = id => String(id ?? '').replace(/[_-]+/g, ' ').replace(/\b\w/g, letter => letter.toUpperCase());
// Ten characters end inside a UUID's second group, so keep only its first group.
export const shortId = id => String(id ?? '').replace(/^sha256:/, '').slice(0, 10).replace(/^([\da-f]{8})-.$|-$/, '$1');
export const json = value => JSON.stringify(value ?? null, null, 2);
export const pre = value => `<pre tabindex="0">${escape(typeof value === 'string' ? value : json(value))}</pre>`;
export const details = (label, value, open = false) =>
  `<details class="details"${open ? ' open' : ''}><summary>${escape(label)}</summary>${pre(value)}</details>`;
export const option = (id, label, selected) =>
  `<option value="${escape(id)}"${id === selected ? ' selected' : ''}>${escape(label)}</option>`;
export const select = (id, label, items, selected, hint = '', extra = '') =>
  `<div class="control"><label class="label" for="${id}">${label}</label><select id="${id}" ${hint ? `aria-describedby="${id}-hint"` : ''} ${extra}>${items.map(([value, text]) => option(value, text, selected)).join('')}</select>${hint ? `<small class="control-hint" id="${id}-hint">${hint}</small>` : ''}</div>`;
export const input = (id, label, value, spec = 'type="text"', hint = '') =>
  `<div class="control"><label class="label" for="${id}">${label}</label><input id="${id}" ${hint ? `aria-describedby="${id}-hint"` : ''} value="${escape(value)}" ${spec}>${hint ? `<small class="control-hint" id="${id}-hint">${hint}</small>` : ''}</div>`;
export const area = (id, label, value, rows = 4, hint = '', code = true, extra = '') =>
  `<div class="control"><label class="label" for="${id}">${label}</label><textarea id="${id}" ${hint ? `aria-describedby="${id}-hint"` : ''} class="${code ? 'code-editor' : ''}" rows="${rows}" spellcheck="false" ${extra}>\n${escape(value)}</textarea>${hint ? `<small class="control-hint" id="${id}-hint">${hint}</small>` : ''}</div>`;
export const button = (action, label, glyph, style = '', attrs = '') =>
  `<button type="button" class="btn ${style}" data-action="${action}" ${attrs}>${glyph ? icon(glyph, 15) : ''}${escape(label)}</button>`;
export const badge = (label, style = '') => `<span class="badge ${style}">${escape(label)}</span>`;
export const empty = (title, message, glyph = 'inbox') =>
  `<div class="empty">${icon(glyph, 20)}<strong>${escape(title)}</strong><p>${escape(message)}</p></div>`;

export function readJson(value, label) {
  try {
    return JSON.parse(value);
  } catch {
    throw new Error(label + ' must contain valid JSON.');
  }
}

export const dimensions = {
  system_prompt: ['System prompt', 'terminal', 'Instructions sent in the system role.'],
  user_prompt: ['User prompt', 'message', 'Template for the final user message. Use placeholders such as {{entry.query}} for typed values.'],
  few_shot: ['Few-shot', 'layers', 'Ordered examples rendered as user and assistant message pairs.'],
  rag: ['Retrieval', 'search', 'Set the lexical query, selection limits and eligible versioned chunks.'],
  memory: ['Memory', 'database', 'Versioned items made available to this invocation.'],
  tools: ['Tools', 'code', 'Edit descriptions and the JSON Schema for tool arguments. Effects are staged by the runtime.'],
  history: ['History', 'clock', 'Ordered conversation messages before the current turn.'],
  model: ['Model', 'sparkle', 'Registered provider profile, sampling and maximum output tokens.'],
  upstream: ['Upstream', 'branch', 'Override named predecessor outputs for this call. The original outputs remain visible in the run.'],
  output_schema: ['Output schema', 'check', 'Draft 2020-12 JSON Schema for the call response. Use null for an unconstrained response.'],
  context_window: ['Context window', 'dashboard', 'Allocate the context budget and choose which optional sources may be dropped first.'],
};

const defaults = {
  system_prompt: '', user_prompt: '', few_shot: [], rag: {query:'', top_k:0, min_score:0, chunks:[]},
  memory: [], tools: [], history: [], model: {id:'', temperature:0, top_p:1, seed:0, max_output_tokens:128},
  upstream: {}, output_schema: null,
  context_window: {max_tokens:16384, truncate:'drop', drop_order:['rag','memory','history','few_shot']},
};

const rowDefaults = {
  few_shot: {user:'', assistant:''},
  rag: {id:'chunk', document:'document', version:'v1', text:''},
  memory: {key:'note', version:'v1', text:''},
  tools: {name:'tool', description:'', parameters:{type:'object', properties:{}}},
  history: {role:'user', content:''},
};

const number = (id, label, value, min, max, step = '1') =>
  input(id, label, value, `type="number" min="${min}" max="${max}" step="${step}" data-field required`);
const text = (id, label, value, hint) => input(id, label, value, 'data-field', hint);
const editArea = (id, label, value, rows = 3, hint = '', code = false) =>
  area(id, label, value, rows, hint, code, 'data-field');

function rowEditor(dimension, item, index) {
  const id = suffix => `field-${index}-${suffix}`;
  switch (dimension) {
    case 'few_shot':
      return editArea(id('user'), 'User message', item.user) + editArea(id('assistant'), 'Assistant response', item.assistant);
    case 'rag':
      return `<div class="control-grid">${text(id('id'), 'Chunk ID', item.id)}${text(id('document'), 'Document ID', item.document)}${text(id('version'), 'Version', item.version)}</div>` +
        editArea(id('text'), 'Chunk text', item.text);
    case 'memory':
      return `<div class="control-pair">${text(id('key'), 'Key', item.key)}${text(id('version'), 'Version', item.version)}</div>` +
        editArea(id('text'), 'Memory text', item.text);
    case 'tools':
      return text(id('name'), 'Name', item.name) + editArea(id('description'), 'Description', item.description) +
        editArea(id('parameters'), 'Argument JSON Schema', json(item.parameters), 5, '', true);
    case 'history':
      return `<div class="control-grid">${select(id('role'), 'Role', ['user','assistant','system','tool'].map(role => [role, nameOf(role)]), item.role, '', 'data-field')}${text(id('name'), 'Name (optional)', item.name)}${text(id('tool_call_id'), 'Tool call ID (optional)', item.tool_call_id)}</div>` +
        editArea(id('content'), 'Content (JSON string or parts array)', json(item.content), 4, '', true);
  }
}

function listEditor(dimension, list) {
  const singular = {few_shot:'example', rag:'chunk', memory:'memory item', tools:'tool', history:'message'}[dimension];
  return `<div class="field-stack">${list.length ? list.map((item, index) => `<section class="compound"><header><h3>${nameOf(singular)} ${index + 1}</h3><div class="actions">${button('move-row','Earlier','', 'quiet', `data-index="${index}" aria-label="Move ${singular} ${index + 1} earlier"${index === 0 ? ' disabled' : ''}`)}${button('move-row','Later','', 'quiet', `data-index="${index}" data-direction="later" aria-label="Move ${singular} ${index + 1} later"${index === list.length - 1 ? ' disabled' : ''}`)}${button('remove-row','Remove','close','danger', `data-index="${index}" aria-label="Remove ${singular} ${index + 1}"`)}</div></header><div class="field-stack">${rowEditor(dimension, item, index)}</div></section>`).join('') : `<p class="hint">No ${singular === 'memory item' ? 'memory items' : singular + 's'} configured.</p>`}<div>${button('add-row','Add ' + singular,'','quiet')}</div></div>`;
}

export function editor(dimension, value, models) {
  value = value === undefined ? defaults[dimension] : value;
  const [label, , hint] = dimensions[dimension];
  switch (dimension) {
    case 'system_prompt':
    case 'user_prompt':
      return editArea('dimension-value', label, value, 7, '', true);
    case 'few_shot':
    case 'memory':
    case 'tools':
    case 'history':
      return listEditor(dimension, value);
    case 'rag':
      return text('field-query', 'Query template', value.query) +
        `<div class="control-pair">${number('field-top_k', 'Top K chunks', value.top_k, 0, 32)}${number('field-min_score', 'Minimum lexical score', value.min_score, 0, Number.MAX_SAFE_INTEGER)}</div>` +
        listEditor(dimension, value.chunks);
    case 'model':
      return select('field-id', 'Model profile', Object.entries(models).map(([id, profile]) =>
        [id, `${nameOf(id)} · ${profile.name} (${profile.provider})`]), value.id, '', 'data-field') +
        `<div class="control-grid">${number('field-temperature', 'Temperature', value.temperature, 0, 2, 'any')}${number('field-top_p', 'Top P', value.top_p, 0, 1, 'any')}${number('field-seed', 'Seed', value.seed, 0, 2147483647)}${number('field-max_output_tokens', 'Output token limit', value.max_output_tokens, 1, 4096)}</div>`;
    case 'context_window':
      return `<div class="control-pair">${number('field-max_tokens', 'Maximum context tokens', value.max_tokens, 128, 131072)}${select('field-truncate', 'Overflow behavior', [['drop','Drop optional sources'],['reject','Reject the request']], value.truncate, '', 'data-field')}</div>` +
        text('field-drop_order', 'Drop order', value.drop_order.join(', '), 'Comma-separated keys: rag, memory, history, few_shot.');
    default:
      return editArea('dimension-value', label, json(value), 7, dimension === 'upstream' ? 'Use a JSON object keyed by predecessor agent ID.' : hint, true);
  }
}

export function readEditor(dimension, body) {
  const field = id => body.querySelector('#' + id);
  const text = id => field(id).value;
  const number = id => field(id).valueAsNumber;
  function rows(keys, decode = {}) {
    return [...body.querySelectorAll('.compound')].map((_, index) => Object.fromEntries(keys.map(key => {
      const id = `field-${index}-${key}`;
      const value = text(id);
      return [key, decode[key] ? decode[key](value) : value];
    }).filter(([, value]) => value !== undefined)));
  }
  const parse = label => value => readJson(value, label);
  const optional = value => value || undefined;
  for (const control of body.querySelectorAll('[data-field]')) {
    if (!control.reportValidity()) throw new Error('Check the highlighted context field.');
  }
  switch (dimension) {
    case 'system_prompt':
    case 'user_prompt':
      return text('dimension-value');
    case 'few_shot':
      return rows(['user','assistant']);
    case 'rag':
      return {query:text('field-query'), top_k:number('field-top_k'), min_score:number('field-min_score'),
        chunks:rows(['id','document','version','text'])};
    case 'memory':
      return rows(['key','version','text']);
    case 'tools':
      return rows(['name','description','parameters'], {parameters:parse('Tool parameters')});
    case 'history':
      return rows(['role','name','tool_call_id','content'], {content:parse('History content'), name:optional, tool_call_id:optional});
    case 'model':
      return {id:text('field-id'), ...Object.fromEntries(['temperature','top_p','seed','max_output_tokens'].map(key => [key, number('field-' + key)]))};
    case 'context_window':
      return {max_tokens:number('field-max_tokens'), truncate:text('field-truncate'),
        drop_order:text('field-drop_order').split(',').map(item => item.trim()).filter(Boolean)};
    default:
      return readJson(text('dimension-value'), dimensions[dimension][0]);
  }
}

export function updateRows(dimension, value, action, index, later) {
  const items = dimension === 'rag' ? value.chunks : value;
  switch (action) {
    case 'add-row': {
      const entry = structuredClone(rowDefaults[dimension]);
      const key = {rag:'id', memory:'key', tools:'name'}[dimension];
      if (key) {
        let suffix = 1;
        while (items.some(item => item[key] === entry[key] + '-' + suffix)) suffix++;
        entry[key] += '-' + suffix;
      }
      items.push(entry);
      break;
    }
    case 'remove-row':
      items.splice(index, 1);
      break;
    case 'move-row': {
      const [item] = items.splice(index, 1);
      items.splice(index + (later ? 1 : -1), 0, item);
      break;
    }
  }
  return value;
}

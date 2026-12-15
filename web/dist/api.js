import {signOut} from './auth.js';
export const instructions = {
  descriptive: 'Write a descriptive title.',
  short: 'Write a short title.',
  question: 'Write a question.',
};

export async function request(connection, path, {body, generation, signal, idempotencyKey} = {}) {
  const headers = new Headers({Accept: 'application/json'});
  if (connection.token) headers.set('Authorization', 'Bearer ' + connection.token);
  if (generation !== undefined) headers.set('If-Match', '"' + generation + '"');
  if (body !== undefined) {
    headers.set('Content-Type', 'application/json');
    headers.set('Idempotency-Key', idempotencyKey || crypto.randomUUID());
  }
  const result = await fetch('/v1/projects/' + encodeURIComponent(connection.project) + path, {
    method: body === undefined ? 'GET' : 'POST', headers, signal, redirect:'error',
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const payload = await result.json().catch(() => null);
  if (!result.ok) {
    if (result.status === 401 && connection.federated) signOut(connection);
    const error = new Error(payload?.message || payload?.detail?.message ||
      (typeof payload?.detail === 'string' ? payload.detail : null) ||
      'Request failed (' + result.status + ').');
    error.status = result.status;
    error.code = payload?.code || payload?.detail?.code;
    throw error;
  }
  if (payload === null) throw new Error('The service returned an unreadable response.');
  return payload;
}

export function sourceWasSent(invocation, source) {
  const prefix = source.toLowerCase() + ':';
  const messages = invocation?.request?.messages ?? [];
  return messages.slice(1,-1).some(message => message.role === 'user' &&
    typeof message.content === 'string' && message.content.toLowerCase().startsWith(prefix));
}

export function experimentInput(state, scope) {
  const input = {scope, compare: state.compare};
  if (scope === 'inspect') return {scope, invocation_id: state.selection, compare: false};
  input.instruction = state.instruction;
  input.include_audience = state.include;
  if (scope === 'workflow') {
    input.entry = {...state.entry};
    if (state.targetVisit) input.target_visit = state.targetVisit;
  }
  else if (state.inputMode === 'direct') input.inputs = {...state.inputs};
  else input.invocation_id = state.selection;
  return input;
}

export function replayScope(state) {
  if (state.inputMode === 'direct') return 'prompt';
  return state.include === state.recordedAudience ? 'call' : 'rebuild';
}

export function resultTitle(arm) {
  if (typeof arm?.result === 'string') return arm.result;
  return arm?.result?.title ?? '';
}

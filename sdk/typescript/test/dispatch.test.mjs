import {deepStrictEqual, equal, rejects, throws} from 'node:assert/strict';
import {generateKeyPairSync, randomUUID} from 'node:crypto';
import {mkdtemp, rm, writeFile} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import test from 'node:test';
import {DispatchLedger, DispatchError} from '@contextplay/sdk/dispatch';

const host = {config: '/operator/example.yaml', reconcileKeyEnv: 'CONTEXTPLAY_LOCAL_TEST_KEY',
  model: 'fixture:1', provider: 'loopback', endpoint: 'http://127.0.0.1:11/api/chat'};
const call = {runId: 'example', scope: 'prompt', arm: 'candidate', step: 'title',
  visit: 1, plan: {scope: 'prompt', compare: false}, maxInputTokens: 50, maxOutputTokens: 10};
const key = generateKeyPairSync('ed25519').publicKey.export({type: 'spki', format: 'der'}).subarray(-32);
process.env[host.reconcileKeyEnv] = key.toString('base64');

test('transport failure and malformed grants never invoke a provider', async t => {
  const dir = await mkdtemp(join(tmpdir(), 'cp-dispatch-'));
  t.after(() => rm(dir, {recursive: true, force: true}));
  throws(() => new DispatchLedger({...host, executable: 'authority'}), TypeError);
  const executable = join(dir, 'stub');
  const ledger = new DispatchLedger({...host, executable});
  const grant = {expires_at: Math.floor(Date.now() / 1000) + 500, fence: '1'.repeat(64), intent: randomUUID(), ok: true};
  let calls = 0;
  const send = async () => { calls++; return {value: 'forbidden', inputTokens: 1, outputTokens: 1}; };
  await rejects(ledger.invoke(call, {}, send), DispatchError);
  for (const output of ['{}', 'null', 'unreadable', '{"ok":true}', JSON.stringify({...grant, extra: true}),
    JSON.stringify({...grant, expires_at: 1}), JSON.stringify({...grant, intent: 'bad'}),
    JSON.stringify({...grant, fence: '1'}), JSON.stringify(grant).replace('"ok":true','"ok":false,"ok":true')]) {
    await writeFile(executable, "#!/bin/sh\n/bin/cat >/dev/null || exit 1\nprintf '%s\\n' '" + output + "'\n", {mode: 0o700});
    await rejects(ledger.invoke(call, {}, send), DispatchError);
  }
  equal(calls, 0);
});

test('cancellation before admission leaves no intent and exposes no result on lost settlement', async t => {
  const dir = await mkdtemp(join(tmpdir(), 'cp-dispatch-'));
  t.after(() => rm(dir, {recursive: true, force: true}));
  const executable = join(dir, 'stub');
  const ledger = new DispatchLedger({...host, executable});
  const abort = new AbortController();
  abort.abort();
  await rejects(ledger.invoke(call, {}, async () => { throw new Error(); }, abort.signal), {name: 'AbortError'});
  const grant = {expires_at: Math.floor(Date.now() / 1000) + 500, fence: '2'.repeat(64), intent: randomUUID(), ok: true};
  await writeFile(executable, "#!/bin/sh\n/bin/cat >/dev/null\nprintf '%s\\n' '" + JSON.stringify(grant) + "'\n", {mode: 0o700});
  const payload = {roles: ['prior']};
  let seen;
  const action = ledger.invoke(call, payload, async body => {
    seen = body;
    return {value: 'private result', inputTokens: 20, outputTokens: 4};
  });
  payload.roles[0] = 'mutated';
  await rejects(action, {code: 'DISPATCH_UNCERTAIN', uncertain: true});
  deepStrictEqual(seen, {roles: ['prior']});
});

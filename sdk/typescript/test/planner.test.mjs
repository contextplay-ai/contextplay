import { deepStrictEqual, rejects, throws } from 'node:assert';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { createRequire } from 'node:module';
import { tmpdir } from 'node:os';
import { test } from 'node:test';
import { planDecisionSync, PlannerUnavailable } from 'contextplay/planner';

const executable = process.env.CONTEXTPLAY_PLANNER_EXECUTABLE;
test('same Rust planner decisions across hosts', {
  skip: !executable && 'set CONTEXTPLAY_PLANNER_EXECUTABLE to a built Rust planner',
}, async () => {
  const cases = JSON.parse(await readFile(new URL('../../fixtures/planner.json', import.meta.url), 'utf8'));
  for (const entry of cases) {
    deepStrictEqual(planDecisionSync(entry.raw ? Buffer.from(entry.raw) : entry.input, executable),
      entry.expected, entry.name);
  }
  deepStrictEqual(planDecisionSync(Buffer.alloc(262_145), executable), {
    format: 'contextplay-plan-v1', ok: false, code: 'INVALID_INPUT',
  });
});

test('planner transport failure never becomes admission', () => {
  throws(() => planDecisionSync({}, join(tmpdir(), 'missing-contextplay-planner')), PlannerUnavailable);
  throws(() => planDecisionSync({}, 'planner-from-path'), TypeError);
});

test('malformed planner action lists fail closed', { skip: process.platform === 'win32' }, async () => {
  const outputs = JSON.parse(await readFile(
    new URL('../../fixtures/planner-invalid-responses.json', import.meta.url), 'utf8',
  ));
  const directory = await mkdtemp(join(tmpdir(), 'contextplay-planner-'));
  try {
    // A reply-only stub can exit before spawnSync finishes writing, turning
    // this protocol check into a transport failure. Exercise backpressure too.
    const input = { padding: 'x'.repeat(250_000) };
    for (const [index, output] of outputs.entries()) {
      const invalid = join(directory, 'invalid-' + index);
      await writeFile(invalid, `#!/bin/sh\n/bin/cat >/dev/null || exit 1\nprintf '%s\\n' '${JSON.stringify(output)}'\n`, { mode: 0o700 });
      throws(() => planDecisionSync(input, invalid), /incompatible decision/);
    }
    // An invalid UTF-8 byte inside an otherwise valid decision must not become U+FFFD.
    const bytes = join(directory, 'invalid-utf8');
    await writeFile(bytes, `#!/bin/sh\n/bin/cat >/dev/null || exit 1\nprintf '${JSON.stringify({
      format: 'contextplay-plan-v1', ok: true, inferences: 1, actions: [{kind: 'run_root', build: 'b@',
        patch: {binding: 'a', slot: 's', expected: 'e', value: 'v'}}],
    }).replace('@', '\\377')}\\n'\n`, { mode: 0o700 });
    throws(() => planDecisionSync(input, bytes), /incompatible decision/);
    // Repeated keys are ambiguous at every depth, including an escaped spelling of the same key.
    const patch = '{"binding":"a","slot":"s","expected":"e","value":"v"}';
    const accepted = `{"format":"contextplay-plan-v1","ok":true,"actions":[{"kind":"infer_one","patch":${patch}}],"inferences":1}`;
    const stub = join(directory, 'repeated');
    const reply = async (text) => {
      await writeFile(join(directory, 'reply.json'), text);
      await writeFile(stub, `#!/bin/sh\n/bin/cat >/dev/null || exit 1\n/bin/cat '${join(directory, 'reply.json')}'\n`, { mode: 0o700 });
      return planDecisionSync(input, stub);
    };
    // The same text in different objects or inside a string value is not a repeated key.
    deepStrictEqual((await reply(accepted.replace('"v"', JSON.stringify('{"value":1,"value":"\\"}')))).ok, true);
    for (const [from, to] of [
      ['"ok":true', '"ok":false,"ok":true'], ['"kind":"infer_one"', '"kind":"run_root","kind":"infer_one"'],
      ['"value":"v"', '"value":"w", "value" : "v"'], ['"value":"v"', '"v\\u0061lue":"w","value":"v"'],
      ['"value":"v"', '"value":"\\"","value":"v"'],
    ]) await rejects(reply(accepted.replace(from, to)), PlannerUnavailable);
    await rejects(reply('{"format":"contextplay-plan-v1","ok":false,"code":"STALE","code":"STALE"}'), PlannerUnavailable);
  } finally {
    await rm(directory, { recursive: true, force: true });
  }
});

const native = process.env.CONTEXTPLAY_PLANNER_NODE_NATIVE;
test('optional Node-API add-on accepts the Rust planner decisions', {
  skip: !native && 'set CONTEXTPLAY_PLANNER_NODE_NATIVE to the built add-on',
}, async () => {
  const { decide } = createRequire(import.meta.url)(native);
  const cases = JSON.parse(
    await readFile(new URL('../../fixtures/planner.json', import.meta.url), 'utf8'),
  );
  for (const entry of cases) {
    const payload = Buffer.from(entry.raw ?? JSON.stringify(entry.input));
    deepStrictEqual(JSON.parse(decide(payload)), entry.expected, entry.name);
  }
  deepStrictEqual(JSON.parse(decide(Buffer.alloc(262_145))), {
    format: 'contextplay-plan-v1', ok: false, code: 'INVALID_INPUT',
  });
});

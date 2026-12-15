import { deepStrictEqual, throws } from 'node:assert';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { createRequire } from 'node:module';
import { tmpdir } from 'node:os';
import { test } from 'node:test';
import { planDecisionSync, PlannerUnavailable } from '@contextplay/sdk/planner';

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

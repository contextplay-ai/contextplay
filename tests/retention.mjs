// Exercise collection using the real local CLI and a disposable SQLite registry.
import { strict as assert } from 'node:assert';
import { execFileSync, spawnSync } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { setTimeout } from 'node:timers/promises';

const directory = mkdtempSync(join(tmpdir(), 'contextplay-retention-'));
const config = join(directory, 'config.yaml');
const database = join(directory, 'registry.sqlite3');
const catalog = join(directory, 'research.yaml');
const catalogSource = readFileSync('workflows/research.yaml', 'utf8');
const binary = resolve(process.argv[2] ?? 'target/debug/contextplay');
const python = resolve('.venv/bin/python');
const env = { PATH: process.env.PATH, HOME: directory };
const fixture = readFileSync('config.yaml', 'utf8')
  .replace('database: .contextplay/studio.sqlite3', 'database: registry.sqlite3')
  .replace('research: workflows/research.yaml', 'research: research.yaml')
  .replace('executable: .venv/bin/python', 'executable: ' + JSON.stringify(python))
  .replace('pythonpath: sdk/python', 'pythonpath: ' + JSON.stringify(resolve('sdk/python')))
  .replace('seed_demo_invocation: true', 'seed_demo_invocation: false');

function configure(policy) {
  const text = policy
    ? fixture.replace('platform:', 'platform:\n  revision_retention: ' + JSON.stringify({
      workflows: ['research'],
      minimum_age_seconds: 1,
      grace_seconds: 1,
      max_scan_bytes: 4_194_304,
      holds: [],
      ...policy,
    }))
    : fixture;
  writeFileSync(config, text);
}

function cli(args, { body, key, code } = {}) {
  const options = key ? ['--key', key] : [];
  const result = spawnSync(binary, ['--config', config, ...options, 'platform', ...args], {
    cwd: directory,
    env,
    input: body === undefined ? undefined : JSON.stringify(body),
    encoding: 'utf8',
    maxBuffer: 4 * 1024 * 1024,
    timeout: 30_000,
  });
  assert.ifError(result.error);
  assert.equal(result.status, code ? 1 : 0, `${args.join(' ')} ${result.stderr} ${result.stdout}`);
  const decoded = JSON.parse(result.stdout || result.stderr);
  if (code) assert.equal(decoded.code, code, JSON.stringify(decoded));
  return decoded;
}

function sql(statement, parameters = []) {
  return JSON.parse(execFileSync(python, ['-c', `
import json
import sqlite3
import sys

with sqlite3.connect(sys.argv[1]) as db:
    rows = db.execute(sys.argv[2], json.loads(sys.argv[3])).fetchall()
    sys.stdout.write(json.dumps(rows))
`, database, statement, JSON.stringify(parameters)], { cwd: directory, env, encoding: 'utf8' }));
}

const bodyFor = name => ({ analysis: { analyze: { system_prompt: `Synthetic ${name}.` } } });
const save = (name, key = name, args = [], code) =>
  cli(['version', 'research', '-', ...args], { body: bodyFor(name), key, code });
const show = (version, code) => cli(['show', 'research', 'versions', version], { code });
const scan = (version, code, key, workflow = 'research') =>
  cli(['submit', workflow, 'revision-scan', '-'], { body: { version }, key, code });
const collect = (mark, code, key) => cli(['submit', 'research', 'revision-collect', '-'], {
  body: { version: mark.version, plan: mark.id, expected_digest: mark.fingerprint },
  key,
  code,
});

try {
  writeFileSync(catalog, catalogSource);
  configure();
  const legacy = save('legacy');
  const initial = cli(['show', 'research']).default_version;
  scan(legacy.id, 'POLICY_DENIED');

  configure({ workflows: [] });
  scan(legacy.id, 'POLICY_DENIED');
  configure({ grace_seconds: 3_600 });
  scan(initial, 'REVISION_IN_USE');
  scan(legacy.id, 'REVISION_IN_USE');
  assert.equal(save('legacy', 'duplicate-legacy').id, legacy.id);
  scan(legacy.id, 'REVISION_IN_USE');
  scan(legacy.id, 'POLICY_DENIED', undefined, 'outside-catalog');

  const graced = save('graced');
  const gracedMark = scan(graced.id);
  assert.equal(gracedMark.format, 'contextplay-revision-scan-v1');
  assert.equal(gracedMark.version, graced.id);
  assert.match(gracedMark.fingerprint, /^[a-f0-9]{64}$/);
  assert.ok(gracedMark.eligible_at > Date.now() / 1000);
  assert.deepEqual(scan(graced.id), gracedMark);
  collect(gracedMark, 'RETENTION_PENDING');

  configure({ grace_seconds: 3_600, holds: [graced.id] });
  scan(graced.id, 'REVISION_IN_USE');
  collect(gracedMark, 'REVISION_IN_USE');
  configure({ grace_seconds: 3_600, holds: [legacy.id] });
  collect(gracedMark, 'STALE_PLAN');
  configure({ grace_seconds: 3_600 });

  const branched = save('late-branch');
  const branchMark = scan(branched.id);
  cli(['branch', 'research', 'late-pin', branched.id]);
  collect(branchMark, 'REVISION_IN_USE');

  const parent = save('late-parent');
  const parentMark = scan(parent.id);
  const child = save('late-child', 'late-child', ['--parent', parent.id]);
  collect(parentMark, 'REVISION_IN_USE');
  assert.equal(show(child.id).parent_version, parent.id);

  const duplicate = save('duplicate');
  const duplicateMark = scan(duplicate.id);
  assert.equal(save('duplicate', 'duplicate-second').id, duplicate.id);
  collect(duplicateMark, 'STALE_PLAN');
  assert.notEqual(scan(duplicate.id).fingerprint, duplicateMark.fingerprint);
  sql("UPDATE platform_receipts SET response='null' WHERE key='duplicate-second'");
  scan(duplicate.id, 'REVISION_IN_USE');

  cli(['branch', 'research', 'merge-target', initial]);
  const mergeSource = save('merge-source');
  cli(['version', 'research', '-', '--branch', 'merge-target', '--generation', '1'], {
    body: { analysis: { analyze: { memory: [] } } },
  });
  const merged = cli(['submit', 'research', 'merge', '-'], {
    body: { branch: 'merge-target', source: mergeSource.id, base: initial, expected_generation: 2, preview: false },
  });
  assert.equal(merged.merge_parent, mergeSource.id);
  const terminal = cli(['plan', 'research', initial, '--scope', 'workflow', '--input', '-'],
    { body: { query: 'synthetic terminal example' } });
  const run = cli(['run', 'research', terminal.id]);
  assert.equal(run.status, 'completed');

  const collectible = save('collectible');
  const second = 'collectible-secondary';
  assert.equal(save('collectible', second).id, collectible.id);
  const marker = '0'.repeat(64);
  const putMetadata = (project, workflow, resource, raw) => sql(
    'INSERT INTO platform_objects(project,workflow,resource,id,value) VALUES(?,?,?,?,?)',
    [project, workflow, resource, marker, raw],
  );
  putMetadata('studio', 'other-scope', 'unknown_resource', '{');
  putMetadata('other-project', 'research', 'unknown_resource', '{');
  putMetadata('studio', 'research', 'unknown_resource', JSON.stringify({ id: marker }));
  scan(collectible.id, 'REVISION_IN_USE');
  sql("UPDATE platform_objects SET resource='runs',value='{' WHERE project='studio' AND workflow='research' AND id=?", [marker]);
  scan(collectible.id, 'REVISION_IN_USE');
  sql("DELETE FROM platform_objects WHERE project='studio' AND workflow='research' AND id=?", [marker]);
  const mergeRecord = sql(`SELECT value FROM platform_objects
    WHERE project='studio' AND workflow='research' AND resource='merges' AND id=?`, [merged.id])[0][0];
  sql(`UPDATE platform_objects SET value=? WHERE project='studio' AND workflow='research'
    AND resource='merges' AND id=?`, [JSON.stringify({ ...JSON.parse(mergeRecord), target: marker }), merged.id]);
  scan(collectible.id, 'REVISION_IN_USE');
  sql(`UPDATE platform_objects SET value=? WHERE project='studio' AND workflow='research'
    AND resource='merges' AND id=?`, [mergeRecord, merged.id]);

  sql(`INSERT INTO platform_receipts(project,actor,key,fingerprint,response,operation)
       VALUES ('studio','fixture','unscoped',?,'{}','versions')`, [marker]);
  scan(collectible.id, 'REVISION_IN_USE');
  sql("UPDATE platform_receipts SET response='null' WHERE key='unscoped'");

  configure({ max_scan_bytes: 1 });
  scan(collectible.id, 'BUDGET_EXCEEDED');
  configure({});
  const finalMark = scan(collectible.id);
  const replacementCatalog = catalogSource.replace('model_calls: 16', 'model_calls: 17');
  assert.notEqual(replacementCatalog, catalogSource);
  writeFileSync(catalog, replacementCatalog);
  scan(collectible.id, 'POLICY_DENIED');
  collect(finalMark, 'POLICY_DENIED');
  assert.equal(show(collectible.id).id, collectible.id);
  writeFileSync(catalog, catalogSource);
  while (Date.now() < finalMark.eligible_at * 1_000) {
    await setTimeout(Math.max(1, finalMark.eligible_at * 1_000 - Date.now()));
  }
  const result = collect(finalMark, undefined, 'sweep');
  assert.equal(result.format, 'contextplay-revision-collect-v1');
  assert.equal(result.version, collectible.id);
  assert.equal(result.retired_receipts, 2);
  assert.deepEqual(collect(finalMark, undefined, 'sweep'), result);
  show(collectible.id, 'NOT_FOUND');
  save('collectible', 'collectible', [], 'RECEIPT_RETIRED');
  save('collectible', second, [], 'RECEIPT_RETIRED');
  save('different request', second, [], 'CONFLICT');
  save('collectible', 'new-creation-key', [], 'REVISION_RETIRED');

  assert.deepEqual(sql(`SELECT resource FROM platform_objects
    WHERE project='studio' AND workflow='research' AND id=? ORDER BY resource`, [collectible.id]),
    [['revision_tombstones']]);
  assert.equal(show(initial).id, initial);
  assert.equal(show(legacy.id).id, legacy.id);
  assert.equal(show(branched.id).id, branched.id);
  assert.equal(cli(['show', 'research', 'runs', run.id]).id, run.id);
  assert.equal(cli(['show', 'research', 'branches', 'main']).version, initial);
  configure();
  collect(finalMark, 'POLICY_DENIED', 'sweep');
  console.log('Local revision retention passed');
} finally {
  rmSync(directory, { recursive: true, force: true });
}

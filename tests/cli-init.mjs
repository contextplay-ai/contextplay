// Exercise the starter outside the repository with an optional installed release wheel.
import assert from 'node:assert/strict';
import {spawn, spawnSync} from 'node:child_process';
import {once} from 'node:events';
import {existsSync, mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, symlinkSync, writeFileSync} from 'node:fs';
import {join, resolve} from 'node:path';
import {tmpdir} from 'node:os';
import {setTimeout as sleep} from 'node:timers/promises';
import {serviceOrigin} from './remote/ready.mjs';

const root = mkdtempSync(join(tmpdir(), 'contextplay-init-'));
const project = join(root, 'starter project');
const bin = resolve(process.env.CONTEXTPLAY_INIT_TEST_BIN ?? 'target/debug/contextplay');
const env = {PATH: process.env.PATH, HOME: process.env.HOME};
function command(program, args, {cwd = project, input, status = 0, extraEnv = {}} = {}) {
  const result = spawnSync(program, args, {cwd, input, env: {...env, ...extraEnv}, encoding: 'utf8', timeout: 120000});
  assert.equal(result.status, status, [program, ...args, result.error, result.stderr, result.stdout].join(' '));
  return result;
}

let server;
try {
  mkdirSync(project);
  const linked = join(root, 'symlink-workspace');
  mkdirSync(linked);
  const sentinel = join(root, 'sentinel');
  writeFileSync(sentinel, 'preserve this file');
  symlinkSync(sentinel, join(linked, 'config.yaml'));
  assert.match(command(bin, ['init'], {cwd: linked, status: 1}).stderr, /empty directory/);
  assert.deepEqual(readdirSync(linked), ['config.yaml']);
  assert.equal(readFileSync(sentinel, 'utf8'), 'preserve this file');

  const concurrent = join(root, 'concurrent starter');
  mkdirSync(concurrent);
  const contenders = Array.from({length: 2}, () => {
    const child = spawn(bin, ['init'], {cwd: concurrent, env, stdio: 'ignore'});
    return once(child, 'exit').then(([code]) => code);
  });
  assert.deepEqual((await Promise.all(contenders)).sort(), [0, 1]);
  assert.deepEqual(readdirSync(concurrent).sort(), ['config.yaml', 'web', 'workflows']);

  const initialized = command(bin, ['init'], {extraEnv: {CONTEXTPLAY_CONFIG: 'missing.yaml'}});
  const info = JSON.parse(initialized.stdout);
  assert.equal(info.status, 'initialized');
  assert.match(info.worker, /^contextplay\[worker\]==\d+\.\d+\.\d+$/);
  assert.deepEqual(readdirSync(project).sort(), ['config.yaml', 'web', 'workflows']);
  const config = readFileSync(join(project, 'config.yaml'), 'utf8');
  assert.match(config, /listen: 127\.0\.0\.1:8417/);
  assert.match(config, /allow_ollama: false/);
  assert.match(config, /pythonpath: \.venv/);
  assert.equal(readFileSync(join(project, 'workflows/research.yaml'), 'utf8'), readFileSync('workflows/research.yaml', 'utf8'));
  const dist = join(project, 'web/dist');
  const web = readdirSync('web/dist').sort();
  assert.deepEqual(readdirSync(dist).sort(), web);
  for (const name of web) assert.deepEqual(readFileSync(join(dist, name)), readFileSync(join('web/dist', name)));
  assert.match(command(bin, ['init'], {status: 1}).stderr, /empty directory/);
  assert.equal(readFileSync(join(project, 'config.yaml'), 'utf8'), config);
  assert.match(command(bin, ['platform', 'show', 'research'], {status: 1}).stderr, /install contextplay\[worker\]/);
  assert.equal(existsSync(join(project, '.venv')), false);
  assert.equal(existsSync(join(project, '.contextplay')), false);

  if (process.env.CONTEXTPLAY_INIT_TEST_WHEEL) {
    const wheel = resolve(process.env.CONTEXTPLAY_INIT_TEST_WHEEL);
    command('uv', ['venv', '--offline', '.venv']);
    command('uv', ['pip', 'install', '--offline', '--python', '.venv/bin/python', wheel + '[worker]']);
    const invoke = (args, input) => JSON.parse(command(bin, args, {input}).stdout);

    const replay = invoke(['replay']);
    assert.equal(replay.candidate.result, 'Keyboard shortcuts for beginners');
    const research = invoke(['platform', 'show', 'research']);
    const plan = invoke(['platform', 'plan', 'research', research.default_version, '--scope', 'workflow', '--input', '-'], '{"query":"battery storage"}');
    const run = invoke(['platform', 'run', 'research', plan.id, '--expected-plan-digest', plan.plan_digest]);
    assert.equal(run.actual_calls, 8);
    assert.match(run.candidate.output.report, /battery storage/i);
    const dataset = (split, query) => invoke(['api', 'platform/workflows/research/datasets', '-'], JSON.stringify({
      name: 'offline-init-' + split,
      split,
      cases: [{id: split, group: split, input: {query}, checks: [{path: '/report', contains: query}]}],
    }));
    const development = dataset('development', 'battery storage');
    const holdout = dataset('holdout', 'heat pumps');
    const matrix = invoke(['api', 'platform/workflows/research/experiments', '-'], JSON.stringify({
      baseline: research.default_version,
      scope: 'workflow', dataset: development.id, holdout: holdout.id,
      dimensions: [{path: '/analysis/analyze/system_prompt', values: ['Name the limitations.']}],
    }));
    assert.equal(matrix.holdout.metrics.quality, 1);
    assert.match(matrix.evidence.claim.worker_digest, /^[a-f0-9]{64}$/);

    let log = '';
    server = spawn(bin, ['serve', '--listen', '127.0.0.1:0'], {cwd: project, env, stdio: ['ignore', 'ignore', 'pipe']});
    server.stderr.on('data', chunk => { log += chunk; });
    for (let i = 0; i < 150 && !serviceOrigin(log) && server.exitCode === null; i++) await sleep(40);
    const origin = serviceOrigin(log);
    assert.ok(origin, log);
    assert.equal(await (await fetch(origin)).text(), readFileSync(join(dist, 'index.html'), 'utf8'));
    assert.equal(await (await fetch(origin + '/platform.js')).text(), readFileSync(join(dist, 'platform.js'), 'utf8'));
  }
  console.log('CLI init passed · offline scaffold, exclusive writes and symlink refusal');
} finally {
  if (server && server.exitCode === null && server.signalCode === null) {
    const exited = once(server, 'exit');
    server.kill();
    await exited;
  }
  rmSync(root, {recursive: true, force: true});
}

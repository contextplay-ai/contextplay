// Offline study recovery against a disposable PostgreSQL cluster and object store.
import assert from "node:assert/strict";
import {execFileSync, spawn} from "node:child_process";
import {createHash, randomBytes, randomUUID} from "node:crypto";
import {once} from "node:events";
import {mkdtempSync, readFileSync, writeFileSync, rmSync} from "node:fs";
import {join, resolve} from "node:path";
import {setTimeout as sleep} from "node:timers/promises";

const root = mkdtempSync("/tmp/cpstudy-");
const cluster = join(root, "db");
const team = join(root, "team.yaml");
const config = join(root, "config.yaml");
const grants = join(root, "grants.yaml");
const bin = "target/debug/contextplay";
const flow = "platform/workflows/research";
const key = () => randomBytes(32).toString("base64");
const author = key();
const env = {
  ...process.env,
  CONTEXTPLAY_DB_URL: "host=" + root + " user=contextplay dbname=postgres",
  CONTEXTPLAY_SIGNING_KEY: key(),
  CONTEXTPLAY_SANDBOX_KEY: key(),
  CONTEXTPLAY_AUTHOR_TOKEN: author,
  CONTEXTPLAY_REVIEWER_TOKEN: key(),
};
delete env.CONTEXTPLAY_CONFIG;
delete env.CONTEXTPLAY_URL;

const run = (file, ...args) => execFileSync(file, args, {
  env, encoding: "utf8", stdio: ["ignore", "pipe", "inherit"], timeout: 60000,
});
// The statement goes on standard input: Linux allows one argument 128 KiB, and a checkpoint is larger.
const sql = query => execFileSync("psql", ["-XAt", "-v", "ON_ERROR_STOP=1", env.CONTEXTPLAY_DB_URL], {
  env, encoding: "utf8", input: query, stdio: ["pipe", "pipe", "inherit"], timeout: 60000,
}).trim();
const workerArgs = ["--config", config, "worker", "--team", team, "--once"];
const work = () => run(bin, ...workerArgs);
const hash = value => createHash("sha256").update(JSON.stringify(value)).digest("hex");
const grant = allowed => writeFileSync(grants, JSON.stringify({grants: allowed ? [{
  tenant: "sandbox", project: "studio", workflow: "research", actors: ["author", "reviewer"],
  region: "study-local", expires_at: Math.floor(Date.now() / 1000) + 1800,
}] : []}));
const appConfig = readFileSync("config.yaml", "utf8")
  .replace(/^  study_page_pairs:.*\n/m, "")
  .replace("platform:\n", "platform:\n  study_page_pairs: 1\n")
  .replace("research: workflows/research.yaml", "research: " + JSON.stringify(resolve("workflows/research.yaml")))
  .replace("executable: .venv/bin/python", "executable: " + JSON.stringify(resolve(".venv/bin/python")))
  .replace("pythonpath: sdk/python", "pythonpath: " + JSON.stringify(resolve("sdk/python")));
const teamConfig = "region: study-local\nsource_grants: grants.yaml\n" +
  readFileSync("team.example.yaml", "utf8").replace("replay, labeler", "replay, labeler, operator");

let dbStarted = false;
let server;
let base;
async function eventually(check, message) {
  const until = Date.now() + 20000;
  while (Date.now() < until) {
    if (check()) return;
    await sleep(40);
  }
  assert.fail(message);
}

async function stop() {
  if (server?.exitCode === null && server.signalCode === null) {
    const done = once(server, "exit");
    server.kill();
    await done;
  }
}

async function start() {
  await stop();
  let log = "";
  server = spawn(bin, ["--config", config, "serve", "--team", team, "--listen", "127.0.0.1:0"], {
    env, stdio: ["ignore", "ignore", "pipe"],
  });
  server.stderr.on("data", chunk => log += chunk);
  await eventually(() => /http:\/\/127\.0\.0\.1:\d+\r?\n/.test(log) || server.exitCode !== null, "Team server did not start");
  const url = log.match(/http:\/\/127\.0\.0\.1:\d+/)?.[0];
  assert.ok(url, log);
  base = url + "/v1/projects/studio/";
}

async function api(path, body, status = 200, id = randomUUID()) {
  const response = await fetch(base + path, {
    method: body === undefined ? "GET" : "POST",
    body: JSON.stringify(body),
    headers: {authorization: "Bearer " + author, "Idempotency-Key": id, "content-type": "application/json"},
    signal: AbortSignal.timeout(20000),
  });
  const reply = await response.json();
  assert.equal(response.status, status, path + " " + JSON.stringify(reply));
  return reply;
}
const jobPath = job => "jobs/" + job.id;
const jobState = job => api(jobPath(job));
const countPages = job => Number(sql(`SELECT count(*) FROM cp_study_pages WHERE job_id='${job.id}'`));
const countReceipts = job => Number(sql(`SELECT count(*) FROM cp_requests WHERE request_key='job-${job.id}'`));
const checkpoint = job => sql(`SELECT encode(checkpoint,'hex') FROM cp_study_pages
  WHERE job_id='${job.id}' AND page=0`);
const expire = job => sql(`UPDATE cp_jobs SET lease_until=now()-interval '1 second' WHERE id='${job.id}'`);
const resetUsage = () => sql("UPDATE cp_queue_charges SET created=now()-interval '61 seconds'");

// The first page is committed before the second blocks on this transaction lock.
async function atSecondPage(job, inspect, interrupt) {
  sql(`CREATE FUNCTION hold_study_checkpoint() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF NEW.page = 1 THEN PERFORM pg_advisory_xact_lock(989641); END IF;
      RETURN NEW;
    END $$;
    CREATE TRIGGER hold_study_checkpoint BEFORE INSERT ON cp_study_pages
      FOR EACH ROW EXECUTE FUNCTION hold_study_checkpoint()`);
  const lock = spawn("psql", ["-XAt", "-v", "ON_ERROR_STOP=1", env.CONTEXTPLAY_DB_URL], {
    env, stdio: ["pipe", "pipe", "inherit"],
  });
  const unlocked = once(lock, "exit");
  let output = "";
  lock.stdout.on("data", chunk => output += chunk);
  lock.stdin.write("BEGIN;\nSELECT pg_advisory_xact_lock(989641);\nSELECT 'ready';\n");
  let child;
  let reaped;
  let outcome;
  let observed = false;
  try {
    await eventually(() => output.includes("ready"), "Checkpoint barrier did not acquire its lock");
    child = spawn(bin, workerArgs, {env, stdio: ["ignore", "ignore", "inherit"], timeout: 60000});
    reaped = once(child, "exit");
    await eventually(() => child.exitCode !== null ||
      sql("SELECT count(*) FROM pg_stat_activity WHERE wait_event='advisory'") === "1",
    "Worker did not reach the second page");
    assert.equal(child.exitCode, null, "Worker stopped before the checkpoint barrier");
    assert.equal(countPages(job), 1);
    assert.equal(countReceipts(job), 0);
    await inspect(child);
    observed = true;
  } finally {
    if ((interrupt || !observed) && child?.exitCode === null && child.signalCode === null) {
      child.kill("SIGKILL");
      await reaped;
    }
    lock.stdin.end("COMMIT;\n\\q\n");
    const lockOutcome = await unlocked;
    if (reaped) outcome = await reaped;
    sql("DROP TRIGGER hold_study_checkpoint ON cp_study_pages; DROP FUNCTION hold_study_checkpoint()");
    assert.equal(lockOutcome[0], 0);
  }
  assert.deepEqual(outcome, interrupt ? [null, "SIGKILL"] : [0, null]);
}
async function abandon(job, inspect = async () => {}) {
  await atSecondPage(job, inspect, true);
  assert.equal(countPages(job), 1);
}
async function rejectsCheckpoint(job) {
  expire(job);
  work();
  const failed = await jobState(job);
  assert.equal(failed.attempt, 2);
  assert.equal(failed.state, "failed");
  assert.equal(failed.result.code, "INVALID_STUDY_CHECKPOINT");
  assert.equal(failed.reused_pages, 0);
  assert.equal(countPages(job), 0);
  assert.equal(countReceipts(job), 0);
}

function stableScore(report) {
  return {
    attempted: report.attempted_pairs, calls: report.calls, failures: report.failures,
    eligible: report.eligible, complete: report.call_count_complete,
    quality: report.metrics.quality, tokens: report.metrics.tokens,
  };
}

try {
  run("initdb", "-U", "contextplay", "-D", cluster, "-A", "trust", "--no-locale", "-E", "UTF8");
  run("pg_ctl", "-D", cluster, "-l", join(root, "postgres.log"), "-o",
    "-k " + root + " -c listen_addresses='' -c shared_buffers=16MB", "-w", "start");
  dbStarted = true;
  writeFileSync(team, teamConfig);
  writeFileSync(config, appConfig);
  grant(true);
  await start();
  const baseline = (await api(flow)).default_version;
  const canary = "study-page-fixture-" + randomUUID();
  const dataset = (split, queries) => api(flow + "/datasets", {
    name: "synthetic-" + split, split,
    cases: queries.map((query, index) => ({
      id: split + "-" + index, group: split + "-" + index, input: {query},
      checks: [{path: "/report", contains: query}],
    })),
  });
  const dev = await dataset("development", [canary, "battery storage"]);
  const selection = await dataset("selection", ["solar panels"]);
  const holdout = await dataset("holdout", ["heat pumps"]);
  const request = {
    baseline, scope: "workflow", dataset: dev.id, selection: selection.id, holdout: holdout.id,
    max_calls: 160, repeats: 2,
    dimensions: [{path: "/analysis/analyze/system_prompt", values: ["Separate observations from assumptions."]}],
    objectives: [{metric: "quality", direction: "maximize"}],
  };
  const enqueue = (operation, study = request, id = randomUUID()) =>
    api(flow + "/jobs", {operation, request: study}, 202, id);
  const control = await api(flow + "/optimize", request);
  assert.equal(control.actual_calls, 128);
  assert.equal(control.holdout.metrics.quality, 1);
  const receiptKey = randomUUID();
  const queued = await enqueue("optimize", request, receiptKey);
  await abandon(queued, async () => {
    const pending = await jobState(queued);
    assert.equal(pending.state, "running");
    assert.equal(pending.result, null);
    assert.equal(pending.study_pages, 1);
    assert.equal(pending.reused_pages, 0);
    const ciphertext = Buffer.from(checkpoint(queued), "hex");
    assert.ok(ciphertext.length > 32);
    assert.equal(ciphertext.includes(canary), false);
    assert.equal(JSON.stringify(pending).includes(canary), false);
  });
  expire(queued);
  await start();
  work();
  const resumed = await jobState(queued);
  assert.equal(resumed.attempt, 2);
  assert.equal(resumed.state, "complete", JSON.stringify(resumed.result));
  assert.equal(resumed.study_pages, 8);
  assert.equal(resumed.reused_pages, 1);
  const result = resumed.result;
  assert.equal(result.actual_calls, control.actual_calls);
  const reservations = sql("SELECT reserved || ':' || coalesce(actual::text,'pending') FROM cp_queue_charges")
    .split("\n").sort();
  assert.deepEqual(reservations, ["160:128", "160:pending"]);
  const executionKey = hash(["receipt", "author", "job-" + queued.id]);
  assert.equal(result.id, hash(["contextplay.queued-study.v1", "author", "studio", "research", executionKey]));
  assert.equal(result.pairing.seed, result.id);
  assert.equal(result.pairing.method, "sha256-paired-order-v1");
  const seed = hash([result.pairing.method, result.id, dev.id, 0]);
  const trials = result.variants[0].trials;
  assert.deepEqual(trials.map(({case: id, repeat}) => [id, repeat]),
    [["development-0", 1], ["development-0", 2], ["development-1", 1], ["development-1", 2]]);
  for (const trial of trials) {
    const digest = hash([seed, trial.case, trial.repeat - 1]);
    assert.equal(trial.first_arm, (Number.parseInt(digest[15], 16) & 1) ? "candidate" : "baseline");
  }
  assert.deepEqual(stableScore(result.variants[0]), stableScore(control.variants[0]));
  assert.deepEqual(stableScore(result.variants[0].selection), stableScore(control.variants[0].selection));
  assert.deepEqual(stableScore(result.holdout), stableScore(control.holdout));
  assert.deepEqual(result.holdout.trials, []);
  assert.equal(countReceipts(queued), 1);
  assert.equal(countPages(queued), 0);
  assert.deepEqual(await enqueue("optimize", request, receiptKey), queued);
  assert.equal((await api(flow + "/experiments/" + result.id)).id, result.id);

  const developmentOnly = {...request};
  delete developmentOnly.holdout;
  delete developmentOnly.selection;
  resetUsage();
  const cancelled = await enqueue("experiments", developmentOnly);
  await abandon(cancelled);
  await api(jobPath(cancelled) + "/cancel", {});
  const cancelledState = await jobState(cancelled);
  assert.equal(cancelledState.state, "cancelled");
  assert.equal(cancelledState.study_pages, 1);
  assert.equal(countPages(cancelled), 0);
  assert.equal(countReceipts(cancelled), 0);

  const corrupt = await enqueue("experiments", developmentOnly);
  await abandon(corrupt);
  const originalCheckpoint = checkpoint(corrupt);
  sql(`UPDATE cp_study_pages SET checkpoint=set_byte(checkpoint,0,get_byte(checkpoint,0) # 1)
    WHERE job_id='${corrupt.id}' AND page=0`);
  await rejectsCheckpoint(corrupt);

  const swapped = await enqueue("experiments", developmentOnly);
  await abandon(swapped);
  assert.match(originalCheckpoint, /^[0-9a-f]+$/);
  sql(`UPDATE cp_study_pages SET checkpoint=decode('${originalCheckpoint}','hex')
    WHERE job_id='${swapped.id}' AND page=0`);
  await rejectsCheckpoint(swapped);

  const omitted = await enqueue("experiments", developmentOnly);
  await abandon(omitted);
  sql(`DELETE FROM cp_study_pages WHERE job_id='${omitted.id}' AND page=0`);
  await rejectsCheckpoint(omitted);

  const drifted = await enqueue("experiments", developmentOnly);
  await abandon(drifted);
  const changedPolicy = appConfig.replace("min_paired_quality_groups: 5", "min_paired_quality_groups: 6");
  assert.notEqual(changedPolicy, appConfig);
  writeFileSync(config, changedPolicy);
  await start();
  await rejectsCheckpoint(drifted);
  writeFileSync(config, appConfig);
  await start();

  resetUsage();
  const revoked = await enqueue("experiments", developmentOnly);
  await abandon(revoked);
  grant(false);
  expire(revoked);
  work();
  assert.equal(sql(`SELECT state FROM cp_jobs WHERE id='${revoked.id}'`), "failed");
  await api(jobPath(revoked), undefined, 403);
  assert.equal(countPages(revoked), 0);
  assert.equal(countReceipts(revoked), 0);

  grant(true);
  const revokedDuringInsert = await enqueue("experiments", developmentOnly);
  const projectObject = sql("SELECT object_id FROM cp_projects");
  await atSecondPage(revokedDuringInsert, async () => {
    grant(false);
    await api(jobPath(revokedDuringInsert), undefined, 403);
  }, false);
  assert.equal(sql("SELECT object_id FROM cp_projects"), projectObject);
  assert.equal(countReceipts(revokedDuringInsert), 0);
  assert.equal(countPages(revokedDuringInsert), 0);
  grant(true);
  const denied = await jobState(revokedDuringInsert);
  assert.equal(denied.state, "failed");
  assert.equal(denied.attempt, 1);
  assert.equal(denied.study_pages, 1);
  assert.equal(denied.reused_pages, 0);
  assert.equal(denied.result.code, "SOURCE_DENIED");
  assert.equal(denied.result.actual_calls, undefined);

  resetUsage();
  const shortLease = teamConfig.replace("lease_seconds: 60", "lease_seconds: 6");
  assert.notEqual(shortLease, teamConfig);
  writeFileSync(team, shortLease);
  await start();
  const timedOut = await enqueue("experiments", developmentOnly);
  await atSecondPage(timedOut, async child => {
    await eventually(() => child.exitCode !== null, "Worker did not time out while the checkpoint lock was held");
  }, false);
  const timeout = await jobState(timedOut);
  assert.equal(timeout.state, "failed");
  assert.equal(timeout.attempt, 1);
  assert.equal(timeout.study_pages, 1);
  assert.equal(timeout.result.code, "STORAGE_ERROR");
  assert.equal(countReceipts(timedOut), 0);
  assert.equal(countPages(timedOut), 0);
  const contended = await enqueue("experiments", developmentOnly);
  await abandon(contended);
  const pending = await jobState(contended);
  const preservedPage = checkpoint(contended);
  const plan = await api(flow + "/plans", {
    candidate: baseline, scope: "workflow", input: {query: "checkpoint lock isolation"},
  });
  const nonStudy = await enqueue("runs", {plan: plan.id, expected_plan_digest: plan.plan_digest});
  const lock = spawn("psql", ["-XAt", "-v", "ON_ERROR_STOP=1", env.CONTEXTPLAY_DB_URL], {
    env, stdio: ["pipe", "pipe", "inherit"],
  });
  const unlocked = once(lock, "exit");
  let lockOutput = "";
  lock.stdout.on("data", chunk => lockOutput += chunk);
  lock.stdin.write("BEGIN;\nLOCK TABLE cp_study_pages IN ACCESS EXCLUSIVE MODE;\nSELECT 'ready';\n");
  try {
    await eventually(() => lockOutput.includes("ready"), "Could not hold the checkpoint table lock");
    const before = performance.now();
    const blocked = api(jobPath(contended) + "/cancel", {}, 500);
    const other = api(jobPath(nonStudy) + "/cancel", {});
    const [refusal, cancelledOther] = await Promise.all([blocked, other]);
    assert.equal(refusal.code, "STORAGE_ERROR");
    assert.equal(cancelledOther.state, "cancelled");
    assert.ok(performance.now() - before < 5500, "Cancellation did not respect the six-second lease");
    assert.deepEqual(await jobState(contended), pending);
    assert.equal(countReceipts(contended), 0);
  } finally {
    lock.stdin.end("COMMIT;\n\\q\n");
    assert.equal((await unlocked)[0], 0);
  }
  assert.equal(checkpoint(contended), preservedPage);
  assert.equal((await api(jobPath(contended) + "/cancel", {})).state, "cancelled");
  assert.equal(countPages(contended), 0);
  assert.equal(countReceipts(contended), 0);
  writeFileSync(team, teamConfig);

  writeFileSync(config, appConfig
    .replace(/^  study_checkpoint_bytes:.*\n/m, "")
    .replace("platform:\n", "platform:\n  study_checkpoint_bytes: 1\n"));
  await start();
  const bounded = await enqueue("experiments", developmentOnly);
  work();
  const boundedState = await jobState(bounded);
  assert.equal(boundedState.state, "failed");
  assert.equal(boundedState.result.code, "STUDY_CHECKPOINT_LIMIT");
  assert.equal(boundedState.study_pages, 0);
  assert.equal(countPages(bounded), 0);
  assert.equal(countReceipts(bounded), 0);

  console.log("Study pages passed · paired ordering, crash recovery, encrypted checkpoints, cleanup and grant withdrawal");
} finally {
  await stop();
  if (dbStarted) run("pg_ctl", "-D", cluster, "-m", "fast", "-w", "stop");
  rmSync(root, {recursive: true, force: true});
}

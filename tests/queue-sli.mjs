// Disposable PostgreSQL queue measurements through the real API and worker.
import assert from "node:assert/strict";
import {execFileSync, spawn} from "node:child_process";
import {randomBytes, randomUUID} from "node:crypto";
import {once} from "node:events";
import {mkdtempSync, rmSync, writeFileSync} from "node:fs";
import {join} from "node:path";
import {setTimeout as sleep} from "node:timers/promises";
import {serviceOrigin} from "./remote/ready.mjs";

const root = mkdtempSync("/tmp/cp-queue-sli-");
const cluster = join(root, "db");
const team = join(root, "team.yaml");
const key = () => randomBytes(32).toString("base64");
const bin = "target/debug/contextplay";
const env = {...process.env, CONTEXTPLAY_DB_URL: "host=" + root + " user=contextplay dbname=postgres",
  CONTEXTPLAY_SIGNING_KEY: key(), CONTEXTPLAY_A_KEY: key(), CONTEXTPLAY_B_KEY: key(),
  CONTEXTPLAY_A_TOKEN: key(), CONTEXTPLAY_B_TOKEN: key(), CONTEXTPLAY_VIEWER_TOKEN: key(),
};
for (const setting of ["URL", "CONFIG", "TOKEN", "OLLAMA_ENDPOINT"]) delete env["CONTEXTPLAY_" + setting];
const member = (actor, token_env, roles) => ({actor, token_env, roles});
const roles = ["viewer", "payload", "replay", "operator"];
const config = {
  database_env: "CONTEXTPLAY_DB_URL", signing_key_env: "CONTEXTPLAY_SIGNING_KEY",
  region: "queue-local", objects: join(root, "objects"), manifest_seconds: 300, review_seconds: 3600, lease_seconds: 60, poll_ms: 5000,
  queue: {calls_per_minute: 4, running: 1, running_per_tenant: 1, running_batch: 1},
  objectives: {enabled: true, queue_ms: 10000},
  tenants: [
    {name: "sandbox", key_env: "CONTEXTPLAY_A_KEY", members: [
      member("author", "CONTEXTPLAY_A_TOKEN", roles),
      member("viewer", "CONTEXTPLAY_VIEWER_TOKEN", ["viewer", "payload"]),
    ]},
    {name: "second", key_env: "CONTEXTPLAY_B_KEY", members: [member("peer", "CONTEXTPLAY_B_TOKEN", roles)]},
  ],
};
const run = (file, ...args) => execFileSync(file, args, {
  env, encoding: "utf8", stdio: ["ignore", "pipe", "inherit"], timeout: 30000,
});
const sql = query => run("psql", "-XAt", "-v", "ON_ERROR_STOP=1", env.CONTEXTPLAY_DB_URL, "-c", query).trim();
const worker = () => run(bin, "worker", "--team", team, "--once");
let started = false;
let child;
let base;
async function request(path, body, token = env.CONTEXTPLAY_A_TOKEN, status = 200, id = randomUUID()) {
  const response = await fetch(base + path, {
    method: body === undefined ? "GET" : "POST", body: JSON.stringify(body),
    headers: {authorization: "Bearer " + token, "Idempotency-Key": id, "content-type": "application/json"},
    signal: AbortSignal.timeout(10000),
  });
  const result = await response.json();
  assert.equal(response.status, status, path + " " + JSON.stringify(result));
  return result;
}
const enqueue = (token, id) => request("jobs", {scope: "prompt"}, token, 202, id);
const cancel = job => request("jobs/" + job.id + "/cancel", {});
const report = async token => (await request("operations", undefined, token)).objectives.queue;
const sandbox = `'["sandbox","studio"]'`;
try {
  run("initdb", "-U", "contextplay", "-D", cluster, "-A", "trust", "--no-locale", "-E", "UTF8");
  run("pg_ctl", "-D", cluster, "-l", join(root, "postgres.log"), "-o",
    "-k " + root + " -c listen_addresses='' -c shared_buffers=16MB", "-w", "start");
  started = true;
  writeFileSync(team, JSON.stringify(config));
  child = spawn(bin, ["serve", "--team", team, "--listen", "127.0.0.1:0"], {env, stdio: ["ignore", "ignore", "pipe"]});
  let log = "";
  child.stderr.on("data", part => { log += part; });
  for (let count = 0; !serviceOrigin(log) && child.exitCode === null && count < 200; count++) await sleep(30);
  const url = serviceOrigin(log);
  assert.ok(url, log);
  base = url + "/v1/projects/studio/";
  const empty = await report();
  assert.equal(empty.status, "no_data");
  assert.equal(empty.p95_ms, null);
  assert.equal(empty.target_ms, 10000);
  assert.equal(empty.window_days, 30);
  await request("operations", undefined, env.CONTEXTPLAY_VIEWER_TOKEN, 403);

  const admissionKey = randomUUID();
  const pending = await enqueue(undefined, admissionKey);
  const peer = await enqueue(env.CONTEXTPLAY_B_TOKEN);
  const created = sql(`SELECT sli_admitted_at FROM cp_jobs WHERE id='${pending.id}'`);
  assert.ok(created);
  assert.deepEqual(await enqueue(undefined, admissionKey), pending);
  assert.equal(sql(`SELECT sli_admitted_at FROM cp_jobs WHERE id='${pending.id}'`), created);
  sql(`UPDATE cp_jobs SET created=now()-interval '11 seconds',sli_admitted_at=now()-interval '11 seconds'
       WHERE id='${pending.id}'`);
  const queued = await report();
  assert.equal(queued.status, "missed");
  assert.equal(queued.admitted, 1);
  assert.equal(queued.started, 0);
  assert.equal(queued.overdue, 1);
  assert.ok(queued.p95_ms >= 11000);
  assert.equal((await report(env.CONTEXTPLAY_B_TOKEN)).overdue, 0);
  assert.equal((await report(env.CONTEXTPLAY_B_TOKEN)).pending, 1);

  // Exhaust only sandbox's call allowance. The eligible second tenant still runs.
  sql(`INSERT INTO cp_queue_charges(id,scope,reserved) VALUES('test-quota',${sandbox},4);
       CREATE FUNCTION fail_quota_telemetry() RETURNS trigger LANGUAGE plpgsql AS $$
       BEGIN
         IF NEW.sli_quota_observations <> OLD.sli_quota_observations
         THEN RAISE EXCEPTION 'synthetic telemetry failure'; END IF;
         RETURN NEW;
       END $$;
       CREATE TRIGGER fail_quota_telemetry BEFORE UPDATE ON cp_jobs
       FOR EACH ROW EXECUTE FUNCTION fail_quota_telemetry()`);
  worker();
  assert.equal((await report()).quota.observations, 0);
  sql("DROP TRIGGER fail_quota_telemetry ON cp_jobs; DROP FUNCTION fail_quota_telemetry()");
  worker();
  assert.equal((await request("jobs/" + peer.id, undefined, env.CONTEXTPLAY_B_TOKEN)).state, "complete");
  assert.equal((await request("jobs/" + pending.id)).state, "queued");
  assert.equal((await report()).quota.observations, 1);
  const peerReport = await report(env.CONTEXTPLAY_B_TOKEN);
  assert.equal(peerReport.status, "met");
  assert.equal(peerReport.on_time, 1);
  assert.equal(peerReport.quota.observations, 0);

  // Put the second tenant into an unexpired running slot. With no pool
  // capacity, the next observation must not count as a sandbox quota wait.
  sql(`UPDATE cp_jobs SET state='running',lease_until=now()+interval '1 minute' WHERE id='${peer.id}'`);
  worker();
  assert.equal((await report()).quota.observations, 1);
  assert.equal(sql(`SELECT sli_quota_last_seen IS NULL FROM cp_jobs WHERE id='${pending.id}'`), "t");
  sql(`UPDATE cp_jobs SET state='complete',lease_until=NULL WHERE id='${peer.id}'`);
  worker();
  worker();
  const quota = (await report()).quota;
  assert.equal(quota.blocked_jobs, 1);
  assert.equal(quota.observations, 3);
  assert.equal(quota.episodes, 2);
  assert.ok(quota.observed_wait_ms > 0);
  sql("DELETE FROM cp_queue_charges WHERE id='test-quota'");
  worker();
  const firstClaim = sql(`SELECT first_claimed FROM cp_jobs WHERE id='${pending.id}'`);
  assert.ok(firstClaim);
  assert.equal((await report()).late, 1);

  // An expired retry lease changes last_claimed and fence, while the first
  // dispatch timestamp still reflects the initial admission and claim.
  sql(`UPDATE cp_jobs SET state='running',lease_until=now()-interval '1 second' WHERE id='${pending.id}'`);
  worker();
  assert.equal(sql(`SELECT first_claimed FROM cp_jobs WHERE id='${pending.id}'`), firstClaim);
  assert.equal(sql(`SELECT fence || ':' || (last_claimed > first_claimed) FROM cp_jobs WHERE id='${pending.id}'`), "2:true");

  const cancelled = await enqueue();
  await cancel(cancelled);
  const legacy = await enqueue();
  sql(`UPDATE cp_jobs SET sli_admitted_at=NULL WHERE id='${legacy.id}'`);
  const old = await enqueue();
  sql(`UPDATE cp_jobs SET created=now()-interval '31 days',sli_admitted_at=now()-interval '31 days' WHERE id='${old.id}'`);
  const future = await enqueue();
  sql(`UPDATE cp_jobs SET sli_admitted_at=now()+interval '1 minute' WHERE id='${future.id}'`);
  const final = await report();
  assert.equal(final.admitted, 1);
  assert.equal(final.started, 1);
  assert.equal(final.late, 1);
  assert.equal(final.cancelled_before_dispatch, 1);
  assert.equal(final.legacy_unknown, 1);
  assert.equal(final.unclaimed_older_than_window, 1);
  assert.equal(final.clock_invalid, 1);
  for (const job of [pending, peer, cancelled, legacy, old, future]) assert.ok(!JSON.stringify(final).includes(job.id));
  console.log("Queue objectives passed · durable first claim, overdue pending work, quota and tenant isolation");
} finally {
  if (child && child.exitCode === null && child.signalCode === null) {
    const exited = once(child, "exit");
    child.kill();
    await exited;
  }
  if (started) run("pg_ctl", "-D", cluster, "-m", "fast", "-w", "stop");
  rmSync(root, {recursive: true, force: true});
}

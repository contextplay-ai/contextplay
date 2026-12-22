// Exercise intake routing and admission against a disposable PostgreSQL cluster.
import assert from "node:assert/strict";
import {execFileSync, spawn} from "node:child_process";
import {randomBytes, randomUUID} from "node:crypto";
import {once} from "node:events";
import {mkdtempSync, readFileSync, rmSync, writeFileSync} from "node:fs";
import {request as httpRequest} from "node:http";
import {join} from "node:path";
import {setTimeout as sleep} from "node:timers/promises";

const root = mkdtempSync("/tmp/cp-collector-");
const cluster = join(root, "db");
const objects = join(root, "objects");
const bin = "target/debug/contextplay";
const flow = "platform/workflows/research/";
const traces = flow + "events:batch";
const observations = flow + "observations";
const summaries = "events:batch";
const sandbox = `'["sandbox","studio"]'`;
const key = () => randomBytes(32).toString("base64");
const env = {
  ...process.env,
  CONTEXTPLAY_DB_URL: "host=" + root + " user=contextplay dbname=postgres",
  CONTEXTPLAY_SIGNING_KEY: key(), CONTEXTPLAY_A_KEY: key(), CONTEXTPLAY_B_KEY: key(),
  CONTEXTPLAY_A_TOKEN: key(), CONTEXTPLAY_B_TOKEN: key(), CONTEXTPLAY_VIEWER_TOKEN: key(),
};
for (const name of ["CONFIG", "URL", "TOKEN", "OLLAMA_ENDPOINT"]) delete env["CONTEXTPLAY_" + name];
const tokens = {first: env.CONTEXTPLAY_A_TOKEN, second: env.CONTEXTPLAY_B_TOKEN, reader: env.CONTEXTPLAY_VIEWER_TOKEN};
const config = {
  database_env: "CONTEXTPLAY_DB_URL", signing_key_env: "CONTEXTPLAY_SIGNING_KEY", objects,
  manifest_seconds: 300, review_seconds: 3600, lease_seconds: 60, poll_ms: 500,
  tenants: [
    {name: "sandbox", key_env: "CONTEXTPLAY_A_KEY", members: [
      {actor: "writer", token_env: "CONTEXTPLAY_A_TOKEN", roles: ["collector", "viewer", "payload", "operator"]},
      {actor: "reader", token_env: "CONTEXTPLAY_VIEWER_TOKEN", roles: ["viewer", "operator"]},
    ]},
    {name: "second", key_env: "CONTEXTPLAY_B_KEY", members: [
      {actor: "writer", token_env: "CONTEXTPLAY_B_TOKEN", roles: ["collector", "viewer", "payload", "operator"]},
    ]},
  ],
};
const policy = {
  enabled: true, split: true, epoch: 1, batches_per_minute: 4, events_per_minute: 3,
  bytes_per_minute: 1536, snapshot_bytes: 67108864, batch_bytes: 1024, batch_events: 2,
  concurrent: 4, per_tenant: 1, body_timeout_ms: 750, lock_timeout_ms: 750,
};
const run = (file, ...args) => execFileSync(file, args, {
  env, encoding: "utf8", stdio: ["ignore", "pipe", "inherit"], timeout: 30000,
});
const sql = query => run("psql", "-XAt", "-v", "ON_ERROR_STOP=1", env.CONTEXTPLAY_DB_URL, "-c", query).trim();
const services = [];
let databaseStarted = false;

async function eventually(predicate, message) {
  const deadline = Date.now() + 10000;
  while (Date.now() < deadline) {
    if (predicate()) return;
    await sleep(20);
  }
  assert.fail(message);
}

async function start(mode, tag, collector, refusal) {
  const file = join(root, tag + ".yaml");
  writeFileSync(file, JSON.stringify({...config, ...(collector ? {collector} : {})}));
  const child = spawn(bin, [mode, "--team", file, "--listen", "127.0.0.1:0"], {
    env, stdio: ["ignore", "ignore", "pipe"],
  });
  services.push(child);
  let log = "";
  child.stderr.on("data", part => { log += part; });
  await eventually(() => /http:\/\/127\.0\.0\.1:\d+/.test(log) || child.exitCode !== null,
    "Server did not become ready: " + tag);
  const url = log.match(/http:\/\/127\.0\.0\.1:\d+/)?.[0];
  if (refusal) {
    assert.ok(child.exitCode > 0 && !url, "Untrusted collector configuration started: " + tag);
    assert.match(log, refusal, tag);
    return null;
  }
  assert.ok(url, log);
  return {child, base: url + "/v1/projects/studio/"};
}

async function stop(child) {
  if (child.exitCode === null && child.signalCode === null) {
    const exited = once(child, "exit");
    child.kill();
    await exited;
  }
}

function wire(value) { return typeof value === "string" ? value : JSON.stringify(value); }
function pad(value, bytes) {
  const json = wire(value);
  assert.ok(Buffer.byteLength(json) <= bytes);
  return json + " ".repeat(bytes - Buffer.byteLength(json));
}

async function api(server, route, {actor = "first", body, status = 200, id = randomUUID(), headers = {}} = {}) {
  const response = await fetch(server.base + route, {
    method: body === undefined ? "GET" : "POST", body: wire(body),
    headers: {
      authorization: "Bearer " + (tokens[actor] ?? actor), "content-type": "application/json",
      "idempotency-key": id, ...headers,
    },
    signal: AbortSignal.timeout(10000),
  });
  const text = await response.text();
  const result = response.headers.get("content-type")?.includes("json") && text ? JSON.parse(text) : text;
  assert.ok([status].flat().includes(response.status),
    route + " expected " + status + ", got " + response.status + " " + JSON.stringify(result));
  return {result, headers: response.headers};
}
const obsEvent = id => ({
  format: 1, id, run_id: "obs-" + id, invocation_id: "agent", attempt: 0, framework: "langgraph",
  kind: "agent", boundary: "framework_hook", fidelity: "metadata", path: ["analysis"], status: "complete",
});
const traceEvent = id => ({
  protocol: "1.0", id, run: "trace-" + id, invocation: "model", attempt: 1, seq: 1,
  parents: [], kind: "request", boundary: "client", fidelity: "opaque", policy: "a".repeat(64), artifact: null,
});
const trace = id => ({events: [traceEvent(id)]});
const observe = (...ids) => ({events: ids.map(obsEvent)});
const summary = id => ({events: [{id, invocation: {
  format: 1, run_id: "summary-" + id, path: "slides/title", step: "title", turn: 1, attempt: 1,
  status: "complete", fidelity: "metadata", boundary: "client_request",
}}]});
const meter = async (control, actor = "first") => (await api(control, "operations", {actor})).result.collector;
const usage = async (control, actor) => {
  const values = await meter(control, actor);
  return [values.batches_60s, values.events_60s, values.bytes_60s];
};
const scratchCount = () => Number(sql(
  `SELECT count(*) FROM cp_snapshot_objects WHERE scope=${sandbox} AND has_scratch`));
const receiptBytes = () => Number(sql(
  `SELECT coalesce(sum(octet_length(response)),0) FROM cp_requests WHERE scope=${sandbox}`));
const expire = () => sql(`DELETE FROM cp_intake_buckets WHERE scope=${sandbox}
    AND bucket_second < floor(extract(epoch FROM now()))-65;
  UPDATE cp_intake_buckets SET bucket_second=bucket_second-130 WHERE scope=${sandbox}`);

function expectQuota(reply) {
  assert.equal(reply.result.code, "COLLECTOR_QUOTA");
  const retry = Number(reply.headers.get("retry-after"));
  assert.ok(Number.isInteger(retry) && retry >= 1 && retry <= 62);
  assert.equal(reply.result.retryable, true);
  assert.equal(reply.result.retry_after_seconds, retry);
}

async function stalledBody(server) {
  return new Promise((resolve, reject) => {
    const pending = httpRequest(server.base + traces, {
      method: "POST",
      headers: {authorization: "Bearer " + tokens.first, "content-type": "application/json",
        "idempotency-key": randomUUID(), "content-length": "40"},
    }, response => {
      let text = "";
      response.setEncoding("utf8");
      response.on("data", value => { text += value; });
      response.on("end", () => {
        resolve({status: response.statusCode, body: text});
        pending.destroy();
      });
    });
    pending.on("error", reject);
    pending.setTimeout(5000, () => pending.destroy(new Error("Stalled body was not rejected")));
    pending.write("{");
  });
}

async function lockedTenant(exercise) {
  const locker = spawn("psql", ["-XAt", "-v", "ON_ERROR_STOP=1", env.CONTEXTPLAY_DB_URL],
    {env, stdio: ["pipe", "pipe", "inherit"]});
  const done = once(locker, "exit");
  let output = "";
  locker.stdout.on("data", chunk => { output += chunk; });
  locker.stdin.write(`BEGIN; SELECT scope FROM cp_projects WHERE scope=${sandbox} FOR UPDATE; SELECT 'ready';\n`);
  try {
    await eventually(() => output.includes("ready"), "Project lock was not acquired");
    await exercise();
  } finally {
    locker.stdin.end("COMMIT;\n\\q\n");
    assert.deepEqual(await done, [0, null]);
  }
}

try {
  run("initdb", "-U", "contextplay", "-D", cluster, "-A", "trust", "--no-locale", "-E", "UTF8");
  run("pg_ctl", "-D", cluster, "-l", join(root, "postgres.log"), "-o",
    "-k " + root + " -c listen_addresses='' -c shared_buffers=16MB", "-w", "start");
  databaseStarted = true;
  await start("collect", "no-split", undefined, /requires collector\.split/);
  const oldControl = await start("serve", "legacy");
  const control = await start("serve", "control", policy);
  let collector = await start("collect", "collector", policy);
  const replica = await start("collect", "replica", policy);
  const firstPolicy = await meter(control);
  const secondPolicy = await meter(control, "second");
  assert.equal(firstPolicy.epoch, 1);
  assert.match(firstPolicy.policy_sha256, /^[a-f0-9]{64}$/);
  assert.match(secondPolicy.policy_sha256, /^[a-f0-9]{64}$/);
  assert.deepEqual(await usage(control), [0, 0, 0]);
  assert.equal(firstPolicy.snapshot_bytes, 0);
  assert.equal(firstPolicy.receipt_bytes, 0);
  assert.equal(firstPolicy.available_bytes, policy.snapshot_bytes);

  for (const [route, body] of [[traces, trace("routing")], [observations, observe("routing")], [summaries, summary("routing")]]) {
    await api(control, route, {body, status: 404});
  }
  await api(collector, "operations", {status: 404});
  await api(collector, flow + "traces", {status: 404});
  await api(collector, flow + "reviews", {body: {}, status: 404});
  await api(collector, traces, {body: trace("invalid-token"), actor: "invalid-credential", status: 401});
  await api(collector, traces, {body: trace("wrong-role"), actor: "reader", status: 403});
  const object = sql(`SELECT coalesce(object_id,'empty') FROM cp_projects WHERE scope=${sandbox}`);
  const oldWriter = await api(oldControl, traces, {body: trace("stale-control"), status: 500});
  assert.equal(oldWriter.result.code, "STORAGE_ERROR");
  await start("serve", "disabled-after-binding", undefined, /cannot reopen with collector admission disabled/);
  assert.equal(sql(`SELECT coalesce(object_id,'empty') FROM cp_projects WHERE scope=${sandbox}`), object);
  assert.deepEqual(await usage(control), [0, 0, 0]);

  const batchLimit = await api(collector, traces,
    {body: pad(trace("oversize"), policy.batch_bytes + 1), status: 413});
  assert.equal(batchLimit.result.code, "COLLECTOR_BATCH_LIMIT");
  const eventLimit = await api(collector, observations, {body: observe("one", "two", "three"), status: 413});
  assert.equal(eventLimit.result.code, "COLLECTOR_BATCH_LIMIT");
  const unsupported = await api(collector, traces, {body: trace("compressed"), headers: {"content-encoding": "gzip"}, status: 415});
  assert.equal(unsupported.result.code, "COLLECTOR_ENCODING");
  await api(collector, traces, {body: "{", status: [400, 422]});
  const priorScratch = scratchCount();
  await api(collector, traces, {body: {events: [{...traceEvent("invalid-event"),seq:0}]}, status: 422});
  assert.equal(scratchCount(), priorScratch);
  const slow = await stalledBody(collector);
  assert.equal(slow.status, 408, slow.body);
  assert.equal(JSON.parse(slow.body).code, "COLLECTOR_BODY_TIMEOUT");
  assert.deepEqual(await usage(control), [0, 0, 0]);

  const original = trace("wire");
  const padded = pad(original, 1000);
  const receipt = randomUUID();
  const delivered = await api(collector, traces, {body: padded, id: receipt});
  assert.equal(delivered.result.accepted, 1);
  assert.deepEqual(await usage(control), [1, 1, 1000]);
  const duplicatedReceipt = await api(replica, traces, {body: padded, id: receipt});
  assert.deepEqual(duplicatedReceipt.result, delivered.result);
  await api(replica, traces, {body: trace("changed"), id: receipt, status: 409});
  assert.deepEqual(await usage(control), [1, 1, 1000]);

  await stop(collector.child);
  collector = await start("collect", "restart", policy);
  assert.deepEqual((await api(collector, traces, {body: padded, id: receipt})).result, delivered.result);
  const duplicateInput = pad(original, 400);
  assert.equal((await api(replica, traces, {body: duplicateInput})).result.duplicate, 1);
  assert.deepEqual(await usage(control), [2, 2, 1400]);
  const delayed = observe("rate-limited");
  const delayedKey = randomUUID();
  expectQuota(await api(collector, observations, {body: delayed, status: 429, id: delayedKey}));
  assert.deepEqual((await api(replica, traces, {body: padded, id: receipt})).result, delivered.result);
  assert.deepEqual(await usage(control), [2, 2, 1400]);
  const traceRead = (await api(control, flow + "traces?run=trace-wire", {actor: "reader"})).result;
  assert.equal(traceRead.event_count, 1);

  expire();
  assert.deepEqual(await usage(control), [0, 0, 0]);
  await api(collector, observations, {body: delayed, id: delayedKey});
  const twice = observe("twice-first", "twice-second");
  await api(replica, observations, {body: twice});
  const measured = [2, 3, Buffer.byteLength(wire(delayed)) + Buffer.byteLength(wire(twice))];
  assert.deepEqual(await usage(control), measured);
  expectQuota(await api(replica, traces, {body: trace("event-rate-limited"), status: 429}));
  assert.deepEqual(await usage(control), measured);

  expire();
  await lockedTenant(async () => {
    const waiting = api(collector, traces, {body: trace("locked"), status: 429});
    await eventually(() => sql(`SELECT count(*)>0 FROM pg_stat_activity
      WHERE wait_event_type='Lock' AND query LIKE '%cp_projects%'`) === "t", "Collector never reached the locked project");
    const [busy, peer] = await Promise.all([
      api(collector, traces, {body: trace("overload"), status: 429}),
      api(collector, summaries, {actor: "second", body: summary("isolation")}),
    ]);
    assert.equal(busy.result.code, "COLLECTOR_BUSY");
    assert.equal(peer.result.accepted, 1);
    assert.equal((await waiting).result.code, "COLLECTOR_BUSY");
    assert.deepEqual(await usage(control), [0, 0, 0]);
  });
  assert.deepEqual(await usage(control, "second"), [1, 1, Buffer.byteLength(wire(summary("isolation")))]);
  await api(control, "runs/summary-isolation/calls", {actor: "second"});
  const snapshot = sql(`SELECT object_id FROM cp_projects WHERE scope=${sandbox}`);
  assert.ok(readFileSync(join(objects, snapshot)).length > 0);

  // The registry copy binds the same authority, even for a process that
  // started before enrollment. Control reads never spend capture quota.
  const detail = flow.slice(0, -1);
  const projections = () => Number(sql(`SELECT count(*) FROM cp_workflow_reads WHERE scope=${sandbox}`));
  const registration = (await api(control, detail)).result;
  assert.equal(registration.id, "research");
  const measuredRegistry = await meter(control);
  assert.equal(measuredRegistry.registry_rows, 1);
  assert.equal(measuredRegistry.registry_bytes, Number(sql(
    `SELECT octet_length(response) FROM cp_workflow_reads WHERE scope=${sandbox}`)));
  assert.equal(projections(), 1);
  assert.equal((await api(oldControl, detail, {status: 500})).result.code, "STORAGE_ERROR");
  assert.deepEqual(await usage(control), [0, 0, 0]);

  const replaces = {sandbox: firstPolicy.policy_sha256, second: secondPolicy.policy_sha256};
  const next = {...policy, epoch: 2, batches_per_minute: 1, events_per_minute: 4};
  await start("collect", "untrusted-replacement", next, /changed without an exact next epoch/);
  const nextControl = await start("serve", "rotated-control", {...next, replaces});
  const nextCollector = await start("collect", "rotated-collector", {...next, replaces});
  const nextReplica = await start("collect", "rotated-replica", {...next, replaces});
  const nextFirst = await meter(nextControl);
  const nextSecond = await meter(nextControl, "second");
  assert.equal(nextFirst.epoch, 2);
  assert.notEqual(nextFirst.policy_sha256, firstPolicy.policy_sha256);

  assert.equal(projections(), 0);
  assert.equal((await api(control, detail, {status: 500})).result.code, "STORAGE_ERROR");
  assert.equal(projections(), 0);
  const cold = await Promise.all(Array.from({length: 4}, () => api(nextControl, detail)));
  assert.ok(cold.every(({result}) => result.id === registration.id));
  assert.equal(projections(), 1);
  assert.deepEqual((await api(nextControl, detail)).result, registration);

  const staleReplica = await api(replica, traces, {body: padded, id: receipt, status: 500});
  assert.equal(staleReplica.result.code, "STORAGE_ERROR");
  assert.deepEqual(await usage(nextControl), [0, 0, 0]);
  const submitted = observe("rotated");
  const contenders = await Promise.all([
    api(nextCollector, observations, {body: submitted, status: [200, 429]}),
    api(nextReplica, observations, {body: submitted, status: [200, 429]}),
  ]);
  assert.equal(contenders.filter(reply => reply.result.accepted === 1).length, 1);
  assert.equal(contenders.filter(reply => reply.result.code === "COLLECTOR_QUOTA").length, 1);
  expectQuota(contenders.find(reply => reply.result.code === "COLLECTOR_QUOTA"));
  assert.deepEqual(await usage(nextControl), [1, 1, Buffer.byteLength(wire(submitted))]);

  // A policy digest alone cannot authorize edited numeric limits.
  const currentObject = sql(`SELECT object_id FROM cp_projects WHERE scope=${sandbox}`);
  sql(`UPDATE cp_intake_policies SET bytes_per_minute=bytes_per_minute+1 WHERE scope=${sandbox}`);
  const tampered = await api(nextCollector, observations, {body: observe("tampered-limits"), status: 500});
  assert.equal(tampered.result.code, "STORAGE_ERROR");
  assert.equal(sql(`SELECT object_id FROM cp_projects WHERE scope=${sandbox}`), currentObject);
  sql(`UPDATE cp_intake_policies SET bytes_per_minute=${next.bytes_per_minute} WHERE scope=${sandbox}`);
  assert.deepEqual(await usage(nextControl), [1, 1, Buffer.byteLength(wire(submitted))]);

  // Leave one byte of headroom so size preflight succeeds but the
  // materialized snapshot and its receipt exceed their combined ceiling.
  const existing = sql(`SELECT object_id FROM cp_projects WHERE scope=${sandbox}`);
  const existingBytes = readFileSync(join(objects, existing)).length;
  assert.ok(existingBytes > 4096);
  const snapshotMeter = await meter(nextControl);
  const priorReceipts = receiptBytes();
  assert.equal(snapshotMeter.snapshot_bytes, existingBytes);
  assert.equal(snapshotMeter.receipt_bytes, priorReceipts);
  assert.equal(snapshotMeter.available_bytes, policy.snapshot_bytes - existingBytes - priorReceipts);
  const closeCap = {...next, epoch: 3, batches_per_minute: 4, snapshot_bytes: existingBytes + priorReceipts + 1,
    replaces: {sandbox: nextFirst.policy_sha256, second: nextSecond.policy_sha256}};
  const cappedControl = await start("serve", "capped-control", closeCap);
  const cappedCollector = await start("collect", "capped-collector", closeCap);
  const cappedFirst = await meter(cappedControl);
  const cappedSecond = await meter(cappedControl, "second");
  assert.equal(cappedFirst.available_bytes, 1);
  const prior = await usage(cappedControl);
  sql(`CREATE TABLE test_intents(object_id text);
       CREATE FUNCTION record_test_intent() RETURNS trigger LANGUAGE plpgsql AS $$
       BEGIN INSERT INTO test_intents VALUES (NEW.object_id); RETURN NEW; END $$;
       CREATE TRIGGER record_test_intent AFTER INSERT ON cp_snapshot_objects
       FOR EACH ROW WHEN (NEW.has_scratch) EXECUTE FUNCTION record_test_intent()`);
  const afterMaterialization = await api(cappedCollector, observations,
    {body: observe("storage-limited-after-materialization"), status: 413});
  assert.equal(afterMaterialization.result.code, "COLLECTOR_STORAGE_LIMIT");
  assert.equal(sql("SELECT count(*) FROM test_intents"), "1");
  assert.equal(scratchCount(), 0);
  assert.deepEqual(await usage(cappedControl), prior);
  assert.equal(sql(`SELECT object_id FROM cp_projects WHERE scope=${sandbox}`), existing);
  assert.equal(receiptBytes(), priorReceipts);

  const lean = {...closeCap, epoch: 4, snapshot_bytes: 4096,
    replaces: {sandbox: cappedFirst.policy_sha256, second: cappedSecond.policy_sha256}};
  const leanControl = await start("serve", "bounded-control", lean);
  const leanCollector = await start("collect", "bounded-collector", lean);
  const leanFirst = await meter(leanControl);
  const leanSecond = await meter(leanControl, "second");
  assert.equal(leanFirst.available_bytes, 0);
  assert.equal(projections(), 0);
  assert.ok(Buffer.byteLength(JSON.stringify(registration)) > lean.snapshot_bytes);
  assert.deepEqual((await api(leanControl, detail)).result, registration);
  assert.equal(projections(), 0);
  assert.equal(sql("SELECT count(*) FROM test_intents"), "2");
  const bounded = await meter(leanControl);
  assert.equal(bounded.registry_bytes, 0);
  assert.equal(bounded.registry_rows, 0);
  const oversize = await api(leanCollector, observations, {body: observe("storage-limited-before-materialization"), status: 413});
  assert.equal(oversize.result.code, "COLLECTOR_STORAGE_LIMIT");
  assert.equal(sql("SELECT count(*) FROM test_intents"), "2");
  assert.deepEqual(await usage(leanControl), prior);
  assert.equal(sql(`SELECT object_id FROM cp_projects WHERE scope=${sandbox}`), existing);

  // The same pinning and quotas also work when the control listener takes
  // the capture routes itself.
  const integrated = {...policy, split: false, epoch: 5, bytes_per_minute: 900,
    replaces: {sandbox: leanFirst.policy_sha256, second: leanSecond.policy_sha256}};
  const unified = await start("serve", "integrated", integrated);
  await start("collect", "integrated-dedicated-refused", integrated, /requires collector\.split/);
  const integratedUsage = await usage(unified);
  const impossible = await api(unified, traces, {body: pad(trace("impossible"), 1000), status: 413});
  assert.equal(impossible.result.code, "COLLECTOR_BATCH_LIMIT");
  assert.equal(impossible.result.retryable, false);
  assert.deepEqual(await usage(unified), integratedUsage);
  const oldCount = integratedUsage[0];
  const integratedBody = trace("integrated");
  assert.equal((await api(unified, traces, {body: integratedBody})).result.accepted, 1);
  assert.equal((await usage(unified))[0], oldCount + 1);
  const integratedTrace = (await api(unified, flow + "traces?run=trace-integrated", {actor: "reader"})).result;
  assert.equal(integratedTrace.event_count, 1);

  console.log("Collector passed · split routing, exact quotas, overload isolation, restart, rotation and storage fencing");
} finally {
  await Promise.all(services.map(stop));
  if (databaseStarted) run("pg_ctl", "-D", cluster, "-m", "fast", "-w", "stop");
  rmSync(root, {recursive: true, force: true});
}

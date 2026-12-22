// Local placement fencing with one disposable PostgreSQL authority and two cells.
import assert from "node:assert/strict";
import {execFileSync, spawn, spawnSync} from "node:child_process";
import {createHash, generateKeyPairSync, randomBytes, randomUUID, sign} from "node:crypto";
import {once} from "node:events";
import {mkdirSync, mkdtempSync, realpathSync, renameSync, rmSync, writeFileSync} from "node:fs";
import {join} from "node:path";
import {setTimeout as sleep} from "node:timers/promises";

const root = realpathSync(mkdtempSync("/tmp/cp-placement-"));
const cluster = join(root, "db");
const objects = join(root, "objects");
const isolated = join(root, "empty-objects");
const bin = "target/debug/contextplay";
const workflow = "platform/workflows/research";
const capture = workflow + "/observations";
const projectScope = `'["sandbox","studio"]'`;
const siblingScope = `'["second","studio"]'`;
const authority = "placement-lab";
const region = "local";
const key = () => randomBytes(32).toString("base64");
const env = {...process.env, CONTEXTPLAY_DB_URL: "host=" + root + " user=contextplay dbname=postgres",
  CONTEXTPLAY_SIGNING_KEY: key(), CONTEXTPLAY_SANDBOX_KEY: key(), CONTEXTPLAY_PEER_KEY: key(),
  CONTEXTPLAY_AUTHOR_TOKEN: key(), CONTEXTPLAY_PEER_TOKEN: key()};
for (const name of ["CONFIG","URL","TOKEN","OLLAMA_ENDPOINT","PLANNER_PYTHON_NATIVE"]) delete env["CONTEXTPLAY_" + name];
const actors = {sandbox: env.CONTEXTPLAY_AUTHOR_TOKEN, second: env.CONTEXTPLAY_PEER_TOKEN};
const roles = ["viewer", "payload", "editor", "collector", "operator", "replay"];
const tenants = [
  {name: "sandbox", key_env: "CONTEXTPLAY_SANDBOX_KEY",
    members: [{actor: "author", token_env: "CONTEXTPLAY_AUTHOR_TOKEN", roles}]},
  {name: "second", key_env: "CONTEXTPLAY_PEER_KEY",
    members: [{actor: "peer", token_env: "CONTEXTPLAY_PEER_TOKEN", roles}]},
];
const baseConfig = {
  region, database_env: "CONTEXTPLAY_DB_URL", signing_key_env: "CONTEXTPLAY_SIGNING_KEY",
  objects, manifest_seconds: 300, review_seconds: 3600, lease_seconds: 60, poll_ms: 500,
  collector: {enabled: true, split: true, lock_timeout_ms: 15000},
  queue: {calls_per_minute: 4}, tenants,
};
const keys = generateKeyPairSync("ed25519");
const rogue = generateKeyPairSync("ed25519");
const publicKey = keys.publicKey.export({format: "der", type: "spki"}).subarray(-32).toString("base64");
const domain = Buffer.from("contextplay.placement.v1\0");
const unix = () => Math.floor(Date.now() / 1000);
const epochTime = unix() - 15;
const routes = "routes.json";
function route(tenant, cell, epoch, state, previous = null, extra = {}) {
  return {
    format: 1, authority, tenant, project: "studio", region, cell,
    legal_regions: [region], epoch, state, previous_sha256: previous,
    issued_at: epochTime + epoch, expires_at: epochTime + 1200, ...extra,
  };
}
function signRoute(payload, signer = keys.privateKey) {
  const bytes = Buffer.from(JSON.stringify(payload));
  return {
    payload: bytes.toString("base64"),
    signature: sign(null, Buffer.concat([domain, bytes]), signer).toString("base64"),
  };
}
const digest = envelope => createHash("sha256").update(Buffer.from(envelope.payload, "base64")).digest("hex");
const place = (cell, territory = tenants, directory = objects) => ({
  ...baseConfig, tenants: territory, objects: directory, placement: {cell, public_key: publicKey, authority, routes},
});
const run = (file, ...args) => execFileSync(file, args, {env, encoding: "utf8", timeout: 30000,
  stdio: ["ignore", "pipe", "inherit"]});
const sql = query => run("psql","-XAt","-v","ON_ERROR_STOP=1",env.CONTEXTPLAY_DB_URL,"-c",query).trim();
const object = () => sql(`SELECT object_id FROM cp_projects WHERE scope=${projectScope}`);
const services = [];
let oldWorker;
let expiringWorker;
let databaseStarted = false;

function team(name, settings) {
  const file = join(root, name + ".yaml");
  writeFileSync(file, JSON.stringify(settings));
  return file;
}
async function install(name, settings, envelopes, refusal) {
  const file = team(name, settings);
  writeFileSync(join(root, routes), JSON.stringify(envelopes));
  let result;
  for (let attempt = 0; attempt < 20; attempt++) {
    result = spawnSync(bin, ["placement", "--team", file], {env, encoding: "utf8", timeout: 15000});
    assert.equal(result.error, undefined);
    if (!result.stderr.includes("Placement scope is busy")) break;
    await sleep(40);
  }
  assert.doesNotMatch(result.stderr, /Placement scope is busy/, "Signed installation never acquired its scope lock");
  if (!refusal) assert.equal(result.status, 0, result.stderr);
  else {
    assert.ok(result.status > 0, "Invalid placement was installed: " + name);
    assert.match(result.stderr, refusal, name);
  }
  return refusal ? undefined : JSON.parse(result.stdout);
}

async function eventually(predicate, message) {
  const until = Date.now() + 10000;
  while (Date.now() < until) {
    if (predicate()) return;
    await sleep(20);
  }
  assert.fail(message);
}

async function start(mode, tag, settings, refusal) {
  const file = team(tag, settings);
  const child = spawn(bin, [mode, "--team", file, "--listen", "127.0.0.1:0"],
    {env, stdio: ["ignore", "ignore", "pipe"]});
  services.push(child);
  let log = "";
  child.stderr.on("data", chunk => { log += chunk; });
  await eventually(() => /http:\/\/127\.0\.0\.1:\d+/.test(log) || child.exitCode !== null,
    "Server did not start: " + tag);
  const url = log.match(/http:\/\/127\.0\.0\.1:\d+/)?.[0];
  if (refusal) {
    assert.ok(!url && child.exitCode > 0, "Stale listener started: " + tag);
    assert.match(log, refusal, tag);
    return null;
  }
  assert.ok(url, log);
  return {child, team: file, base: url + "/v1/projects/studio/"};
}

async function api(server, path, {actor = "sandbox", body, status = 200, id = randomUUID(), requestEpoch, responseEpoch} = {}) {
  const response = await fetch(server.base + path, {
    method: body === undefined ? "GET" : "POST", body: JSON.stringify(body),
    headers: {authorization: "Bearer " + actors[actor], "content-type": "application/json", "idempotency-key": id,
      ...(requestEpoch === undefined ? {} : {"x-contextplay-placement-epoch": String(requestEpoch)})},
    signal: AbortSignal.timeout(15000),
  });
  const text = await response.text();
  const result = response.headers.get("content-type")?.includes("json") && text ? JSON.parse(text) : text;
  assert.equal(response.status, status, path + " " + JSON.stringify(result));
  if (responseEpoch !== undefined) assert.equal(response.headers.get("x-contextplay-placement-epoch"), String(responseEpoch));
  return result;
}
const expectFence = async (server, path, options = {}) => {
  const result = await api(server, path, {...options, status: 503});
  assert.equal(result.code, "PLACEMENT_UNAVAILABLE");
};
const observation = id => ({events: [{
  format: 1, id, run_id: id, invocation_id: "assistant", attempt: 0, framework: "langgraph",
  kind: "agent", boundary: "framework_hook", fidelity: "metadata", path: ["analysis"], status: "complete",
}]});

async function stop(child) {
  if (child.exitCode === null && child.signalCode === null) {
    const exited = once(child, "exit");
    child.kill();
    await exited;
  }
}

async function lockProject(exercise, scope = projectScope) {
  const locker = spawn("psql", ["-XAt","-v","ON_ERROR_STOP=1",env.CONTEXTPLAY_DB_URL],
    {env, stdio: ["pipe","pipe","inherit"]});
  const done = once(locker,"exit");
  let output = "";
  locker.stdout.on("data", part => { output += part; });
  locker.stdin.write(`BEGIN; SELECT scope FROM cp_projects WHERE scope=${scope} FOR UPDATE; SELECT 'ready';\n`);
  try {
    await eventually(() => output.includes("ready"), "Could not lock the fixture project");
    await exercise();
  } finally {
    locker.stdin.end("COMMIT;\n\\q\n");
    assert.deepEqual(await done, [0, null]);
  }
}

function poolEvents(log) {
  return log.split("\n").flatMap(line => {
    try {
      const event = JSON.parse(line);
      return event.event === "worker_pool" ? [event] : [];
    } catch {
      return [];
    }
  });
}

try {
  run("initdb","-U","contextplay","-D",cluster,"-A","trust","--no-locale","-E","UTF8");
  run("pg_ctl","-D",cluster,"-l",join(root,"postgres.log"),"-o",
    "-k " + root + " -c listen_addresses='' -c shared_buffers=16MB","-w","start");
  databaseStarted = true;
  const legacy = await start("serve", "legacy-control", baseConfig);
  const legacyCapture = await start("collect", "legacy-collector", baseConfig);
  const notice = observation("original");
  const receipt = randomUUID();
  const original = await api(legacyCapture, capture, {body: notice, id: receipt});
  assert.equal(original.accepted, 1);
  const graph = await api(legacy, workflow + "/graphs/original");
  const baseline = await api(legacy, workflow);
  await api(legacyCapture, capture, {actor: "second", body: observation("peer-original")});
  const originalObject = object();
  assert.ok(originalObject);

  const signedA = signRoute(route("sandbox", "a", 1, "active"));
  const signedSecond = signRoute(route("second", "a", 1, "active"));
  const a = place("a");
  const onlyA = place("a", [tenants[0]]);
  const b = place("b", [tenants[0]]);
  await install("bad-signature", onlyA, [signRoute(route("sandbox", "a", 1, "active"), rogue.privateKey)], /Invalid placement signature/);
  await install("changed-body", onlyA, [{
    ...signedA,
    payload: Buffer.from(JSON.stringify(route("sandbox", "a", 1, "active", null, {expires_at: epochTime + 1199}))).toString("base64"),
  }], /Invalid placement signature/);
  await install("wrong-region", onlyA, [signRoute(route("sandbox", "a", 1, "active", null,
    {region: "outside", legal_regions: ["outside"]}))], /not current for the configured authority/);
  await install("expired-initial", onlyA, [signRoute(route("sandbox", "a", 1, "active", null,
    {expires_at: unix() - 1}))], /not current for the configured authority/);
  assert.deepEqual(await api(legacy, workflow + "/graphs/original"), graph);
  assert.equal(object(), originalObject);

  await install("enroll", a, [signedA, signedSecond]);
  await expectFence(legacy, workflow);
  await expectFence(legacyCapture, capture, {body: notice, id: receipt});
  await start("serve", "removed-settings", baseConfig, /settings are required for an enrolled scope/);
  await start("collect", "removed-collector-settings", baseConfig, /settings are required for an enrolled scope/);
  // The signed input file belongs only to the installer.
  renameSync(join(root, routes), join(root, "installed-routes.json"));
  const old = await start("serve", "active-a", a);
  const oldCapture = await start("collect", "active-a-collector", a);
  assert.deepEqual(await api(old, workflow, {requestEpoch: 1, responseEpoch: 1}), baseline);
  await expectFence(old, workflow, {requestEpoch: 2});
  assert.deepEqual(await api(oldCapture, capture, {body: notice, id: receipt}), original);

  const direct = signRoute(route("sandbox", "b", 2, "active", digest(signedA)));
  await install("no-direct-move", b, [direct], /require a frozen predecessor/);
  const wrongPrevious = signRoute(route("sandbox", "a", 2, "frozen", "0".repeat(64)));
  await install("wrong-predecessor", onlyA, [wrongPrevious], /must link the next epoch/);
  // Keep the sandbox job behind a durable quota until after placement
  // moves. Prove the existing worker reached its poll loop with a peer job.
  sql(`INSERT INTO cp_queue_charges(id,scope,reserved) VALUES('placement-test-quota',${projectScope},4)`);
  const oldWorkerTeam = team("old-worker", a);
  oldWorker = spawn(bin, ["worker", "--team", oldWorkerTeam], {env, stdio: ["ignore", "ignore", "inherit"]});
  const ready = await api(old, "jobs", {actor: "second", body: {scope: "prompt"}, status: 202});
  await eventually(() => sql(`SELECT state FROM cp_jobs WHERE id='${ready.id}'`) === "complete",
    "Original worker did not complete the initial sibling job");
  const queued = await api(old, "jobs", {body: {scope: "prompt"}, status: 202});
  const jobPath = "jobs/" + queued.id;
  const progress = await fetch(old.base + jobPath + "/events", {
    headers: {authorization: "Bearer " + actors.sandbox},
    signal: AbortSignal.timeout(12000),
  });
  assert.equal(progress.status, 200);
  assert.match(progress.headers.get("content-type"), /text\/event-stream/);
  const progressReader = progress.body.getReader();
  const initialProgress = await progressReader.read();
  assert.equal(initialProgress.done, false);
  assert.match(Buffer.from(initialProgress.value).toString(), /"state":"queued"/);

  const frozenPayload = route("sandbox", "a", 2, "frozen", digest(signedA));
  const roguePublic = rogue.publicKey.export({format: "der", type: "spki"}).subarray(-32).toString("base64");
  await install("wrong-pinned-operator-key", {...onlyA, placement: {...onlyA.placement, public_key: roguePublic}},
    [signRoute(frozenPayload, rogue.privateKey)], /authority or key differs from the enrolled binding/);
  const frozen = signRoute(frozenPayload);
  await install("freeze", onlyA, [frozen]);
  await expectFence(old, workflow + "/graphs/original");
  await expectFence(oldCapture, capture, {body: notice, id: receipt});
  let remainingProgress = "";
  for (;;) {
    const part = await progressReader.read();
    if (part.done) break;
    remainingProgress += Buffer.from(part.value).toString();
  }
  assert.doesNotMatch(remainingProgress, /"state":"(?:running|complete)"/);
  assert.ok(await api(old, workflow + "/graphs/peer-original", {actor: "second"}));
  assert.equal((await api(oldCapture, capture, {actor: "second", body: observation("peer-during-freeze")})).accepted, 1);
  await start("serve", "frozen-a", onlyA, /not active for this cell and region/);
  await start("serve", "premature-b", b, /not active for this cell and region/);

  const activated = signRoute(route("sandbox", "b", 3, "active", digest(frozen)));
  await install("cross-region-transfer", {...b, region: "outside"}, [signRoute(
    route("sandbox", "b", 3, "active", digest(frozen), {region: "outside", legal_regions: [region, "outside"]}),
  )], /must link the next epoch/);
  mkdirSync(isolated);
  await install("wrong-object-volume", place("b", [tenants[0]], isolated), [activated], /authenticate state for placement activation/);
  const activatedStatus = (await install("activate-b", b, [activated])).routes[0];
  assert.equal(activatedStatus.changed, true);
  assert.equal(activatedStatus.payload_sha256, digest(activated));
  assert.deepEqual((await install("exact-installer-retry", b, [activated])).routes[0], {...activatedStatus, changed: false});
  await install("replayed-epoch", onlyA, [signedA], /must link the next epoch/);

  sql(`CREATE TABLE saved_test_anchor AS SELECT * FROM cp_placement_anchors WHERE scope=${projectScope}`);
  try {
    sql(`UPDATE cp_placement_anchors SET epoch=1,payload_sha256='${digest(signedA)}'
      WHERE scope=${projectScope}`);
    await start("serve", "rewound-anchor-a", onlyA, /anchor does not match/);
    sql(`DELETE FROM cp_placement_anchors WHERE scope=${projectScope}`);
    assert.equal(sql(`SELECT count(*) FROM cp_placement_history WHERE scope=${projectScope}`), "3");
    await start("serve", "missing-anchor-unconfigured", {...baseConfig, tenants:[tenants[0]]}, /anchor does not match/);
  } finally {
    sql(`DELETE FROM cp_placement_anchors WHERE scope=${projectScope};
      INSERT INTO cp_placement_anchors SELECT * FROM saved_test_anchor;
      DROP TABLE saved_test_anchor`);
  }
  await start("serve", "stale-a", a, /not active for this cell and region/);
  await start("collect", "stale-a-collector", a, /not active for this cell and region/);
  await start("serve", "active-b-wrong-volume", place("b", [tenants[0]], isolated), /authenticate state on the startup placement volume/);
  await start("collect", "active-b-collector-wrong-volume", place("b", [tenants[0]], isolated), /authenticate state on the startup placement volume/);
  const current = await start("serve", "active-b", b);
  const currentCapture = await start("collect", "active-b-collector", b);
  await expectFence(old, workflow);
  await expectFence(oldCapture, capture, {body: notice, id: receipt});
  assert.deepEqual(await api(current, workflow + "/graphs/original"), graph);
  await expectFence(current, workflow, {requestEpoch: 1});
  assert.deepEqual(await api(current, workflow, {requestEpoch: 3, responseEpoch: 3}), baseline);
  assert.equal(object(), originalObject);
  assert.deepEqual(await api(currentCapture, capture, {body: notice, id: receipt}), original);
  assert.equal(object(), originalObject);
  assert.equal((await api(currentCapture, capture, {body: observation("after-transfer")})).accepted, 1);
  assert.ok(await api(old, workflow + "/graphs/peer-during-freeze", {actor: "second"}));
  // The old worker can only claim the sibling job. Leave the relocated
  // sandbox's job queued until a worker with B's current placement claims it.
  sql("DELETE FROM cp_queue_charges WHERE id='placement-test-quota'");
  const siblingJob = await api(old, "jobs", {actor: "second", body: {scope: "prompt"}, status: 202});
  await eventually(() => sql(`SELECT state FROM cp_jobs WHERE id='${siblingJob.id}'`) === "complete",
    "Old A worker stopped servicing the sibling tenant after transfer");
  assert.equal((await api(old, "jobs/" + siblingJob.id, {actor: "second"})).attempt, 1);
  await stop(oldWorker);
  const migratedJob = await api(current, jobPath);
  assert.equal(migratedJob.state, "queued");
  assert.equal(migratedJob.attempt, 0);
  run(bin, "worker", "--team", current.team, "--once");
  const completedJob = await api(current, jobPath);
  assert.equal(completedJob.state, "complete", JSON.stringify(completedJob.result));
  assert.equal(completedJob.attempt, 1);

  const restarted = await start("serve", "active-b-restart", b);
  assert.deepEqual(await api(restarted, workflow + "/graphs/original"), graph);
  // Put both tenants on B for the active-job expiry regression. The sibling
  // keeps a long deadline while sandbox renews for only a few seconds.
  const secondFrozen = signRoute(route("second", "a", 2, "frozen", digest(signedSecond)));
  await install("freeze-second", place("a", [tenants[1]]), [secondFrozen]);
  const secondActive = signRoute(route("second", "b", 3, "active", digest(secondFrozen)));
  await install("activate-second", place("b", [tenants[1]]), [secondActive]);
  const bothB = {...place("b"), lease_seconds: 3, poll_ms: 80,
    autoscaling: {enabled: true, max_slots: 2, scale_up_step: 1, idle_ms: 300}};
  const shortExpiry = unix() + 12;
  const renewed = signRoute(route("sandbox", "b", 4, "active", digest(activated),
    {issued_at: unix() - 1, expires_at: shortExpiry}));
  await install("renew-b", b, [renewed]);
  await expectFence(restarted, workflow);
  const expiringControl = await start("serve", "expiring-b-control", bothB);
  const expiring = await start("collect", "expiring-b", bothB);
  const expiringWorkerTeam = team("expiring-b-worker", bothB);
  // Earlier single-worker assertions used this sibling's allowance. Reset
  // only its synthetic charges before measuring the new pool.
  sql(`DELETE FROM cp_queue_charges WHERE scope=${siblingScope}`);
  expiringWorker = spawn(bin, ["worker", "--team", expiringWorkerTeam], {
    env, stdio: ["ignore", "ignore", "pipe"],
  });
  let expiringWorkerLog = "";
  expiringWorker.stderr.on("data", part => { expiringWorkerLog += part; });
  const activeWorkerPid = expiringWorker.pid;
  assert.ok(activeWorkerPid);
  await eventually(() => poolEvents(expiringWorkerLog).some(event =>
    event.state === "ready" && event.slots === 1 && event.busy === 0 && event.max_slots === 2),
  "B autoscaling worker did not report one warm slot");
  const siblingReady = await api(expiringControl, "jobs", {actor: "second", body: {scope: "prompt"}, status: 202});
  await eventually(() => sql(`SELECT state FROM cp_jobs WHERE id='${siblingReady.id}'`) === "complete",
    "B worker did not complete the sibling setup job");
  // Hold admission until the sandbox project row is locked. Worker startup
  // has finished, so the next blocking project read belongs to job execution.
  sql(`INSERT INTO cp_queue_charges(id,scope,reserved) VALUES('expiring-job-quota',${projectScope},4)`);
  const expiringJob = await api(expiringControl, "jobs", {body: {scope: "prompt"}, status: 202});
  const beforeExpiry = object();
  const expiringKey = randomUUID();
  let delayed;
  await lockProject(async () => {
    sql("DELETE FROM cp_queue_charges WHERE id='expiring-job-quota'");
    await eventually(() => sql(`SELECT state='running' AND fence=1 FROM cp_jobs WHERE id='${expiringJob.id}'`) === "t",
      "B worker did not admit the sandbox job");
    await eventually(() => sql(`SELECT count(*)>0 FROM pg_stat_activity
      WHERE wait_event_type='Lock' AND query LIKE 'SELECT object_id FROM cp_projects%FOR UPDATE'`) === "t",
    "Admitted job did not block on the sandbox project row");
    assert.ok(Date.now() < shortExpiry * 1000, "Sandbox job was not executing before signed expiry");
    const parallelSibling = await api(expiringControl, "jobs", {
      actor: "second", body: {scope: "prompt"}, status: 202,
    });
    await eventually(() => poolEvents(expiringWorkerLog).some(event =>
      event.state === "scaled" && event.slots === 2 && event.busy === 2),
    "Autoscaler did not add a real sibling slot while sandbox was blocked");
    await eventually(() => sql(`SELECT state FROM cp_jobs WHERE id='${parallelSibling.id}'`) === "complete",
      "Sibling slot did not complete while sandbox still held its active job");
    assert.ok(Date.now() < shortExpiry * 1000, "The concurrent sibling did not complete before sandbox expiry");
    delayed = expectFence(expiring, capture, {body: observation("blocked-at-expiry"), id: expiringKey});
    await eventually(() => sql(`SELECT count(*)>0 FROM pg_stat_activity
      WHERE wait_event_type='Lock' AND query LIKE 'SELECT object_id FROM cp_projects%FOR NO KEY UPDATE'`) === "t",
    "Capture did not wait behind the same project lock");
    await sleep(Math.max(0, shortExpiry * 1000 - Date.now()) + 100);
  });
  await delayed;
  assert.equal(sql(`SELECT count(*) FROM cp_requests WHERE request_key='${expiringKey}'`), "0");
  assert.equal(object(), beforeExpiry);
  const siblingAfterExpiry = await api(expiringControl, "jobs", {
    actor: "second", body: {scope: "prompt"}, status: 202,
  });
  await eventually(() => sql(`SELECT state FROM cp_jobs WHERE id='${siblingAfterExpiry.id}'`) === "complete",
    "A sibling job did not complete on the original B worker after active-job expiry");
  assert.equal(expiringWorker.pid, activeWorkerPid);
  assert.equal(expiringWorker.exitCode, null);
  assert.equal(expiringWorker.signalCode, null);
  assert.equal((await api(expiringControl, "jobs/" + siblingAfterExpiry.id, {actor: "second"})).attempt, 1);
  assert.equal(sql(`SELECT state <> 'complete' AND result IS NULL FROM cp_jobs WHERE id='${expiringJob.id}'`), "t");
  assert.equal(sql(`SELECT count(*) FROM cp_requests WHERE request_key='job-${expiringJob.id}'`), "0");
  assert.equal(object(), beforeExpiry);
  await expectFence(expiring, capture, {body: observation("after-expiry")});
  await start("collect", "expired-restart", b, /not active for this cell and region/);
  assert.equal((await api(expiring, capture, {actor: "second", body: observation("peer-after-expiry")})).accepted, 1);

  // Keep this exact autoscaling process alive through another handoff.
  await eventually(() => sql(`SELECT NOT EXISTS(SELECT 1 FROM cp_jobs WHERE scope=${projectScope}
    AND state='running' AND lease_until>clock_timestamp())`) === "t",
  "Expired sandbox worker lease did not drain");
  const frozenAgain = signRoute(route("sandbox", "b", 5, "frozen", digest(renewed), {issued_at: unix() - 1}));
  await install("freeze-expired-b", b, [frozenAgain]);
  const returned = signRoute(route("sandbox", "a", 6, "active", digest(frozenAgain), {issued_at: unix() - 1}));
  await install("return-expired-sandbox-to-a", onlyA, [returned]);
  const returnedControl = await start("serve", "returned-a-control", onlyA);
  assert.deepEqual(await api(returnedControl, workflow, {requestEpoch: 6, responseEpoch: 6}), baseline);
  assert.ok(await api(returnedControl, workflow + "/graphs/after-transfer"));
  await expectFence(expiringControl, workflow);
  assert.equal(expiringWorker.pid, activeWorkerPid);
  assert.equal(expiringWorker.exitCode, null);
  sql(`DELETE FROM cp_queue_charges WHERE scope=${siblingScope}`);
  const transferredSibling = await api(expiringControl, "jobs", {
    actor: "second", body: {scope: "prompt"}, status: 202,
  });
  await eventually(() => sql(`SELECT state FROM cp_jobs WHERE id='${transferredSibling.id}'`) === "complete",
    "The original B autoscaling worker stopped servicing the sibling after the live transfer");

  sql(`INSERT INTO cp_queue_charges(id,scope,reserved) VALUES('placement-drain-quota',${siblingScope},4)`);
  const acceptedAtDrain = await api(expiringControl, "jobs", {
    actor: "second", body: {scope: "prompt"}, status: 202,
  });
  const unclaimedAtDrain = await api(expiringControl, "jobs", {
    actor: "second", body: {scope: "prompt"}, status: 202,
  });
  const workerExit = once(expiringWorker, "exit");
  await lockProject(async () => {
    sql("DELETE FROM cp_queue_charges WHERE id='placement-drain-quota'");
    await eventually(() => sql(`SELECT state='running' AND fence=1 FROM cp_jobs WHERE id='${acceptedAtDrain.id}'`) === "t",
      "Autoscaling worker did not admit the drain fixture job");
    await eventually(() => sql(`SELECT count(*)>0 FROM pg_stat_activity
      WHERE wait_event_type='Lock' AND query LIKE 'SELECT object_id FROM cp_projects%FOR UPDATE'`) === "t",
    "Drain fixture job did not wait on the sibling project row");
    assert.equal(expiringWorker.pid, activeWorkerPid);
    assert.ok(expiringWorker.kill("SIGTERM"));
    await eventually(() => poolEvents(expiringWorkerLog).some(event => event.state === "draining" && event.busy === 1),
      "Autoscaling worker did not enter drain with an admitted sibling job");
    assert.equal(sql(`SELECT state='queued' AND fence=0 FROM cp_jobs WHERE id='${unclaimedAtDrain.id}'`), "t");
  }, siblingScope);
  assert.deepEqual(await workerExit, [0, null]);
  assert.ok(poolEvents(expiringWorkerLog).some(event =>
    event.state === "stopped" && event.slots === 0 && event.busy === 0));
  const drained = await api(expiringControl, "jobs/" + acceptedAtDrain.id, {actor: "second"});
  assert.equal(drained.state, "complete");
  assert.equal(drained.attempt, 1);
  assert.equal(sql(`SELECT state='queued' AND fence=0 FROM cp_jobs WHERE id='${unclaimedAtDrain.id}'`), "t");

  console.log("Placement passed · signed transitions, replay, active-job expiry and autoscaling drain");
} finally {
  if (oldWorker) await stop(oldWorker);
  if (expiringWorker) await stop(expiringWorker);
  await Promise.all(services.map(stop));
  if (databaseStarted) run("pg_ctl","-D",cluster,"-m","fast","-w","stop");
  rmSync(root, {recursive: true, force: true});
}

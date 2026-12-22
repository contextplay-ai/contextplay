// Private PostgreSQL fixture for immutable registry reads and projection recovery.
import assert from "node:assert/strict";
import {execFileSync, spawn} from "node:child_process";
import {randomBytes, randomUUID} from "node:crypto";
import {once} from "node:events";
import {mkdtempSync, readFileSync, realpathSync, renameSync, rmSync, writeFileSync} from "node:fs";
import {join, resolve} from "node:path";
import {setTimeout as sleep} from "node:timers/promises";

const root = realpathSync(mkdtempSync("/tmp/cp-registry-reads-"));
const cluster = join(root, "db");
const objects = join(root, "objects");
const grantsFile = join(root, "grants.json");
const config = join(root, "config.yaml");
const withLateCatalog = join(root, "config-late.yaml");
const bin = "target/debug/contextplay";
const platform = "platform/workflows";
const scope = `'["sandbox","studio"]'`;
const peerScope = `'["second","studio"]'`;
const databaseUrl = database => "host=" + root + " user=contextplay dbname=" + database;
const key = () => randomBytes(32).toString("base64");
const env = {...process.env, CONTEXTPLAY_DB_URL: databaseUrl("postgres"),
  CONTEXTPLAY_SIGNING_KEY: key(), CONTEXTPLAY_SANDBOX_KEY: key(), CONTEXTPLAY_SECOND_KEY: key()};
for (const setting of ["URL","CONFIG","TOKEN","OLLAMA_ENDPOINT","PLANNER_PYTHON_NATIVE"]) {
  delete env["CONTEXTPLAY_" + setting];
}
const actors = {
  author: ["viewer", "payload", "editor", "collector", "eraser", "operator"],
  reader: ["viewer", "payload", "reviewer"],
  metadata: ["viewer"],
  ungranted: ["viewer", "payload"],
  peer: ["viewer", "payload", "editor", "collector"],
};
const tokens = {};
const members = Object.entries(actors).map(([actor, roles]) => {
  const token_env = "REGISTRY_TEST_" + actor.toUpperCase();
  tokens[actor] = env[token_env] = key();
  return {actor, token_env, roles};
});
const settings = {
  region: "registry-local", source_grants: grantsFile,
  database_env: "CONTEXTPLAY_DB_URL", signing_key_env: "CONTEXTPLAY_SIGNING_KEY", objects,
  manifest_seconds: 300, review_seconds: 3600, lease_seconds: 60, poll_ms: 500,
  collector: {enabled: true, split: true},
  tenants: [
    {name: "sandbox", key_env: "CONTEXTPLAY_SANDBOX_KEY", members: members.filter(member => member.actor !== "peer")},
    {name: "second", key_env: "CONTEXTPLAY_SECOND_KEY", members: members.filter(member => member.actor === "peer")},
  ],
};
const run = (file, ...args) => execFileSync(file, args, {
  env, encoding: "utf8", stdio: ["ignore", "pipe", "inherit"], timeout: 30000,
});
const sql = (query, database = "postgres") => run("psql", "-XAt", "-v", "ON_ERROR_STOP=1",
  databaseUrl(database), "-c", query).trim();
const recoveryEnv = {
  PATH: env.PATH, PGUSER: "contextplay", PGHOST: root, TMPDIR: root,
  CONTEXTPLAY_BACKUP_KEY: key(), CONTEXTPLAY_DELETION_KEY: key(),
  CONTEXTPLAY_SANDBOX_KEY: env.CONTEXTPLAY_SANDBOX_KEY, CONTEXTPLAY_SECOND_KEY: env.CONTEXTPLAY_SECOND_KEY,
};
const authority = randomUUID();
const recovery = (mode, database, ...args) => execFileSync(".venv/bin/python",
  ["scripts/team-backup.py", mode, "--authority", authority, ...args],
  {env: {...recoveryEnv, PGDATABASE: database}, encoding: "utf8", stdio: "pipe", timeout: 60000}).trim();

function grant(allowReader = true) {
  const grants = [
    ["sandbox", "projected", ["author", "metadata", ...(allowReader ? ["reader"] : [])]],
    ["sandbox", "sibling", ["author", "reader"]],
    ["sandbox", "late", ["author", "reader"]],
    ["sandbox", "research", ["author", "reader"]],
    ["second", "projected", ["peer"]],
  ].map(([tenant, workflow, actors]) => ({
    tenant, project: "studio", workflow, actors, region: settings.region, expires_at: Math.floor(Date.now() / 1000) + 1200,
  }));
  writeFileSync(grantsFile, JSON.stringify({grants}));
}

function manifest(id, marker) {
  return {
    format: 1, id, output_agent: "assistant",
    entry_schema: {type: "object", properties: {query: {type: "string"}}, required: ["query"]},
    models: {offline: {provider: "offline", name: "synthetic:1"}},
    agents: [{id: "assistant", calls: [{id: "answer", context: {
      system_prompt: marker, user_prompt: "{{ entry.query }}", model: {id: "offline"},
    }, offline_output: "{{ context.user_prompt }}"}]}],
  };
}

const children = [];
let dbStarted = false;
async function eventually(predicate, message) {
  const until = Date.now() + 10000;
  while (Date.now() < until) {
    if (predicate()) return;
    await sleep(20);
  }
  assert.fail(message);
}

async function start(mode, tag, database = "postgres", directory = objects, appConfig = config) {
  const team = join(root, tag + ".yaml");
  writeFileSync(team, JSON.stringify({...settings, objects: directory}));
  const child = spawn(bin, ["--config", appConfig, mode, "--team", team, "--listen", "127.0.0.1:0"],
    {env: {...env, CONTEXTPLAY_DB_URL: databaseUrl(database)}, stdio: ["ignore", "ignore", "pipe"]});
  children.push(child);
  let log = "";
  child.stderr.on("data", chunk => { log += chunk; });
  await eventually(() => /http:\/\/127\.0\.0\.1:\d+/.test(log) || child.exitCode !== null, "Server did not start: " + tag);
  const url = log.match(/http:\/\/127\.0\.0\.1:\d+/)?.[0];
  assert.ok(url, log);
  return {child, team, base: url + "/v1/projects/studio/"};
}

async function stop(child) {
  if (child.exitCode === null && child.signalCode === null) {
    const exited = once(child, "exit");
    child.kill();
    await exited;
  }
}

async function api(server, route, {actor = "author", body, status = 200} = {}) {
  const response = await fetch(server.base + route, {
    method: body === undefined ? "GET" : "POST", body: JSON.stringify(body),
    headers: {authorization: "Bearer " + tokens[actor], "Idempotency-Key": randomUUID(), "content-type": "application/json"},
    signal: AbortSignal.timeout(10000),
  });
  const text = await response.text();
  const result = response.headers.get("content-type")?.includes("json") && text ? JSON.parse(text) : text;
  assert.equal(response.status, status, route + " " + JSON.stringify(result));
  return result;
}

async function lockDatabase(statement, exercise) {
  const locker = spawn("psql", ["-XAt", "-v", "ON_ERROR_STOP=1", env.CONTEXTPLAY_DB_URL],
    {env, stdio: ["pipe", "pipe", "inherit"]});
  const exited = once(locker, "exit");
  let output = "";
  locker.stdout.on("data", chunk => { output += chunk; });
  locker.stdin.write(`BEGIN; ${statement}; SELECT 'ready';\n`);
  try {
    await eventually(() => output.includes("ready"), "Could not install disposable database lock");
    await exercise();
  } finally {
    locker.stdin.end("COMMIT;\n\\q\n");
    assert.deepEqual(await exited, [0, null]);
  }
}

const lockProject = (mode, exercise) => lockDatabase(
  `SELECT scope FROM cp_projects WHERE scope=${scope} FOR ${mode}`, exercise);
const readCount = (actor, workflow = "projected", tenant = scope, database = "postgres") => Number(sql(
  `SELECT count(*) FROM cp_access WHERE scope=${tenant} AND actor='${actor}' AND workflow='${workflow}' AND kind='resource'`, database));
const object = (database = "postgres") => sql(`SELECT object_id FROM cp_projects WHERE scope=${scope}`, database);
const projected = (tenant = scope, workflow = "projected", database = "postgres") => sql(
  `SELECT encode(response,'hex') FROM cp_workflow_reads WHERE scope=${tenant} AND workflow='${workflow}'`, database);

try {
  run("initdb","-U","contextplay","-D",cluster,"-A","trust","--no-locale","-E","UTF8");
  run("pg_ctl","-D",cluster,"-l",join(root,"postgres.log"),"-o",
    "-k " + root + " -c listen_addresses='' -c shared_buffers=16MB","-w","start");
  dbStarted = true;
  const app = readFileSync("config.yaml", "utf8")
    .replace("research: workflows/research.yaml", "research: " + JSON.stringify(resolve("workflows/research.yaml")))
    .replace("executable: .venv/bin/python", "executable: " + JSON.stringify(resolve(".venv/bin/python")))
    .replace("pythonpath: sdk/python", "pythonpath: " + JSON.stringify(resolve("sdk/python")))
    .replace("seed_demo_invocation: true", "seed_demo_invocation: false");
  writeFileSync(config, app);
  const late = join(root, "late.json");
  writeFileSync(late, JSON.stringify(manifest("late", "Synthetic catalog appeared after startup.")));
  writeFileSync(withLateCatalog, app.replace(/^(    research: .+)$/m,
    "$1\n    late: " + JSON.stringify(late)));
  grant();
  let control = await start("serve", "control");
  const collector = await start("collect", "collector");
  const replica = await start("serve", "control-replica");
  const target = platform + "/projected";
  const ownMarker = "synthetic-sandbox-projection-marker";
  const peerMarker = "synthetic-second-projection-marker";
  const siblingMarker = "synthetic-sibling-projection-marker";
  const own = await api(control, platform, {body: {id: "projected", manifest: manifest("projected", ownMarker)}});
  const peer = await api(control, platform, {actor: "peer", body: {id: "projected", manifest: manifest("projected", peerMarker)}});
  const sibling = await api(control, platform, {body: {id: "sibling", manifest: manifest("sibling", siblingMarker)}});
  assert.ok(JSON.stringify(own).includes(ownMarker));
  assert.ok(JSON.stringify(peer).includes(peerMarker));
  assert.ok(JSON.stringify(sibling).includes(siblingMarker));
  assert.deepEqual(await api(control, target, {actor: "reader"}), own);
  assert.deepEqual(await api(control, target, {actor: "peer"}), peer);
  assert.deepEqual(await api(control, platform + "/sibling", {actor: "reader"}), sibling);
  await api(collector, target, {actor: "reader", status: 404});
  let firstObject = object();
  assert.ok(firstObject);
  const sealed = projected();
  assert.ok(sealed);
  assert.ok(projected(peerScope));
  assert.ok(projected(scope, "sibling"));
  assert.equal(Buffer.from(sealed, "hex").includes(ownMarker), false);
  assert.equal(Buffer.from(projected(peerScope), "hex").includes(peerMarker), false);

  // The projection answers only immutable registration requests. It does
  // not certify availability of the underlying project or changing data.
  const active = join(objects, firstObject);
  const withheld = join(root, "temporarily-offline");
  renameSync(active, withheld);
  try {
    assert.deepEqual(await api(replica, target, {actor: "reader"}), own);
    const ops = await api(control, "operations");
    assert.equal(ops.collector.storage_unavailable, true);
    assert.equal(ops.collector.registry_rows, 2);
    assert.equal((await api(control, target + "/branches", {actor: "reader", status: 500})).code, "STORAGE_ERROR");
  } finally {
    renameSync(withheld, active);
  }
  const previous = readCount("reader");
  await lockProject("NO KEY UPDATE", async () => {
    assert.deepEqual(await api(replica, target, {actor: "reader"}), own);
    assert.equal(readCount("reader"), previous + 1);
  });
  assert.equal(object(), firstObject);
  assert.equal(projected(), sealed);

  const denied = await api(control, target, {actor: "ungranted", status: 403});
  assert.equal(denied.code, "SOURCE_DENIED");
  await api(control, target, {actor: "metadata", status: 403});
  assert.equal(readCount("ungranted"), 0);
  assert.equal(readCount("metadata"), 0);
  grant(false);
  assert.equal((await api(control, target, {actor: "reader", status: 403})).code, "SOURCE_DENIED");
  assert.equal(readCount("reader"), previous + 1);
  assert.deepEqual(await api(control, target, {actor: "peer"}), peer);
  grant();
  const movedGrants = join(root, "grants-withheld.json");
  renameSync(grantsFile, movedGrants);
  try {
    assert.equal((await api(replica, target, {actor: "reader", status: 403})).code, "SOURCE_DENIED");
    assert.equal(readCount("reader"), previous + 1);
  } finally {
    renameSync(movedGrants, grantsFile);
  }

  // Each denial below is seen only by a warm read. It must retire the reviewer
  // epoch, or a restored grant would revive approvals from before the withdrawal.
  const reviewEpoch = async () => {
    await api(control, target + "/resolve", {body: {environment: "production"}});
    firstObject = object(); // Resolving stores a receipt in the project.
    return sql(`SELECT epoch FROM cp_review_epochs WHERE scope=${scope} AND workflow='projected'`);
  };
  const epochs = [await reviewEpoch()];
  assert.match(epochs[0], /^[a-f0-9-]{36}$/);
  assert.equal(await reviewEpoch(), epochs[0]);

  // Warm reads coexist with capture locks, but must wait behind the lock
  // used for destructive lifecycle operations and recheck the source grant.
  let wait;
  let completed = false;
  await lockProject("UPDATE", async () => {
    wait = api(control, target, {actor: "reader", status: 403}).finally(() => { completed = true; });
    await eventually(() => sql(`SELECT count(*)>0 FROM pg_stat_activity
      WHERE wait_event_type='Lock' AND query LIKE '%cp_projects%'`) === "t", "Warm lookup did not take a conflicting lock");
    assert.equal(completed, false);
    grant(false);
  });
  assert.equal((await wait).code, "SOURCE_DENIED");
  assert.equal(readCount("reader"), previous + 1);
  grant();
  epochs.push(await reviewEpoch());
  assert.notEqual(epochs[1], epochs[0], "A warm denial left the earlier reviewer epoch current");

  // Inserting the required access audit can block even after the projection
  // was authenticated. A grant withdrawn during that wait must still win.
  let delayedAudit;
  await lockDatabase("LOCK TABLE cp_access IN SHARE MODE", async () => {
    delayedAudit = api(replica, target, {actor: "reader", status: 403});
    await eventually(() => sql(`SELECT count(*)>0 FROM pg_stat_activity
      WHERE wait_event_type='Lock' AND query LIKE '%INSERT INTO cp_access%'`) === "t",
    "Warm lookup never reached the blocked access audit");
    grant(false);
  });
  assert.equal((await delayedAudit).code, "SOURCE_DENIED");
  assert.equal(readCount("reader"), previous + 1);
  assert.equal(object(), firstObject);
  grant();
  epochs.push(await reviewEpoch());
  assert.notEqual(epochs[2], epochs[1], "A denial after the audit wait left the reviewer epoch current");

  const lastSource = () => sql(`SELECT via_projection FROM cp_access
    WHERE scope=${scope} AND workflow='projected' AND actor='reader' ORDER BY id DESC LIMIT 1`);
  assert.equal(lastSource(), "t");
  const variants = [
    `response=decode(repeat('00',2097153),'hex')`,
    `response=set_byte(response,0,get_byte(response,0) # 1)`,
    `response=(SELECT response FROM cp_workflow_reads WHERE scope=${peerScope} AND workflow='projected')`,
    `response=(SELECT response FROM cp_workflow_reads WHERE scope=${scope} AND workflow='sibling')`,
    `policy_sha256='${"0".repeat(64)}'`,
  ];
  for (const mutation of variants) {
    sql(`UPDATE cp_workflow_reads SET ${mutation} WHERE scope=${scope} AND workflow='projected'`);
    const wrong = sql(`SELECT md5(response) FROM cp_workflow_reads WHERE scope=${scope} AND workflow='projected'`);
    const count = readCount("reader");
    const recovered = await api(control, target, {actor: "reader"});
    assert.deepEqual(recovered, own);
    assert.equal(readCount("reader"), count + 1);
    assert.equal(lastSource(), "f");
    assert.notEqual(sql(`SELECT md5(response) FROM cp_workflow_reads WHERE scope=${scope} AND workflow='projected'`), wrong);
    assert.equal(object(), firstObject);
  }

  const capture = await api(collector, target + "/observations", {body: {events: [{
    format: 1, id: "captured", run_id: "private-observation-fixture", invocation_id: "observer", attempt: 0,
    framework: "langgraph", kind: "agent", boundary: "framework_hook", fidelity: "metadata",
    path: ["assistant"], status: "complete",
  }]}});
  assert.equal(capture.accepted, 1);
  const capturedObject = object();
  assert.notEqual(capturedObject, firstObject);
  await lockProject("NO KEY UPDATE", async () => {
    assert.deepEqual(await api(replica, target, {actor: "reader"}), own);
  });
  assert.equal(object(), capturedObject);

  // A configured workflow can be assembled in a scratch database for a
  // direct GET. Only a durable publication may create its projection.
  await stop(control.child);
  control = await start("serve", "control-catalog-extension", "postgres", objects, withLateCatalog);
  const lateRead = await api(control, platform + "/late", {actor: "reader"});
  assert.equal(lateRead.id, "late");
  assert.equal(projected(scope, "late"), "");
  assert.equal(object(), capturedObject);

  const archive = join(root, "archive");
  const checkpoint = join(root, "checkpoint.json");
  await Promise.all([stop(control.child), stop(collector.child), stop(replica.child)]);
  recovery("snapshot", "postgres", "--backup", archive, "--objects", objects);
  const catalog = run("pg_restore", "--list", join(archive, "registry.dump"));
  assert.match(catalog, /TABLE public cp_workflow_reads /);
  assert.doesNotMatch(catalog, /TABLE DATA public cp_workflow_reads /);
  const digest = recovery("checkpoint", "postgres", "--checkpoint", checkpoint);
  const restored = join(root, "restored");
  sql("CREATE DATABASE restored");
  recovery("restore", "restored", "--backup", archive, "--objects", restored, "--checkpoint", checkpoint,
    "--expected-checkpoint-digest", digest, "--team", control.team);
  assert.equal(projected(scope, "projected", "restored"), "");
  assert.equal(projected(peerScope, "projected", "restored"), "");
  control = await start("serve", "restored-control", "restored", restored, withLateCatalog);
  const restoredObject = object("restored");
  const oldReads = readCount("reader", "projected", scope, "restored");
  grant(false);
  assert.equal((await api(control, target, {actor: "reader", status: 403})).code, "SOURCE_DENIED");
  assert.equal(projected(scope, "projected", "restored"), "");
  grant();
  assert.deepEqual(await api(control, target, {actor: "reader"}), own);
  assert.equal(readCount("reader", "projected", scope, "restored"), oldReads + 1);
  assert.ok(projected(scope, "projected", "restored"));
  assert.deepEqual(await api(control, target, {actor: "peer"}), peer);
  assert.equal(object("restored"), restoredObject);

  const preview = await api(control, target + "/erasure-plan", {body: {}});
  await api(control, target + "/erase", {body: {plan: preview.id, confirm: "projected", expected_digest: preview.fingerprint}});
  assert.equal(projected(scope, "projected", "restored"), "");
  assert.equal((await api(control, target, {actor: "reader", status: 409})).code, "WORKFLOW_ERASED");
  assert.deepEqual(await api(control, target, {actor: "peer"}), peer);

  console.log("Registry reads passed · warm locks, current grants, authenticated fallback, restore and erasure");
} finally {
  await Promise.all(children.map(stop));
  if (dbStarted) run("pg_ctl","-D",cluster,"-m","fast","-w","stop");
  rmSync(root, {recursive: true, force: true});
}

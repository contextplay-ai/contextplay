// Restore one frozen placement onto a fresh disposable PostgreSQL database.
import assert from "node:assert/strict";
import {execFileSync, spawn, spawnSync} from "node:child_process";
import {createHash, generateKeyPairSync, randomBytes, randomUUID, sign} from "node:crypto";
import {once} from "node:events";
import {existsSync, mkdtempSync, readFileSync, realpathSync, renameSync, rmSync, writeFileSync} from "node:fs";
import {join} from "node:path";
import {setTimeout as sleep} from "node:timers/promises";
import {serviceOrigin} from "./remote/ready.mjs";

const root = realpathSync(mkdtempSync("/tmp/cp-placement-recovery-"));
const cluster = join(root, "db");
const objects = join(root, "objects");
const restoreObjects = join(root, "restored-objects");
const routes = join(root, "routes.json");
const bin = "target/debug/contextplay";
const workflow = "platform/workflows/research";
const authority = "placement-recovery-fixture";
const recoveryAuthority = randomUUID();
const databaseUrl = database => "host=" + root + " user=contextplay dbname=" + database;
const key = () => randomBytes(32).toString("base64");
const env = {
  ...process.env, CONTEXTPLAY_DB_URL: databaseUrl("postgres"),
  CONTEXTPLAY_SIGNING_KEY: key(), CONTEXTPLAY_SANDBOX_KEY: key(), CONTEXTPLAY_AUTHOR_TOKEN: key(),
};
for (const name of ["CONFIG","URL","TOKEN","OLLAMA_ENDPOINT","PLANNER_PYTHON_NATIVE"]) delete env["CONTEXTPLAY_" + name];
const recoveryEnv = {
  PATH: env.PATH, PGUSER: "contextplay", PGHOST: root, TMPDIR: root,
  CONTEXTPLAY_BACKUP_KEY: key(), CONTEXTPLAY_DELETION_KEY: key(), CONTEXTPLAY_SANDBOX_KEY: env.CONTEXTPLAY_SANDBOX_KEY,
};
const signer = generateKeyPairSync("ed25519");
const publicKey = signer.publicKey.export({format: "der", type: "spki"}).subarray(-32).toString("base64");
const signedAt = Math.floor(Date.now() / 1000) - 5;
function route(cell, epoch, state, predecessor = null) {
  const payload = Buffer.from(JSON.stringify({
    format: 1, authority, tenant: "sandbox", project: "studio", region: "local", cell,
    legal_regions: ["local"], epoch, state,
    previous_sha256: predecessor && createHash("sha256").update(Buffer.from(predecessor.payload, "base64")).digest("hex"),
    issued_at: signedAt + epoch, expires_at: signedAt + 1200,
  }));
  const signature = sign(null, Buffer.concat([Buffer.from("contextplay.placement.v1\0"), payload]), signer.privateKey);
  return {payload: payload.toString("base64"), signature: signature.toString("base64")};
}
function team(tag, cell, directory) {
  const file = join(root, tag + ".yaml");
  writeFileSync(file, JSON.stringify({
    region: "local", placement: {cell, public_key: publicKey, authority, routes: "routes.json"},
    database_env: "CONTEXTPLAY_DB_URL", signing_key_env: "CONTEXTPLAY_SIGNING_KEY",
    objects: directory, manifest_seconds: 300, review_seconds: 3600, lease_seconds: 60, poll_ms: 500,
    collector: {enabled: true},
    tenants: [{name: "sandbox", key_env: "CONTEXTPLAY_SANDBOX_KEY", members: [{
      actor: "author", token_env: "CONTEXTPLAY_AUTHOR_TOKEN", roles: ["editor", "collector", "viewer", "payload"],
    }]}],
  }));
  return file;
}

const run = (file, ...args) => execFileSync(file, args, {env, encoding: "utf8", timeout: 30000,
  stdio: ["ignore", "pipe", "inherit"]});
const sql = (query, database = "postgres") => run("psql","-XAt","-v","ON_ERROR_STOP=1",databaseUrl(database),"-c",query).trim();
function install(file, envelope, database = "postgres") {
  writeFileSync(routes, JSON.stringify([envelope]));
  const result = spawnSync(bin, ["placement", "--team", file], {
    env: {...env, CONTEXTPLAY_DB_URL: databaseUrl(database)}, encoding: "utf8", timeout: 15000,
  });
  assert.equal(result.error, undefined);
  assert.equal(result.status, 0, result.stderr);
}
const recovery = (mode, database, ...args) => execFileSync(".venv/bin/python",
  ["scripts/team-backup.py", mode, "--authority", recoveryAuthority, ...args],
  {env: {...recoveryEnv, PGDATABASE: database}, encoding: "utf8", stdio: "pipe", timeout: 60000}).trim();
const snapshot = archive => recovery("snapshot", "postgres", "--backup", archive, "--objects", objects);
const checkpoint = file => recovery("checkpoint", "postgres", "--checkpoint", file);
const restore = (database, archive, directory, file, digest, settings) => recovery("restore", database,
  "--backup", archive, "--objects", directory, "--checkpoint", file, "--expected-checkpoint-digest", digest,
  "--team", settings);

let started = false;
const children = [];
async function start(file, database, expected = true) {
  const child = spawn(bin, ["serve", "--team", file, "--listen", "127.0.0.1:0"], {
    env: {...env, CONTEXTPLAY_DB_URL: databaseUrl(database)}, stdio: ["ignore", "ignore", "pipe"],
  });
  children.push(child);
  let log = "";
  child.stderr.on("data", chunk => { log += chunk; });
  const until = Date.now() + 10000;
  while (Date.now() < until && !serviceOrigin(log) && child.exitCode === null) await sleep(20);
  const url = serviceOrigin(log);
  if (!expected) {
    assert.ok(!url && child.exitCode > 0, "Frozen restored project started");
    assert.match(log, /Placement is not active for this cell and region/);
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

async function api(server, path, body, id = randomUUID()) {
  const response = await fetch(server.base + path, {
    method: body === undefined ? "GET" : "POST", body: JSON.stringify(body),
    headers: {authorization: "Bearer " + env.CONTEXTPLAY_AUTHOR_TOKEN, "Idempotency-Key": id, "content-type": "application/json"},
    signal: AbortSignal.timeout(10000),
  });
  const result = await response.json();
  assert.equal(response.status, 200, path + " " + JSON.stringify(result));
  return result;
}

function refuse(archive, tag, file, digest, settings, reason) {
  const directory = join(root, tag);
  assert.throws(() => restore("refused", archive, directory, file, digest, settings), reason);
  assert.equal(sql("SELECT count(*) FROM pg_tables WHERE schemaname='public'", "refused"), "0");
  assert.equal(existsSync(directory), false);
}

// A replacement database server gets no access to its predecessor's data or objects.
function initialize() {
  run("initdb","-U","contextplay","-D",cluster,"-A","trust","--no-locale","-E","UTF8");
  run("pg_ctl","-D",cluster,"-l",join(root,"postgres.log"),"-o",
    "-k " + root + " -c listen_addresses='' -c shared_buffers=16MB","-w","start");
  started = true;
}

function replaceStorage(sourceObjects, phase) {
  const startTime = performance.now();
  run("pg_ctl", "-D", cluster, "-m", "immediate", "-w", "stop");
  started = false;
  renameSync(cluster, join(root, "offline-db-" + phase));
  renameSync(sourceObjects, join(root, "offline-objects-" + phase));
  assert.equal(existsSync(cluster) || existsSync(sourceObjects), false);
  initialize();
  assert.equal(sql("SELECT count(*) FROM pg_tables WHERE schemaname='public'"), "0");
  return startTime;
}

try {
  initialize();
  const settingsA = team("source-a", "a", objects);
  const active = route("a", 1, "active");
  install(settingsA, active);
  const source = await start(settingsA, "postgres");
  const request = {events: [{
    format: 1, id: "restore-fixture-event", run_id: "restore-fixture", invocation_id: "analysis",
    attempt: 0, framework: "langgraph", kind: "agent", boundary: "framework_hook",
    fidelity: "metadata", path: ["analysis"], status: "complete",
  }]};
  const receipt = randomUUID();
  const captured = await api(source, workflow + "/observations", request, receipt);
  assert.equal(captured.accepted, 1);
  const graph = await api(source, workflow + "/graphs/restore-fixture");
  const registered = await api(source, workflow);
  const object = sql("SELECT object_id FROM cp_projects");
  await stop(source.child);
  const activeArchive = join(root, "active");
  const activeCheckpoint = join(root, "active.json");
  snapshot(activeArchive);
  const activeDigest = checkpoint(activeCheckpoint);
  assert.equal(JSON.parse(readFileSync(join(activeArchive,"inventory.json"),"utf8")).body.format, 5);
  assert.equal(JSON.parse(readFileSync(activeCheckpoint,"utf8")).body.format, 4);
  sql("CREATE DATABASE refused");
  refuse(activeArchive, "active-refused", activeCheckpoint, activeDigest, settingsA, /requires frozen placement/);

  const frozen = route("a", 2, "frozen", active);
  install(settingsA, frozen);
  const frozenArchive = join(root, "frozen");
  const frozenCheckpoint = join(root, "frozen.json");
  snapshot(frozenArchive);
  const frozenDigest = checkpoint(frozenCheckpoint);
  const contents = JSON.parse(readFileSync(frozenCheckpoint,"utf8")).body;
  assert.equal(contents.format, 4);
  assert.equal(contents.placement[0][2], "frozen");
  assert.equal(JSON.parse(readFileSync(join(frozenArchive,"inventory.json"),"utf8")).body.format, 5);
  refuse(activeArchive, "older-epoch-refused", frozenCheckpoint, frozenDigest, settingsA, /placement checkpoint differs/);

  // Alter only an older signature. The active anchor and current frozen
  // route are unchanged, but the independent continuity digest must differ.
  const original = sql("SELECT encode(signature,'hex') FROM cp_placement_history WHERE epoch=1");
  assert.match(original, /^[a-f0-9]{128}$/);
  sql("UPDATE cp_placement_history SET signature=set_byte(signature,0,get_byte(signature,0) # 1) WHERE epoch=1");
  const corruptedCheckpoint = join(root, "corrupted-history.json");
  const corruptedDigest = checkpoint(corruptedCheckpoint);
  assert.notEqual(corruptedDigest, frozenDigest);
  refuse(frozenArchive, "tampered-history-refused", corruptedCheckpoint, corruptedDigest, settingsA, /placement checkpoint differs/);
  sql(`UPDATE cp_placement_history SET signature=decode('${original}','hex') WHERE epoch=1`);

  const lostAt = replaceStorage(objects, "a");
  sql("CREATE DATABASE recovered");
  restore("recovered", frozenArchive, restoreObjects, frozenCheckpoint, frozenDigest, settingsA);
  const former = team("recovered-a", "a", restoreObjects);
  const receiving = team("recovered-b", "b", restoreObjects);
  assert.equal(sql("SELECT epoch FROM cp_placement_anchors", "recovered"), "2");
  assert.equal(sql("SELECT object_id FROM cp_projects", "recovered"), object);
  await start(former, "recovered", false);
  await start(receiving, "recovered", false);
  const activeB = route("b", 3, "active", frozen);
  install(receiving, activeB, "recovered");
  const target = await start(receiving, "recovered");
  assert.equal(sql("SELECT epoch FROM cp_placement_anchors", "recovered"), "3");
  assert.deepEqual(await api(target, workflow), registered);
  assert.deepEqual(await api(target, workflow + "/graphs/restore-fixture"), graph);
  assert.deepEqual(await api(target, workflow + "/observations", request, receipt), captured);
  assert.equal(sql("SELECT object_id FROM cp_projects", "recovered"), object);
  const recoveryMs = Math.ceil(performance.now() - lostAt);
  await start(former, "recovered", false);

  // A genuine write in B prevents an old backup from satisfying the return check.
  const newer = structuredClone(request);
  newer.events[0].id = "return-event";
  newer.events[0].run_id = "return-fixture";
  const secondKey = randomUUID();
  const secondReceipt = await api(target, workflow + "/observations", newer, secondKey);
  assert.equal(secondReceipt.accepted, 1);
  const secondGraph = await api(target, workflow + "/graphs/return-fixture");
  await stop(target.child);
  const frozenB = route("b", 4, "frozen", activeB);
  install(receiving, frozenB, "recovered");
  const returnArchive = join(root, "return-archive");
  const returnCheckpoint = join(root, "return-checkpoint.json");
  recovery("snapshot", "recovered", "--backup", returnArchive, "--objects", restoreObjects);
  const returnDigest = recovery("checkpoint", "recovered", "--checkpoint", returnCheckpoint);
  const returnAt = replaceStorage(restoreObjects, "b");
  const returnObjects = join(root, "return-objects");
  const returning = team("return-a", "a", returnObjects);
  sql("CREATE DATABASE refused");
  refuse(frozenArchive, "stale-return", returnCheckpoint, returnDigest, receiving, /placement checkpoint differs/);
  sql("CREATE DATABASE failback");
  restore("failback", returnArchive, returnObjects, returnCheckpoint, returnDigest, receiving);
  await start(returning, "failback", false);
  install(returning, route("a", 5, "active", frozenB), "failback");
  const final = await start(returning, "failback");
  assert.equal(sql("SELECT epoch FROM cp_placement_anchors", "failback"), "5");
  assert.deepEqual(await api(final, workflow + "/graphs/restore-fixture"), graph);
  assert.deepEqual(await api(final, workflow + "/graphs/return-fixture"), secondGraph);
  assert.deepEqual(await api(final, workflow + "/observations", request, receipt), captured);
  assert.deepEqual(await api(final, workflow + "/observations", newer, secondKey), secondReceipt);
  const failbackMs = Math.ceil(performance.now() - returnAt);
  console.log(JSON.stringify({scenario:"local-frozen-placement", epochs:[1,2,3,4,5],
    postgresClusters:3, independentObjectDirectories:3, recoveryMs, failbackMs, receiptsVerified:2,
    serviceSha256:createHash("sha256").update(readFileSync(bin)).digest("hex")}));
  console.log("Placement recovery passed · active refusal, stale history fencing and two cold restores");
} finally {
  await Promise.all(children.map(stop));
  if (started) run("pg_ctl","-D",cluster,"-m","fast","-w","stop");
  rmSync(root, {recursive: true, force: true});
}

// Recovery checks against fresh databases and synthetic registered releases.
import assert from "node:assert/strict";
import {execFileSync, spawn} from "node:child_process";
import {createHmac, createPrivateKey, createPublicKey, randomBytes, randomUUID, verify} from "node:crypto";
import {once} from "node:events";
import {cpSync, existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync} from "node:fs";
import {join, resolve} from "node:path";
import {setTimeout as sleep} from "node:timers/promises";

const root = mkdtempSync("/tmp/cp-governance-recovery-");
const cluster = join(root, "db");
const config = join(root, "config.yaml");
const team = join(root, "team.yaml");
const objects = join(root, "objects");
const bin = "target/debug/contextplay";
const workflow = "platform/workflows/research";
const authority = randomUUID();
const key = () => randomBytes(32).toString("base64");
const databaseUrl = database => "host=" + root + " user=contextplay dbname=" + database;
const env = {
  ...process.env,
  CONTEXTPLAY_DB_URL: databaseUrl("postgres"),
  CONTEXTPLAY_SIGNING_KEY: key(),
  CONTEXTPLAY_SANDBOX_KEY: key(),
};
for (const variable of ["CONFIG", "URL", "TOKEN", "OLLAMA_ENDPOINT", "PLANNER_PYTHON_NATIVE"]) {
  delete env["CONTEXTPLAY_" + variable];
}
const tokens = {};
const members = Object.entries({
  author: ["editor", "replay", "labeler"],
  reviewer: ["reviewer"],
  publisher: ["publisher"],
  on_call: ["publisher", "on_call"],
  runtime: ["runtime"],
}).map(([actor, roles]) => {
  const token_env = "CONTEXTPLAY_RECOVERY_" + actor.toUpperCase();
  tokens[actor] = env[token_env] = key();
  return {actor, token_env, roles: ["viewer", "payload", ...roles]};
});
const teamConfig = {
  database_env: "CONTEXTPLAY_DB_URL", signing_key_env: "CONTEXTPLAY_SIGNING_KEY",
  objects, manifest_seconds: 300, review_seconds: 3600, lease_seconds: 60, poll_ms: 500,
  tenants: [{name: "sandbox", key_env: "CONTEXTPLAY_SANDBOX_KEY", members}],
  governance: {enabled: true, followup_seconds: 86400},
};
const appConfig = readFileSync("config.yaml", "utf8")
  .replace("research: workflows/research.yaml", "research: " + JSON.stringify(resolve("workflows/research.yaml")))
  .replace("executable: .venv/bin/python", "executable: " + JSON.stringify(resolve(".venv/bin/python")))
  .replace("pythonpath: sdk/python", "pythonpath: " + JSON.stringify(resolve("sdk/python")))
  .replace("seed_demo_invocation: true", "seed_demo_invocation: false")
  .replace("    enabled: false", "    enabled: true")
  .replace("    min_samples: 20", "    min_samples: 1");

const run = (file, ...args) => execFileSync(file, args, {
  env, encoding: "utf8", stdio: ["ignore", "pipe", "inherit"], timeout: 60000,
});
const sql = (query, database = "postgres") => run("psql", "-XAt", "-v", "ON_ERROR_STOP=1",
  databaseUrl(database), "-c", query).trim();
const recoveryEnv = {
  PATH: env.PATH, PGUSER: "contextplay", PGHOST: root, TMPDIR: root,
  CONTEXTPLAY_BACKUP_KEY: key(), CONTEXTPLAY_DELETION_KEY: key(),
  CONTEXTPLAY_SANDBOX_KEY: env.CONTEXTPLAY_SANDBOX_KEY,
};
const recovery = (mode, database, ...args) => execFileSync(".venv/bin/python",
  ["scripts/team-backup.py", mode, "--authority", authority, ...args],
  {env: {...recoveryEnv, PGDATABASE: database}, encoding: "utf8", stdio: "pipe", timeout: 60000}).trim();
const snapshot = archive => recovery("snapshot", "postgres", "--backup", archive, "--objects", objects);
const checkpoint = file => recovery("checkpoint", "postgres", "--checkpoint", file);
const restore = (database, archive, directory, file, digest) => recovery("restore", database,
  "--backup", archive, "--objects", directory, "--checkpoint", file,
  "--expected-checkpoint-digest", digest, "--team", team);

let dbStarted = false;
let server;
let base;
async function stop() {
  if (server && server.exitCode === null && server.signalCode === null) {
    const exited = once(server, "exit");
    server.kill();
    await exited;
  }
}
async function start(database = "postgres", directory = objects) {
  await stop();
  writeFileSync(team, JSON.stringify({...teamConfig, objects: directory}));
  let log = "";
  server = spawn(bin, ["--config", config, "serve", "--team", team, "--listen", "127.0.0.1:0"], {
    env: {...env, CONTEXTPLAY_DB_URL: databaseUrl(database)}, stdio: ["ignore", "ignore", "pipe"],
  });
  server.stderr.on("data", chunk => { log += chunk; });
  const until = Date.now() + 10000;
  while (Date.now() < until && server.exitCode === null) {
    const url = log.match(/http:\/\/127\.0\.0\.1:\d+/)?.[0];
    if (url) {
      base = url + "/v1/projects/studio/";
      return;
    }
    await sleep(40);
  }
  assert.fail("Team server did not start: " + log);
}

async function request(actor, path, body, status = 200, id = randomUUID()) {
  const response = await fetch(base + path, {
    method: body === undefined ? "GET" : "POST", body: JSON.stringify(body),
    headers: {
      authorization: "Bearer " + tokens[actor], "Idempotency-Key": id, "content-type": "application/json",
      ...(Number.isInteger(body?.expected_generation) ? {"If-Match": String(body.expected_generation)} : {}),
    },
    signal: AbortSignal.timeout(60000),
  });
  const reply = await response.json();
  assert.equal(response.status, status, actor + " " + path + " " + JSON.stringify(reply));
  return reply;
}
const operation = (actor, path, body, status, id) => request(actor, workflow + "/" + path, body, status, id);

// The fixture uses ASCII keys and values with exact integers, which makes
// this encoding suitable for both recovery metadata and the signed notice.
function canonical(value) {
  if (Array.isArray(value)) return "[" + value.map(canonical).join(",") + "]";
  if (value !== null && typeof value === "object") {
    return "{" + Object.keys(value).sort()
      .map(key => JSON.stringify(key) + ":" + canonical(value[key])).join(",") + "}";
  }
  return JSON.stringify(value);
}

function rejectRestore(archive, name, file, digest) {
  const destination = join(root, name);
  assert.throws(() => restore("restore_refused", archive, destination, file, digest), /governance/i);
  assert.equal(sql("SELECT count(*) FROM pg_tables WHERE schemaname='public'", "restore_refused"), "0");
  assert.equal(existsSync(destination), false);
}

try {
  run("initdb", "-U", "contextplay", "-D", cluster, "-A", "trust", "--no-locale", "-E", "UTF8");
  run("pg_ctl", "-D", cluster, "-l", join(root, "postgres.log"), "-o",
    "-k " + root + " -c listen_addresses='' -c shared_buffers=16MB", "-w", "start");
  dbStarted = true;
  writeFileSync(config, appConfig);
  await start();
  const baseline = (await request("author", workflow)).default_version;
  const dataset = (split, query) => operation("author", "datasets", {
    name: "recovery-" + split, split,
    cases: [{
      id: split + "-1", group: split + "-1", input: {query},
      checks: [{path: "/report", contains: query}],
    }],
  });
  const development = await dataset("development", "battery storage");
  const selection = await dataset("selection", "grid storage");
  const holdout = await dataset("holdout", "heat pumps");
  const study = {
    baseline, scope: "workflow", dataset: development.id, selection: selection.id, holdout: holdout.id,
    max_calls: 64, dimensions: [{
      path: "/analysis/analyze/system_prompt", values: ["Separate observations from assumptions."],
    }],
    objectives: [{metric: "quality", direction: "maximize"}],
  };
  const result = await operation("author", "optimize", study);
  assert.ok(result.evidence);
  const review = await operation("reviewer", "reviews", {
    experiment: result.id, environment: "staging", expected_generation: 0, decision: "approve",
  });
  const stageRequest = {action: "stage", environment: "staging", expected_generation: 0, review: review.id};
  const stageKey = randomUUID();
  const staged = await operation("publisher", "transitions", stageRequest, 200, stageKey);
  assert.equal(staged.version, review.version);
  const pin = await operation("runtime", "resolve", {environment: "staging"});
  assert.equal(pin.version, staged.version);

  const beforeRevoke = join(root, "before-revoke");
  snapshot(beforeRevoke);
  const revoke = {
    environment: "staging", expected_generation: staged.generation, version: staged.version,
    reason: "Synthetic recovery revocation.", incident: "INC-RECOVERY",
    health: {error_rate: 0.2, latency_ms: 123, observed_at: Math.floor(Date.now() / 1000)},
  };
  const revokeKey = randomUUID();
  const revoked = await operation("on_call", "revoke", revoke, 200, revokeKey);
  assert.equal(revoked.state.version, baseline);
  const [incident] = revoked.state.pending_followups;
  assert.ok(incident);
  const afterRevoke = join(root, "after-revoke.json");
  const revokedDigest = checkpoint(afterRevoke);
  sql("CREATE DATABASE restore_refused");
  rejectRestore(beforeRevoke, "refused-revoke", afterRevoke, revokedDigest);

  const job = await operation("author", "jobs", {operation: "optimize", request: study}, 202);
  const trackedJob = "jobs/" + job.id;
  assert.equal((await request("author", trackedJob)).state, "queued");
  const object = sql("SELECT object_id FROM cp_projects");
  const beforeCancel = join(root, "before-cancel");
  snapshot(beforeCancel);
  const cancelKey = randomUUID();
  const cancelled = await request("author", trackedJob + "/cancel", {}, 200, cancelKey);
  assert.equal(cancelled.state, "cancelled");
  assert.equal(sql("SELECT object_id FROM cp_projects"), object);

  const fresh = join(root, "fresh");
  snapshot(fresh);
  const finalCheckpoint = join(root, "after-cancel.json");
  const finalDigest = checkpoint(finalCheckpoint);
  rejectRestore(beforeCancel, "refused-cancel", finalCheckpoint, finalDigest);
  // Make the authenticated metadata match the checkpoint while leaving the
  // stale SQL dump, pointer and cursor intact. Only the SQL guard can detect this.
  const inconsistent = join(root, "inconsistent");
  cpSync(beforeCancel, inconsistent, {recursive: true});
  const inventory = join(inconsistent, "inventory.json");
  const {body: staleInventory} = JSON.parse(readFileSync(inventory, "utf8"));
  const {body: currentInventory} = JSON.parse(readFileSync(join(fresh, "inventory.json"), "utf8"));
  const {body: currentCheckpoint} = JSON.parse(readFileSync(finalCheckpoint, "utf8"));
  assert.equal(staleInventory.format, 3);
  assert.deepEqual(staleInventory.projects, currentInventory.projects);
  assert.notDeepEqual(staleInventory.governance, currentCheckpoint.governance);
  const inconsistentInventory = {...staleInventory, governance: currentCheckpoint.governance};
  const mac = createHmac("sha256", Buffer.from(recoveryEnv.CONTEXTPLAY_BACKUP_KEY, "base64"))
    .update("contextplay.team-backup.v3\0").update(canonical(inconsistentInventory)).digest("hex");
  writeFileSync(inventory, canonical({body: inconsistentInventory, mac}));
  assert.throws(() => restore("restore_refused", inconsistent, join(root, "refused-sql"),
    finalCheckpoint, finalDigest), /Restored governance history/);
  assert.equal(sql("SELECT count(*) FROM pg_tables WHERE schemaname='public'", "restore_refused"), "0");

  const decisions = (await operation("reviewer", "decisions")).items;
  assert.equal(decisions[0].action, "revoke");

  const recovered = join(root, "recovered");
  sql("CREATE DATABASE recovered");
  restore("recovered", fresh, recovered, finalCheckpoint, finalDigest);
  await start("recovered", recovered);
  assert.deepEqual((await operation("reviewer", "decisions")).items, decisions);
  assert.deepEqual(await operation("reviewer", "reviews/" + review.id), reviewWithoutAttestation(review));
  assert.equal((await operation("runtime", "resolve", {environment: "staging"})).version, baseline);
  const revokedPin = await operation("runtime", "resolve", {environment: "staging", pin_id: pin.pin_id}, 422);
  assert.equal(revokedPin.code, "VERSION_REVOKED");
  const notices = await request("runtime", "invalidations/research");
  const [notice] = notices.items.filter(item => item.kind === "revoke");
  const {payload, signature} = notice.attestation;
  assert.equal(payload.kind, "revoke");
  assert.equal(payload.workflow, "research");
  assert.equal(payload.record.version, revoked.version);
  assert.equal(payload.record.generation, revoked.generation);
  const privateKey = createPrivateKey({
    key: Buffer.concat([Buffer.from("302e020100300506032b657004220420", "hex"),
      Buffer.from(env.CONTEXTPLAY_SIGNING_KEY, "base64")]),
    format: "der", type: "pkcs8",
  });
  assert.ok(verify(null, Buffer.from(canonical(payload)), createPublicKey(privateKey), Buffer.from(signature, "base64")));
  assert.ok(!JSON.stringify(notice).includes(revoke.reason));
  assert.equal((await request("author", trackedJob)).state, "cancelled");
  assert.equal((await operation("reviewer", "incidents/" + incident)).action, "revoke");
  assert.deepEqual(await operation("publisher", "transitions", stageRequest, 200, stageKey), staged);
  assert.deepEqual(await operation("on_call", "revoke", revoke, 200, revokeKey), revoked);

  console.log("Governance recovery passed · stale revocation and cancellation backups refused, current state restored");
} finally {
  await stop();
  if (dbStarted) run("pg_ctl", "-D", cluster, "-m", "fast", "-w", "stop");
  rmSync(root, {recursive: true, force: true});
}

function reviewWithoutAttestation({attestation, ...review}) {
  return review;
}

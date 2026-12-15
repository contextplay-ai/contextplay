// Verify runtime acknowledgements and operator aggregation against disposable PostgreSQL.
import assert from "node:assert/strict";
import {execFileSync, spawn} from "node:child_process";
import {createPrivateKey, createPublicKey, randomBytes, randomUUID, sign} from "node:crypto";
import {once} from "node:events";
import {mkdtempSync, readFileSync, rmSync, writeFileSync} from "node:fs";
import {join, resolve} from "node:path";
import {setTimeout as wait} from "node:timers/promises";
import {PlatformAuthority, SigningTrust} from "../sdk/typescript/dist/index.js";

const root = mkdtempSync("/tmp/cp-distribution-");
const cluster = join(root, "pg");
const config = join(root, "config.yaml");
const settings = join(root, "team.yaml");
const grantFile = join(root, "grants.yaml");
const privateSeed = randomBytes(32);
const privateKey = createPrivateKey({
  key: Buffer.concat([Buffer.from("302e020100300506032b657004220420", "hex"), privateSeed]),
  format: "der",
  type: "pkcs8",
});
const trustedKey = createPublicKey(privateKey).export({format:"der",type:"spki"}).subarray(-32).toString("base64");
const region = "synthetic-east";
const workflow = "research";
const environment = "production";
const encodeKey = () => randomBytes(32).toString("base64");
const roles = Object.fromEntries(
  ["one", "two", "three", "new", "extra", "other"].map((actor) => [actor, ["runtime"]]),
);
roles.operator = ["operator"];
const tokens = Object.fromEntries(Object.keys(roles).map((actor) => [actor, encodeKey()]));
const env = {
  ...process.env,
  CONTEXTPLAY_DB_URL: `host=${root} user=contextplay dbname=postgres`,
  CONTEXTPLAY_SIGNING_KEY: privateSeed.toString("base64"),
  CONTEXTPLAY_SCOPE_KEY: encodeKey(),
  CONTEXTPLAY_OTHER_KEY: encodeKey(),
};
for (const actor of Object.keys(roles)) env[`CP_DISTRIBUTION_${actor}`] = tokens[actor];
const scope = JSON.stringify(["sandbox", "studio"]);
const run = (program, ...args) => execFileSync(program, args, {env, encoding:"utf8"});
const sql = (query) => run("psql", "-XqAt", "-v", "ON_ERROR_STOP=1", env.CONTEXTPLAY_DB_URL, "-c", query);
let child;
let dbStarted = false;
let base;

function grants(deny = []) {
  const actors = Object.keys(roles).filter((actor) => actor !== "other" && !deny.includes(actor));
  writeFileSync(grantFile, JSON.stringify({grants: [
    {tenant:"sandbox", project:"studio", workflow, region, actors, expires_at:Math.floor(Date.now()/1000)+120},
    {tenant:"other", project:"studio", workflow, region, actors:["other"], expires_at:Math.floor(Date.now()/1000)+120},
  ]}));
}

function canonical(value) {
  if (Array.isArray(value)) return value.map(canonical);
  if (value !== null && typeof value === "object") {
    return Object.fromEntries(Object.keys(value).sort().map((key) => [key, canonical(value[key])]));
  }
  return value;
}

function fixtureProof(actor, generation, changes = {}) {
  const issued_at = Math.floor(Date.now()/1000);
  const payload = {
    tenant:"sandbox", project:"studio", workflow, actor, environment, generation, pin_id:randomUUID(),
    key_id:"synthetic", epoch:1, format:"contextplay-distribution-ack-v1", issued_at, expires_at:issued_at+60,
    ...changes,
  };
  const domain = Buffer.from("ContextPlay\0distribution-ack\0v1\0");
  const signature = sign(null, Buffer.concat([domain, Buffer.from(JSON.stringify(canonical(payload)))]), privateKey);
  return {payload, signature:signature.toString("base64")};
}

function publication(generation, kind = "transitions") {
  // Populate the committed-outbox fixture directly so the test can control timing
  // without a model evaluation. The route below still verifies native signatures.
  const notice = {workflow, environment, generation, kind};
  if (kind === "transitions") Object.assign(notice, {
    distribution:true, distribution_ack_seconds:1, distribution_health_seconds:30,
  });
  sql(`INSERT INTO cp_outbox(scope,actor,event,generation,notice,created)
       VALUES ('${scope}','publisher','platform/workflows/research/${kind}',${generation},'${JSON.stringify(notice)}',clock_timestamp())`);
}

async function request(actor, path, status, body) {
  const response = await fetch(base + path, {
    method:body === undefined ? "GET" : "POST",
    headers:{Authorization:`Bearer ${tokens[actor]}`,"Content-Type":"application/json","Idempotency-Key":randomUUID()},
    body:body === undefined ? undefined : JSON.stringify(body),
    signal:AbortSignal.timeout(15000),
  });
  const value = await response.json();
  assert.equal(response.status, status, `${actor} ${path}: ${JSON.stringify(value)}`);
  return value;
}

const path = `runtime/${workflow}/acknowledgements`;
const ack = (actor, acknowledgement, status = 200) => request(actor, path, status, {acknowledgement});
async function report() {
  const value = await request("operator", "operations", 200);
  assert.equal(value.objectives.distribution.enabled, true);
  return value.objectives.distribution.updates;
}

try {
  run("initdb", "-U", "contextplay", "-D", cluster, "-A", "trust", "--no-locale", "-E", "UTF8");
  run("pg_ctl", "-D", cluster, "-l", join(root,"pg.log"), "-o", `-k ${root} -c listen_addresses=''`, "-w", "start");
  dbStarted = true;
  grants();
  const member = (actor) => ({actor, roles:roles[actor], token_env:`CP_DISTRIBUTION_${actor}`});
  writeFileSync(settings, JSON.stringify({
    region, source_grants:grantFile, objects:join(root,"objects"),
    database_env:"CONTEXTPLAY_DB_URL", signing_key_env:"CONTEXTPLAY_SIGNING_KEY", signing_key_id:"synthetic", signing_epoch:1,
    manifest_seconds:300, review_seconds:3600, lease_seconds:60, poll_ms:500,
    objectives:{enabled:true, distribution:{ack_seconds:1, health_seconds:30, heartbeat_seconds:1, max_processes:4}},
    tenants:[
      {name:"sandbox",key_env:"CONTEXTPLAY_SCOPE_KEY",members:["one","two","three","new","extra","operator"].map(member)},
      {name:"other",key_env:"CONTEXTPLAY_OTHER_KEY",members:[member("other")]},
    ],
  }));
  writeFileSync(config, readFileSync("config.yaml","utf8")
    .replace("research: workflows/research.yaml",`research: ${JSON.stringify(resolve("workflows/research.yaml"))}`)
    .replace("executable: .venv/bin/python",`executable: ${JSON.stringify(resolve(".venv/bin/python"))}`)
    .replace("pythonpath: sdk/python",`pythonpath: ${JSON.stringify(resolve("sdk/python"))}`));
  child = spawn("target/debug/contextplay", ["--config",config,"serve","--team",settings,"--listen","127.0.0.1:0"], {env});
  let log = "";
  child.stderr.on("data", (chunk) => {log += chunk;});
  const deadline = Date.now() + 10000;
  while (!base && Date.now() < deadline && child.exitCode === null) {
    const url = log.match(/http:\/\/127\.0\.0\.1:\d+/)?.[0];
    if (url) base = url + "/v1/projects/studio/";
    else await wait(25);
  }
  assert.ok(base, log);

  assert.deepEqual(await report(), []);
  const pins = {};
  for (const actor of ["one", "two", "three"]) {
    const pin = await request(actor, `platform/workflows/${workflow}/resolve`, 200, {environment});
    assert.equal(pin.generation, 0);
    pins[actor] = pin.acknowledgement;
    assert.equal(pin.acknowledgement.payload.pin_id,pin.pin_id);
    assert.deepEqual(Object.keys(pin.acknowledgement.payload).sort(), [
      "actor","environment","epoch","expires_at","format","generation","issued_at","key_id","pin_id","project","tenant","workflow",
    ].sort());
    if (actor === "one") {
      const authority = new PlatformAuthority({
        tenant:"sandbox", project:"studio", workflow, environment, workflowDigest:pin.workflow_digest,
      },new SigningTrust(1,{synthetic:trustedKey}));
      authority.install(pin);
      assert.deepEqual(await authority.acknowledge(pin.acknowledgement), {acknowledgement:pin.acknowledgement});
      const python = execFileSync(".venv/bin/python", ["-c", `
import asyncio, json, sys
from contextplay.platform import PlatformAuthority, PlatformScope
from contextplay.trust import SigningTrust
pin, verifier = json.load(sys.stdin)
authority = PlatformAuthority(PlatformScope("sandbox","studio","research","production",pin["workflow_digest"]),
                              SigningTrust(1,{"synthetic":verifier}))
authority.install(pin)
print(json.dumps(asyncio.run(authority.acknowledge(pin["acknowledgement"]))))
`], {env, encoding:"utf8", input:JSON.stringify([pin,trustedKey])});
      assert.deepEqual(JSON.parse(python), {acknowledgement:pin.acknowledgement});
    }
    assert.deepEqual(await ack(actor, pin.acknowledgement), {recorded:true});
  }
  assert.deepEqual(await ack("one", pins.one), {recorded:false});
  await ack("two", pins.one, 400);
  await ack("other", pins.one, 400);
  await ack("operator", pins.one, 403);
  await request("new", "operations", 403);
  await request("one", path, 400, {acknowledgement:pins.one, observed_at:5});
  await ack("one", {...pins.one, signature:pins.one.signature.replace(/^./, pins.one.signature[0] === "A" ? "B" : "A")}, 400);

  // A process reporting in a previous region counts only in its last observed region.
  sql(`INSERT INTO cp_distribution_signals(scope,workflow,environment,region,process,pin,generation,issued_at,observed_at)
       SELECT scope,workflow,environment,'previous-west',process,sha256(pin),generation,issued_at,
              observed_at - interval '1 second'
       FROM cp_distribution_signals WHERE scope='${scope}' LIMIT 1`);
  publication(1);
  assert.equal((await ack("one", pins.one, 409)).code, "STALE_ACKNOWLEDGEMENT");
  const initialUpdates = await report();
  assert.equal(initialUpdates.length,1);
  const before = initialUpdates[0];
  assert.equal(before.region, region);
  assert.equal(before.eligible, 3);
  assert.equal(before.pending, 3);
  assert.equal(before.acknowledged, 0);
  const firstProof = fixtureProof("one",1);
  assert.deepEqual(await ack("one", firstProof), {recorded:true});
  assert.deepEqual(await ack("one", firstProof), {recorded:false});
  assert.deepEqual(await ack("new",fixtureProof("new",1)), {recorded:true});

  await wait(1200);
  assert.deepEqual(await ack("two",fixtureProof("two",1)), {recorded:true});
  const after = (await report())[0];
  assert.equal(after.release_ref,before.release_ref);
  assert.deepEqual([after.eligible,after.acknowledged,after.pending,after.late,after.unconfirmed],[3,1,0,1,1]);
  assert.deepEqual(Object.keys(after).sort(),[
    "acknowledged","deadline_at","eligible","generation","late","pending","published_at","region","release_ref","unconfirmed",
  ].sort());

  publication(2);
  publication(3,"revoke");
  const updates = await report();
  assert.deepEqual(updates.map((item) => item.generation), [2,1]);
  assert.equal(updates[0].eligible,4);
  assert.equal(updates[0].unconfirmed,4);
  assert.equal(updates[0].pending,0);
  assert.equal((await ack("one",fixtureProof("one",2),409)).code,"STALE_ACKNOWLEDGEMENT");
  grants(["one"]);
  assert.equal((await ack("one",fixtureProof("one",3),403)).code,"SOURCE_DENIED");
  assert.equal((await ack("extra",fixtureProof("extra",3),429)).code,"DISTRIBUTION_CAPACITY");
  const pressured = await request("operator","operations",200);
  assert.equal(pressured.objectives.distribution.cohort_may_be_partial,true);

  const lock = spawn("psql", ["-XqAt","-v","ON_ERROR_STOP=1",env.CONTEXTPLAY_DB_URL], {env});
  const lockExited = once(lock,"exit");
  const locked = once(lock.stdout,"data");
  lock.stdin.end(`BEGIN; SELECT 'held' FROM cp_projects WHERE scope='${scope}' FOR UPDATE;
    SELECT pg_sleep(0.9);
    INSERT INTO cp_outbox(scope,actor,event,generation,notice,created)
    VALUES ('${scope}','publisher','platform/workflows/research/revoke',4,
      '{"workflow":"research","environment":"production","kind":"revoke","generation":4}',clock_timestamp());
    COMMIT;`);
  assert.match(String((await locked)[0]), /held/);
  const raced = fixtureProof("three",3);
  assert.equal((await ack("three",raced,503)).code,"DISTRIBUTION_BUSY");
  assert.equal((await lockExited)[0],0);
  assert.equal((await ack("three",raced,409)).code,"STALE_ACKNOWLEDGEMENT");
  const stale = Math.floor(Date.now()/1000)-31;
  assert.equal((await ack("two",fixtureProof("two",4,{issued_at:stale}),409)).code,"STALE_ACKNOWLEDGEMENT");

  // Future records after a database clock correction cannot claim success.
  sql(`UPDATE cp_distribution_signals SET observed_at=now()+interval '1 hour' WHERE generation=1`);
  assert.equal((await report()).find(item=>item.generation===1).acknowledged,0);
  sql(`UPDATE cp_outbox SET created=now()+interval '1 hour' WHERE generation=1`);
  assert.equal((await report()).some(item=>item.generation===1),false);
  console.log("Distribution acknowledgement and eligible cohort checks passed");
} finally {
  if (child && child.exitCode === null && child.signalCode === null) {
    const done = once(child,"exit");
    child.kill();
    await done;
  }
  if (dbStarted) run("pg_ctl", "-D", cluster, "-m","fast","-w","stop");
  rmSync(root,{recursive:true,force:true});
}

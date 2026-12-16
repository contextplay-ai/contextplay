// Short, single-PostgreSQL cell-loss drill. No production endpoints or providers.
import assert from "node:assert/strict";
import {execFile, execFileSync, spawn} from "node:child_process";
import {createHash, generateKeyPairSync, randomBytes, randomUUID, sign} from "node:crypto";
import {once} from "node:events";
import {mkdtempSync, readFileSync, realpathSync, rmSync, writeFileSync} from "node:fs";
import {createServer} from "node:http";
import {arch, cpus, platform, release} from "node:os";
import {join} from "node:path";
import {fileURLToPath} from "node:url";
import {setTimeout as sleep} from "node:timers/promises";
import {parseArgs, promisify} from "node:util";

const {values: args} = parseArgs({options: {
  release: {type: "boolean", default: false},
  "capture-rps": {type: "string", default: "8"},
  "read-rps": {type: "string", default: "20"},
  "warm-ms": {type: "string", default: "1500"},
  "freeze-ms": {type: "string", default: "500"},
  "post-ms": {type: "string", default: "1500"},
  "max-in-flight": {type: "string", default: "6"},
}});
function positive(name, minimum, maximum) {
  const value = Number(args[name]);
  assert.ok(Number.isInteger(value) && value >= minimum && value <= maximum, "Invalid " + name);
  return value;
}
const captureRate = positive("capture-rps", 1, 50);
const readRate = positive("read-rps", 1, 100);
const warmMs = positive("warm-ms", 250, 10000);
const freezeMs = positive("freeze-ms", 150, 5000);
const postMs = positive("post-ms", 250, 10000);
const cap = positive("max-in-flight", 1, 32);
const bin = args.release ? "target/release/contextplay" : "target/debug/contextplay";
const binarySha = hash(readFileSync(bin));
const root = realpathSync(mkdtempSync("/tmp/cp-placement-load-"));
const cluster = join(root, "pg");
const objects = join(root, "objects");
const exec = promisify(execFile);
const region = "load-local";
const authority = "placement-load";
const routeFile = "routes.json";
const workflow = "platform/workflows/research";
const observations = workflow + "/observations";
const members = ["moving", "sibling"];
const key = () => randomBytes(32).toString("base64");
const env = {...process.env, CONTEXTPLAY_DB_URL: "host=" + root + " user=contextplay dbname=postgres",
  CONTEXTPLAY_SIGNING_KEY: key(), CP_MOVING_KEY: key(), CP_SIBLING_KEY: key(),
  CP_MOVING_TOKEN: key(), CP_SIBLING_TOKEN: key()};
for (const name of ["URL", "CONFIG", "TOKEN", "OLLAMA_ENDPOINT", "PLANNER_PYTHON_NATIVE"]) delete env["CONTEXTPLAY_" + name];
const tokens = {moving: env.CP_MOVING_TOKEN, sibling: env.CP_SIBLING_TOKEN};
const tenants = members.map(name => ({
  name, key_env: "CP_" + name.toUpperCase() + "_KEY",
  members: [{actor: name, token_env: "CP_" + name.toUpperCase() + "_TOKEN", roles: ["viewer","payload","collector","operator"]}],
}));
const base = {
  region, database_env: "CONTEXTPLAY_DB_URL", signing_key_env: "CONTEXTPLAY_SIGNING_KEY",
  objects, manifest_seconds: 300, review_seconds: 3600, lease_seconds: 60, poll_ms: 500,
  collector: {enabled: true, split: true, concurrent: 8, per_tenant: 4, lock_timeout_ms: 1000,
    batches_per_minute: 50000, events_per_minute: 100000, bytes_per_minute: 33554432},
};
const signer = generateKeyPairSync("ed25519");
const public_key = signer.publicKey.export({format: "der", type: "spki"}).subarray(-32).toString("base64");
const issued = Math.floor(Date.now() / 1000) - 5;
const children = [];
const destinations = {};
let postgres = false;
let relay;
let heldResponse;
let finishLoad = false;
let workers = [];
let phase = "before_loss";
let loadsStarted;
const timing = {};
const now = () => performance.now();
const round = value => Number(value.toFixed(3));

function hash(data) { return createHash("sha256").update(data).digest("hex"); }
function command(file, ...args) {
  return execFileSync(file, args, {env, encoding: "utf8", timeout: 30000, stdio: ["ignore","pipe","inherit"]}).trim();
}
function sql(query) {
  return command("psql","-XAt","-v","ON_ERROR_STOP=1",env.CONTEXTPLAY_DB_URL,"-c",query);
}
function settings(tag, cell, names) {
  const file = join(root, tag + ".yaml");
  writeFileSync(file, JSON.stringify({...base, tenants: tenants.filter(tenant => names.includes(tenant.name)),
    placement: {cell, authority, public_key, routes: routeFile}}));
  return file;
}
function route(tenant, cell, epoch, state, prior = null) {
  const payload = Buffer.from(JSON.stringify({format: 1, authority, tenant, project: "studio", region, cell,
    legal_regions: [region], epoch, state, previous_sha256: prior && hash(Buffer.from(prior.payload, "base64")),
    issued_at: issued + epoch, expires_at: issued + 900}));
  return {payload: payload.toString("base64"),
    signature: sign(null, Buffer.concat([Buffer.from("contextplay.placement.v1\0"), payload]), signer.privateKey).toString("base64")};
}
async function install(file, routes) {
  writeFileSync(join(root, routeFile), JSON.stringify(routes));
  for (let attempt = 0; attempt < 30; attempt++) {
    try {
      return JSON.parse((await exec(bin, ["placement","--team",file], {env, timeout: 15000})).stdout);
    } catch (error) {
      if (!error.stderr?.includes("Placement scope is busy") || attempt === 29) throw error;
      await sleep(30);
    }
  }
}
async function start(mode, team) {
  const child = spawn(bin,[mode,"--team",team,"--listen","127.0.0.1:0"],{env,stdio:["ignore","ignore","pipe"]});
  children.push(child);
  let log = "";
  child.stderr.on("data", chunk => { log += chunk; });
  const until = now() + 10000;
  while (now() < until && child.exitCode === null) {
    const url = log.match(/http:\/\/127\.0\.0\.1:\d+/)?.[0];
    if (url) return {child, url: url + "/v1/projects/studio/"};
    await sleep(15);
  }
  assert.fail(mode + " failed to start: " + log);
}
async function cell(file) {
  const [api, collector] = await Promise.all([start("serve",file),start("collect",file)]);
  return {api,collector};
}
async function kill(child, signal = "SIGTERM") {
  if (child.exitCode !== null || child.signalCode !== null) return [child.exitCode, child.signalCode];
  const exit = once(child,"exit");
  child.kill(signal);
  return exit;
}

function headers(tenant,id) {
  return {authorization:"Bearer " + tokens[tenant],"content-type":"application/json","idempotency-key":id};
}
async function call(url,tenant,{body,id = randomUUID(),timeout = 4000} = {}) {
  const begin = now();
  try {
    const response = await fetch(url,{method:body === undefined ? "GET" : "POST",body,
      headers:headers(tenant,id),signal:AbortSignal.timeout(timeout)});
    const text = await response.text();
    let result;
    try { result = JSON.parse(text); } catch { result = text; }
    const retryAfter = response.headers.get("retry-after");
    return {status:response.status,code:result?.code ?? null,result,ms:now()-begin,
      retry_after_ms:retryAfter && /^\d+$/.test(retryAfter) ? 1000 * Number(retryAfter) : null};
  } catch (error) {
    return {status:0,code:error.cause?.code ?? error.name,ms:now()-begin};
  }
}
async function ok(listener,path,tenant,options) {
  const value = await call(listener.url+path,tenant,options);
  assert.equal(value.status,200,path + " " + JSON.stringify(value));
  return value.result;
}

async function witnessBatch(listener, options) {
  // Saturation is part of the workload. Retry only a confirmed busy response
  // and keep the request key and body fixed so the witness identifies one batch.
  const deadline = now() + 4000;
  let retries = 0;
  while (true) {
    const remaining = Math.max(1, Math.ceil(deadline - now()));
    const value = await call(listener.url + observations, "moving", {...options, timeout:remaining});
    const delay = Math.max(1000, value.retry_after_ms ?? 1000);
    if (value.status === 429 && value.code === "COLLECTOR_BUSY" && now() + delay < deadline) {
      await sleep(delay);
      retries++;
      continue;
    }
    assert.equal(value.status, 200, JSON.stringify(value));
    return {receipt:value.result, retries};
  }
}
function observation(run) {
  return JSON.stringify({events:[{
    format:1,id:run,run_id:run,invocation_id:"analysis",attempt:0,framework:"langgraph",
    kind:"agent",boundary:"framework_hook",fidelity:"metadata",path:["analysis"],status:"complete",
  }]});
}
let sequence = 0;
const attempts = {moving:[],sibling:[]};
function capture(tenant) {
  const run = tenant + "-" + (++sequence);
  const entry = {run,id:randomUUID(),body:observation(run)};
  attempts[tenant].push(entry);
  return entry;
}

const lanes = {};
for (const tenant of members) for (const type of ["read","capture"]) {
  lanes[tenant + "." + type] = {tenant,type,phases:{}};
}
function metrics(lane,current) {
  return lane.phases[current] ??= {offered:0,attempted:0,skipped_late:0,skipped_in_flight:0,results:[]};
}
async function schedule(lane,rate) {
  const interval = 1000 / rate;
  const running = new Set();
  let next = loadsStarted;
  while (!finishLoad) {
    const wait = next - now();
    if (wait > 0) await sleep(wait);
    if (finishLoad) break;
    const current = metrics(lane,phase);
    const behind = Math.floor(Math.max(0,now()-next) / interval);
    if (behind) {
      current.offered += behind;
      current.skipped_late += behind;
      next += behind * interval;
    }
    next += interval;
    current.offered++;
    if (running.size >= cap) {
      current.skipped_in_flight++;
      continue;
    }
    current.attempted++;
    const {tenant,type} = lane, destination = destinations[tenant];
    const entry = type === "capture" ? capture(tenant) : null;
    const value = type === "capture"
      ? call(destination.collector.url + observations,tenant,entry)
      : call(destination.api.url + workflow,tenant);
    const tracked = value.then(result => {
      if (entry) entry.first = result;
      current.results.push(result);
    });
    running.add(tracked);
    tracked.finally(() => running.delete(tracked));
  }
  await Promise.all(running);
}
function p95(samples) {
  const ordered = samples.toSorted((a,b) => a-b);
  return ordered.length ? round(ordered[Math.ceil(ordered.length * .95) - 1]) : null;
}
function summarize(lane,durations) {
  return Object.fromEntries(Object.entries(lane.phases).map(([name,m]) => {
    const success = m.results.filter(item => item.status === 200);
    const errors = {};
    for (const item of m.results.filter(item => item.status !== 200)) {
      const label = item.status ? item.status + ":" + (item.code ?? "unknown") : item.code;
      errors[label] = (errors[label] ?? 0) + 1;
    }
    const skipped = m.skipped_in_flight + m.skipped_late;
    assert.equal(m.offered, m.attempted + skipped);
    assert.equal(m.attempted,m.results.length);
    return [name,{offered:m.offered,attempted:m.attempted,succeeded:success.length,errors,
      skipped_late:m.skipped_late,skipped_in_flight:m.skipped_in_flight,skipped_fraction:round(skipped/m.offered),
      attempted_per_second:round(m.attempted * 1000 / durations[name]),
      success_latency_p95_ms:p95(success.map(item => item.ms))}];
  }));
}

function releaseIdentity(pin) {
  return {environment:pin.environment,generation:pin.generation,version:pin.version};
}
const resolve = (destination,tenant) => ok(destination.api,workflow+"/resolve",tenant,
  {body:JSON.stringify({environment:"production"})});

try {
  command("initdb","-U","contextplay","-D",cluster,"-A","trust","--no-locale","-E","UTF8");
  command("pg_ctl","-D",cluster,"-l",join(root,"postgres.log"),"-o",
    "-k "+root+" -c listen_addresses='' -c shared_buffers=16MB","-w","start");
  postgres = true;
  const fileA = settings("a","a",["moving"]), fileB = settings("b","b",["sibling"]);
  const a = route("moving","a",1,"active"), b = route("sibling","b",1,"active");
  await install(fileA,[a]);
  await install(fileB,[b]);
  const [source,sibling] = await Promise.all([cell(fileA),cell(fileB)]);
  destinations.moving = source;
  destinations.sibling = sibling;
  const pinned = {};
  for (const tenant of members) {
    await ok(destinations[tenant].api,"platform/workflows",tenant);
    await ok(destinations[tenant].api,workflow,tenant);
    pinned[tenant] = releaseIdentity(await resolve(destinations[tenant],tenant));
  }

  // Establish a known ambiguous request before the warm workload can consume collector capacity.
  // The relay holds the client socket across warm traffic until the source cells die.
  let committed;
  const committedPromise = new Promise((resolve,reject) => { committed = {resolve,reject}; });
  relay = createServer(async (incoming,response) => {
    try {
      const chunks = [];
      for await (const chunk of incoming) chunks.push(chunk);
      heldResponse = response;
      const upstream = await witnessBatch(source.collector,{
        body:Buffer.concat(chunks).toString(),id:incoming.headers["idempotency-key"],
      });
      committed.resolve(upstream);
    } catch (error) {
      response.destroy();
      committed.reject(error);
    }
  });
  relay.listen(0,"127.0.0.1");
  await once(relay,"listening");
  const ambiguous = capture("moving");
  const ambiguousClient = call("http://127.0.0.1:"+relay.address().port+"/","moving",{...ambiguous,timeout:warmMs+6000});
  const {receipt:witnessedReceipt, retries:witnessRetries} = await committedPromise;
  loadsStarted = now();
  workers = Object.values(lanes).map(lane => schedule(lane,lane.type === "capture" ? captureRate : readRate));
  await sleep(warmMs);
  timing.loss = now();
  phase = "recovering";
  const deaths = await Promise.all([kill(source.api.child,"SIGKILL"),kill(source.collector.child,"SIGKILL")]);
  assert.deepEqual(deaths,[[null,"SIGKILL"],[null,"SIGKILL"]]);
  assert.ok(heldResponse.socket && !heldResponse.socket.destroyed,"the relay client must stay connected until source loss");
  heldResponse.destroy();
  ambiguous.first = await ambiguousClient;
  assert.equal(ambiguous.first.status,0);
  assert.notEqual(ambiguous.first.code,"TimeoutError","the relay must close the reply after source loss");
  relay.close();

  const frozen = route("moving","a",2,"frozen",a);
  await install(fileA,[frozen]);
  timing.frozen = now();
  await sleep(freezeMs);
  const movingOnB = route("moving","b",3,"active",frozen);
  const takeover = settings("b-expanded","b",members);
  await install(takeover,[movingOnB]);
  timing.activated = now();
  const target = await cell(takeover);
  timing.listeners_ready = now();
  // Verify the recovered release before sending the moving tenant's open-loop traffic.
  const newPin = await resolve(target,"moving");
  assert.deepEqual(releaseIdentity(newPin),pinned.moving);
  destinations.moving = target;
  timing.recovered = now();
  phase = "after_recovery";
  await sleep(postMs);
  const measuredUntil = now();
  finishLoad = true;
  await Promise.all(workers);
  assert.equal(sibling.api.child.exitCode,null);
  assert.equal(sibling.collector.child.exitCode,null);
  assert.deepEqual(releaseIdentity(await resolve(sibling,"sibling")),pinned.sibling);
  assert.deepEqual(releaseIdentity(await resolve(target,"sibling")),pinned.sibling);

  const verification = {};
  for (const tenant of members) {
    const destination = destinations[tenant];
    let exact = 0, committedWithoutReply = 0, firstCommitOnRetry = 0;
    const quoted = attempts[tenant].map(entry => "'" + entry.id + "'").join(",");
    assert.ok(quoted);
    const scope = JSON.stringify([tenant,"studio"]);
    const durableBeforeRetry = new Set(sql(
      `SELECT request_key FROM cp_requests WHERE scope='${scope}' AND request_key IN (${quoted})`).split("\n"));
    for (const entry of attempts[tenant]) {
      const current = await ok(destination.collector,observations,tenant,entry);
      assert.equal(current.accepted,1);
      if (entry === ambiguous) {
        assert.ok(durableBeforeRetry.has(entry.id));
        assert.deepEqual(current,witnessedReceipt);
      }
      if (entry.first.status === 200) {
        assert.ok(durableBeforeRetry.has(entry.id));
        assert.deepEqual(current,entry.first.result);
        exact++;
      } else if (durableBeforeRetry.has(entry.id)) committedWithoutReply++;
      else firstCommitOnRetry++;
      assert.deepEqual(await ok(destination.collector,observations,tenant,entry),current);
      const graph = await ok(destination.api,workflow+"/graphs/"+entry.run,tenant);
      assert.equal(graph.run_id,entry.run);
      assert.deepEqual(graph.nodes[0].events,[entry.run]);
    }
    assert.equal(Number(sql(`SELECT count(*) FROM cp_requests WHERE scope='${scope}' AND request_key IN (${quoted})`)), attempts[tenant].length);
    const rollingAccountingChecked = now() - loadsStarted < 55000;
    if (rollingAccountingChecked) {
      const operator = await ok(destination.api,"operations",tenant);
      assert.equal(operator.collector.batches_60s,attempts[tenant].length);
      assert.equal(operator.collector.bytes_60s,attempts[tenant].reduce((n,entry)=>n+Buffer.byteLength(entry.body),0));
    }
    verification[tenant] = {keys:attempts[tenant].length,exact_success_replays:exact,
      committed_without_reply:committedWithoutReply,first_commit_on_retry:firstCommitOnRetry,
      durable_receipts:attempts[tenant].length,rolling_accounting_checked:rollingAccountingChecked};
  }
  for (const tenant of members) {
    const other = tenant === "moving" ? "sibling" : "moving";
    const denied = await call(target.api.url+workflow+"/graphs/"+attempts[other][0].run,tenant);
    assert.equal(denied.status,404);
  }

  const durations = {before_loss:timing.loss - loadsStarted,recovering:timing.recovered - timing.loss,
    after_recovery:measuredUntil - timing.recovered};
  const observationsByClient = Object.fromEntries(Object.entries(lanes).map(([name,lane]) =>
    [name,summarize(lane,durations)]));
  assert.ok(observationsByClient["sibling.read"].recovering.succeeded > 0, "Sibling never served reads during transfer");
  console.log(JSON.stringify({
    scenario:"local-shared-authority-cell-loss",
    runtime:{node:process.version,postgres:sql("SHOW server_version"),os:platform(),os_release:release(),architecture:arch(),cpu:cpus()[0]?.model},
    executable:{profile:args.release?"release":"debug",version:command(bin,"--version"),sha256:binarySha},
    driver_sha256:hash(readFileSync(fileURLToPath(import.meta.url))),
    workload:{capture_rps_per_tenant:captureRate,read_rps_per_tenant:readRate,max_in_flight_per_client:cap,
      events_per_batch:1,configured_warm_ms:warmMs,configured_frozen_hold_ms:freezeMs,configured_post_recovery_ms:postMs,
      capture_batch_bytes:Buffer.byteLength(ambiguous.body),tenants:members.length,shared_postgres:true,shared_volume:true,
      lost_reply_injection:"relay witnesses the receipt before warm traffic and closes the client socket after source SIGKILL"},
    observed_phase_ms:Object.fromEntries(Object.entries(durations).map(([k,v])=>[k,round(v)])),
    failover:{source_signals:deaths.map(death=>death[1]),freeze_committed_ms:round(timing.frozen-timing.loss),
      activation_committed_ms:round(timing.activated-timing.loss),listeners_ready_ms:round(timing.listeners_ready-timing.loss),
      first_verified_resolution_ms:round(timing.recovered-timing.loss),known_ambiguous_receipts_verified:1,
      witness_busy_retries:witnessRetries},
    clients:observationsByClient,verification,stable_releases_verified:true,tenant_isolation_verified:true,
  },null,2));
} finally {
  finishLoad = true;
  heldResponse?.destroy();
  relay?.closeAllConnections();
  relay?.close();
  await Promise.allSettled(workers);
  await Promise.all(children.map(child => kill(child)));
  if (postgres) command("pg_ctl","-D",cluster,"-m","fast","-w","stop");
  rmSync(root,{recursive:true,force:true});
}

// Exercise team service objectives with a disposable database and offline fixtures.
import assert from "node:assert/strict";
import {execFileSync, spawn, spawnSync} from "node:child_process";
import {randomBytes, randomUUID} from "node:crypto";
import {once} from "node:events";
import {mkdtempSync, renameSync, rmSync, writeFileSync} from "node:fs";
import {join} from "node:path";
import {setTimeout as wait} from "node:timers/promises";

const root = mkdtempSync("/tmp/cp-objectives-");
const cluster = join(root, "db");
const team = join(root, "team.yaml");
const objects = join(root, "objects");
const bin = "target/debug/contextplay";
const secret = () => randomBytes(32).toString("base64");
const env = {
  ...process.env,
  CONTEXTPLAY_DB_URL: `host=${root} user=contextplay dbname=postgres`,
  CONTEXTPLAY_SIGNING_KEY: secret(), CONTEXTPLAY_A_KEY: secret(), CONTEXTPLAY_B_KEY: secret(),
  CONTEXTPLAY_AUTHOR_TOKEN: secret(), CONTEXTPLAY_PEER_TOKEN: secret(), CONTEXTPLAY_RESTRICTED_TOKEN: secret(),
};
for (const name of ["URL", "CONFIG", "TOKEN", "OLLAMA_ENDPOINT"]) delete env[`CONTEXTPLAY_${name}`];
const author = env.CONTEXTPLAY_AUTHOR_TOKEN;
const peer = env.CONTEXTPLAY_PEER_TOKEN;
const restricted = env.CONTEXTPLAY_RESTRICTED_TOKEN;
const authorName = "private-objective-author";
const scope = `'["sandbox","studio"]'`;
const member = (actor, token_env, roles) => ({actor, token_env, roles});
const settings = {
  database_env:"CONTEXTPLAY_DB_URL", signing_key_env:"CONTEXTPLAY_SIGNING_KEY",
  objects, region:"fixture-east", manifest_seconds:300, review_seconds:3600, lease_seconds:60, poll_ms:200,
  objectives:{
    enabled:true, cell:"fixture-cell", deployment:"fixture-build",
    registry_success:0.99, short_minutes:2, long_minutes:5, min_requests:4, burn_multiple:2,
  },
  tenants:[
    {name:"sandbox",key_env:"CONTEXTPLAY_A_KEY",members:[
      member(authorName,"CONTEXTPLAY_AUTHOR_TOKEN",["viewer","payload","replay","editor","operator"]),
      member("private-objective-restricted","CONTEXTPLAY_RESTRICTED_TOKEN",[]),
    ]},
    {name:"peer",key_env:"CONTEXTPLAY_B_KEY",members:[
      member("private-objective-peer","CONTEXTPLAY_PEER_TOKEN",["viewer","payload","operator"]),
    ]},
  ],
};
const args = ["serve","--team",team,"--listen","127.0.0.1:0"];
const run = (file, ...argv) => execFileSync(file, argv, {env, encoding:"utf8", timeout:30000});
const sql = (query) => run("psql","-XqAt","-v","ON_ERROR_STOP=1",env.CONTEXTPLAY_DB_URL,"-c",query).trim();
const flow = "platform/workflows/research/";
let dbStarted = false;
let child;
let base;
let log = "";

async function start() {
  log = "";
  child = spawn(bin, args, {env, stdio:["ignore","ignore","pipe"]});
  child.stderr.on("data", (part) => {log += part;});
  for (let i=0; i<300 && child.exitCode === null; i++) {
    const url = log.match(/http:\/\/127\.0\.0\.1:\d+/)?.[0];
    if (url) {
      base = url + "/v1/projects/studio/";
      return;
    }
    await wait(25);
  }
  assert.fail(log);
}

async function stop() {
  if (child && child.exitCode === null && child.signalCode === null) {
    const done = once(child, "exit");
    child.kill();
    await done;
  }
}

async function request(path, {token=author, body, statuses=[200], id=randomUUID(), headers={}}={}) {
  const response = await fetch(base+path, {
    method:body === undefined ? "GET" : "POST",
    body:body === undefined ? undefined : JSON.stringify(body),
    headers:{Authorization:`Bearer ${token}`,"Idempotency-Key":id,"Content-Type":"application/json",...headers},
    signal:AbortSignal.timeout(15000),
  });
  const value = response.status === 304 ? null : await response.json();
  assert.ok(statuses.includes(response.status), `${path}: ${response.status} ${JSON.stringify(value)} ${log}`);
  return {value, status:response.status, headers:response.headers};
}

const report = async (token=author) => (await request("operations",{token})).value;
async function eventually(check, failure) {
  for (let i=0; i<140; i++) {
    const result = await check();
    if (result) return result;
    await wait(40);
  }
  assert.fail(failure);
}

function nearMinuteBoundary() {
  return Date.now() % 60000 > 53_000;
}

try {
  run("initdb","-U","contextplay","-D",cluster,"-A","trust","--no-locale","-E","UTF8");
  run("pg_ctl","-D",cluster,"-l",join(root,"postgres.log"),"-o",
    `-k ${root} -c listen_addresses='' -c shared_buffers=16MB`,"-w","start");
  dbStarted = true;

  writeFileSync(team,JSON.stringify({...settings,objectives:{...settings.objectives,registry_success:1}}));
  const invalid = spawnSync(bin,args,{env,encoding:"utf8",timeout:6000});
  assert.ok(invalid.status > 0, invalid.stderr);
  assert.match(invalid.stderr,/objective/i);
  writeFileSync(team,JSON.stringify(settings));
  await start();
  const empty = (await report()).objectives;
  assert.equal(empty.status,"observed");
  assert.equal(empty.registry.eligible,0);
  assert.equal(empty.registry.success_fraction,null);
  assert.equal(empty.plan.p95_upper_ms,null);
  assert.equal(empty.registry_burn.status,"insufficient_data");
  assert.deepEqual(empty.labels,{region:"fixture-east",cell:"fixture-cell",deployment:"fixture-build",service:"contextplay"});
  await request("operations",{token:restricted,statuses:[403]});
  await request("operations",{token:"invalid-token",statuses:[401]});

  const manifestPath = "channels/production/manifest";
  let manifest = await request(manifestPath);
  let conditional;
  for (let attempt=0; attempt<8; attempt++) {
    assert.ok(manifest.headers.get("etag"));
    conditional = await request(manifestPath,{statuses:[200,304],headers:{"If-None-Match":manifest.headers.get("etag")}});
    if (conditional.status === 304) break;
    manifest = conditional;
  }
  assert.equal(conditional.status,304);
  await request(manifestPath,{token:restricted,statuses:[403]});

  const registered = (await request(flow.slice(0,-1))).value;
  const plan = {candidate:registered.default_version,scope:"workflow",input:{query:"private-objective-prompt"}};
  const prepared = (await request(flow+"plans",{body:plan})).value;
  assert.ok(prepared.id);
  await request(flow+"plans",{body:{...plan,scope:"private-invalid-scope"},statuses:[400,422]});

  const event = {
    format:1,id:"private-objective-event",run_id:"private-objective-run",invocation_id:"private-native-invocation",
    attempt:0,framework:"langgraph",kind:"agent",boundary:"framework_hook",fidelity:"metadata",
    path:["private-observation-step"],status:"complete",
  };
  const events = {events:[event]};
  const receipt = "private-objectives-receipt";
  const first = (await request(flow+"observations",{body:events,id:receipt})).value;
  assert.equal(first.accepted,1);
  assert.deepEqual((await request(flow+"observations",{body:events,id:receipt})).value,first);
  const duplicate = (await request(flow+"observations",{body:events})).value;
  assert.equal(duplicate.accepted,0);
  assert.equal(duplicate.duplicate,1);

  const pointer = sql(`SELECT object_id FROM cp_projects WHERE scope=${scope}`);
  assert.match(pointer,/^[a-f0-9-]{36}$/);
  const temporarilyUnavailable = join(root,"snapshot-offline");
  renameSync(join(objects,pointer),temporarilyUnavailable);
  try {
    const failed = (await request(manifestPath,{statuses:[500]})).value;
    assert.equal(failed.code,"STORAGE_ERROR");
  } finally {
    renameSync(temporarilyUnavailable,join(objects,pointer));
  }
  await request(manifestPath);
  const observed = await eventually(async () => {
    const data = (await report()).objectives;
    return data.registry_read.errors === 1 && data.capture_requests.success === 3
      && data.plan.success === 1 && data.local_export.pending === 0 && data;
  },"Expected classified objectives were not exported");
  assert.ok(observed.registry_read.success >= 4,"Conditional manifest and recovery must count");
  assert.equal(observed.registry_read.denied,1);
  assert.equal(observed.registry_read.failed,1);
  assert.equal(observed.registry_read.eligible,observed.registry_read.success+1);
  assert.equal(observed.plan.eligible,1);
  assert.equal(observed.plan.invalid,1);
  assert.equal(observed.observation.eligible,1);
  assert.equal(observed.observation.success,1);
  assert.equal(observed.observation.duplicates,1);
  assert.equal(observed.observation.on_time,1);
  assert.equal(observed.observation.within_target_fraction,1);
  assert.equal((await report(peer)).objectives.registry.eligible,0);
  assert.equal((await report(peer)).objectives.observation.eligible,0);

  const rawReport = JSON.stringify(observed);
  for (const privateValue of [author,authorName,event.id,event.run_id,event.invocation_id,
    ...event.path,receipt,prepared.id,plan.input.query,"research"]) {
    assert.ok(!rawReport.includes(privateValue), "Report leaks a private test marker");
  }
  const columns = sql("SELECT string_agg(column_name,',' ORDER BY ordinal_position) FROM information_schema.columns WHERE table_name='cp_objective_minutes'");
  assert.equal(columns,"scope,profile,minute,surface,outcome,upper_ms,total");

  // Use the database minute for deterministic strict window boundary checks.
  if (nearMinuteBoundary()) await wait(61_000 - Date.now()%60_000);
  const profile = sql(`SELECT DISTINCT profile FROM cp_objective_minutes WHERE scope=${scope}`);
  assert.match(profile,/^[a-f0-9]{64}$/);
  sql(`DELETE FROM cp_objective_minutes WHERE scope=${scope};
    WITH clock AS (SELECT floor(extract(epoch FROM statement_timestamp())/60)::bigint AS minute)
    INSERT INTO cp_objective_minutes(scope,profile,minute,surface,outcome,upper_ms,total)
    SELECT ${scope},'${profile}',minute-age,'registry_read',class,10,n
    FROM clock CROSS JOIN (VALUES (0,'ok',9),(0,'error',1),(2,'ok',1000),(5,'error',10000),
      (-1,'error',100000),(43200,'error',100000)) samples(age,class,n)`);
  const shortSnapshot = (await report()).objectives;
  const shortOnly = shortSnapshot.registry_burn;
  assert.deepEqual([shortOnly.short.eligible,shortOnly.short.failed,shortOnly.long.eligible,shortOnly.long.failed],[10,1,1010,1]);
  assert.equal(shortOnly.status,"below_threshold");
  assert.equal(shortSnapshot.registry.eligible,11010);
  assert.equal(shortSnapshot.registry.success,1009);
  sql(`UPDATE cp_objective_minutes SET total=100 WHERE scope=${scope} AND outcome='ok' AND total=1000`);
  const both = (await report()).objectives.registry_burn;
  assert.deepEqual([both.short.eligible,both.short.failed,both.long.eligible,both.long.failed],[10,1,110,1]);
  assert.equal(both.status,"below_threshold");
  sql(`UPDATE cp_objective_minutes SET total=20 WHERE scope=${scope} AND outcome='error' AND total=1`);
  const alert = (await report()).objectives.registry_burn;
  assert.equal(alert.status,"alert");
  assert.ok(alert.short.multiple >= alert.threshold && alert.long.multiple >= alert.threshold);
  sql(`DELETE FROM cp_objective_minutes WHERE scope=${scope}`);

  sql(`CREATE FUNCTION fail_objectives_export() RETURNS trigger LANGUAGE plpgsql AS $$
      BEGIN RAISE EXCEPTION 'synthetic exporter outage'; END $$;
      CREATE TRIGGER fail_objectives_export BEFORE INSERT OR UPDATE ON cp_objective_minutes
      FOR EACH ROW EXECUTE FUNCTION fail_objectives_export()`);
  await request(manifestPath);
  const gap = await eventually(() => sql(`SELECT floor(extract(epoch FROM last_loss))::bigint
    FROM cp_objective_gaps WHERE scope=${scope} AND profile='${profile}'`),"Exporter loss marker did not persist");
  const partial = (await report()).objectives;
  assert.equal(partial.status,"partial");
  assert.equal(partial.last_export_gap,Number(gap));
  assert.equal(partial.registry_burn.status,"incomplete");
  assert.equal((await report(peer)).objectives.status,"observed");
  sql("DROP TRIGGER fail_objectives_export ON cp_objective_minutes; DROP FUNCTION fail_objectives_export()");
  await stop();
  await start();
  const restarted = (await report()).objectives;
  assert.equal(restarted.status,"partial");
  assert.equal(restarted.last_export_gap,Number(gap));
  assert.equal(restarted.registry.eligible,0);
  assert.deepEqual(restarted.local_export,{dropped:0,pending:0,unconfirmed:0});

  const baseReport = await report();
  sql("ALTER TABLE cp_objective_minutes RENAME TO cp_objective_minutes_unavailable");
  try {
    const unavailable = await report();
    assert.equal(unavailable.objectives.status,"unavailable");
    for (const keyName of ["jobs","queue","coverage","capture_batches","transitions","revocations"]) {
      assert.deepEqual(unavailable[keyName],baseReport[keyName]);
    }
  } finally {
    sql("ALTER TABLE cp_objective_minutes_unavailable RENAME TO cp_objective_minutes");
  }
  assert.equal((await report()).objectives.status,"partial");

  // Stall a write while the same project fills the only remaining slot.
  // The other project has no sample in either batch to carry its loss marker.
  await stop();
  writeFileSync(team,JSON.stringify({...settings,objectives:{...settings.objectives,buffer:1}}));
  await start();
  sql(`CREATE FUNCTION slow_export() RETURNS trigger LANGUAGE plpgsql AS $$
      BEGIN PERFORM pg_sleep(0.75); RETURN NEW; END; $$;
      CREATE TRIGGER slow_export BEFORE INSERT ON cp_objective_minutes
      FOR EACH ROW EXECUTE FUNCTION slow_export()`);
  await request(manifestPath);
  await eventually(() => sql("SELECT count(*) FROM pg_stat_activity WHERE wait_event='PgSleep'") === "1",
    "Could not synchronize with the exporter");
  await request(manifestPath);
  await request(manifestPath,{token:peer});
  const isolated = (await report(peer)).objectives;
  assert.equal(isolated.local_export.dropped,1);
  assert.equal(isolated.status,"partial");
  await eventually(() => sql(`SELECT count(*) FROM cp_objective_gaps WHERE scope='["peer","studio"]'`) === "1",
    "An idle tenant lost its gap marker");
  sql("DROP TRIGGER slow_export ON cp_objective_minutes; DROP FUNCTION slow_export()");
  await stop();
  await start();
  assert.equal((await report(peer)).objectives.status,"partial");

  // A placement change can hold the peer's lock while its loss is being recorded.
  // Keep the loss pending until the scope is available again.
  await stop();
  writeFileSync(team,JSON.stringify(settings));
  await start();
  const peerGaps = () => sql(`SELECT count(*) FROM cp_objective_gaps WHERE scope='["peer","studio"]'`);
  sql(`DELETE FROM cp_objective_gaps WHERE scope='["peer","studio"]'`);
  const exported = () => Number(sql(`SELECT coalesce(sum(total),0) FROM cp_objective_minutes WHERE scope=${scope}`));
  const exportOne = async () => {
    const before = exported();
    await request(manifestPath);
    await eventually(() => exported() > before,"The available tenant stopped exporting");
  };
  const holder = spawn("psql",["-XAt","-v","ON_ERROR_STOP=1",env.CONTEXTPLAY_DB_URL],{env,stdio:["pipe","pipe","inherit"]});
  const released = once(holder,"exit");
  let held = "";
  holder.stdout.on("data", part => {held += part;});
  holder.stdin.write(`SELECT pg_advisory_lock(hashtextextended('contextplay.placement:["peer","studio"]',0));\nSELECT 'held';\n`);
  try {
    await eventually(() => held.includes("held"),"Could not hold the peer placement lock");
    await request(manifestPath,{token:peer,statuses:[503]});
    // The second export starts only after the first batch has swept its gaps.
    await exportOne();
    await exportOne();
    assert.equal(peerGaps(),"0");
  } finally {
    holder.stdin.end("\\q\n");
    assert.equal((await released)[0],0);
  }
  await exportOne();
  await eventually(() => peerGaps() === "1","A loss recorded during a placement change was forgotten");
  assert.equal((await report(peer)).objectives.status,"partial");

  // Disabled deployments still expire old measurements. Leave one recent row
  // in each relation to detect an overbroad cleanup.
  sql(`INSERT INTO cp_distribution_signals(scope,workflow,environment,region,process,pin,generation,issued_at,observed_at)
    VALUES (${scope},'retention-probe','old','fixture-east',sha256('process'::bytea),sha256('old'::bytea),0,1,now()-interval '2 hours'),
           (${scope},'retention-probe','recent','fixture-east',sha256('process'::bytea),sha256('new'::bytea),0,1,now());
    INSERT INTO cp_objective_minutes(scope,profile,minute,surface,outcome,upper_ms,total)
    VALUES (${scope},'retention-old',floor(extract(epoch FROM now()-interval '31 days')/60)::bigint,'registry_read','ok',1,1),
           (${scope},'retention-recent',floor(extract(epoch FROM now())/60)::bigint,'registry_read','ok',1,1);
    INSERT INTO cp_objective_gaps(scope,profile,last_loss)
    VALUES (${scope},'retention-old',now()-interval '31 days'),(${scope},'retention-recent',now())`);
  await stop();
  writeFileSync(team,JSON.stringify({...settings,objectives:{...settings.objectives,enabled:false}}));
  await start();
  assert.ok(!Object.hasOwn(await report(),"objectives"));
  await eventually(() => sql(`
    SELECT (SELECT count(*) FROM cp_distribution_signals WHERE workflow='retention-probe' AND environment='old')
        + (SELECT count(*) FROM cp_objective_minutes WHERE profile='retention-old')
        + (SELECT count(*) FROM cp_objective_gaps WHERE profile='retention-old')`) === "0",
  "Disabled team maintenance failed to remove expired objective data");
  assert.equal(sql(`
    SELECT (SELECT count(*) FROM cp_distribution_signals WHERE workflow='retention-probe' AND environment='recent')
        + (SELECT count(*) FROM cp_objective_minutes WHERE profile='retention-recent')
        + (SELECT count(*) FROM cp_objective_gaps WHERE profile='retention-recent')`),"3");
  console.log("Service objectives passed · classified requests, tenant privacy, burn windows and persistent exporter gaps");
} finally {
  await stop();
  if (dbStarted) run("pg_ctl","-D",cluster,"-m","fast","-w","stop");
  rmSync(root,{recursive:true,force:true});
}

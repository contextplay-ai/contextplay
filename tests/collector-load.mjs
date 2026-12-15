// Open-loop synthetic load on one split collector, one API and disposable PostgreSQL.
import assert from "node:assert/strict";
import {execFile, execFileSync, spawn} from "node:child_process";
import {createHash, randomBytes} from "node:crypto";
import {once} from "node:events";
import {mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync} from "node:fs";
import {arch, cpus, platform, release, totalmem} from "node:os";
import {join} from "node:path";
import {setTimeout as sleep} from "node:timers/promises";
import {parseArgs, promisify} from "node:util";

const {values:args} = parseArgs({options:{
  "budget-rps":{type:"string",default:"18"},
  "phase-seconds":{type:"string",default:"4"},
  "max-in-flight":{type:"string",default:"96"},
  release:{type:"boolean",default:false},
  "build-flags":{type:"string"},
  "checked-build-log":{type:"string"},
  "expected-binary-sha256":{type:"string"},
}});
const budget = Number(args["budget-rps"]);
const seconds = Number(args["phase-seconds"]);
const cap = Number(args["max-in-flight"]);
assert.ok(Number.isFinite(budget) && budget>=4 && budget<=1000);
assert.ok(Number.isFinite(seconds) && seconds>=2 && seconds<=600);
assert.ok(Number.isInteger(cap) && cap>=1 && cap<=1000);

const root = mkdtempSync("/tmp/cp-collector-load-");
const cluster = join(root,"pg");
const team = join(root,"team.yaml");
const profile = args.release ? "release" : "dev";
const bin = args.release ? "target/release/contextplay" : "target/debug/contextplay";
const hash = (data) => createHash("sha256").update(data).digest("hex");
const secret = () => randomBytes(32).toString("base64");
const env = {...process.env, CONTEXTPLAY_DB_URL:`host=${root} user=contextplay dbname=postgres`, CP_SIGNER:secret()};
for (const name of ["URL","CONFIG","TOKEN","OLLAMA_ENDPOINT"]) delete env[`CONTEXTPLAY_${name}`];
const tenants = ["hot","peer","ambient"];
const quiet = "quiet";
const tokens = {};
const actors = [...tenants,quiet].map((tenant) => {
  const key_env = `CP_DEK_${tenant}`;
  const token_env = `CP_TOKEN_${tenant}`;
  const roles = ["viewer","payload","operator"];
  if (tenant !== quiet) roles.push("collector");
  if (tenant === "hot") roles.push("editor","replay");
  env[key_env] = secret();
  tokens[tenant] = env[token_env] = secret();
  return {name:tenant,key_env,members:[{actor:tenant,token_env,roles}]};
});
tokens.reviewer = env.CP_TOKEN_REVIEWER = secret();
actors[0].members.push({actor:"reviewer",token_env:"CP_TOKEN_REVIEWER",roles:["viewer","payload","reviewer","publisher"]});
const policy = {
  enabled:true,split:true,batches_per_minute:Math.ceil(budget*30),
  events_per_minute:120000,bytes_per_minute:268435456,snapshot_bytes:536870912,
  concurrent:6,per_tenant:2,batch_bytes:262144,batch_events:128,body_timeout_ms:2000,lock_timeout_ms:250,
};
const config = {
  database_env:"CONTEXTPLAY_DB_URL",signing_key_env:"CP_SIGNER",objects:join(root,"objects"),
  region:"synthetic-local",manifest_seconds:300,review_seconds:3600,lease_seconds:60,poll_ms:200,
  collector:policy,tenants:actors,
};
const command = (program,...parameters) => execFileSync(program,parameters,{env,encoding:"utf8",timeout:30000});
const exec = promisify(execFile);
const children = [];
let postgres = false;
let api;
let collector;
const round = (value) => Number(value.toFixed(3));

function sourceInventory() {
  const roots = ["src","crates","sdk/python/contextplay","workflows"];
  const files = ["Cargo.toml","Cargo.lock","config.yaml"];
  for (const prefix of roots) {
    for (const entry of readdirSync(prefix,{recursive:true,withFileTypes:true})) {
      if (entry.isFile() && /\.(rs|sql|py|toml|json|yaml)$/.test(entry.name)) {
        files.push(join(entry.parentPath,entry.name));
      }
    }
  }
  const manifest = files.sort().map((path)=>[path,hash(readFileSync(path))]);
  return {sha256:hash(JSON.stringify(manifest)),files:manifest.length,roots};
}

function buildEvidence() {
  const binary = hash(readFileSync(bin));
  if (args["expected-binary-sha256"]) {
    assert.equal(binary,args["expected-binary-sha256"],"Selected executable differs from the checked binary");
  }
  const flags = args["build-flags"] ?? `--locked --bin contextplay${args.release ? " --release" : ""}`;
  assert.equal(flags.split(/\s+/).includes("--release"),args.release,
    "Declared Cargo flags disagree with the selected binary profile");
  let buildLog = null;
  if (args["checked-build-log"]) {
    const raw = readFileSync(args["checked-build-log"]);
    assert.ok(raw.toString().includes(`Finished \`${profile}\` profile`),
      "Build log does not identify the selected successful Cargo profile");
    buildLog = hash(raw);
  }
  return {
    binary_sha256:binary,executable:bin,binary_version:command(bin,"--version").trim(),profile,
    cargo:command("cargo","--version").trim(),rustc:command("rustc","-vV").trim(),
    cargo_flags_declared:flags,rustflags_environment:env.RUSTFLAGS ?? null,
    cargo_encoded_rustflags_environment:env.CARGO_ENCODED_RUSTFLAGS?.split("\u001f") ?? null,
    cargo_profile_in_log_checked:Boolean(buildLog),build_log_sha256:buildLog,
    binary_digest_checked:Boolean(args["expected-binary-sha256"]),
  };
}

async function start(action) {
  const begin = performance.now();
  const child = spawn(bin,[action,"--team",team,"--listen","127.0.0.1:0"],{env,stdio:["ignore","ignore","pipe"]});
  children.push(child);
  let log="";
  child.stderr.on("data",(data)=>{log+=data;});
  for (let i=0; i<350 && child.exitCode===null; i++) {
    const url=log.match(/http:\/\/127\.0\.0\.1:\d+/)?.[0];
    if (url) return {child,url:url+"/v1/projects/studio/",startup_ms:round(performance.now()-begin)};
    await sleep(25);
  }
  assert.fail(log);
}

function timeSeconds(value) {
  return value.trim().split(":").reduce((total,part)=>total*60+Number(part),0);
}

async function processSample() {
  const services = [api.child.pid,collector.child.pid];
  const results = await Promise.all(services.map(async (pid) => {
    const {stdout} = await exec("ps",["-p",String(pid),"-o","rss=","-o","time="]);
    const [rss,cpu] = stdout.trim().split(/\s+/);
    return {rss_kib:Number(rss),cpu_seconds:timeSeconds(cpu)};
  }));
  return {api:results[0],collector:results[1]};
}

function percentiles(values) {
  const sorted = values.slice().sort((a,b)=>a-b);
  const p=(q)=>sorted.length ? round(sorted[Math.ceil(q*sorted.length)-1]) : null;
  return {samples:sorted.length,p50_ms:p(0.5),p95_ms:p(0.95),p99_ms:p(0.99)};
}

let nextRequest = 0;
function bodyFor(index) {
  const large = index%5===4;
  const count = large ? 48 : index%3===0 ? 2 : 8;
  const path = large ? Array.from({length:12},(_,i)=>`synthetic-action-${i}-${"a".repeat(84)}`) : ["analysis"];
  const events = Array.from({length:count},(_,i)=>({
    format:1,id:`event-${index}-${i}`,run_id:`run-${index}`,invocation_id:`invoke-${index}-${i}`,
    attempt:0,framework:"langgraph",kind:"agent",boundary:"framework_hook",fidelity:"metadata",path,status:"complete",
  }));
  return {count,blob:JSON.stringify({events}),shape:large ? "large" : count===2 ? "tiny" : "small"};
}

async function request(service,actor,path,{body,stamp=performance.now(),key=`load-${++nextRequest}`}={}) {
  try {
    const response = await fetch(service.url+path,{
      method:body===undefined?"GET":"POST",body,
      headers:{Authorization:`Bearer ${tokens[actor]}`,"Content-Type":"application/json","Idempotency-Key":key,
        ...(path.endsWith("/transitions") ? {"If-Match":String(JSON.parse(body).expected_generation)} : {})},
      signal:AbortSignal.timeout(15000),
    });
    const value=await response.json();
    return {ms:round(performance.now()-stamp),status:response.status,code:value.code ?? null,value};
  } catch (error) {
    return {ms:round(performance.now()-stamp),status:null,code:error.name,value:null};
  }
}

async function capture(actor, stamp) {
  const sequence = ++nextRequest;
  const {count,blob,shape} = bodyFor(sequence);
  const result = await request(collector,actor,"platform/workflows/research/observations",
    {body:blob,stamp,key:`load-${sequence}`});
  if (result.status===200) assert.equal(result.value.accepted,count);
  return {ms:result.ms,status:result.status,code:result.code,actor,shape,bytes:Buffer.byteLength(blob),count};
}

async function prepareRelease() {
  const post = async (actor,path,body) => {
    const result = await request(api,actor,path,{body:JSON.stringify(body)});
    assert.equal(result.status,200,`${path}: ${JSON.stringify(result.value)}`);
    return result.value;
  };
  const draft = await post("hot","drafts",{instruction:"Write a short title."});
  const version = await post("hot","versions",{draft_id:draft.id});
  const evidence = await post("hot","evaluations",{revision:version.revision});
  const manifest = await request(api,"hot","channels/production/manifest");
  assert.equal(manifest.status,200);
  const approval = {evidence_id:evidence.id,revision:evidence.revision,expected_generation:manifest.value.payload.generation};
  await post("reviewer","approvals",approval);
  return {action:"promote",...approval};
}

function summarize(items) {
  const outcome = {};
  for (const item of items) {
    const key = item.status===200 ? "200" : `${item.status ?? "transport"}:${item.code ?? "unknown"}`;
    outcome[key]=(outcome[key]??0)+1;
  }
  const accepted=items.filter((item)=>item.status===200);
  return {
    outcomes:outcome,completed:items.length,accepted:accepted.length,
    events_committed:accepted.reduce((total,item)=>total+item.count,0),
    bytes_offered:items.reduce((total,item)=>total+item.bytes,0),
    bytes_committed:accepted.reduce((total,item)=>total+item.bytes,0),
    latency_all:percentiles(items.map((item)=>item.ms)),
    latency_accepted:percentiles(accepted.map((item)=>item.ms)),
  };
}

function payloadHistogram(items) {
  const histogram = new Map();
  for (const {shape,bytes,count} of items) {
    const key = JSON.stringify([shape,bytes,count]);
    const bin = histogram.get(key) ?? {shape,bytes,events:count,attempts:0};
    bin.attempts++;
    histogram.set(key,bin);
  }
  return [...histogram.values()].sort((a,b)=>a.bytes-b.bytes || a.events-b.events);
}

function checkRegistryReads(records,actor) {
  assert.ok(records.length>0,`No registry reads observed for ${actor}`);
  for (const item of records) {
    assert.equal(item.status,200,`${actor} registry read: ${item.code}`);
    assert.equal(item.value.id,"research");
    assert.match(item.value.discovery.workflow_digest,/^[a-f0-9]{64}$/);
  }
  return {...percentiles(records.map((item)=>item.ms)),successful:records.length};
}

async function phase(load, release) {
  const rate=budget*load;
  const planned=Math.round(rate*seconds);
  const running=new Set();
  const items=[];
  const lateness=[];
  const reads={peer:[],quiet:[]};
  let transition=null;
  let sentRelease=false;
  let missed=0;
  let peak=0;
  const reading=new Set();
  const before=await processSample();
  const peakRss={api:before.api.rss_kib,collector:before.collector.rss_kib};
  const monitor=setInterval(async()=>{
    try {
      const current=await processSample();
      for (const key of Object.keys(peakRss)) peakRss[key]=Math.max(peakRss[key],current[key].rss_kib);
    } catch {}
  },500);
  const start=performance.now();
  for (let i=0;i<planned;i++) {
    const due=start+i*1000/rate;
    const remaining=due-performance.now();
    if (remaining>0) await sleep(remaining);
    if (i%Math.max(Math.round(rate*0.5),1)===0) {
      for (const actor of [ "peer", quiet ]) {
        if (reading.has(actor)) continue;
        reading.add(actor);
        reads[actor].push(request(api,actor,"platform/workflows/research").finally(()=>reading.delete(actor)));
      }
    }
    if (release && !sentRelease && i>=Math.floor(planned*0.4)) {
      transition=request(api,"reviewer","channels/production/transitions",{body:JSON.stringify(release)});
      sentRelease=true;
    }
    if (running.size>=cap) {
      missed++;
      continue;
    }
    lateness.push(Math.max(0,performance.now()-due));
    const actor=i%2===0 ? "hot" : i%4===1 ? "peer" : "ambient";
    const add=capture(actor,performance.now()).then((value)=>items.push(value)).finally(()=>running.delete(add));
    running.add(add);
    peak=Math.max(peak,running.size);
  }
  const scheduledMs=Math.max(seconds*1000,performance.now()-start);
  if (performance.now()<start+scheduledMs) await sleep(start+scheduledMs-performance.now());
  await Promise.all(running);
  const drainMs=performance.now()-start;
  clearInterval(monitor);
  const after=await processSample();
  const peerResults=await Promise.all(reads.peer);
  const quietResults=await Promise.all(reads.quiet);
  const releaseResult=transition ? await transition : null;
  if (releaseResult) assert.equal(releaseResult.status,200,JSON.stringify(releaseResult.value));
  const result=summarize(items);
  return {
    load_percent:load*100,requested_rps:round(rate),planned_attempts:planned,missed_client_limit:missed,
    attempted:items.length,achieved_offer_rps:round(items.length/(scheduledMs/1000)),
    accepted_per_second:round(result.accepted/(drainMs/1000)),
    accepted_events_per_second:round(result.events_committed/(drainMs/1000)),
    accepted_bytes_per_second:round(result.bytes_committed/(drainMs/1000)),
    offer_duration_ms:round(scheduledMs),
    drained_duration_ms:round(drainMs),peak_in_flight:peak,schedule_lateness:percentiles(lateness),
    ...result, input_histogram:payloadHistogram(items),
    tenants:Object.fromEntries(tenants.map((name)=>[name,summarize(items.filter((item)=>item.actor===name))])),
    shapes:Object.fromEntries(["tiny","small","large"].map((name)=>[name,summarize(items.filter((item)=>item.shape===name))])),
    peer_registry_reads:checkRegistryReads(peerResults,"peer"),
    quiet_registry_reads:checkRegistryReads(quietResults,quiet),
    release:releaseResult && {status:releaseResult.status,latency_ms:releaseResult.ms,generation:releaseResult.value.generation},
    resources:Object.fromEntries(Object.keys(peakRss).map((key)=>[key,{
      peak_rss_kib:Math.max(peakRss[key],after[key].rss_kib),
      cpu_seconds:round(after[key].cpu_seconds-before[key].cpu_seconds),
    }])),
  };
}

try {
  const build=buildEvidence();
  const source=sourceInventory();
  command("initdb","-U","contextplay","-D",cluster,"-A","trust","--no-locale","-E","UTF8");
  command("pg_ctl","-D",cluster,"-l",join(root,"postgres.log"),"-o",`-k ${root} -c listen_addresses='' -c shared_buffers=16MB`,"-w","start");
  postgres=true;
  writeFileSync(team,JSON.stringify(config));
  api=await start("serve");
  collector=await start("collect");
  const cpuStart=process.cpuUsage();
  const cold=[];
  for (const tenant of tenants) {
    const result=await capture(tenant,performance.now());
    assert.equal(result.status,200,JSON.stringify(result));
    cold.push(result);
  }
  const quietCold=checkRegistryReads([await request(api,quiet,"platform/workflows/research")],quiet);
  const activation=await prepareRelease();
  const phases=[];
  for (const load of [0.25,0.5,0.8,1,1.5]) {
    phases.push(await phase(load,load===1.5 ? activation : null));
  }
  const final=await request(api,"reviewer","channels/production/manifest");
  assert.equal(final.status,200);
  assert.equal(final.value.payload.generation,activation.expected_generation+1);
  const endChecks = {};
  for (const actor of ["peer",quiet]) {
    const manifest=await request(api,actor,"channels/production/manifest");
    assert.equal(manifest.status,200);
    assert.equal(manifest.value.payload.tenant,actor);
    assert.equal(manifest.value.payload.generation,activation.expected_generation);
    const operator=await request(api,actor,"operations");
    assert.equal(operator.status,200);
    const captureBatches=operator.value.capture_batches;
    if (actor===quiet) assert.equal(captureBatches,0);
    else assert.ok(captureBatches>0);
    // Check the complete audit after the timed phases. Only the first
    // workflow read may need discovery and authenticated snapshot hydration.
    const expected=phases.reduce((sum,p)=>sum+p[actor+"_registry_reads"].successful,Number(actor===quiet));
    const audit=command("psql","-XAtq","-v","ON_ERROR_STOP=1",env.CONTEXTPLAY_DB_URL,"-c",
      `SELECT count(*),count(*) FILTER(WHERE via_projection) FROM cp_access
        WHERE scope='${JSON.stringify([actor,"studio"])}' AND kind='resource' AND workflow='research'`);
    const [total,projected]=audit.trim().split("|").map(Number);
    assert.equal(total,expected);
    assert.equal(projected,expected-1);
    assert.equal(operator.value.collector.registry_rows,1);
    assert.ok(operator.value.collector.registry_bytes>0);
    endChecks[actor]={tenant_verified:true,generation:manifest.value.payload.generation,capture_batches:captureBatches,
      audited_workflow_reads:total,projected_workflow_reads:projected,registry_bytes:operator.value.collector.registry_bytes};
  }
  const usage=process.cpuUsage(cpuStart);
  console.log(JSON.stringify({
    profile:"synthetic-loopback-split-collector-v2",
    topology:{api_processes:1,collector_processes:1,client_processes:1,postgres_clusters:1,
      capturing_tenants:3,registry_only_tenants:1,hot_share:0.5,
      postgres_transport:"private Unix socket",http_transport:"loopback",build:profile},
    runtime:{node:process.version,os:platform(),kernel:release(),arch:arch(),cpu:cpus()[0]?.model,logical_cpus:cpus().length,
      memory_bytes:totalmem(),postgres:command("pg_ctl","--version").trim()},
    arguments:{budget_rps:budget,phase_seconds:seconds,max_in_flight:cap,release:args.release},
    build,
    digests:{policy_sha256:hash(JSON.stringify(policy)),driver_sha256:hash(readFileSync(new URL(import.meta.url))),
      cargo_lock_sha256:hash(readFileSync("Cargo.lock")),source,binary_sha256:build.binary_sha256},
    policy,
    startup_ms:{api:api.startup_ms,collector:collector.startup_ms},
    cold_capture:cold,
    cold_quiet_registry_read:quietCold,
    end_isolation_checks:endChecks,
    resource_sampling:{rss_source:"ps rss (KiB)",rss_interval_ms:500,includes_phase_endpoints:true,
      cpu_source:"ps cumulative process CPU time",postgres_backend_processes_included:false},
    driver_cpu_seconds:round((usage.user+usage.system)/1e6),
    phases,
  },null,2));
} finally {
  for (const child of children.reverse()) {
    if (child.exitCode===null && child.signalCode===null) {
      const exited=once(child,"exit");
      child.kill();
      await exited;
    }
  }
  if (postgres) command("pg_ctl","-D",cluster,"-m","fast","-w","stop");
  rmSync(root,{recursive:true,force:true});
}

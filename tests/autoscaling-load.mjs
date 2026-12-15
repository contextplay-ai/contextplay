// A measured burst through two real local worker pools and a private PG queue.
import assert from "node:assert/strict";
import {execFile, execFileSync, spawn} from "node:child_process";
import {createHash, randomBytes} from "node:crypto";
import {once} from "node:events";
import {mkdtempSync, readFileSync, realpathSync, rmSync, writeFileSync} from "node:fs";
import {arch, cpus, platform} from "node:os";
import {join} from "node:path";
import {fileURLToPath} from "node:url";
import {setTimeout as sleep} from "node:timers/promises";
import {parseArgs, promisify} from "node:util";

const {values: args} = parseArgs({options:{
  release:{type:"boolean",default:false},
  tenants:{type:"string",default:"6"},
  "burst-per-tenant":{type:"string",default:"3"},
  "steady-waves":{type:"string",default:"6"},
  "steady-ms":{type:"string",default:"100"},
}});
function count(name,min,max) {
  const value=Number(args[name]);
  assert.ok(Number.isInteger(value) && value>=min && value<=max,"Invalid "+name);
  return value;
}
const tenantCount=count("tenants",4,8), burst=count("burst-per-tenant",2,5);
const waves=count("steady-waves",3,12), gap=count("steady-ms",50,500);
const bin=args.release?"target/release/contextplay":"target/debug/contextplay";
const binarySha=sha256(readFileSync(bin));
const root=realpathSync(mkdtempSync("/tmp/cp-autoscaling-load-"));
const cluster=join(root,"db"), team=join(root,"team.yaml");
const exec=promisify(execFile);
const secret=()=>randomBytes(32).toString("base64");
const env={...process.env,CONTEXTPLAY_DB_URL:"host="+root+" user=contextplay dbname=postgres",
  CONTEXTPLAY_SIGNING_KEY:secret()};
for(const name of ["URL","CONFIG","TOKEN","OLLAMA_ENDPOINT","PLANNER_PYTHON_NATIVE"]) delete env["CONTEXTPLAY_"+name];
const names=Array.from({length:tenantCount},(_,index)=>"load"+index);
const tokens={};
const tenants=names.map(name=>{
  const key_env="CP_KEY_"+name,token_env="CP_TOKEN_"+name;
  env[key_env]=secret();
  tokens[name]=env[token_env]=secret();
  return {name,key_env,members:[{actor:name,token_env,roles:["viewer","editor","payload","replay","operator"]}]};
});
const config={
  database_env:"CONTEXTPLAY_DB_URL",signing_key_env:"CONTEXTPLAY_SIGNING_KEY",objects:join(root,"objects"),
  tenants,manifest_seconds:300,review_seconds:3600,lease_seconds:30,poll_ms:60,
  objectives:{enabled:true},
  queue:{running:6,running_per_tenant:1,running_batch:2},
  autoscaling:{enabled:true,max_slots:3,scale_up_step:2,idle_ms:500},
};
const children=[];
let dbStarted=false, base;
const workers=[];
let sampling=false, sampleTask;
let clockPhase="setup";
const resources={};
const phaseResults={};
const issued=[];
let ordinal=0;
const now=()=>performance.now();
const round=value=>Number(value.toFixed(3));

function sha256(value){return createHash("sha256").update(value).digest("hex");}
function command(file,...parameters){return execFileSync(file,parameters,{env,encoding:"utf8",timeout:30000}).trim();}
const psql=["-XAt","-v","ON_ERROR_STOP=1",env.CONTEXTPLAY_DB_URL];
const sql=query=>command("psql",...psql,"-c",query);
const asyncSql=async query=>(await exec("psql",[...psql,"-c",query],{env,timeout:6000})).stdout.trim();
async function until(predicate,message,timeout=10000){
  const deadline=now()+timeout;
  while(now()<deadline){
    if(await predicate())return;
    await sleep(25);
  }
  assert.fail(message);
}

function launch(args){
  const child=spawn(bin,args,{env,stdio:["ignore","ignore","pipe"]});
  children.push(child);
  let log="",pending="";
  const events=[];
  child.stderr.on("data",chunk=>{
    log+=chunk; pending+=chunk;
    const lines=pending.split("\n");
    pending=lines.pop();
    for(const line of lines){
      try{
        const event=JSON.parse(line);
        if(event.event==="worker_pool")events.push(event);
      }catch{ /* Other service diagnostics are plain text. */ }
    }
  });
  return {child,events,log:()=>log};
}

async function stop(child,signal="SIGTERM"){
  if(child.exitCode!==null||child.signalCode!==null)return [child.exitCode,child.signalCode];
  const done=once(child,"close");
  child.kill(signal);
  return done;
}

async function hold(statement){
  const child=spawn("psql",psql,{env,stdio:["pipe","pipe","inherit"]});
  children.push(child);
  const done=once(child,"exit");
  let output="";
  child.stdout.on("data",part=>{output+=part;});
  child.stdin.write("BEGIN; "+statement+"; SELECT 'ready';\n");
  await until(()=>output.includes("ready"),"Could not hold burst barrier");
  let released=false;
  return async()=>{
    if(released)return;
    released=true;
    child.stdin.end("COMMIT;\n\\q\n");
    assert.deepEqual(await done,[0,null]);
  };
}

async function post(tenant,id){
  const response=await fetch(base+"jobs",{method:"POST",body:JSON.stringify({scope:"prompt"}),
    headers:{authorization:"Bearer "+tokens[tenant],"content-type":"application/json","idempotency-key":id},
    signal:AbortSignal.timeout(10000)});
  const value=await response.json();
  assert.equal(response.status,202,JSON.stringify(value));
  return value;
}
async function enqueue(tenant,label){
  const receipt="load-"+label+"-"+(++ordinal);
  const sent=now();
  const job=await post(tenant,receipt);
  const entry={tenant,label,receipt,job,admissionMs:now()-sent};
  issued.push(entry);
  return entry;
}
const ids=entries=>entries.map(entry=>"'"+entry.job.id+"'").join(",");
async function complete(entries){
  const list=ids(entries);
  await until(async()=>
    Number(await asyncSql(`SELECT count(*) FROM cp_jobs WHERE id IN (${list}) AND state='complete'`))===entries.length,
  "Jobs did not complete: "+entries[0].label);
}
function summary(values){
  const ordered=values.toSorted((a,b)=>a-b);
  const at=q=>ordered.length?round(ordered[Math.ceil(ordered.length*q)-1]):null;
  return {samples:ordered.length,p50_ms:at(.5),p95_ms:at(.95),p99_ms:at(.99),max_ms:ordered.length?round(ordered.at(-1)):null};
}
async function measure(label,start,entries){
  await complete(entries);
  const elapsed=now()-start;
  const result=await asyncSql(`SELECT id,extract(epoch FROM first_claimed-sli_admitted_at)*1000
    FROM cp_jobs WHERE id IN (${ids(entries)}) AND fence=1 AND first_claimed IS NOT NULL ORDER BY id`);
  const delays=result.split("\n").map(row=>Number(row.split("|")[1]));
  assert.equal(delays.length,entries.length);
  assert.ok(delays.every(delay=>Number.isFinite(delay)&&delay>=0));
  phaseResults[label]={jobs:entries.length,elapsed_ms:round(elapsed),
    completed_per_second:round(entries.length*1000/elapsed),durable_first_claim:summary(delays),
    enqueue_round_trip:summary(entries.map(entry=>entry.admissionMs))};
}

const cpuTime=value=>value.split(":").reduce((total,part)=>total*60+Number(part),0);
async function processUsage(){
  const {stdout}=await exec("ps",["-p",workers.map(worker=>worker.child.pid).join(","),"-o","pid=","-o","rss=","-o","time="],{timeout:4000});
  return stdout.trim().split("\n").map(line=>{
    const [pid,rss,time]=line.trim().split(/\s+/);
    return {pid:Number(pid),rss:Number(rss),cpu:cpuTime(time)};
  });
}
async function sample(){
  while(sampling){
    const observed=clockPhase;
    const group=resources[observed]??={samples:0,peak_active_leases:0,workers:{}};
    const [count,usage]=await Promise.all([
      asyncSql("SELECT count(*) FROM cp_jobs WHERE state='running' AND lease_until>clock_timestamp()"),
      processUsage(),
    ]);
    group.samples++;
    group.peak_active_leases=Math.max(group.peak_active_leases,Number(count));
    for(let index=0;index<workers.length;index++){
      const row=usage.find(item=>item.pid===workers[index].child.pid);
      assert.ok(row,"Worker disappeared during measurement");
      const stats=group.workers[index]??={peak_rss_kib:0,first_cpu_seconds:row.cpu,last_cpu_seconds:row.cpu};
      stats.peak_rss_kib=Math.max(stats.peak_rss_kib,row.rss);
      stats.last_cpu_seconds=row.cpu;
    }
    await sleep(65);
  }
}

try{
  command("initdb","-U","contextplay","-D",cluster,"-A","trust","--no-locale","-E","UTF8");
  command("pg_ctl","-D",cluster,"-l",join(root,"postgres.log"),"-o",
    "-k "+root+" -c listen_addresses='' -c shared_buffers=16MB","-w","start");
  dbStarted=true;
  writeFileSync(team,JSON.stringify(config));
  const api=launch(["serve","--team",team,"--listen","127.0.0.1:0"]);
  await until(()=>/http:\/\/127\.0\.0\.1:\d+/.test(api.log())||api.child.exitCode!==null,"API startup timeout");
  const url=api.log().match(/http:\/\/127\.0\.0\.1:\d+/)?.[0];
  assert.ok(url,api.log());
  base=url+"/v1/projects/studio/";
  for(let index=0;index<2;index++) workers.push(launch(["worker","--team",team]));
  await until(()=>workers.every(worker=>worker.events.some(event=>event.state==="ready")),"Both workers did not start");
  clockPhase="warmup";
  sampling=true;
  sampleTask=sample();
  const startWarm=now();
  await measure("warmup",startWarm,await Promise.all(names.map(tenant=>enqueue(tenant,"warmup"))));

  clockPhase="burst";
  const releaseSchedule=await hold("SELECT project FROM cp_queue_schedule WHERE project='studio' FOR UPDATE");
  let releaseProjects;
  const startBurst=now();
  try{
    const enqueued=await Promise.all(names.flatMap(tenant=>Array.from({length:burst},()=>enqueue(tenant,"burst"))));
    releaseProjects=await hold("SELECT scope FROM cp_projects ORDER BY scope FOR UPDATE");
    await releaseSchedule();
    await until(async()=>Number(await asyncSql("SELECT count(*) FROM cp_jobs WHERE state='running'"))>=Math.min(tenantCount,config.queue.running),
      "Burst did not create simultaneous project claims");
    await sleep(150);
    await releaseProjects();
    await measure("burst",startBurst,enqueued);
  }finally{
    await releaseSchedule();
    if(releaseProjects)await releaseProjects();
  }

  clockPhase="steady";
  const steady=[];
  const startSteady=now();
  for(let wave=0;wave<waves;wave++){
    await sleep(Math.max(0,startSteady+wave*gap-now()));
    steady.push(...names.map(tenant=>enqueue(tenant,"steady")));
  }
  await measure("steady",startSteady,await Promise.all(steady));

  clockPhase="shrink";
  const startShrink=now();
  await until(()=>workers.every(worker=>{
    const last=worker.events.at(-1);
    return last?.slots===1&&last.busy===0;
  }),"Worker pools did not return to their one-slot floor");
  const shrinkMs=round(now()-startShrink);
  sampling=false;
  await sampleTask;
  for(const worker of workers)assert.deepEqual(await stop(worker.child),[0,null],worker.log());

  const jobCount=issued.length;
  assert.equal(Number(sql("SELECT count(*) FROM cp_jobs WHERE state='complete' AND fence=1")),jobCount);
  assert.equal(Number(sql("SELECT count(*) FROM cp_requests WHERE request_key LIKE 'load-%'")),jobCount);
  assert.equal(Number(sql("SELECT count(*) FROM cp_requests WHERE request_key LIKE 'job-%'")),jobCount);
  assert.equal(sql("SELECT count(*) || ':' || sum(reserved) || ':' || sum(actual) FROM cp_queue_charges"),
    [jobCount,jobCount,jobCount].join(":"));
  for(const entry of issued){
    assert.deepEqual(await post(entry.tenant,entry.receipt),entry.job);
  }
  assert.equal(Number(sql("SELECT count(*) FROM cp_jobs")),jobCount);
  assert.equal(Number(sql("SELECT count(*) FROM cp_queue_charges")),jobCount);

  const peak=Math.max(...Object.values(resources).map(phase=>phase.peak_active_leases));
  assert.ok(peak>=2&&peak<=config.queue.running);
  for(const phase of Object.values(resources)) for(const worker of Object.values(phase.workers)){
    worker.sampled_cpu_seconds=round(worker.last_cpu_seconds-worker.first_cpu_seconds);
  }
  const profiles=workers.map((worker,index)=>({
    worker:index+1,
    peak_slots:Math.max(...worker.events.map(event=>event.slots)),
    peak_reported_busy:Math.max(...worker.events.map(event=>event.busy)),
    scale_events:worker.events.filter(event=>event.state==="scaled").length,
  }));
  console.log(JSON.stringify({
    scenario:"synthetic-local-worker-autoscaling",runtime:{node:process.version,postgres:sql("SHOW server_version"),
      os:platform(),architecture:arch(),cpu:cpus()[0]?.model},
    executable:{profile:args.release?"release":"debug",version:command(bin,"--version"),sha256:binarySha},
    driver_sha256:sha256(readFileSync(fileURLToPath(import.meta.url))),
    workload:{tenants:tenantCount,worker_processes:2,max_slots_per_worker:3,project_running_cap:6,
      burst_per_tenant:burst,steady_waves:waves,steady_wave_interval_ms:gap,
      burst_project_hold_ms:150,scope:"synthetic offline Slides prompt"},
    phases:phaseResults,shrink_elapsed_ms:shrinkMs,peak_observed_active_leases:peak,
    worker_pools:profiles,resources,
    reconciliation:{requests:jobCount,jobs:jobCount,execution_receipts:jobCount,exact_admission_replays:jobCount,
      charges:jobCount,reserved_calls:jobCount,actual_calls:jobCount},
  },null,2));
}finally{
  sampling=false;
  if(sampleTask)await Promise.allSettled([sampleTask]);
  await Promise.all(children.map(child=>stop(child,"SIGKILL")));
  if(dbStarted)command("pg_ctl","-D",cluster,"-m","fast","-w","stop");
  rmSync(root,{recursive:true,force:true});
}

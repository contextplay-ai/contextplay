// Private PostgreSQL test for admission, lease concurrency, pooled workers and rolling usage.
import {serviceOrigin} from "./remote/ready.mjs";
import {checkReplicas} from "./autoscaling-replicas.mjs";
import assert from "node:assert/strict";
import {execFileSync,spawn} from "node:child_process";
import {randomBytes,randomUUID} from "node:crypto";
import {once} from "node:events";
import {mkdtempSync,readFileSync,writeFileSync,rmSync} from "node:fs";
import {join} from "node:path";
import {setTimeout as sleep} from "node:timers/promises";

const root=mkdtempSync("/tmp/cpq-"),cluster=join(root,"db"),auth=join(root,"team.yaml");
const key=()=>randomBytes(32).toString("base64"), bin="target/debug/contextplay";
const a=key(),b=key(),env={...process.env,CONTEXTPLAY_DB_URL:"host="+root+" user=contextplay dbname=postgres",
  CONTEXTPLAY_SIGNING_KEY:key(),CONTEXTPLAY_SANDBOX_KEY:key(),CONTEXTPLAY_OTHER_KEY:key(),
  CONTEXTPLAY_AUTHOR_TOKEN:a,CONTEXTPLAY_REVIEWER_TOKEN:key(),CONTEXTPLAY_PEER_TOKEN:b};
delete env.CONTEXTPLAY_URL;
delete env.CONTEXTPLAY_CONFIG;
const run=(exe,...args)=>execFileSync(exe,args,{env,encoding:"utf8",stdio:["ignore","pipe","inherit"],timeout:30000});
const sql=query=>run("psql","-XAt","-v","ON_ERROR_STOP=1",env.CONTEXTPLAY_DB_URL,"-c",query).trim();
const worker=()=>run(bin,"worker","--team",auth,"--once");
const config=readFileSync("team.example.yaml","utf8")
  .replace("outstanding_jobs: 128","outstanding_jobs: 4")
  .replace("outstanding_calls: 8192","outstanding_calls: 64")
  .replace("calls_per_minute: 2048","calls_per_minute: 64")
  .replace("running: 8","running: 2").replace("running_batch: 4","running_batch: 1")
  .replace("queue_weight: 1","queue_weight: 2").replace("replay, labeler","replay, labeler, operator")+
  "  - name: second\n    key_env: CONTEXTPLAY_OTHER_KEY\n    members:\n      - actor: peer\n        token_env: CONTEXTPLAY_PEER_TOKEN\n        roles: [viewer, editor, payload, replay, labeler, operator]\n";
let live=false,server,base;
async function eventually(fn) {
  for(let i=0;i<200;i++) { if(fn())return; await sleep(30); }
  assert.fail("Timed out waiting for a database or worker transition");
}
async function stop(){
  if(server?.exitCode===null&&!server.killed){const done=once(server,"exit");server.kill();await done;}
}
async function start(yaml) {
  await stop();
  writeFileSync(auth,yaml);
  let log="";
  server=spawn(bin,["serve","--team",auth,"--listen","127.0.0.1:0"],{env,stdio:["ignore","ignore","pipe"]});
  server.stderr.on("data",part=>log+=part);
  await eventually(()=>serviceOrigin(log)||server.exitCode!==null);
  const url=serviceOrigin(log);
  assert.ok(url,log);
  base=url+"/v1/projects/studio/";
}
async function api(token,path,body,status=200,id=randomUUID()){
  const response=await fetch(base+path,{method:body?"POST":"GET",body:JSON.stringify(body),
    headers:{authorization:"Bearer "+token,"Idempotency-Key":id,"content-type":"application/json"},
    signal:AbortSignal.timeout(12000)});
  const data=await response.json();
  assert.ok([status].flat().includes(response.status),path+" "+response.status+" "+JSON.stringify(data));
  if(response.status===429){
    assert.equal(response.headers.get("retry-after"),"5");
    assert.equal(data.retryable,true);
    assert.equal(data.code,"QUEUE_FULL");
    assert.ok(data.trace_id);
  }
  return data;
}
const enqueue=(token,id=randomUUID(),status=202,scope="prompt")=>api(token,"jobs",{scope},status,id);
const cancel=(token,job)=>api(token,"jobs/"+job.id+"/cancel",{});
const state=(token,job)=>api(token,"jobs/"+job.id);
const usage=async token=>(await api(token,"operations")).queue;
async function locked(query,fn){
  const p=spawn("psql",["-XAt","-v","ON_ERROR_STOP=1",env.CONTEXTPLAY_DB_URL],{env,stdio:["pipe","pipe","inherit"]});
  const done=once(p,"exit");
  let output="";
  p.stdout.on("data",chunk=>output+=chunk);
  p.stdin.write("BEGIN;\n"+query+";\nSELECT 'ready';\n");
  try{await eventually(()=>output.includes("ready"));await fn();}
  finally{p.stdin.end("COMMIT;\n\\q\n");assert.equal((await done)[0],0);}
}
try {
  run("initdb","-U","contextplay","-D",cluster,"-A","trust","--no-locale","-E","UTF8");
  run("pg_ctl","-D",cluster,"-l",join(root,"postgres.log"),"-o","-k "+root+" -c listen_addresses='' -c shared_buffers=16MB","-w","start");
  live=true;
  await start(config);
  const raced=await Promise.all(Array.from({length:7},async (_,i)=>{
    const id="race-"+i;
    return {id,reply:await enqueue(a,id,[202,429])};
  }));
  const accepted=raced.filter(x=>x.reply.id), refused=raced.filter(x=>!x.reply.id);
  assert.equal(accepted.length,4);
  assert.equal(refused.length,3);
  assert.equal((await usage(a)).outstanding_calls,4);
  assert.ok((await usage(a)).outstanding_bytes>0);
  assert.deepEqual(await enqueue(a,accepted[0].id),accepted[0].reply);
  assert.equal((await enqueue(a,accepted[0].id,409,"workflow")).code,"KEY_REUSED");
  assert.equal(sql("SELECT count(*) FROM cp_requests WHERE request_key LIKE 'race-%'"),"4");
  await cancel(a,accepted[0].reply);
  await enqueue(a,refused[0].id);
  for(let i=0;i<4;i++) await enqueue(b);

  // One member can hold a bounded number of job streams. Slow polling shows that a
  // disconnect, not the next poll, returns the slot.
  await start(config.replace("poll_ms: 500","poll_ms: 60000"));
  const held=accepted[1].reply.id,closers=[],streams=[];
  const follow=async(token,id)=>{
    const closer=new AbortController();
    closers.push(closer);
    const response=await fetch(base+"jobs/"+id+"/events",{headers:{authorization:"Bearer "+token},signal:closer.signal});
    streams.push(response); // An unread response that is collected would close its stream.
    return response;
  };
  const denials=()=>Number(sql("SELECT count(*) FROM cp_denials"));
  const before=denials();
  try {
    for(let i=0;i<128;i++) assert.equal((await follow(a,held)).status,200);
    const limited=await follow(a,held);
    assert.equal(limited.status,429);
    assert.equal(limited.headers.get("retry-after"),"5");
    const refusal=await limited.json();
    assert.equal(refusal.code,"JOB_STREAM_LIMIT");
    assert.ok(refusal.trace_id);
    assert.equal(denials(),before,"A stream limit is not an access denial");
    // Another member of the same project keeps an independent allowance.
    assert.equal((await follow(env.CONTEXTPLAY_REVIEWER_TOKEN,held)).status,200);
    closers[0].abort();
    let reopened=429;
    for(let i=0;i<100&&reopened===429;i++){await sleep(30);reopened=(await follow(a,held)).status;}
    assert.equal(reopened,200,"A disconnected stream kept its slot");
  } finally {
    for(const closer of closers) closer.abort();
  }
  // Repeated refusals keep a bounded audit trail. A different refusal is still recorded.
  const flood=await Promise.all(Array.from({length:70},()=>fetch(base+"jobs",{method:"POST",body:"{}",
    headers:{authorization:"Bearer "+env.CONTEXTPLAY_REVIEWER_TOKEN,"content-type":"application/json"}}).then(r=>r.status)));
  assert.deepEqual([...new Set(flood)],[403]);
  assert.equal(denials(),before+60);
  await api(b,"jobs/"+held,undefined,404);
  assert.equal(denials(),before+61);
  await start(config);

  // Deficit round robin carries credits across separate worker processes.
  for(let i=0;i<3;i++) worker();
  assert.equal(sql("SELECT string_agg(scope::json->>0,',' ORDER BY last_claimed) FROM cp_jobs WHERE state='complete'"),
    "sandbox,sandbox,second");
  // A locked tenant must not block another. Hold all its eligible rows across a claim.
  await locked("SELECT id FROM cp_jobs WHERE scope::json->>0='sandbox' AND state='queued' FOR UPDATE",async()=>{
    worker();
    assert.equal(sql("SELECT count(*) FROM cp_jobs WHERE scope::json->>0='second' AND state='complete'"),"2");
  });
  // Force workers to pause after leasing, before project access. Extra processes must exit idle.
  const workers=[];
  try {
    await locked("SELECT scope FROM cp_projects FOR UPDATE",async()=>{
      for(let i=0;i<6;i++){
        const p=spawn(bin,["worker","--team",auth,"--once"],{env,stdio:["ignore","ignore","inherit"]});
        workers.push({p,done:once(p,"exit")});
      }
      await eventually(()=>workers.filter(w=>w.p.exitCode===0).length>=4);
      assert.equal(sql("SELECT count(*) FROM cp_jobs WHERE state='running'"),"2");
      assert.equal(sql("SELECT count(DISTINCT scope) FROM cp_jobs WHERE state='running'"),"2");
      const id=sql("SELECT id FROM cp_jobs WHERE state='running' AND scope::json->>0='sandbox'");
      await cancel(a,{id});
    });
  } finally {
    for(const w of workers) assert.equal((await w.done)[0],0);
  }
  assert.equal(sql("SELECT count(*) FROM cp_jobs WHERE state='cancelled' AND fence=1"),"1");
  worker();worker();
  assert.equal((await usage(a)).outstanding_jobs,0);
  assert.equal((await usage(b)).outstanding_jobs,0);
  // The rate window is per scope, including failed/ambiguous attempts.
  await start(config.replace("calls_per_minute: 64","calls_per_minute: 2"));
  sql("UPDATE cp_queue_charges SET created=now()-interval '61 seconds'");
  const first=await enqueue(a,"full-cost",202,"workflow");
  worker();
  assert.equal((await state(a,first)).state,"complete");
  const delayed=await enqueue(a),peer=await enqueue(b);
  worker();worker();
  assert.equal((await state(b,peer)).state,"complete");
  assert.equal((await state(a,delayed)).state,"queued");
  assert.equal((await usage(a)).charged_calls_60s,2);
  sql("UPDATE cp_queue_charges SET created=now()-interval '61 seconds'");
  sql("UPDATE cp_jobs SET state='running',lease_until=now()-interval '1 second',fence=1 WHERE state='queued'");
  worker();
  assert.equal((await state(a,delayed)).attempt,2);
  assert.equal((await state(a,delayed)).state,"complete");
  // Exceed the outstanding call allowance while job count is still below its limit.
  await start(config.replace("outstanding_calls: 64","outstanding_calls: 2"));
  const full=await enqueue(a,"call-limit",202,"workflow");
  await enqueue(a,"over",429);
  await cancel(a,full);
  await start(config.replace("outstanding_bytes: 33554432","outstanding_bytes: 10"));
  assert.equal((await enqueue(a,"large",422)).code,"BUDGET_EXCEEDED");
  await start(config);
  const flow="platform/workflows/research/";
  const baseline=(await api(a,flow.slice(0,-1))).default_version;
  const dataset=await api(a,flow+"datasets",{name:"demo",split:"development",cases:[
    {id:"case-1",group:"fixture",input:{query:"storage"},checks:[{path:"/report",contains:"storage"}]}
  ]});
  const request={baseline,dataset:dataset.id,scope:"workflow",max_calls:48,
    dimensions:[{path:"/analysis/analyze/system_prompt",values:["Assess carefully."]}],
    objectives:[{metric:"tokens",direction:"minimize"}]};
  sql("UPDATE cp_queue_charges SET created=now()-interval '61 seconds'");
  const batch=await api(a,flow+"jobs",{operation:"experiments",request},202);
  assert.equal((await usage(a)).outstanding_calls,48);
  worker();
  const study=await state(a,batch);
  assert.equal(study.state,"complete",JSON.stringify(study.result).slice(0,200));
  assert.equal(study.result.actual_calls,16);
  assert.equal((await usage(a)).reserved_calls_60s,48);
  assert.equal((await usage(a)).charged_calls_60s,16);
  assert.equal((await usage(b)).reserved_calls_60s,0);
  // Require queue admission at the server and check the digests before issuing a receipt.
  await start(config.replace("require_for_runs: false","require_for_runs: true"));
  assert.equal((await usage(a)).require_for_runs,true);
  assert.equal((await api(a,"experiments",{scope:"prompt"},409)).code,"QUEUE_REQUIRED");
  for(const op of ["runs","experiments","optimize"]){
    assert.equal((await api(a,flow+op,{},409)).code,"QUEUE_REQUIRED");
  }
  const plan=await api(a,flow+"plans",{candidate:baseline,scope:"workflow",input:{query:"storage"}});
  const submission={operation:"runs",request:{plan:plan.id,expected_plan_digest:"0".repeat(64)}};
  assert.equal((await api(a,flow+"jobs",submission,409,"reviewed")).code,"STALE_PLAN");
  submission.request.expected_plan_digest=plan.plan_digest;
  const reviewed=await api(a,flow+"jobs",submission,202,"reviewed");
  worker();
  assert.equal((await state(a,reviewed)).state,"complete");
  // A run-local visit edit survives queue storage, restart and a fresh worker.
  const draft=await api(a,flow+"versions",{parent_version:baseline,
    context:{source_review:{review:{system_prompt:"Check this occurrence."}}}});
  const edit_scope={base:baseline,agent:"source_review",call:"review",visit:2};
  const scoped=await api(a,flow+"plans",{candidate:draft.id,scope:"workflow",edit_scope,input:{query:"storage"}});
  const queued=await api(a,flow+"jobs",{operation:"runs",request:{plan:scoped.id,expected_plan_digest:scoped.plan_digest}},202);
  assert.equal((await usage(a)).outstanding_calls,8);
  await start(config.replace("require_for_runs: false","require_for_runs: true"));
  worker();
  const scopedJob=await state(a,queued);
  assert.equal(scopedJob.state,"complete");
  assert.equal(scopedJob.result.plan_digest,scoped.plan_digest);
  assert.equal(scopedJob.result.candidate.target_attempts,1);
  assert.deepEqual(scopedJob.result.candidate.calls.filter(call=>call.agent==="source_review")
    .map(call=>call.targeted),[false,true]);
  const replay=await api(a,flow+"plans",{candidate:draft.id,scope:"prompt",target:"source_review",call:"review",
    visit:2,boundary_run:scopedJob.result.id,edit_scope,input:{query:"storage"}});
  const queuedPrompt=await api(a,flow+"jobs",{operation:"runs",request:{plan:replay.id,expected_plan_digest:replay.plan_digest}},202);
  assert.equal((await usage(a)).outstanding_calls,1);
  worker();
  const isolated=await state(a,queuedPrompt);
  assert.equal(isolated.result.actual_calls,1);
  assert.deepEqual(isolated.result.candidate.calls[0].transport,
    scopedJob.result.candidate.calls.find(call=>call.targeted).transport);
  const changed=await enqueue(a,"changed",202,"workflow");
  sql("UPDATE cp_jobs SET call_ceiling=1 WHERE id='"+changed.id+"'");
  worker();
  assert.equal((await state(a,changed)).result.code,"INVALID_JOB");
  const beforeLimit=await enqueue(a,"new-limit",202,"workflow");
  await start(config.replace("calls_per_minute: 64","calls_per_minute: 1"));
  worker();
  assert.equal((await state(a,beforeLimit)).result.code,"BUDGET_EXCEEDED");
  await start(config);
  sql("UPDATE cp_queue_charges SET created=now()-interval '61 seconds'");
  worker(); // Restore normal limits while the project has no running leases.
  // Simulate another tenant holding the single batch slot, then submit a batch and an interactive job.
  const occupied=await enqueue(b);
  sql("UPDATE cp_jobs SET batch=true,state='running',lease_until=now()+interval '5 minutes' WHERE id='"+occupied.id+"'");
  const waiting=await api(a,flow+"jobs",{operation:"experiments",request},202);
  const interactive=await enqueue(a);
  worker();
  assert.equal((await state(a,interactive)).state,"complete");
  assert.equal((await state(a,waiting)).state,"queued");
  await cancel(b,occupied);
  worker();
  assert.equal((await state(a,waiting)).state,"complete");
  assert.equal(sql("SELECT count(*) FROM cp_schema_migrations"),"1");
  await checkReplicas({root,bin,env,config,sql,locked,start,eventually,api,usage,enqueue,a,b,flow,request});
  console.log("Queue passed · weighted turns, admission races, locked rows, six workers, quotas, cancellation, recovery and reconciliation");
} finally {
  await stop();
  if(live)run("pg_ctl","-D",cluster,"-m","fast","-w","stop");
  rmSync(root,{recursive:true,force:true});
}

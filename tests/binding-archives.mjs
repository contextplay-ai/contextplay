// End-to-end control-plane enrollment, permanent archive, execution and recovery.
import assert from "node:assert/strict";
import {spawn,spawnSync} from "node:child_process";
import {randomUUID} from "node:crypto";
import {once} from "node:events";
import {writeFileSync} from "node:fs";
import {join} from "node:path";
import {setTimeout as sleep} from "node:timers/promises";

export async function checkArchives({api,decision,action,request,queue,getJob,run,worker,cli,permit,flow,old,input,
  baseline,find,now,waitUntil,tokens,env,root,config,team,bin,settings,sql,command,start,stop,origin,
  snapshot,recover,checkpointKey,waitForService}) {
  const reason = "Private withdrawal "+randomUUID();
  const archive = (name,expected_generation)=>({name,reason,expected_generation});
  const prompt = {scope:"prompt",target:"source_review",call:"review",candidate:baseline,input};
  const named = binding=>({scope:"prompt",binding,candidate:baseline,input});
  const full = {scope:"workflow",candidate:baseline,input};
  const hashes = ()=>Object.fromEntries(sql("SELECT scope::jsonb->>0,policy_sha256 FROM cp_governance_scopes")
    .split("\n").map(row=>row.split("|")));
  const previous = process.env.CONTEXTPLAY_PREARCHIVE_BINARY || bin;
  await api("binding-archives",archive(old,1),403);
  // Pause a live pre-enrollment worker before admitting the job. Its next
  // claim must fail even though it loaded a valid policy at startup.
  sql("CREATE ROLE archive_poller LOGIN SUPERUSER");
  const poller = spawn(previous,["--config",config,"worker","--team",team],{
    env:{...env,DATABASE:env.DATABASE.replace("user=contextplay","user=archive_poller")},
    stdio:["ignore","ignore","pipe"]});
  let pollerLog = "", stranded;
  poller.stderr.on("data",chunk=>{ pollerLog+=chunk; });
  const closed = once(poller,"close");
  const stale = spawn(previous,["--config",config,"serve","--team",team,"--listen","127.0.0.1:0"],
    {env,stdio:["ignore","ignore","pipe"]});
  try {
    const endpoint = await waitForService(stale)+"/v1/projects/studio/"+flow;
    const headers = {authorization:"Bearer "+tokens.author,"content-type":"application/json","idempotency-key":randomUUID()};
    assert.equal((await fetch(endpoint+"bindings",{headers})).status,200);
    const ready = ()=>sql("SELECT count(*)>0 FROM pg_stat_activity WHERE usename='archive_poller' AND state='idle'")==="t";
    const deadline = Date.now()+10000;
    while (!ready() && poller.exitCode===null && Date.now()<deadline) await sleep(40);
    assert.ok(ready(),"Worker did not start");
    assert.ok(poller.kill("SIGSTOP"));
    // A stop inside a claim would keep the queue row locked. Resume and stop again until every session is idle.
    const busy = ()=>sql("SELECT count(*) FROM pg_stat_activity WHERE usename='archive_poller' AND state<>'idle'")!=="0";
    for (let tries=0; busy(); tries++) {
      assert.ok(tries<50,"Worker never paused between claims");
      poller.kill("SIGCONT"); await sleep(5); poller.kill("SIGSTOP");
    }
    stranded = await queue("runs",run(await api("plans",prompt)));
    settings.governance = {enabled:true,binding_archives:true,epoch:2,replaces:hashes()};
    await start();
    const edit = {context:{source_review:{review:{system_prompt:"Unapproved update"}}}};
    const denied = await fetch(endpoint+"versions",{headers,method:"POST",body:JSON.stringify(edit)});
    assert.equal(denied.status,500);
    assert.equal((await denied.json()).code,"STORAGE_ERROR");
    assert.equal((await api("bindings")).permissions.archive,true);
    assert.ok(poller.kill("SIGCONT"));
    const [code] = await Promise.race([closed,once(AbortSignal.timeout(10000),"abort").then(()=>{
      assert.fail("Worker kept polling after archive enrollment");
    })]);
    assert.ok(code>0);
    assert.match(pollerLog,/governance binding changed/i);
    assert.equal((await getJob(stranded)).attempt,0);
  } finally {
    if (poller.exitCode===null && !poller.signalCode) {
      poller.kill("SIGKILL");
      await closed;
    }
    if (stale.exitCode===null && !stale.signalCode) {
      const done = once(stale,"exit");
      stale.kill();
      await done;
    }
  }
  worker();
  assert.equal((await getJob(stranded)).result.code,"INVALID_JOB");
  const before = join(root,"before");
  snapshot(before);
  const edit = {context:{source_review:{review:{system_prompt:"New interpretation"}}}};
  const variant = await api("versions",edit);
  const state = await api("component-states/"+baseline);
  const shared = {component:"review-style",expected_revision:state.components["review-style"].revision,branch:"main",
    expected_generation:1,replacement:"Check source dates.",preview:true};
  const preview = await api("component-revisions",shared);
  const dataset = await api("datasets",{name:"bindings",split:"development",
    cases:[{id:"one",group:"one",input,checks:[{path:"",contains:"storage"}]}]});
  const study = {scope:"prompt",target:prompt.target,call:prompt.call,baseline,dataset:dataset.id,max_calls:8,
    dimensions:[{path:"/source_review/review/system_prompt",values:["Check the source."]}],
    objectives:[{metric:"tokens",direction:"minimize"}]};
  const saved = await api("plans",prompt);
  const history = await api("runs",run(saved));
  const alias = "check-sources";
  const activate_at = now()+4, sunset_at = activate_at+3;
  const rename = await api("binding-renames",{...archive(old,1),new_name:alias,activate_at,sunset_at});
  await decision("owner",rename,"binding_owner");
  await decision("reviewer",rename,"reviewer");
  await api("binding-archives",archive(old,2),409);
  await waitUntil(activate_at);
  await api("binding-archives",archive(alias,2),409);
  await waitUntil(sunset_at);
  const byName = await api("plans",named(alias));
  const pending = [await queue("runs",run(saved)),await queue("runs",run(byName)),await queue("experiments",study)];
  const proposal = cli("author",["submit","research","binding-archives","-"],archive(alias,2));
  assert.equal(proposal.operation,"archive");
  const rejected = await api("binding-archives",archive(alias,2));
  const rejection = action(rejected,"reviewer","reject");
  assert.equal((await api("binding-decisions",rejection,200,"reviewer")).status,"rejected");
  await decision("owner",rejected,"binding_owner",409);
  const rival = await api("binding-archives",archive(alias,2));
  await decision("author",proposal,"reviewer",403);
  await decision("other",proposal,"binding_owner",403);
  await decision("owner",proposal,"binding_owner");
  await decision("owner",proposal,"reviewer",403);
  permit("owner");
  await decision("reviewer",proposal,"reviewer",403);
  permit();
  const receipt = randomUUID();
  const retry = (status=200)=>decision("reviewer",proposal,"reviewer",status,receipt);
  const implicit = await api("resolve",{environment:"pilot"},200,"runtime");
  const approved = await retry();
  assert.equal(approved.status,"approved");
  assert.deepEqual(await retry(),approved);
  await decision("owner",rival,"binding_owner",409);
  const directory = await api("bindings");
  assert.equal(directory.generation,3);
  assert.equal(find(directory,old).status,"retired");
  assert.equal(find(directory,alias).status,"archived");
  assert.ok(!JSON.stringify(directory).includes(reason));
  const gone = async (path,body,actor)=>assert.equal((await api(path,body,410,actor)).code,"BINDING_ARCHIVED");
  const revoke = {environment:"pilot",version:baseline,expected_generation:0,reason:"Synthetic recall",
    incident:"INC-001",health:{error_rate:0.2,latency_ms:123,observed_at:now()}};
  await gone("resolve",{environment:"pilot"},"runtime");
  const leased = {environment:"pilot",pin_id:implicit.pin_id};
  assert.equal((await api("resolve",leased,200,"runtime")).version,baseline);
  await gone("revoke",revoke,"publisher");
  await api("revoke",{...revoke,...leased,environment:"unrelated"},404,"publisher");
  const revoked = await api("revoke",{...revoke,...leased},200,"publisher");
  assert.equal(revoked.state.version,null);
  await api("followups",{incident_id:revoked.state.pending_followups[0],notes:"Checked pilot shutdown."},200,"reviewer");
  assert.equal((await api("resolve",leased,422,"runtime")).code,"VERSION_REVOKED");
  for (const plan of [prompt,named(old),named(alias),{...prompt,call:undefined},{...prompt,scope:"agent",call:undefined},
      {...full,candidate:variant.id}]) await gone("plans",plan);
  for (const plan of [saved,byName]) {
    await gone("runs",run(plan));
    await queue("runs",run(plan),410);
  }
  for (const path of ["experiments","optimize"]) {
    await gone(path,study);
    await queue(path,study,410);
  }
  const count = (await api("runs")).items.length;
  for (const job of pending) {
    worker();
    assert.equal((await getJob(job)).result.code,"BINDING_ARCHIVED");
  }
  assert.equal((await api("runs")).items.length,count);
  assert.equal((await api("runs/"+history.id)).id,history.id);
  await gone("versions",edit);
  await gone("branches",{name:"forbidden",version:variant.id});
  await api("branches",{name:"preserve",version:baseline});
  await gone("component-revisions",shared);
  await gone("component-revisions",{...shared,preview:false,expected_preview:preview.preview_digest});
  await gone("merge",{branch:"main",expected_generation:1,source:variant.id,base:baseline});
  await api("versions",{context:{editing:{edit:{system_prompt:"Keep it short."}}}});
  await api("runs",run(await api("plans",full)));
  assert.equal((await api("bindings",undefined,200,"peer_author")).generation,1);
  console.log("Archive execution passed · retired aliases, canonical jobs, studies, components, history and stable workflow");

  const build = async (split,query)=>(await api("datasets",{name:"synthetic-"+split,split,
    cases:[{id:split+"-1",group:split+"-1",input:{query},checks:[{path:"/report",contains:query}]}]})).id;
  const candidate = await api("optimize",{baseline,scope:"workflow",dataset:await build("development","battery systems"),
    selection:await build("selection","grid storage"),holdout:await build("holdout","heat pumps"),max_calls:64,
    dimensions:[{path:"/analysis/analyze/system_prompt",values:["Separate observations from assumptions."]}],
    objectives:[{metric:"quality",direction:"maximize"}]});
  const review = environment=>api("reviews",{experiment:candidate.id,environment,expected_generation:0,
    decision:"approve"},200,"reviewer");
  const staging = await review("staging"), production = await review("production");
  const publish = (action,environment,options)=>api("transitions",{action,environment,expected_generation:0,...options},200,"publisher");
  await publish("stage","staging",{review:staging.id});
  await publish("canary","production",{review:production.id,percent:50});
  const resolve = (body,status=200)=>api("resolve",{environment:"production",...body},status,"runtime");
  const arms = new Map();
  for (let i=0; i<64 && arms.size<2; i++) {
    const cohort_key = "binding-test-"+i;
    const pin = await resolve({cohort_key});
    arms.set(pin.canary,{pin,cohort_key});
  }
  assert.equal(arms.size,2);
  for (const {pin,cohort_key} of arms.values()) {
    await api("telemetry",{environment:"production",generation:pin.generation,pin_id:pin.pin_id,sample_id:randomUUID(),
      cohort_key,metrics:{error:false,latency_ms:10,cost_usd:0.01,quality:1,violation:false}},200,"runtime");
  }
  assert.notEqual(production.version,baseline);
  const prior = await api("environments");
  const second = await api("binding-archives",archive("analysis/analyze",3));
  await decision("owner",second,"binding_owner");
  await decision("reviewer",second,"reviewer");
  assert.deepEqual(await api("environments"),prior);
  await gone("transitions",{action:"promote",environment:"production",expected_generation:1,review:production.id},"publisher");
  for (const {pin,cohort_key} of arms.values()) {
    assert.equal((await resolve({pin_id:pin.pin_id,cohort_key})).version,pin.version);
    if (pin.canary) assert.equal((await resolve({cohort_key},410)).code,"BINDING_ARCHIVED");
    else assert.equal((await resolve({cohort_key})).version,baseline);
  }
  const incident = {incident:"INC-123",health:{error_rate:0.2,latency_ms:123,observed_at:now()}};
  const fallback = await publish("rollback","production",{expected_generation:1,version:baseline,...incident});
  assert.equal(fallback.version,baseline);
  assert.equal(fallback.canary,null);
  console.log("Archive release passed · existing pins, blocked promotion and canary selection, stable resolution and rollback");

  const decisions = await api("decisions");
  assert.ok(decisions.items.some(row=>row.operation==="binding-archives"));
  assert.ok(!JSON.stringify(decisions).includes(reason));
  const file = join(root,"decisions.json");
  writeFileSync(file,JSON.stringify(decisions));
  command(".venv/bin/python",["scripts/verify_governance.py",file,"--tenant","studio-a","--project","studio",
    "--workflow","research","--key-env","TRUST"],{env:{...env,TRUST:checkpointKey}});
  const priorPolicies = hashes();
  const downgrade = join(root,"downgrade.yaml");
  const rotation = {enabled:true,epoch:3,replaces:priorPolicies};
  writeFileSync(downgrade,JSON.stringify({...settings,governance:rotation}));
  for (const program of new Set([bin,previous])) {
    const attempt = spawnSync(program,["--config",config,"worker","--team",downgrade,"--once"],
      {env,encoding:"utf8",timeout:15000});
    assert.ifError(attempt.error);
    assert.ok(attempt.status>0);
    assert.deepEqual(hashes(),priorPolicies);
  }
  const unaware = spawnSync("psql",["-XAt","-v","ON_ERROR_STOP=1",env.DATABASE,"-c",
    "UPDATE cp_governance_scopes SET policy_sha256=repeat('0',64)"],{env,encoding:"utf8"});
  assert.match(unaware.stderr,/violates check constraint/);
  settings.governance = {...rotation,binding_archives:true};
  await start();
  assert.notDeepEqual(hashes(),priorPolicies);
  await gone("plans",prompt);
  assert.equal(find(await api("bindings"),alias).status,"archived");
  console.log("Archive enrollment passed · stale writer and poller, old jobs, downgrade refusal, rotation and signed history");
  if (previous!==bin) console.log("Pre-archive binary refused after enrollment");
  if (process.env.CONTEXTPLAY_ARCHIVE_BROWSER==="1") {
    await request("author","platform/workflows/second");
    command(process.env.PLAYWRIGHT_PYTHON||"python3",["web/tests/archive_team.py"],{
      env:{PATH:env.PATH,HOME:process.env.HOME,LC_ALL:"C",CONTEXTPLAY_WEB_URL:origin(),
        AUTHOR_TOKEN:tokens.author,OWNER_TOKEN:tokens.owner,REVIEWER_TOKEN:tokens.reviewer,VIEWER_TOKEN:tokens.viewer},
      stdio:["ignore","pipe","inherit"],timeout:120000});
  }

  await stop();
  const latest = join(root,"latest"), checkpoint = join(root,"checkpoint");
  snapshot(latest);
  const digest = recover("checkpoint","postgres","--checkpoint",checkpoint);
  const restore = (archive,db,volume)=>recover("restore",db,"--backup",archive,
    "--objects",volume,"--team",team,"--checkpoint",checkpoint,"--expected-checkpoint-digest",digest);
  sql("CREATE DATABASE refused");
  assert.throws(()=>restore(before,"refused",join(root,"refused")),/governance/i);
  sql("CREATE DATABASE recovered");
  const recovered = join(root,"recovered");
  restore(latest,"recovered",recovered);
  await start(env.DATABASE.replace("dbname=postgres","dbname=recovered"),recovered);
  assert.equal(find(await api("bindings"),alias).status,"archived");
  assert.deepEqual((await api("decisions")).items,decisions.items);
  await gone("plans",prompt);
  const erase = await api("erasure-plan",{});
  await api("erase",{plan:erase.id,confirm:"research",expected_digest:erase.fingerprint});
  assert.equal((await api("bindings",undefined,409)).code,"WORKFLOW_ERASED");
  assert.equal((await retry(409)).code,"WORKFLOW_ERASED");
  assert.equal((await api("bindings",undefined,200,"peer_author")).generation,1);
  console.log("Archive recovery passed · rejected earlier backup, restored archive, tenant isolation and erasure");
}

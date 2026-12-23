// Review and execute a renamed prompt on an isolated, governed team installation.
import assert from "node:assert/strict";
import {execFileSync, spawn} from "node:child_process";
import {createPrivateKey, createPublicKey, generateKeyPairSync, randomBytes, randomUUID, sign} from "node:crypto";
import {once} from "node:events";
import {closeSync, constants, openSync, existsSync, mkdtempSync, readFileSync, renameSync, rmSync, writeFileSync} from "node:fs";
import {join, resolve} from "node:path";
import {setTimeout as sleep} from "node:timers/promises";
import {waitForService} from "./remote/ready.mjs";

const archives = process.argv[3] === "--archives";
const retention = process.argv[3] === "--retention";
const root = mkdtempSync("/tmp/cpbinding-");
const cluster = join(root, "postgres");
const catalog = join(root,"research.yaml");
const config = join(root, "config.yaml");
const team = join(root, "team.yaml");
const grants = join(root, "sources.json");
const objects = join(root, "objects");
const bin = process.argv[2] || "target/debug/contextplay";
const key = () => randomBytes(32).toString("base64");
const now = () => Math.floor(Date.now()/1000);
const waitUntil = at => sleep(Math.max(0, at*1000 - Date.now() + 15));
const env = {PATH:process.env.PATH, LC_ALL:"C", HOME:root, SIGN_KEY:key(), TEAM_KEY:key(), PEER_KEY:key(),
  DATABASE:"host="+root+" user=contextplay dbname=postgres"};
const tokens = {};
const old = "source_review/review";
const flow = "platform/workflows/research/";
const input = {query:"battery storage"};
const roles = {
  author:["editor","binding_owner","reviewer","replay","labeler","eraser"],
  owner:["binding_owner","reviewer"],
  reviewer:["reviewer"],
  other:["binding_owner"],
  viewer:[],
};
function member(actor, roles, prefix="") {
  const name = prefix+actor;
  const token_env = name.toUpperCase()+"_TOKEN";
  tokens[name] = env[token_env] = key();
  const record = {actor,token_env,roles:["viewer",...roles]};
  if (actor !== "viewer") record.roles.push("payload");
  if (roles.includes("binding_owner")) record.owns_bindings = actor === "other"
    ? ["research/research/gather"] : ["research/"+old, "second/"+old];
  return record;
}
const settings = {
  database_env:"DATABASE", signing_key_env:"SIGN_KEY", region:"test-only", source_grants:grants,
  governance:{enabled:true}, objects, manifest_seconds:300, review_seconds:3600, lease_seconds:60, poll_ms:100,
  tenants:[{name:"studio-a",key_env:"TEAM_KEY",members:Object.entries(roles).map(([a,r])=>member(a,r))},
    {name:"studio-b",key_env:"PEER_KEY",members:[member("author",roles.author,"peer_")]}],
};
function permit(withdraw) {
  const items = settings.tenants.flatMap(t => ["research","second","@slides"].map(workflow => ({
    tenant:t.name,project:"studio",workflow,region:"test-only",expires_at:now()+3600,
    actors:t.members.map(m=>m.actor).filter(name => name!==withdraw),
  })));
  writeFileSync(grants+".new", JSON.stringify({grants:items}));
  renameSync(grants+".new", grants);
}
function command(program, args, options={}) {
  return execFileSync(program, args, {encoding:"utf8", env, timeout:60000, ...options}).trim();
}
const sql = query => command("psql", ["-XAt","-v","ON_ERROR_STOP=1",env.DATABASE,"-c",query]);
const worker = (program=bin) => command(program, ["--config",config,"worker","--team",team,"--once"]);
let dbStarted = false, server, origin;
async function stop() {
  if (server && server.exitCode === null && server.signalCode === null) {
    const done = once(server,"exit");
    server.kill();
    await done;
  }
}
async function start(database=env.DATABASE, volume=objects) {
  await stop();
  writeFileSync(team,JSON.stringify({...settings, objects:volume}));
  server = spawn(bin, ["--config",config,"serve","--team",team,"--listen","127.0.0.1:0"],
    {env:{...env,DATABASE:database},stdio:["ignore","ignore","pipe"]});
  origin = await waitForService(server);
}
async function request(actor, path, body, status=200, id=randomUUID()) {
  const response = await fetch(origin+"/v1/projects/studio/"+path, {
    method: body===undefined ? "GET" : "POST",
    headers:{authorization:"Bearer "+tokens[actor], "idempotency-key":id, "content-type":"application/json",
      ...(Number.isInteger(body?.expected_generation) ? {"If-Match": String(body.expected_generation)} : {})},
    body:typeof body==="string" ? body : JSON.stringify(body),signal:AbortSignal.timeout(45000),
  });
  const reply = await response.json();
  assert.ok([status].flat().includes(response.status),
    actor+" "+path+" expected "+status+" got "+response.status+" "+JSON.stringify(reply).slice(0,450));
  assert.match(response.headers.get("cache-control"),/no-store/);
  return reply;
}
const api = (path,body,status,actor="author",id) => request(actor,flow+path,body,status,id);
function cli(actor, args, data) {
  return JSON.parse(command(bin,["--config",config,"--remote",origin,"platform",...args],
    {input:JSON.stringify(data), env:{...env,CONTEXTPLAY_TOKEN:tokens[actor]}}));
}
const action = (proposal,duty,decision="approve") => ({proposal:proposal.id,
  proposal_digest:proposal.proposal_digest,duty,decision});
const decision = (actor,proposal,duty,status=200,id=randomUUID()) =>
  api("binding-decisions",action(proposal,duty),status,actor,id);
const queue = (operation,request,status=202) => api("jobs",{operation,request},status);
const getJob = job => request("author","jobs/"+job.id);
const run = plan => ({plan:plan.id,expected_plan_digest:plan.plan_digest});
const find = (directory,name) => directory.items.find(item=>item.name===name);
const checkpointKey = createPublicKey(createPrivateKey({key:Buffer.concat([
  Buffer.from("302e020100300506032b657004220420","hex"),Buffer.from(env.SIGN_KEY,"base64")]),
  format:"der",type:"pkcs8"})).export({format:"der",type:"spki"}).subarray(-32).toString("base64");
const recoveryEnv = {PATH:env.PATH,PGUSER:"contextplay", PGHOST:root, TMPDIR:root,
  CONTEXTPLAY_BACKUP_KEY:key(),CONTEXTPLAY_DELETION_KEY:key(),TEAM_KEY:env.TEAM_KEY,PEER_KEY:env.PEER_KEY};
const authority = randomUUID();
const recover = (mode,database,...args)=>command(".venv/bin/python",
  ["scripts/team-backup.py",mode,"--authority",authority,...args],
  {env:{...recoveryEnv,PGDATABASE:database},stdio:"pipe"});
const snapshot = path=>recover("snapshot","postgres","--backup",path,"--objects",objects);
// Pause the last actor-only permission read after the original roster was sampled.
// The reviewer remains valid throughout. The transaction must still roll back.
async function publicationRace(proposal, change, placementExpiry) {
  const id = randomUUID();
  const original = readFileSync(catalog);
  const before = sql("SELECT object_id FROM cp_projects ORDER BY scope");
  sql(`CREATE FUNCTION delay_approval() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN PERFORM pg_sleep(1); RETURN NEW; END; $$;
    CREATE TRIGGER delay_approval BEFORE INSERT ON cp_outbox FOR EACH ROW
    WHEN (NEW.event LIKE '%/binding-decisions') EXECUTE FUNCTION delay_approval()`);
  const pending = decision("reviewer",proposal,"reviewer",placementExpiry ? 503 : 401,id);
  const until = Date.now()+15000;
  while (sql("SELECT count(*) FROM pg_stat_activity WHERE wait_event='PgSleep'")!=="1") {
    assert.ok(Date.now()<until,"Decision did not reach outbox");
    await sleep(10);
  }
  const pipe = () => {
    command("mkfifo",[grants+".pipe"]);
    renameSync(grants+".pipe",grants);
  };
  const writer = async () => {
    while (Date.now()<until) {
      try { return openSync(grants,constants.O_WRONLY|constants.O_NONBLOCK); }
      catch (error) { if (error.code!=="ENXIO") throw error; }
      await sleep(10);
    }
    throw new Error("Missing final grant read");
  };
  const content = JSON.parse(readFileSync(grants));
  pipe();
  const roster = await writer();
  const expires = now()+2;
  if (change==="owner") {
    for (const item of [...content.grants]) {
      if (item.tenant!=="studio-a" || item.workflow!=="research") continue;
      item.actors = item.actors.filter(actor=>actor!=="owner");
      content.grants.push({...item,actors:["owner"],expires_at:expires});
    }
  }
  const bytes = JSON.stringify(content);
  pipe();
  writeFileSync(roster,bytes);
  closeSync(roster);
  let permission = await writer();
  if (placementExpiry) {
    // Block the final all-participants read until after placement has expired.
    pipe();
    writeFileSync(permission,bytes);
    closeSync(permission);
    permission = await writer();
  }
  writeFileSync(grants+".plain",bytes);
  renameSync(grants+".plain",grants);
  if (change==="owner") {
    assert.ok(now()<expires);
    await waitUntil(expires);
  } else if (placementExpiry) {
    assert.ok(now()<placementExpiry);
    await waitUntil(placementExpiry);
  } else writeFileSync(catalog,original+"\n# new policy bytes\n");
  writeFileSync(permission,bytes);
  closeSync(permission);
  assert.equal((await pending).code,placementExpiry ? "PLACEMENT_UNAVAILABLE" : "ACCESS_REVOKED");
  writeFileSync(catalog,original);
  permit();
  sql("DROP TRIGGER delay_approval ON cp_outbox; DROP FUNCTION delay_approval()");
  assert.equal(sql("SELECT object_id FROM cp_projects ORDER BY scope"),before);
  assert.equal(sql("SELECT count(*) FROM cp_requests WHERE request_key='"+id+"'"),"0");
  if (!placementExpiry) assert.equal((await api("bindings")).generation,1);
}
const before = join(root,"before");
try {
  command("initdb",["-U","contextplay","-D",cluster,"-A","trust","--no-locale","-E","UTF8"]);
  command("pg_ctl",["-D",cluster,"-l",join(root,"server.log"),"-o",
    "-k "+root+" -c listen_addresses='' -c shared_buffers=16MB","-w","start"]);
  dbStarted = true;
  const other = join(root,"second.yaml");
  writeFileSync(other,readFileSync("workflows/research.yaml","utf8").replace(/^id: research$/m,"id: second"));
  let manifest = readFileSync("workflows/research.yaml","utf8");
  if (archives) {
    manifest = manifest.replace("system_prompt: Identify source limitations.", 'system_prompt: {"$include":"source-style"}')
      + "\nfragments:\n  source-style: Identify source limitations.\ncomponent_ids:\n  source-style: review-style\n";
    settings.tenants[0].members.push(member("publisher",["publisher","on_call"]),member("runtime",["runtime"]));
    settings.tenants[0].members.find(m=>m.actor==="owner").owns_bindings.push("research/analysis/analyze");
  }
  writeFileSync(catalog,manifest);
  const sourceConfig = readFileSync("config.yaml","utf8")
    .replace("web_dir: web/dist","web_dir: "+JSON.stringify(resolve("web/dist")))
    .replace("research: workflows/research.yaml","research: "+JSON.stringify(catalog)+
      "\n    second: "+JSON.stringify(other))
    .replace("executable: .venv/bin/python","executable: "+JSON.stringify(resolve(".venv/bin/python")))
    .replace("pythonpath: sdk/python","pythonpath: "+JSON.stringify(resolve("sdk/python")))
    .replace("    min_samples: 20",archives ? "    min_samples: 1" : "    min_samples: 20")
    .replace("    enabled: false","    enabled: true");
  if (retention) {
    settings.tenants[0].members.find(m=>m.actor==="viewer").roles.push("eraser");
  }
  writeFileSync(config,retention ? sourceConfig.replace(/^platform:$/m,
    'platform:\n  revision_retention: {"workflows":["research"],"minimum_age_seconds":1,"grace_seconds":3,"max_scan_bytes":2097152,"holds":[]}') : sourceConfig);
  permit();
  await start();
  const baseline = (await request("author",flow.slice(0,-1))).default_version;
  if (archives) {
    const {checkArchives} = await import("./binding-archives.mjs");
    await checkArchives({api,decision,action,request,queue,getJob,run,worker,cli,permit,flow,old,input,baseline,
      find,now,waitUntil,tokens,env,root,config,team,bin,settings,sql,command,start,stop,origin:()=>origin,
      snapshot,recover,checkpointKey,waitForService});
  } else if (retention) {
    const {checkRetention} = await import("./retention-team.mjs");
    await checkRetention({api,request,queue,getJob,worker,permit,flow,input,baseline,waitUntil,
      env,root,config,team,bin,settings,sql,start,stop,snapshot,recover,grants,now});
  } else await renameScenario(baseline);
} finally {
  await stop();
  if (!dbStarted && existsSync(join(root,"server.log"))) console.error(readFileSync(join(root,"server.log"),"utf8"));
  if (dbStarted) command("pg_ctl",["-D",cluster,"-m","fast","-w","stop"]);
  rmSync(root,{recursive:true,force:true});
}

async function renameScenario(baseline) {
  const canonical = {candidate:baseline,scope:"prompt",input,target:"source_review",call:"review"};
  const named = {candidate:baseline,scope:"prompt",input,binding:old};
  const directory = cli("author",["show","research","bindings"]);
  assert.equal(directory.generation,1);
  assert.deepEqual(directory.permissions,{actor:"author",propose:true,review:true,owns:[old]});
  assert.deepEqual((await api("bindings",undefined,200,"reviewer")).permissions,
    {actor:"reviewer",propose:false,review:true,owns:[]});
  assert.equal(find(directory,old).status,"active");
  await api("bindings",undefined,403,"viewer");
  await api("plans",{...canonical,binding:old},422);
  await api("plans",{...named,scope:"workflow"},422);
  await api("plans",{...named,binding_resolution:{}},422);
  await api("plans",JSON.stringify(named).replace('{"candidate"','{"binding":"x","candidate"'),400);
  const full = await api("plans",{candidate:baseline,scope:"workflow",input});
  const boundary = await api("runs",run(full));
  const visit = {visit:2,boundary_run:boundary.id};
  const direct = await api("runs",run(await api("plans",{...canonical,...visit})));
  const approved = await api("plans",{...named,...visit});
  const queued = await queue("runs",run(approved));
  const dataset = await api("datasets",{name:"bindings",split:"development",
    cases:[{id:"one",group:"one",input,checks:[{path:"",contains:"storage"}]}]});
  const experiment = {scope:"prompt",binding:old,baseline,dataset:dataset.id,max_calls:8,
    dimensions:[{path:"/source_review/review/system_prompt",values:["Check the source."]}],
    objectives:[{metric:"tokens",direction:"minimize"}]};
  await queue("experiments",{...experiment,binding_resolution:{}},409);
  const queuedStudy = await queue("experiments",experiment);
  const initialRelease = await api("environments");
  const reason = "Private rename test "+randomUUID();
  const proposal = {name:old,new_name:"review-sources",reason,expected_generation:1,
    activate_at:now()+80,sunset_at:now()+120};
  await api("binding-renames",proposal,403,"reviewer");
  await api("binding-renames",{...proposal,new_name:"bad/name"},422);
  await api("binding-renames",{...proposal,activate_at:now()-1},422);
  await api("binding-renames",{...proposal,expected_generation:2},409);
  const rejected = cli("author",["submit","research","binding-renames","-"],proposal);
  await decision("author",rejected,"reviewer",403);
  await decision("other",rejected,"binding_owner",403);
  await api("binding-decisions",{...action(rejected,"reviewer"),proposal_digest:"0".repeat(64)},409,"reviewer");
  await decision("owner",rejected,"binding_owner");
  await decision("owner",rejected,"reviewer",403);
  assert.equal((await api("binding-decisions",action(rejected,"reviewer","reject"),200,"reviewer")).status,"rejected");
  await decision("reviewer",rejected,"reviewer",409);
  const withdrawal = await api("binding-renames",{...proposal,new_name:"review-draft"});
  await decision("owner",withdrawal,"binding_owner");
  await publicationRace(withdrawal,"owner");
  await publicationRace(withdrawal,"catalog");
  assert.equal((await api("binding-decisions",action(withdrawal,"binding_owner","reject"),200,"owner")).status,"rejected");
  await decision("reviewer",withdrawal,"reviewer",409);
  console.log("Commit race passed · expired owner and replaced catalog rolled back, withdrawal closed proposal");
  snapshot(before);
  // Compete for one directory generation. Neither approval is portable to a different proposal.
  const activate = now()+7, sunset = activate+21;
  const drafts = await Promise.all(["review-sources","check-sources"].map(new_name =>
    api("binding-renames",{...proposal,new_name,activate_at:activate,sunset_at:sunset})));
  for (const draft of drafts) assert.equal((await decision("owner",draft,"binding_owner")).status,"pending");
  for (const withdrawn of ["owner","author"]) {
    permit(withdrawn);
    await decision("reviewer",drafts[0],"reviewer",403);
    permit();
  }
  const keys = drafts.map(()=>randomUUID());
  const race = await Promise.all(drafts.map((draft,i)=>decision("reviewer",draft,"reviewer",[200,409],keys[i])));
  assert.deepEqual(race.map(d=>d.status||d.code).sort(),["STALE_GENERATION","approved"]);
  const winner = race.findIndex(d=>d.status==="approved");
  const proposalWon = drafts[winner], alias = proposalWon.new_name;
  const retry = ()=>decision("reviewer",proposalWon,"reviewer",200,keys[winner]);
  assert.deepEqual(await retry(),race[winner]);
  const pending = await api("bindings");
  assert.equal(pending.generation,2);
  assert.equal(find(pending,alias).status,"reserved");
  assert.equal(find(pending,old).sunset_at,sunset);
  assert.equal(find(pending,drafts[1-winner].new_name),undefined);
  assert.equal((await api("plans",{...named,binding:alias},409)).code,"BINDING_NOT_ACTIVE");
  await queue("optimize",{...experiment,binding:alias},409);
  await request("author","platform/workflows/second/plans",{...named,binding:alias},404);
  await api("plans",{...named,binding:alias},404,"peer_author");
  assert.equal((await api("bindings",undefined,200,"peer_author")).generation,1);
  const oldPlan = await api("plans",named);
  assert.equal(oldPlan.expires_at,sunset);
  await queue("runs",run(approved),409);
  for (const job of [queued, queuedStudy]) worker();
  for (const job of [queued, queuedStudy]) {
    const failed = await getJob(job);
    assert.equal(failed.state,"failed");
    assert.equal(failed.result.code,"STALE_PLAN");
  }
  await waitUntil(activate);
  const after = await api("bindings");
  assert.equal(find(after,old).status,"deprecated");
  assert.equal(find(after,alias).status,"active");
  const aliasPlan = cli("author",["plan","research",baseline,"--scope","prompt","--binding",alias,
      "--visit","2","--boundary-run",boundary.id,"--input","-"],input);
  assert.equal(aliasPlan.target,"source_review");
  assert.equal(aliasPlan.call,"review");
  assert.equal(aliasPlan.binding_resolution.name,alias);
  const fresh = await api("runs",run(aliasPlan));
  assert.equal(fresh.actual_calls,1);
  assert.deepEqual(fresh.candidate.calls[0].request,direct.candidate.calls[0].request);
  assert.equal(fresh.binding_resolution.name,alias);
  const overlap = await api("runs",run(oldPlan));
  assert.equal(overlap.actual_calls,1);
  const exp = await api("experiments",{...experiment,binding:alias});
  assert.equal(exp.binding_resolution.name,alias);
  const valid = await queue("experiments",{...experiment,binding:alias});
  worker();
  const study = await getJob(valid);
  assert.equal(study.state,"complete",JSON.stringify(study.result).slice(0,360));
  assert.equal(study.result.binding_resolution.name,alias);
  if (process.env.CONTEXTPLAY_LEGACY_BINDING_WORKER) {
    const legacy = await queue("runs",run(aliasPlan));
    worker(process.env.CONTEXTPLAY_LEGACY_BINDING_WORKER);
    assert.equal((await getJob(legacy)).result.code,"INVALID_JOB");
    console.log("Prior worker refused the named plan");
  }
  const expired = await queue("runs",run(oldPlan));
  const expiredStudy = await queue("experiments",experiment);
  const count = (await api("runs")).items.length;
  await api("binding-renames",{...proposal,name:alias,new_name:"reassigned",expected_generation:2},409);
  const decisions = await api("decisions");
  assert.ok(decisions.items.some(row=>row.operation==="binding-decisions" && row.status==="approved"));
  assert.ok(!JSON.stringify(decisions).includes(reason));
  assert.ok(!JSON.stringify(after).includes(reason));
  const file = join(root,"decisions.json");
  writeFileSync(file,JSON.stringify(decisions));
  command(".venv/bin/python",["scripts/verify_governance.py",file,"--tenant","studio-a","--project","studio",
    "--workflow","research","--key-env","TRUST"],{env:{...env,TRUST:checkpointKey}});
  await start();
  await waitUntil(sunset);
  assert.equal(find(await api("bindings"),old).status,"retired");
  assert.equal((await api("plans",named,410)).code,"BINDING_RETIRED");
  await api("runs",run(oldPlan),409);
  await queue("runs",run(oldPlan),409);
  await queue("experiments",experiment,410);
  for (const job of [expired,expiredStudy]) worker();
  for (const job of [expired,expiredStudy]) assert.equal((await getJob(job)).result.code,"STALE_PLAN");
  assert.equal((await api("runs")).items.length,count);
  assert.deepEqual(await retry(),race[winner]);
  await api("binding-renames",{...proposal,name:alias,new_name:alias,expected_generation:2},409);
  assert.equal((await api("plans",canonical)).target,"source_review");
  assert.equal((await api("plans",{...named,binding:alias})).binding_resolution.name,alias);
  assert.deepEqual(await api("environments"),initialRelease);
  assert.deepEqual((await api("decisions")).items,decisions.items);
  console.log("Binding review passed · independent seats, competing schedules, signed history, visit 2, studies, stale jobs and sunset");
  await stop();
  const latest = join(root,"latest"), checkpoint = join(root,"checkpoint");
  snapshot(latest);
  const digest = recover("checkpoint","postgres","--checkpoint",checkpoint);
  const restore = (archive,db,volume) => recover("restore",db,"--backup",archive,
    "--objects",volume,"--team",team,"--checkpoint",checkpoint,"--expected-checkpoint-digest",digest);
  sql("CREATE DATABASE refused");
  assert.throws(()=>restore(before,"refused",join(root,"refused")),/governance/i);
  sql("CREATE DATABASE recovered");
  const recovered = join(root,"recovered");
  restore(latest,"recovered",recovered);
  await start(env.DATABASE.replace("dbname=postgres","dbname=recovered"),recovered);
  assert.equal(find(await api("bindings"),old).status,"retired");
  assert.deepEqual((await api("decisions")).items,decisions.items);
  assert.deepEqual(await retry(),race[winner]);
  await api("plans",named,410);
  await api("plans",{...named,binding:alias});
  console.log("Binding recovery passed · refused pre-rename backup, preserved retirement, approved name and receipt");
  if (process.env.CONTEXTPLAY_BINDING_BROWSER==="1") {
    await request("author","platform/workflows/second");
    command(process.env.PLAYWRIGHT_PYTHON||"python3",["web/tests/binding_team.py"],{
      env:{PATH:env.PATH, HOME:process.env.HOME, LC_ALL:"C", CONTEXTPLAY_WEB_URL:origin,
        AUTHOR_TOKEN:tokens.author, OWNER_TOKEN:tokens.owner, REVIEWER_TOKEN:tokens.reviewer, VIEWER_TOKEN:tokens.viewer},
      stdio:["ignore","pipe","inherit"],timeout:120000,
    });
  }
  const erase = await api("erasure-plan",{});
  await api("erase",{plan:erase.id,confirm:"research",expected_digest:erase.fingerprint});
  assert.equal((await api("bindings",undefined,409)).code,"WORKFLOW_ERASED");
  assert.equal((await decision("reviewer",proposalWon,"reviewer",409,keys[winner])).code,"WORKFLOW_ERASED");
  assert.equal((await api("bindings",undefined,200,"peer_author")).generation,1);
  console.log("Erasure passed · directory and earlier receipt denied, peer tenant unchanged");
  // Enroll only the original scratch database. The restored copy is independent.
  await start();
  const candidate = await api("binding-renames",{name:"research/gather",new_name:"collected",
    reason:"Test placement expiry",expected_generation:2,activate_at:now()+90,sunset_at:now()+180});
  await decision("other",candidate,"binding_owner");
  await stop();
  const keysForRoute = generateKeyPairSync("ed25519");
  const publicKey = keysForRoute.publicKey.export({format:"der",type:"spki"}).subarray(-32).toString("base64");
  // The route must outlive a restart and the race setup: about 1.3 s on a fast machine, three times that on a shared runner.
  const expiry = now()+15, region = settings.region, cell = "local", authorityName = "bindings";
  const envelopes = settings.tenants.map(tenant=>{
    const payload = Buffer.from(JSON.stringify({format:1,authority:authorityName,tenant:tenant.name,
      project:"studio",region,cell,legal_regions:[region],epoch:1,state:"active",previous_sha256:null,
      issued_at:now()-1,expires_at:tenant.name==="studio-a"?expiry:now()+300}));
    const signature = sign(null,Buffer.concat([Buffer.from("contextplay.placement.v1\0"),payload]),keysForRoute.privateKey);
    return {payload:payload.toString("base64"),signature:signature.toString("base64")};
  });
  settings.placement = {cell,public_key:publicKey,authority:authorityName,routes:"routes.json"};
  writeFileSync(join(root,"routes.json"),JSON.stringify(envelopes));
  writeFileSync(team,JSON.stringify(settings));
  command(bin,["--config",config,"placement","--team",team]);
  await start();
  await publicationRace(candidate,"placement",expiry);
  console.log("Placement race passed · expired route blocked approval before commit");
}

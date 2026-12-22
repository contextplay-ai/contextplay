// Operator lifecycle on a private PostgreSQL cluster. No installation credentials.
import assert from "node:assert/strict";
import {execFileSync, spawn, spawnSync} from "node:child_process";
import {createHash, randomBytes, randomUUID} from "node:crypto";
import {once} from "node:events";
import {readFileSync, writeFileSync, mkdtempSync, rmSync} from "node:fs";
import {join} from "node:path";
import {setTimeout as delay} from "node:timers/promises";

const root = mkdtempSync("/tmp/cp-envelope-");
const cluster = join(root,"db");
const binary = "target/debug/contextplay";
const random = () => randomBytes(32).toString("base64");
const env = {
  LC_ALL:"C", PATH:process.env.PATH, HOME:root, TMPDIR:root, PGUSER:"pilot", PGHOST:root, PGDATABASE:"postgres",
  DB:"host="+root+" user=pilot dbname=postgres", SIGNER:random(), TOKEN:random(), OLD:random(),
  FIRST:random(), SECOND:random(), THIRD:random(), FRESH:random(),
};
const run = (command,...args) => execFileSync(command,args,{env,encoding:"utf8",timeout:30000,stdio:"pipe"}).trim();
const query = sql => run("psql","-XAt","-v","ON_ERROR_STOP=1","-c",sql);
const scope = '["sandbox","studio"]';
const epoch = () => query("SELECT coalesce(epoch,0) FROM cp_team_key_bindings WHERE scope='"+scope+"'");
const authFile = join(root,"team.yaml");
const team = {
  database_env:"DB", signing_key_env:"SIGNER", region:"test", objects:"objects",
  manifest_seconds:120, review_seconds:300, lease_seconds:30, poll_ms:50,
  tenants:[{name:"sandbox",key_env:"OLD",members:[{
    actor:"author", token_env:"TOKEN", roles:["viewer","editor","payload","replay"],
  }]}],
};
const sha = bytes => createHash("sha256").update(bytes).digest("hex");
const pin = (path,key_env,...args) => {
  const output = join(root,path);
  const response = run(".venv/bin/python","scripts/team_keys.py",...args,"--output",output);
  const fields = JSON.parse(response);
  assert.deepEqual(Object.keys(fields).sort(),["epoch","key_id","sha256"]);
  assert.equal(sha(readFileSync(output)),fields.sha256);
  return {path,key_env,...fields};
};
const init = (id,key,...args) => pin(id+".json",key,"init","--tenant","sandbox","--project","studio",
  "--region","test","--key-id",id,"--key-env",key,...args);
const rotate = (from,id,key,path=id+".json") => pin(path,key,"rewrap","--input",join(root,from.path),
  "--sha256",from.sha256,"--key-env",from.key_env,"--new-key-id",id,"--new-key-env",key);
function configure(envelope,extra={}) {
  const settings = structuredClone(team);
  if (envelope) {
    delete settings.tenants[0].key_env;
    settings.tenants[0].envelope = envelope;
  }
  writeFileSync(authFile,JSON.stringify({...settings,...extra}));
}
const children = new Set();
const serveArgs = ["serve","--team",authFile,"--listen","127.0.0.1:0"];
async function serve() {
  const child = spawn(binary,serveArgs,{env,stdio:["ignore","ignore","pipe"]});
  children.add(child);
  let log="";
  child.stderr.on("data",data=>log+=data);
  for(let i=0;i<200 && child.exitCode===null;i++) {
    const match=log.match(/ContextPlay at (http:\/\/127\.0\.0\.1:\d+)\r?\n/);
    if(match) return {child,base:match[1]+"/v1/projects/studio/"};
    await delay(25);
  }
  throw new Error("Startup failed "+log);
}
async function stop({child}) {
  if(child.exitCode===null && child.signalCode===null) {
    const exited=once(child,"exit");
    child.kill();
    await exited;
  }
  children.delete(child);
}
function rejectStartup(pattern) {
  const res=spawnSync(binary,serveArgs,{env,encoding:"utf8",timeout:4000});
  assert.equal(res.signal,null,"invalid configuration reached the listening state");
  assert.notEqual(res.status,0);
  assert.match(res.stderr,pattern);
  for(const name of ["OLD","FIRST","SECOND","THIRD","SIGNER","TOKEN"]) {
    if(env[name]) assert.ok(!res.stderr.includes(env[name]),"key or token was logged");
  }
}
async function api(server,path,body,expected=200,key=randomUUID()) {
  const response=await fetch(server.base+path,{
    method:body===undefined?"GET":"POST",
    headers:{Authorization:"Bearer "+env.TOKEN,"content-type":"application/json","Idempotency-Key":key},
    body:JSON.stringify(body),signal:AbortSignal.timeout(10000),
  });
  const value=await response.json();
  assert.equal(response.status,expected,path+" "+JSON.stringify(value));
  return value;
}
function ciphertext() {
  const id=query("SELECT object_id FROM cp_projects WHERE scope='"+scope+"'");
  return {
    id,object:sha(readFileSync(join(root,"objects",id))),
    receipts:query("SELECT md5(response) FROM cp_requests ORDER BY request_key"),
    jobs:query("SELECT md5(request),md5(result) FROM cp_jobs ORDER BY id"),
  };
}
let started=false;
try {
  run("initdb","-D",cluster,"-U","pilot","-A","trust","--no-locale","-E","UTF8");
  run("pg_ctl","-D",cluster,"-l",join(root,"server.log"),"-o","-k "+root+" -c listen_addresses='' -c shared_buffers=16MB","-w","start");
  started=true;
  configure();
  let service=await serve();
  const draft={instruction:"Write a short title."};
  const saved=await api(service,"drafts",draft,200,"saved");
  const evaluated=await api(service,"evaluations",{draft_id:saved.id});
  assert.equal(evaluated.passed,evaluated.cases);
  assert.equal(query("SELECT count(*) FROM cp_reviews WHERE score ? 'bundle'"),"0");
  const payload={scope:"workflow"};
  const job=await api(service,"jobs",payload,202,"queued");
  await stop(service);
  const before=ciphertext();
  // Simulate an older installation with an extra plaintext field in its
  // review index. Never sign or display that copy, even if it claims a title.
  query("ALTER TABLE cp_reviews DROP CONSTRAINT IF EXISTS cp_review_metadata_only;"+
    "UPDATE cp_reviews SET score=score||jsonb_build_object('bundle','untrusted copy');"+
    "DELETE FROM cp_schema_migrations");
  assert.equal(epoch(),"0");
  // Model an installation created before the key binding tables existed.
  query("DELETE FROM cp_team_key_bindings; DELETE FROM cp_team_key_material");
  const bad=init("unrelated","FRESH");
  configure(bad);
  rejectStartup(/authenticate existing/i);
  assert.equal(epoch(),"");
  assert.deepEqual(ciphertext(),before);
  const a=init("wrap1","FIRST","--import-key-env","OLD");
  configure(a);
  service=await serve();
  assert.equal(epoch(),"1");
  assert.equal(query("SELECT count(*) FROM cp_reviews WHERE score ? 'bundle'"),"0");
  const pending=(await api(service,"workspace")).pending_reviews;
  assert.deepEqual(pending.find(x=>x.evidence_id===evaluated.id).bundle,evaluated.bundle);
  assert.deepEqual(await api(service,"drafts",draft,200,"saved"),saved);
  const workerArgs=["worker","--team",authFile,"--once"];
  const b=rotate(a,"wrap2","SECOND");
  configure(b);
  rejectStartup(/stop.*process|in use/i);
  assert.equal(epoch(),"1");
  assert.deepEqual(ciphertext(),before);
  // Drop the long-lived guard while the old API is idle. New connections
  // from that process must be refused even once the replacement starts.
  const stale=service;
  assert.equal(query("SELECT pg_terminate_backend(pid,3000) FROM pg_locks WHERE locktype='advisory' AND mode='ShareLock'"),"t");
  const legacy=env.OLD;
  delete env.OLD;
  service=await serve();
  assert.equal(epoch(),"2");
  assert.equal((await api(stale,"workspace",undefined,500)).code,"STORAGE_ERROR");
  await stop(stale);
  assert.deepEqual(ciphertext(),before);
  assert.deepEqual(await api(service,"jobs",payload,202,"queued"),job);
  run(binary,...workerArgs);
  const completed=await api(service,"jobs/"+job.id);
  assert.equal(completed.state,"complete");
  await stop(service);
  const after=ciphertext();
  configure();
  env.OLD=legacy;
  rejectStartup(/downgrade/i);
  delete env.OLD;
  configure(a);
  rejectStartup(/Invalid team key envelope rotation/);
  configure(b);
  const signer=env.SIGNER;
  env.SIGNER=env.FIRST;
  rejectStartup(/purpose/i);
  env.SIGNER=signer;
  env.OLD_SIGNER=signer;
  const wrongRole=rotate(b,"signer","OLD_SIGNER");
  configure(wrongRole);
  env.SIGNER=random();
  rejectStartup(/purpose/i);
  env.SIGNER=signer;
  const c=rotate(b,"wrap3","THIRD");
  const repeated=rotate(b,"wrap4","FIRST");
  configure(repeated);
  rejectStartup(/version or wrapping key has already been used/);
  configure({...c,sha256:"0".repeat(64)});
  rejectStartup(/envelope digest mismatch/);
  configure(c,{region:"elsewhere"});
  rejectStartup(/envelope context mismatch/);
  assert.equal(epoch(),"2");
  assert.deepEqual(ciphertext(),after);
  delete env.FIRST;
  configure(c);
  delete env.SECOND;
  service=await serve();
  assert.equal(epoch(),"3");
  assert.deepEqual(ciphertext(),after);
  assert.deepEqual(await api(service,"jobs/"+job.id),completed);
  assert.equal((await api(service,"workspace")).channel.generation,1);
  await stop(service);
  assert.equal(query("SELECT count(*) FROM cp_team_key_history"),"3");
  // A second tenant with an existing legacy key may be accessible in
  // multiple legacy projects, but cannot import one DEK into both.
  env.OLD=random();
  const secondary=structuredClone(team.tenants[0]);
  secondary.name="legacy";
  configure(null,{tenants:[secondary]});
  service=await serve();
  await stop(service);
  env.CONTEXTPLAY_CONFIG=join(root,"other.yaml");
  writeFileSync(env.CONTEXTPLAY_CONFIG,readFileSync("config.yaml","utf8")
    .replace("project: studio","project: other")
    .replace("research: workflows/", "research: "+process.cwd()+"/workflows/")
    .replace("web_dir: web/dist","web_dir: "+process.cwd()+"/web/dist")
    .replace("pythonpath: sdk/python","pythonpath: "+process.cwd()+"/sdk/python")
    .replace("executable: .venv/", "executable: "+process.cwd()+"/.venv/"));
  service=await serve();
  await stop(service);
  delete env.CONTEXTPLAY_CONFIG;
  assert.equal(query("SELECT count(*) FROM cp_team_key_bindings WHERE scope::json->>0='legacy'"),"2");
  secondary.envelope=pin("shared.json","FRESH","init","--tenant","legacy","--project","studio",
    "--region","test","--key-id","shared","--key-env","FRESH","--import-key-env","OLD");
  delete secondary.key_env;
  configure(null,{tenants:[secondary]});
  rejectStartup(/bound to another project/);
  console.log("Envelope rotation passed · legacy import, live lock, ciphertext stability, queue recovery, retired keys and pins");
} finally {
  for(const child of children) await stop({child});
  if(!started) console.error(readFileSync(join(root,"server.log"),"utf8"));
  if(started) run("pg_ctl","-D",cluster,"-m","immediate","-w","stop");
  rmSync(root,{recursive:true,force:true});
}

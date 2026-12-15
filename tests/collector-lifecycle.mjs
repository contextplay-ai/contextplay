// Authenticated POST disconnect, delayed final authority read and recovery.
import assert from "node:assert/strict";
import {execFileSync, spawn} from "node:child_process";
import {createHmac,randomBytes,randomUUID} from "node:crypto";
import {once} from "node:events";
import {existsSync,closeSync,constants,cpSync,mkdtempSync,openSync,readFileSync,renameSync,rmSync,writeFileSync} from "node:fs";
import {join} from "node:path";
import {setTimeout as wait} from "node:timers/promises";

const root=mkdtempSync("/tmp/cp-intake-lifecycle-");
const pg=join(root,"db"), settings=join(root,"team.yaml"), grants=join(root,"grants.yaml");
const key=()=>randomBytes(32).toString("base64");
const env={PATH:process.env.PATH,HOME:root,LC_ALL:"C",TMPDIR:root,PGHOST:root,PGUSER:"pilot",PGDATABASE:"postgres",
  CONTEXTPLAY_BACKUP_KEY:key(),CONTEXTPLAY_DELETION_KEY:key(),SIGNING:key(),MEMBER:key(),DATAKEY:key()};
const authority=randomUUID();
const run=(bin,...args)=>execFileSync(bin,args,{env,encoding:"utf8",timeout:30000,stdio:"pipe"}).trim();
const sql=(q,database="postgres")=>run("psql","-XAtq","-v","ON_ERROR_STOP=1","-d",database,"-c",q);
const recovery=(mode,db,...args)=>execFileSync(".venv/bin/python",
  ["scripts/team-backup.py",mode,"--authority",authority,...args],
  {env:{...env,PGDATABASE:db},stdio:"pipe",encoding:"utf8",timeout:60000}).trim();
const volume=join(root,"objects");
const snapshot=name=>recovery("snapshot","postgres","--objects",volume,"--backup",join(root,name));
const anchor=join(root,"current.json");
const restore=(name,db,hash)=>recovery("restore",db,"--backup",join(root,name),"--objects",join(root,"objects-"+name),
  "--checkpoint",anchor,"--expected-checkpoint-digest",hash,"--team",settings);
const rule=JSON.stringify({grants:[{tenant:"sandbox",actors:["author"],region:"local",project:"studio",
  workflow:"@slides",expires_at:Math.floor(Date.now()/1000)+600}]});
const config={database_env:"DB",signing_key_env:"SIGNING",objects:volume,region:"local",source_grants:"grants.yaml",
  manifest_seconds:120,review_seconds:120,lease_seconds:30,poll_ms:100,
  tenants:[{name:"sandbox",key_env:"DATAKEY",members:[{actor:"author",token_env:"MEMBER",roles:["viewer","operator","collector"]}]}],
  collector:{enabled:true,per_tenant:1,batches_per_minute:1}};
let child,url,active=false;
async function eventually(check){
  for(let i=0;i<250;i++){
    const value=check();
    if(value)return value;
    await wait(15);
  }
  assert.fail("Expected database or service signal did not arrive");
}
async function stop(){
  if(child && child.exitCode===null && child.signalCode===null){
    const exit=once(child,"exit");
    child.kill();
    await exit;
  }
}
async function launch(database,objects,enabled=true){
  const team={...config,objects};
  if(!enabled)delete team.collector;
  writeFileSync(settings,JSON.stringify(team));
  child=spawn("target/debug/contextplay",["serve","--team",settings,"--listen","127.0.0.1:0"],
    {env:{...env,DB:"host="+root+" user=pilot dbname="+database},stdio:["ignore","ignore","pipe"]});
  let log="";
  child.stderr.on("data",chunk=>log+=chunk);
  url=await eventually(()=>log.match(/http:\/\/127\.0\.0\.1:\d+/)?.[0]);
}
const batch=JSON.stringify({events:[{id:"retained-1",invocation:{run_id:"r",step:"title",path:"slides/title",
  attempt:1,turn:1,format:1,status:"complete",fidelity:"metadata",boundary:"client_request"}}]});
async function upload(id,signal){
  const response=await fetch(url+"/v1/projects/studio/events:batch",{method:"POST",body:batch,signal:signal??AbortSignal.timeout(12000),
    headers:{authorization:"Bearer "+env.MEMBER,"content-type":"application/json","idempotency-key":id}});
  const body=await response.json();
  return {status:response.status,code:body.code,accepted:body.accepted};
}
const trigger=()=>sql(`CREATE FUNCTION hold_commit() RETURNS trigger LANGUAGE plpgsql AS $$
  BEGIN PERFORM pg_sleep(1); RETURN NEW; END; $$;
  CREATE TRIGGER hold_commit BEFORE INSERT ON cp_outbox FOR EACH ROW EXECUTE FUNCTION hold_commit()`);
const writing=()=>eventually(()=>sql("SELECT count(*) FROM pg_stat_activity WHERE wait_event='PgSleep'")==="1");
const counts=()=>sql(`SELECT (SELECT count(*) FROM cp_requests),(SELECT count(*) FROM cp_outbox),
  (SELECT coalesce(sum(batches),0) FROM cp_intake_buckets),(SELECT count(*) FROM cp_snapshot_objects WHERE has_scratch)`);
function canonical(v){
  if(Array.isArray(v))return "["+v.map(canonical).join(",")+"]";
  if(v && typeof v==="object")return "{"+Object.keys(v).sort().map(k=>JSON.stringify(k)+":"+canonical(v[k])).join(",")+"}";
  return JSON.stringify(v);
}
try{
  run("initdb","-U","pilot","-D",pg,"-A","trust","--no-locale","-E","UTF8");
  run("pg_ctl","-D",pg,"-l",join(root,"log"),"-o","-k "+root+" -c listen_addresses='' -c shared_buffers=16MB","-w","start");
  active=true;
  writeFileSync(grants,rule);
  await launch("postgres",volume,false);
  await stop();
  snapshot("legacy");
  await launch("postgres",volume);
  trigger();
  // Gate the last source check after the transactional outbox insertion.
  const delayed=upload(randomUUID());
  await writing();
  run("mkfifo",grants+".pending");
  renameSync(grants+".pending",grants);
  const fd=await eventually(()=>{
    try{return openSync(grants,constants.O_WRONLY|constants.O_NONBLOCK);}
    catch(error){if(error.code!=="ENXIO")throw error;return null;}
  });
  writeFileSync(grants+".normal",rule);
  renameSync(grants+".normal",grants);
  // The server must refuse the upload and release its lock while the
  // underlying filesystem read is still incomplete.
  const denied=await Promise.race([delayed,wait(3500).then(()=>null)]);
  try {
    assert.ok(denied,"The authority read did not time out");
    assert.equal(denied.code,"SOURCE_DENIED");
    assert.equal(sql("SELECT 1 FROM cp_projects FOR UPDATE NOWAIT"),"1");
  } finally {
    writeFileSync(fd,rule);
    closeSync(fd);
  }

  assert.equal(counts(),"0|0|0|0");

  // Disconnect during a fully delivered upload. Keep the slot until the
  // transaction resolves and retry exactly the original key.
  const id=randomUUID();
  const controller=new AbortController();
  const disconnected=upload(id,controller.signal);
  await writing();
  controller.abort();
  await assert.rejects(disconnected,{name:"AbortError"});
  assert.equal((await upload(randomUUID())).code,"COLLECTOR_BUSY");
  await eventually(()=>counts()==="1|1|1|0");
  assert.equal((await upload(id)).accepted,1);
  assert.equal((await upload(randomUUID())).code,"COLLECTOR_QUOTA");
  assert.equal(counts(),"1|1|1|0");
  await stop();
  sql("DROP TRIGGER hold_commit ON cp_outbox; DROP FUNCTION hold_commit()");
  snapshot("clean");
  // Preserve the archive pointer and receipts but change just the live debit.
  sql("UPDATE cp_intake_buckets SET bytes=bytes+1");
  snapshot("matching");
  const hash=recovery("checkpoint","postgres","--checkpoint",anchor);
  const independent=JSON.parse(readFileSync(anchor)).body;
  assert.equal(independent.format,3);
  assert.equal(independent.intake.length,1);
  sql("CREATE DATABASE refused");
  for(const name of ["legacy","clean"]){
    assert.throws(()=>restore(name,"refused",hash),/Current collector checkpoint differs/);
  }
  cpSync(join(root,"clean"),join(root,"stale"),{recursive:true});
  const inventory=join(root,"stale","inventory.json");
  const body=JSON.parse(readFileSync(inventory)).body;
  assert.equal(body.format,4);
  body.intake=independent.intake;
  const mac=createHmac("sha256",Buffer.from(env.CONTEXTPLAY_BACKUP_KEY,"base64"))
    .update("contextplay.team-backup.v4\0").update(canonical(body)).digest("hex");
  writeFileSync(inventory,canonical({body,mac}));
  assert.throws(()=>restore("stale","refused",hash),/Restored collector history/);
  assert.equal(sql("SELECT count(*) FROM pg_tables WHERE schemaname='public'","refused"),"0");
  sql("CREATE DATABASE recovered");
  restore("matching","recovered",hash);
  await launch("recovered",join(root,"objects-matching"));
  assert.equal((await upload(id)).accepted,1);
  assert.equal((await upload(randomUUID())).code,"COLLECTOR_QUOTA");
  assert.equal(sql("SELECT sum(batches) FROM cp_intake_buckets","recovered"),"1");
  console.log("Collector lifecycle passed · delayed grant, disconnected receipt, legacy refusal and anchored restore");
} finally {
  await stop();
  if(!active&&existsSync(join(root,"log"))) console.error(readFileSync(join(root,"log"),"utf8"));
  if(active)run("pg_ctl","-D",pg,"-m","fast","-w","stop");
  rmSync(root,{recursive:true,force:true});
}

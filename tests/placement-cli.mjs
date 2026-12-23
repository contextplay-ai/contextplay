// Sign routes independently of the service. Never give a listener the signing seed.
import assert from "node:assert/strict";
import {spawn,spawnSync} from "node:child_process";
import {createHash, randomBytes} from "node:crypto";
import {once} from "node:events";
import {existsSync,mkdtempSync,readFileSync,realpathSync,rmSync,writeFileSync} from "node:fs";
import {join} from "node:path";
import {setTimeout as sleep} from "node:timers/promises";

const root=realpathSync(mkdtempSync("/tmp/cp-placement-cli-"));
const cluster=join(root,"db");
const key=()=>randomBytes(32).toString("base64");
const base={PATH:process.env.PATH,HOME:root,TMPDIR:root,LC_ALL:"C"};
const env={...base,DB:"host="+root+" user=pilot dbname=postgres",SIGNER:key(),A:key(),B:key(),KA:key(),KB:key()};
const signer={...base,CONTEXTPLAY_PLACEMENT_SEED:key()};
const bin="target/debug/contextplay";
const script="scripts/team_placement.py";
const services=[];
function run(cmd,args,environment=base,refusal){
  const result=spawnSync(cmd,args,{env:environment,timeout:30000,encoding:"utf8"});
  assert.equal(result.error,undefined);
  if(!refusal) assert.equal(result.status,0,result.stderr);
  else {
    assert.ok(result.status>0,"Unsafe operation accepted");
    assert.match(result.stderr,refusal);
  }
  return result.stdout;
}
function write(name,value){
  const path=join(root,name);
  writeFileSync(path,JSON.stringify(value));
  return path;
}
const tenant=(name,token)=>({name,key_env:"K"+token,members:[{actor:"tester",token_env:token,roles:["viewer","operator","payload","editor"]}]});
const tenants=[tenant("alpha","A"),tenant("beta","B")];
const authority="lab";
const region="local";
let public_key;
function issue(name,cell,state,previous,refusal,extra={}){
  const old=previous?JSON.parse(readFileSync(join(root,previous))):[];
  const requests=tenants.map(({name:tenant},i)=>({tenant,authority,region,cell,state,project:"studio",
    lifetime_seconds:900,legal_regions:[region],previous_sha256:old[i]?
      createHash("sha256").update(Buffer.from(old[i].payload,"base64")).digest("hex"):null,...extra}));
  const input=write("request.yaml",requests);
  run(".venv/bin/python",[script,"--output",join(root,name),"--requests",input,
    ...(previous?["--previous",join(root,previous)]:[])],signer,refusal);
}
function apply(routes,cell){
  const path=write(cell+".yaml",{region,tenants,database_env:"DB",signing_key_env:"SIGNER",
    placement:{public_key,authority,cell,routes},collector:{enabled:true,split:true},
    objects:"objects",manifest_seconds:60,review_seconds:60,lease_seconds:30,poll_ms:100});
  const result=JSON.parse(run(bin,["placement","--team",path],env));
  assert.equal(result.routes.length,2);
  return path;
}
async function start(path,mode){
  const child=spawn(bin,[mode,"--team",path,"--listen","127.0.0.1:0"],{env,stdio:["ignore","ignore","pipe"]});
  services.push(child);
  let log="";
  child.stderr.on("data",chunk=>{log+=chunk;});
  for(let attempt=0;attempt<500;attempt++){
    const match=log.match(/http:\/\/127\.0\.0\.1:\d+/);
    if(match)return match[0];
    if(child.exitCode!==null)break;
    await sleep(20);
  }
  assert.fail(log);
}
const cells={};
async function open(path,cell){
  cells[cell]={api:await start(path,"serve"),collector:await start(path,"collect")};
}
function route(routes,overrides={}){
  return write("routing.yaml",{tenant:"alpha",region,authority,public_key,routes,cells,...overrides});
}
function cli(policy,command=["workspace"],refusal,token=env.A){
  const output=run(bin,["--routing",policy,...command],{...base,CONTEXTPLAY_TOKEN:token},refusal);
  return refusal?undefined:JSON.parse(output);
}
let running=false;
try {
  run("initdb",["-D",cluster,"-U","pilot","--no-locale","-A","trust","-E","UTF8"]);
  run("pg_ctl",["-D",cluster,"-l",join(root,"postgres.log"),"-o","-k "+root+" -c listen_addresses='' -c shared_buffers=16MB","-w","start"]);
  running=true;
  const pub=join(root,"public");
  run(".venv/bin/python",[script,"--public-key","--output",pub],signer);
  public_key=readFileSync(pub,"utf8").trim();
  issue("first","one","active");
  const malformed=join(root,"request.yaml");
  writeFileSync(malformed,readFileSync(malformed,"utf8").replace('"cell":"one"','"cell":"other","cell":"one"'));
  const refused=join(root,"refused");
  run(".venv/bin/python",[script,"--output",refused,"--requests",malformed],signer,/unique explicit/);
  assert.equal(existsSync(refused),false);
  issue("error","two","active","first",/reviewed predecessor/);
  issue("error","one","frozen","first",/reviewed predecessor/,{previous_sha256:"0".repeat(64)});
  issue("error","one","active",null,/legal region list/,{legal_regions:["foreign"]});
  issue("error","one","active",null,/lifetime_seconds\s+Input should be less than or equal to 86400/,{lifetime_seconds:86401});
  await open(apply("first","one"),"one");
  const initial=cli(route("first"));
  assert.equal(initial.channel.generation,1);
  cli(route("first"),["workspace"],/PLACEMENT_UNAVAILABLE/,env.B);
  cli(route("first",{region:"foreign"}),["workspace"],/No signed placement route matches/);
  cli(route("first",{cells:{two:cells.one}}),["workspace"],/No local endpoint for the signed placement cell/);
  cli(route("first",{cells:{one:{api:"http://example.invalid"}}}),["workspace"],/requires HTTPS or loopback/);
  const records=JSON.parse(readFileSync(join(root,"first")));
  write("duplicate",[...records,records[0]]);
  cli(route("duplicate"),["workspace"],/Ambiguous signed placement route/);
  records[0].payload=records[1].payload;
  write("bad",records);
  cli(route("bad"),["workspace"],/Invalid placement signature/);
  const observation=write("event.json",{events:[{format:1,id:"event1",run_id:"run1",invocation_id:"call",
    attempt:0,framework:"langgraph",kind:"agent",boundary:"framework_hook",fidelity:"metadata",
    path:["analysis"],status:"complete"}]});
  const capture=["--key","fixed","platform","submit","research","observations",observation];
  cli(route("first",{cells:{one:{api:cells.one.api}}}),capture,/No local collector endpoint/);
  const receipt=cli(route("first"),capture);
  assert.equal(receipt.accepted,1);
  issue("frozen","one","frozen","first");
  apply("frozen","one");
  cli(route("frozen"),["workspace"],/route is not active/);
  cli(route("first"),capture,/PLACEMENT_UNAVAILABLE/);
  issue("next","two","active","frozen");
  await open(apply("next","two"),"two");
  assert.deepEqual(cli(route("next"),capture),receipt);
  assert.deepEqual(cli(route("next")).channel,initial.channel);
  cli(route("next",{cells:{two:cells.one}}),["workspace"],/PLACEMENT_UNAVAILABLE/);
  console.log("Placement CLI passed · offline signer, verified destination, credential binding and capture replay across handoff");
} finally {
  for(const child of services){
    if(child.exitCode===null && child.signalCode===null){
      const done=once(child,"exit"); child.kill(); await done;
    }
  }
  if(running)run("pg_ctl",["-D",cluster,"-m","fast","-w","stop"]);
  rmSync(root,{recursive:true,force:true});
}

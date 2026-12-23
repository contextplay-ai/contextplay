// Real PostgreSQL resolutions and revocations across two independent signing keys.
import assert from "node:assert/strict";
import {execFileSync,spawn} from "node:child_process";
import {randomBytes,randomUUID,createPrivateKey,createPublicKey} from "node:crypto";
import {mkdtempSync,readFileSync,writeFileSync,rmSync} from "node:fs";
import {join} from "node:path";
import {once} from "node:events";
import {setTimeout as delay} from "node:timers/promises";
import {renderPlatformRequest,SigningTrust,ManifestCache,PlatformAuthority,Delivery,Lab,binding} from "../sdk/typescript/dist/index.js";
import {serviceOrigin} from './remote/ready.mjs';

const root=mkdtempSync("/tmp/cp-rotation-"), cluster=join(root,"db"), auth=join(root,"team.yaml");
const random=()=>randomBytes(32).toString("base64");
const author=random(), reviewer=random();
const env={...process.env,CONTEXTPLAY_DB_URL:"host="+root+" user=contextplay dbname=postgres",
  CONTEXTPLAY_SANDBOX_KEY:random(),CONTEXTPLAY_AUTHOR_TOKEN:author,CONTEXTPLAY_REVIEWER_TOKEN:reviewer};
delete env.CONTEXTPLAY_URL;
delete env.CONTEXTPLAY_CONFIG;
const cli=(cmd,...args)=>execFileSync(cmd,args,{env,stdio:["ignore","pipe","inherit"]});
const base="platform/workflows/research";
let live=false,server,url;

async function request(path,body,id=randomUUID(),token=author) {
  const headers={Authorization:"Bearer "+token,"content-type":"application/json","Idempotency-Key":id};
  if(body?.expected_generation!==undefined) headers["If-Match"]=String(body.expected_generation);
  const response=await fetch(url+"/v1/projects/studio/"+path,{
    method:body?"POST":"GET",headers,body:JSON.stringify(body),signal:AbortSignal.timeout(10000)
  });
  const data=await response.json();
  assert.equal(response.status,200,path+" "+JSON.stringify(data));
  return data;
}
async function stop() {
  if(server?.exitCode===null && !server.killed){const done=once(server,"exit");server.kill();await done;}
}
async function issue(name,epoch,ttl) {
  await stop();
  const seed=randomBytes(32);
  env.CONTEXTPLAY_SIGNING_KEY=seed.toString("base64");
  // Derive trust independently from the temporary operator's seed, never from the response.
  const privateKey=createPrivateKey({format:"der",type:"pkcs8",
    key:Buffer.concat([Buffer.from("302e020100300506032b657004220420","hex"),seed])});
  const key=createPublicKey(privateKey).export({format:"der",type:"spki"}).subarray(-32).toString("base64");
  const settings=readFileSync("team.example.yaml","utf8").replace("manifest_seconds: 300","manifest_seconds: "+ttl);
  writeFileSync(auth,`signing_key_id: ${name}\nsigning_epoch: ${epoch}\n`+settings);
  let log="";
  server=spawn("target/debug/contextplay",["serve","--team",auth,"--listen","127.0.0.1:0"],
    {env,stdio:["ignore","ignore","pipe"]});
  server.stderr.on("data",b=>log+=b);
  for(let i=0;i<200&&!serviceOrigin(log)&&server.exitCode===null;i++)await delay(40);
  url=serviceOrigin(log);
  assert.ok(url,log);
  await request("workspace");
  const manifest=await request("channels/production/manifest");
  const pin=await request(base+"/resolve",{environment:"production",cohort_key:"group-1"},name+"-pin");
  for(const {payload} of [manifest,pin.attestation]){
    assert.equal(payload.format,2);
    assert.equal(payload.key_id,name);
    assert.equal(payload.epoch,epoch);
  }
  return {key,manifest,pin};
}

try {
  cli("initdb","-U","contextplay","-D",cluster,"-A","trust","--no-locale","-E","UTF8");
  cli("pg_ctl","-D",cluster,"-l",join(root,"postgres.log"),"-o","-k "+root+" -c listen_addresses='' -c shared_buffers=16MB","-w","start");
  live=true;
  const a=await issue("alpha",1,300);
  const workflow=await request(base);
  const b=await issue("beta",2,90);
  assert.deepEqual(await request(base+"/resolve",{environment:"production",cohort_key:"group-1"},"alpha-pin"),a.pin);
  const feed=cursor=>request("invalidations/research?cursor="+cursor);
  const beforeRevocation=await feed("0");
  const trust=new SigningTrust(1,{alpha:a.key});
  const scope={tenant:"sandbox",project:"studio",channel:"production"};
  const cache=new ManifestCache(scope,trust);
  const authority=new PlatformAuthority({...scope,workflow:"research",environment:"production",
    workflowDigest:workflow.discovery.workflow_digest,cohortKey:"group-1"},trust);
  cache.refresh(a.manifest);
  authority.install(a.pin);
  assert.ok(cache.resolve(a.manifest.payload.issued_at));
  assert.ok(authority.resolve(a.pin.attestation.payload.issued_at));
  for(const now of [NaN,a.manifest.payload.issued_at-1,a.manifest.payload.expires_at]) {
    assert.throws(()=>cache.resolve(now));
  }
  for(const now of [NaN,a.pin.attestation.payload.issued_at-1,a.pin.attestation.payload.expires_at]) {
    assert.throws(()=>authority.resolve(now));
  }
  assert.throws(()=>cache.refresh(b.manifest));
  assert.throws(()=>new ManifestCache(scope,a.key).refresh(a.manifest));
  const overlap={alpha:a.key,beta:b.key};
  trust.rotate(2,overlap);
  delete overlap.alpha;
  // A newer authority can shorten a lease in the same generation during overlap.
  const advancing=new ManifestCache(scope,trust);
  const advancingPlatform=new PlatformAuthority(authority.scope,trust);
  advancing.refresh(a.manifest);
  advancingPlatform.install(a.pin);
  assert.equal(advancing.refresh(b.manifest).key_id,"beta");
  assert.equal(advancingPlatform.install(b.pin).export().payload.key_id,"beta");
  assert.throws(()=>advancing.refresh(a.manifest),/regressed/);
  assert.throws(()=>advancingPlatform.install(a.pin),/regressed/);
  const forged=structuredClone(a.manifest);
  forged.payload.key_id="beta";
  assert.throws(()=>cache.refresh(forged),/signature/);
  assert.throws(()=>trust.rotate(3,{alpha:b.key}));
  assert.throws(()=>trust.rotate(2,{}));
  const lab=new Lab(new Delivery(async()=>{}),cache);
  let calls=0;
  await lab.run(run=>authority.run(async platform=>{
    run.render(binding,{topic:"Risk",audience:"Team"});
    platform.render(workflow.manifest,"research","gather",{entry:{query:"storage"}});
    trust.rotate(3,{beta:b.key});
    await assert.rejects(lab.wrap({async generate(){calls++;}}).generate({}),/retired/);
    assert.equal(calls,0);
    assert.throws(()=>lab.run(()=>{}),/retired/);
    assert.throws(()=>run.render(binding,{topic:"Risk",audience:"Team"}),/retired/);
    assert.throws(()=>authority.run(()=>{}),/retired/);
    assert.throws(()=>renderPlatformRequest(workflow.manifest,platform.pin,"research","gather",{entry:{query:"storage"}}),/retired/);
    assert.throws(()=>platform.render(workflow.manifest,"research","gather",{entry:{query:"storage"}}),/retired/);
  }));
  assert.throws(()=>cache.resolve(),/retired/);
  assert.throws(()=>authority.resolve(),/retired/);
  assert.throws(()=>trust.rotate(4,{renamed:a.key}));
  assert.throws(()=>trust.rotate(4,{alpha:a.key}));
  assert.equal(cache.refresh(b.manifest).key_id,"beta");
  const renewed=await authority.syncInvalidations(async()=>({items:[],next_cursor:"0",more:false}),async()=>b.pin);
  assert.equal(renewed.export().payload.key_id,"beta");
  const key=random(), nodePath=join(root,"node.pin"), pyPath=join(root,"python.pin");
  const slidePath=join(root,"slides.pin");
  const slideReceipt=await cache.saveSnapshot(slidePath,key);
  const coldCache=await ManifestCache.fromSnapshot(scope,trust,slidePath,key,slideReceipt);
  assert.deepEqual(coldCache.resolve(),cache.resolve());
  await assert.rejects(PlatformAuthority.fromSnapshot(authority.scope,trust,slidePath,key,slideReceipt,feed));
  const receipt=await authority.saveSnapshot(nodePath,key);
  const restored=await PlatformAuthority.fromSnapshot(authority.scope,trust,nodePath,key,receipt,feed);
  assert.deepEqual(restored.resolve().export(),renewed.export());
  await assert.rejects(PlatformAuthority.fromSnapshot({...authority.scope,tenant:"second"},trust,nodePath,key,receipt,feed));
  await assert.rejects(PlatformAuthority.fromSnapshot(authority.scope,trust,nodePath,key,"0".repeat(64),feed));
  await assert.rejects(PlatformAuthority.fromSnapshot(authority.scope,new SigningTrust(4,{beta:b.key}),nodePath,key,receipt,feed),/trust/);
  assert.throws(()=>authority.accept(a.pin));
  assert.throws(()=>cache.refresh(a.manifest));
  const revocation=await request(base+"/revoke",{environment:"production",expected_generation:0,
    version:b.pin.version,reason:"Synthetic rotation drill"},randomUUID(),reviewer);
  const notices=await request("invalidations/research");
  await assert.rejects(PlatformAuthority.fromSnapshot(authority.scope,trust,nodePath,key,receipt,feed),/fresh lease/);
  await assert.rejects(authority.syncInvalidations(async()=>notices,async()=>{throw new Error("no replacement");}),/no replacement/);
  assert.throws(()=>authority.resolve(),/revoked/);
  await assert.rejects(authority.saveSnapshot(nodePath,key),/revoked/);
  restored.observeRevocation(revocation);
  assert.throws(()=>restored.resolve(),/revoked/);
  authority.observeRevocation(revocation);
  trust.rotate(4,{beta:b.key});
  assert.throws(()=>authority.install(b.pin),/revoked/);
  trust.rotate(5,{});
  assert.throws(()=>cache.resolve(),/retired/);
  const pyReceipt=execFileSync(".venv/bin/python",["sdk/python/tests/key_rotation.py"],{
    input:JSON.stringify({a,b,workflow,notices,beforeRevocation,revocation,key,nodePath,pyPath,receipt,slidePath,slideReceipt}),
    encoding:"utf8",stdio:["pipe","pipe","inherit"]
  }).trim();
  const cold=await PlatformAuthority.fromSnapshot(authority.scope,new SigningTrust(3,{beta:b.key}),pyPath,key,pyReceipt,async()=>beforeRevocation);
  assert.deepEqual(cold.resolve().export(),renewed.export());
  await assert.rejects(PlatformAuthority.fromSnapshot(authority.scope,new SigningTrust(3,{beta:b.key}),pyPath,key,pyReceipt,feed),/fresh lease/);
  cold.observeRevocation(revocation);
  assert.throws(()=>cold.resolve(),/revoked/);
  console.log("Signing rotation passed · Rust/PostgreSQL, Python and Node, nested pins, emergency retirement and revocations");
} finally {
  await stop();
  if(live)cli("pg_ctl","-D",cluster,"-m","fast","-w","stop");
  rmSync(root,{recursive:true,force:true});
}

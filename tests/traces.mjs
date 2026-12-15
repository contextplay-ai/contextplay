// Cross-runtime collector probe against two live project snapshots on a private socket.
import assert from "node:assert/strict";
import {execFileSync,spawn} from "node:child_process";
import {randomBytes,randomUUID} from "node:crypto";
import {once} from "node:events";
import {mkdtempSync,readFileSync,writeFileSync,rmSync} from "node:fs";
import {join} from "node:path";
import {setTimeout as delay} from "node:timers/promises";
import {Delivery,httpSink,StreamObserver} from "../sdk/typescript/dist/index.js";
import {pushChecks} from "./push.mjs";
import {serviceOrigin} from './remote/ready.mjs';

const dir=mkdtempSync("/tmp/cp-traces-"), cluster=join(dir,"pg"), auth=join(dir,"team.yaml");
const key=()=>randomBytes(32).toString("base64");
const bin="target/debug/contextplay";
const env={...process.env,CONTEXTPLAY_DB_URL:"host="+dir+" user=contextplay dbname=postgres",
  CONTEXTPLAY_SIGNING_KEY:key(),CONTEXTPLAY_SANDBOX_KEY:key(),OTHER_KEY:key(),TMPDIR:dir,
  CONTEXTPLAY_AUTHOR_TOKEN:key(),CONTEXTPLAY_REVIEWER_TOKEN:key(),COLLECTOR:key(),VIEWER:key(),OTHER:key()};
delete env.CONTEXTPLAY_URL;
delete env.CONTEXTPLAY_CONFIG;
delete env.CONTEXTPLAY_TOKEN;
const run=(cmd,...args)=>execFileSync(cmd,args,{env,encoding:"utf8",timeout:30000});
writeFileSync(auth,"objectives: {enabled: true}\n"+readFileSync("team.example.yaml","utf8")+
  "      - {actor: writer, token_env: COLLECTOR, roles: [collector]}\n"+
  "      - {actor: reader, token_env: VIEWER, roles: [viewer, operator]}\n"+
  "  - name: second\n    key_env: OTHER_KEY\n    members:\n"+
  "      - {actor: writer, token_env: OTHER, roles: [collector, viewer]}\n");
let live=false, server, base;
async function api(token,path,body,status=200){
  const response=await fetch(base+path,{method:body?"POST":"GET",body:JSON.stringify(body),
    headers:{authorization:"Bearer "+token,"content-type":"application/json","idempotency-key":randomUUID()},
    signal:AbortSignal.timeout(12000)});
  const data=await response.json();
  assert.equal(response.status,status,path+" "+JSON.stringify(data));
  return data;
}
try {
  run("initdb","-U","contextplay","-D",cluster,"-A","trust","--no-locale","-E","UTF8");
  run("pg_ctl","-D",cluster,"-l",join(dir,"postgres.log"),"-o","-k "+dir+" -c listen_addresses='' -c shared_buffers=16MB","-w","start");
  live=true;
  let log="";
  server=spawn(bin,["serve","--team",auth,"--listen","127.0.0.1:0"],{env,stdio:["ignore","ignore","pipe"]});
  server.stderr.on("data",part=>log+=part);
  for(let i=0;i<200&&!serviceOrigin(log)&&server.exitCode===null;i++)await delay(50);
  const url=serviceOrigin(log);
  assert.ok(url,log);
  base=url+"/v1/projects/studio/platform/workflows/research/";
  const batch="events:batch",path="traces?run=run%2F0",pages="fragments?run=run%2F0";
  await api(env.COLLECTOR,path,undefined,403);
  await api(env.CONTEXTPLAY_AUTHOR_TOKEN,batch,{events:[]},403);
  await api(env.VIEWER,batch,{events:[]},403);
  const vector=JSON.parse(readFileSync("sdk/fixtures/stream.json"));
  const delivery=new Delivery(httpSink(base+batch,env.COLLECTOR,"node-1"));
  const capture=new StreamObserver(delivery,vector.policy,Buffer.from(Array.from({length:32},(_,i)=>i)));
  async function* chunks(){yield "secret";yield "secret";yield "secret";}
  for await(const chunk of capture.stream({run:"run/0",invocation:"title",parents:["outline"]},chunks())) assert.equal(chunk,"secret");
  await delivery.close();
  assert.equal(delivery.metrics().delivered,4);
  const partial=await api(env.VIEWER,path);
  assert.deepEqual(partial.missing_parents,["outline"]);
  const first=await api(env.VIEWER,pages+"&limit=1");
  await api(env.OTHER,path,undefined,404);
  env.ENDPOINT=base+batch;
  run(".venv/bin/python","-c",`
import json, os
from pathlib import Path
from contextplay import Delivery, http_sink
from contextplay.streams import StreamIdentity, StreamObserver, StreamPolicy
delivery=Delivery(http_sink(os.environ["ENDPOINT"], token=os.environ["COLLECTOR"], producer="python-1"))
policy=StreamPolicy(**json.loads(Path("sdk/fixtures/stream.json").read_text())["policy"])
capture=StreamObserver(delivery,policy,bytes(range(32)))
assert list(capture.stream(StreamIdentity("run/0","outline"),iter(["private"]*3)))==["private"]*3
assert delivery.close() and delivery.metrics().get("delivered")==4,delivery.metrics()
`);
  const trace=await api(env.VIEWER,path);
  const counters=await api(env.VIEWER,"../../../operations");
  assert.equal(counters.trace_events,8);
  assert.equal(counters.trace_duplicates,0);
  assert.ok(counters.capture_batches>=2);
  assert.equal(trace.sequence_complete,true);
  assert.equal(trace.event_count,8);
  assert.equal(trace.replay_eligible,false);
  assert.deepEqual(trace.nodes.map(n=>n.id),["outline","title"]);
  assert.ok(trace.nodes.every(n=>n.attempts[0].policy===vector.digest&&!n.attempts[0].response_complete));
  const tail=await api(env.VIEWER,pages+"&cursor="+first.next_cursor);
  assert.equal(tail.revision,first.revision);
  assert.equal(tail.items.length,3);
  const all=await api(env.VIEWER,pages);
  assert.doesNotMatch(JSON.stringify([all,trace]),/secret|private|cursor_key|declared/);
  const duplicate=await api(env.COLLECTOR,batch,{producer:"node-1",events:[first.items[0].event]});
  assert.equal(duplicate.duplicate,1);
  const after=await api(env.VIEWER,"../../../operations");
  assert.equal(after.trace_events,8);
  assert.equal(after.trace_duplicates,1);
  let metrics=after.objectives;
  for(let i=0; i<100 && metrics.local_export.pending; i++){
    await delay(40);
    metrics=(await api(env.VIEWER,"../../../operations")).objectives;
  }
  assert.equal(metrics.trace.success,8);
  assert.equal(metrics.trace.duplicates,1);
  assert.equal(metrics.trace.on_time,8);
  assert.equal(metrics.capture_requests.denied,2);
  assert.equal(metrics.summary.eligible,0);
  const copied={events:all.items.map(r=>r.event)};
  copied.events[0].artifact="hidden/ref";
  await api(env.OTHER,batch,copied);
  await api(env.OTHER,pages+"&cursor="+first.next_cursor,undefined,422);
  assert.equal((await api(env.OTHER,pages)).items[0].event.artifact,null);
  env.CONTEXTPLAY_TOKEN=env.VIEWER;
  const remote=(...args)=>JSON.parse(run(bin,"--remote",url,"platform","trace","research","run/0",...args));
  assert.deepEqual(remote("--revision",String(first.revision)),partial);
  assert.deepEqual(remote("--fragments","--cursor",first.next_cursor),tail);
  const history=JSON.parse(run(bin,"--remote",url,"platform","trace","research","--outcome","complete"));
  assert.equal(history.items.length,1);
  assert.equal(history.items[0].run,"run/0");
  assert.equal(history.items[0].revision,trace.revision);
  assert.deepEqual((await api(env.VIEWER,"traces?outcome=incomplete")).items,[]);
  await pushChecks(api, env, run);
  console.log("Trace collector passed · Python and Node, causal order, remote CLI, role denial, tenant-bound cursors and artifact redaction");
} finally {
  if(server?.exitCode===null&&!server.killed){const done=once(server,"exit");server.kill();await done;}
  if(live)run("pg_ctl","-D",cluster,"-m","fast","-w","stop");
  rmSync(dir,{recursive:true,force:true});
}

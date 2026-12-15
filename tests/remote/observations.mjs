// Run identical application callbacks and verify their persisted graphs on a private team.
import assert from 'node:assert/strict';
import {execFile, execFileSync, spawn} from 'node:child_process';
import {randomBytes, randomUUID} from 'node:crypto';
import {once} from 'node:events';
import {mkdtempSync, readFileSync, rmSync, writeFileSync} from 'node:fs';
import {join, resolve} from 'node:path';
import {promisify} from 'node:util';
import {streamChecks} from './pull-streams.mjs';
import {waitForService} from './ready.mjs';

const run = promisify(execFile);
const classes = resolve(process.argv[2]);
const binary = resolve(process.argv[3] ?? 'target/debug/contextplay');
const previous = process.argv[4] && resolve(process.argv[4]);
const drivers = {
  go:{record:[join(classes,'observe-go')], client:[join(classes,'go')]},
  jvm:{record:['java','-cp',classes,'Observe'], client:['java','-cp',classes,'Driver']},
};
const secret = () => randomBytes(32).toString('base64');
const runID = 'museum.shared-id';
const key = randomUUID();
const root = mkdtempSync('/tmp/cp-observe-');
const env = {PATH:process.env.PATH, LC_ALL:'C', HOME:root, TMPDIR:root,
  DATABASE:'host='+root+' user=contextplay dbname=postgres', SIGNING:secret()};
const config = join(root,'config.yaml'), team = join(root,'team.yaml'), cluster = join(root,'db');
const grantPath = join(root,'grants.json');
const pg = (cmd,...args) => execFileSync(cmd,args,{env,stdio:['ignore','ignore','inherit']});
const tenants = Object.keys(drivers).map(language => {
  const prefix=language.toUpperCase();
  env[prefix+'_KEY']=secret();
  const members = Object.entries({collector:['collector'],reader:['viewer','operator'],
      editor:['viewer','editor','payload']}).map(([actor,roles]) => {
    const token_env=prefix+'_'+actor.toUpperCase();
    env[token_env]=secret();
    return {actor,roles,token_env};
  });
  return {name:language,key_env:prefix+'_KEY',members};
});
function grant(withdraw) {
  writeFileSync(grantPath,JSON.stringify({grants:tenants.flatMap(({name}) =>
    ['research','@slides'].map(workflow=>({tenant:name,project:'studio',workflow,region:'test-local',
      actors:['reader','editor',...(withdraw===name ? [] : ['collector'])],
      expires_at:Math.floor(Date.now()/1000)+1800})))}));
}
const token = (lang, actor) => env[(lang+'_'+actor).toUpperCase()];
let server, origin, started=false;
async function stop() {
  if(server && server.exitCode===null && server.signalCode===null){
    const done=once(server,'exit');
    server.kill();
    await done;
  }
}
async function launch(bin) {
  await stop();
  server=spawn(bin,['--config',config,'serve','--team',team,'--listen','127.0.0.1:0'],
    {env,stdio:['ignore','ignore','pipe']});
  origin=await waitForService(server);
}
async function invoke(lang, actor, method, body='', expected=200, requestKey=key, id=runID) {
  const [cmd,...args] = drivers[lang][method==='record' ? 'record' : 'client'];
  const params=method==='record' ? [origin,id] : [origin,method,id];
  const pending=run(cmd,[...args,...params],{timeout:25000, maxBuffer:2**20,
    env:{PATH:env.PATH,HOME:root,TEST_TOKEN:token(lang,actor),TEST_KEY:requestKey}});
  pending.child.stdin.end(body);
  const {stdout} = await pending;
  assert.ok(!stdout.includes(token(lang,actor)));
  if(method==='record') return stdout.trim();
  const index=stdout.indexOf('\n');
  assert.equal(Number(stdout.slice(0,index).split('\t')[0]),expected,lang+' '+method);
  return JSON.parse(stdout.slice(index+1));
}
async function read(lang, actor, path) {
  const response = await fetch(origin+'/v1/projects/studio/'+path,{
    headers:{authorization:'Bearer '+token(lang,actor)}, signal:AbortSignal.timeout(8000)});
  assert.equal(response.status,200);
  return response.json();
}
function verifyBatch(lang, body) {
  const {events} = JSON.parse(body);
  assert.equal(events.length,5);
  assert.equal(new Set(events.map(event=>event.id)).size,5);
  const fields = new Set(['format','id','run_id','invocation_id','attempt','framework',
    'kind','boundary','fidelity','path','status','parent_id','duration_ms']);
  for (const event of events) {
    assert.ok(Object.keys(event).every(field=>fields.has(field)));
    assert.equal(event.run_id,runID);
    assert.equal(event.framework,lang);
    assert.equal(event.format,1);
    assert.equal(event.fidelity,'metadata');
    assert.equal(event.boundary,event.kind==='provider' ? 'client_request' : 'framework_hook');
    if(event.kind!=='provider') assert.equal(event.attempt,0);
    assert.equal(event.status,event.attempt===1 ? 'error' : 'complete');
  }
  const rootEvent=events.find(event=>event.kind==='agent');
  const lookup=events.find(event=>event.kind==='tool');
  const answer=events.find(event=>event.kind==='model');
  assert.deepEqual(rootEvent.path,['writer']);
  assert.equal(rootEvent.parent_id,undefined);
  assert.deepEqual(lookup.path,['writer','lookup']);
  assert.deepEqual(answer.path,['writer','answer']);
  const attempts=events.filter(event=>event.kind==='provider').sort((a,b)=>a.attempt-b.attempt);
  assert.deepEqual(attempts.map(event=>event.attempt),[1,2]);
  for(const event of [lookup,answer,...attempts]) assert.equal(event.parent_id,rootEvent.invocation_id);
  for(const event of attempts) {
    assert.equal(event.invocation_id,answer.invocation_id);
    assert.deepEqual(event.path,answer.path);
  }
  return {rootEvent,lookup,answer,attempts,events};
}
async function verifyGraph(lang, batch) {
  const graph=await invoke(lang,'reader','observedGraph');
  assert.equal(graph.declared,undefined);
  assert.equal(graph.fidelity,'metadata');
  assert.equal(graph.replay_eligible,false);
  assert.equal(graph.nodes.length,3);
  assert.ok(graph.nodes.every(node=>!node.replay_eligible));
  assert.deepEqual(graph.missing_parents,[]);
  assert.deepEqual(graph.nodes.flatMap(node=>node.events).sort(),batch.events.map(e=>e.id).sort());
  assert.deepEqual(graph.edges.map(edge=>edge.from),Array(2).fill(batch.rootEvent.invocation_id));
  assert.deepEqual(graph.edges.map(edge=>edge.to).sort(),[batch.lookup.invocation_id,batch.answer.invocation_id].sort());
  const answer=graph.nodes.find(node=>node.id===batch.answer.invocation_id);
  assert.equal(answer.correlation,'explicit');
  assert.deepEqual(answer.attempts,batch.attempts.map(({attempt,id})=>({attempt,events:[id]})));
  assert.deepEqual(answer.message_comparison,[]);
  assert.equal((await invoke(lang,'editor','observedGraph')).declared.workflow_id,'research');
  const metrics=await read(lang,'reader','operations');
  assert.deepEqual(metrics.coverage,[{framework:lang,events:5,complete:4,incomplete:1}]);
}
async function exercise(lang) {
  const before=await read(lang,'editor','workspace');
  await invoke(lang,'editor','workflow');
  const body=await invoke(lang,'collector','record');
  const batch=verifyBatch(lang,body);
  const submit=(actor,status,id,payload=body)=>invoke(lang,actor,'observeWorkflow',payload,status,id);
  const first=await submit('collector',200,key);
  assert.equal(first.accepted,5);
  assert.deepEqual(first.coverage,{[lang]:[5,4]});
  const second=await submit('editor',200,randomUUID());
  assert.equal(second.duplicate,5);
  assert.equal(second.accepted,0);
  await submit('reader',403,randomUUID());
  await invoke(lang,'collector','observedGraph','',403);
  const collision=JSON.parse(body);
  collision.events[0].status='cancelled';
  await submit('collector',409,key,JSON.stringify(collision));
  await submit('collector',409,randomUUID(),JSON.stringify(collision));
  const unsafe=JSON.parse(body);
  unsafe.events[0].prompt='synthetic body must be refused';
  const rejection=await submit('collector',422,randomUUID(),JSON.stringify(unsafe));
  assert.ok(!JSON.stringify(rejection).includes(unsafe.events[0].prompt));
  await verifyGraph(lang,batch);
  const after=await read(lang,'editor','workspace');
  for(const field of ['audit','channel','experiments'])assert.deepEqual(after[field],before[field]);
  return {body,batch};
}
try {
  writeFileSync(config,readFileSync('config.yaml','utf8')
    .replace(/(research: |executable: |pythonpath: |web_dir: )(workflows\/research.yaml|\.venv\/bin\/python|sdk\/python|web\/dist)/g,
      (_,prefix,path)=>prefix+resolve(path)));
  grant();
  const settings={database_env:'DATABASE',signing_key_env:'SIGNING',region:'test-local',
    source_grants:grantPath,objects:join(root,'objects'),manifest_seconds:300,
    review_seconds:3600,lease_seconds:60,poll_ms:500,tenants};
  writeFileSync(team,JSON.stringify(settings));
  pg('initdb','-U','contextplay','-D',cluster,'-A','trust','--no-locale','-E','UTF8');
  pg('pg_ctl','-D',cluster,'-l',join(root,'postgres.log'),'-o',
      "-k "+root+" -c listen_addresses='' -c shared_buffers=16MB",'-w','start');
  started=true;
  await launch(binary);
  const results=await Promise.allSettled(Object.keys(drivers).map(exercise));
  for(const result of results) if(result.status==='rejected') throw result.reason;
  const [go,jvm]=results.map(result=>result.value);
  const goIDs=new Set(go.batch.events.map(e=>e.id));
  assert.ok(jvm.batch.events.every(e=>!goIDs.has(e.id)));
  grant('go');
  const denied=await invoke('go','collector','observeWorkflow',go.body,403);
  assert.equal(denied.code,'SOURCE_DENIED');
  assert.equal((await invoke('jvm','collector','observeWorkflow',jvm.body)).accepted,5);
  grant();
  await launch(binary);
  await verifyGraph('go',go.batch);
  await verifyGraph('jvm',jvm.batch);
  console.log('Native observations passed · Go and JVM, two scoped tenants, real callbacks, retries, grant withdrawal, metadata redaction and encrypted restart');
  const streams=await Promise.allSettled(Object.keys(drivers).map(lang=>streamChecks(classes,lang,invoke,read)));
  for(const result of streams) if(result.status==='rejected') throw result.reason;
  const [first,second]=streams.map(result=>result.value);
  grant('go');
  assert.equal((await invoke('go','collector','observeWorkflow',first.body,403,first.key)).code,'SOURCE_DENIED');
  await second.verify();
  grant();
  await launch(binary);
  await first.verify();
  await second.verify();
  console.log('Pull streams passed · seven cases per SDK, strict framing, retries, isolated receipts, encrypted restart and unchanged releases');
  const preStream=process.env.CONTEXTPLAY_PRE_STREAM_SERVER;
  if(preStream) {
    await stop();
    pg('createdb','-h',root,'-U','contextplay','unary');
    env.DATABASE='host='+root+' user=contextplay dbname=unary';
    writeFileSync(team,JSON.stringify({...settings,objects:join(root,'unary-objects')}));
    await launch(resolve(preStream));
    for(const [lang,prior,stream] of [['go',go,first],['jvm',jvm,second]]) {
      await invoke(lang,'editor','workflow');
      assert.equal((await invoke(lang,'collector','observeWorkflow',prior.body)).accepted,5);
      assert.equal((await invoke(lang,'collector','observeWorkflow',stream.body,422,stream.key)).code,'INVALID_INPUT');
      await stream.graph(404);
      await verifyGraph(lang,prior.batch);
    }
    console.log('Earlier unary server accepted both ordinary batches and rejected stream summaries without partial writes');
  }
  if(previous) {
    // Use fresh database and object roots. No old writer ever touches the new database.
    await stop();
    pg('createdb','-h',root,'-U','contextplay','earlier');
    env.DATABASE='host='+root+' user=contextplay dbname=earlier';
    writeFileSync(team,JSON.stringify({...settings,objects:join(root,'earlier-objects')}));
    await launch(previous);
    for(const [lang,{body}] of [['go',go],['jvm',jvm]]) {
      await invoke(lang,'editor','workflow');
      const response=await invoke(lang,'collector','observeWorkflow',body,422);
      assert.equal(response.code,'INVALID_INPUT');
      await invoke(lang,'reader','observedGraph','',404);
    }
    console.log('Earlier server rejected both new recorder labels without creating a graph');
  }
} finally {
  await stop();
  if(started)pg('pg_ctl','-D',cluster,'-m','fast','-w','stop');
  rmSync(root,{recursive:true,force:true});
}

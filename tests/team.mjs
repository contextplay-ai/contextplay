// End-to-end test on a disposable PostgreSQL cluster with a private Unix socket.
import {Lab, Delivery, ManifestCache, binding, httpSink} from '../sdk/typescript/dist/index.js';
import {strict as assert} from 'node:assert';
import {execFileSync,spawn} from 'node:child_process';
import {createHash, randomBytes, randomUUID} from 'node:crypto';
import {existsSync,mkdtempSync,readFileSync,writeFileSync,rmSync,readdirSync,renameSync} from 'node:fs';
import {join} from 'node:path';
import {once} from 'node:events';
import {setTimeout as delay} from 'node:timers/promises';
import {serviceOrigin} from './remote/ready.mjs';

const root=mkdtempSync('/tmp/contextplay-');
const cluster=join(root,'postgres');
const auth=join(root,'team.yaml');
const grants=join(root,'grants.yaml');
const lineage=join(root,'subject-lineage.json');
const subjectA=randomUUID(),subjectB=randomUUID();
const controlWorkflow='privacy-control';
const controlBase='platform/workflows/'+controlWorkflow+'/';
const grantAccess=(region='test-local',expires_at=Math.floor(Date.now()/1000)+600,slides=true,slideActors=['author','reviewer','observer','peer'])=>
  writeFileSync(grants,JSON.stringify({grants:['sandbox','second'].flatMap(tenant=>
    (slides || tenant==='second'?['research',controlWorkflow,'@slides']:['research',controlWorkflow]).map(workflow=>({
      tenant,project:'studio',workflow,actors:workflow==='@slides' ? slideActors : ['author','reviewer','observer','peer'],region,expires_at
    })))}));
const bin=process.env.CONTEXTPLAY_TEAM_TEST_BIN || 'target/debug/contextplay';
const key=()=>randomBytes(32).toString('base64');
const recoveryAuthority=randomUUID();
const backupKey=key(), deletionKey=key();
const backupBeforeErase=join(root,'backup-before-erasure');
const checkpointBeforeErase=join(root,'deletions-before-erasure.json');
const currentCheckpoint=join(root,'current-deletions.json');
const author=key(),reviewer=key(),outsider=key(),observer=key(),peer=key();
const env={...process.env, CONTEXTPLAY_DB_URL:'host='+root+' user=contextplay dbname=postgres',
  TMPDIR:root,
  CONTEXTPLAY_SIGNING_KEY:key(),CONTEXTPLAY_SANDBOX_KEY:key(),CONTEXTPLAY_SECOND_KEY:key(),
  CONTEXTPLAY_OBSERVER_TOKEN:observer,CONTEXTPLAY_PEER_TOKEN:peer,
  CONTEXTPLAY_AUTHOR_TOKEN:author,CONTEXTPLAY_REVIEWER_TOKEN:reviewer,CONTEXTPLAY_OTHER_TOKEN:outsider};
delete env.CONTEXTPLAY_URL;
delete env.CONTEXTPLAY_CONFIG;
const run=(cmd,...args)=>execFileSync(cmd,args,{env,encoding:'utf8',stdio:['pipe','pipe','inherit']});
const sql=(query)=>run('psql','-XAt',env.CONTEXTPLAY_DB_URL,'-c',query).trim();
function recovery(mode,database,args,overrides={}){
  return execFileSync('.venv/bin/python',[
    'scripts/team-backup.py',mode,'--authority',overrides.authority || recoveryAuthority,...args
  ],{encoding:'utf8',env:{PATH:env.PATH,PGDATABASE:database,PGUSER:'contextplay',PGHOST:root,TMPDIR:root,
    CONTEXTPLAY_BACKUP_KEY:backupKey,CONTEXTPLAY_DELETION_KEY:deletionKey,
    ...(overrides.wrappingKey ? {CURRENT_KEK:overrides.wrappingKey}
        : {CONTEXTPLAY_SANDBOX_KEY:overrides.sandboxKey || env.CONTEXTPLAY_SANDBOX_KEY}),
    CONTEXTPLAY_SECOND_KEY:env.CONTEXTPLAY_SECOND_KEY},stdio:'pipe'}).trim();
}
let dbStarted=false, server,log='',url,trust;
const channel='channels/production/';
async function request(token,endpoint,body,expected=200,id=randomUUID()){
  const headers={Authorization:'Bearer '+token,'content-type':'application/json','Idempotency-Key':id};
  if(body?.expected_generation!==undefined)headers['If-Match']=String(body.expected_generation);
  const response=await fetch(url+'/v1/projects/studio/'+endpoint,{method:body===undefined?'GET':'POST',headers,body:JSON.stringify(body)});
  const data=await response.json();
  assert.equal(response.status,expected,endpoint+' '+JSON.stringify(data)+' '+log);
  return data;
}
async function start(){
  log='';
  server=spawn(bin,['serve','--team',auth,'--listen','127.0.0.1:0'],{env,stdio:['ignore','ignore','pipe']});
  server.stderr.on('data',b=>log+=b);
  for(let i=0;i<150 && !serviceOrigin(log) && server.exitCode===null;i++)await delay(40);
  url=serviceOrigin(log);
  trust=log.match(/verification key (\S+)/)?.[1];
  assert.ok(url && trust,log);
}
async function stop(){
  if(server?.exitCode===null && !server.killed){const done=once(server,'exit');server.kill();await done;}
}

async function cancelJob(token,id,expected=200){
  const response=await fetch(url+'/v1/projects/studio/jobs/'+id+'/cancel',{
    method:'POST',headers:{Authorization:'Bearer '+token,'content-type':'application/json'},
    body:'{}',signal:AbortSignal.timeout(5000)
  });
  const data=await response.json();
  assert.equal(response.status,expected,JSON.stringify(data));
  return data;
}

async function eventually(check,message){
  for(let attempt=0;attempt<150;attempt++){
    if(check())return;
    await delay(40);
  }
  assert.fail(message);
}

const objectFiles=(directory)=>readdirSync(directory,{withFileTypes:true}).filter(entry=>entry.isFile()).map(entry=>entry.name).sort();

async function publicationBarrier(table,operation,condition,callback){
  sql(`CREATE FUNCTION hold_worker_publication() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF ${condition} THEN PERFORM pg_advisory_xact_lock(836493); END IF;
      RETURN NEW;
    END $$;
    CREATE TRIGGER hold_worker_publication BEFORE ${operation} ON ${table}
      FOR EACH ROW EXECUTE FUNCTION hold_worker_publication()`);
  const locker=spawn('psql',['-XAt',env.CONTEXTPLAY_DB_URL],{env,stdio:['pipe','pipe','inherit']});
  const unlocked=once(locker,'exit');
  let output='';
  locker.stdout.on('data',chunk=>output+=chunk);
  locker.stdin.write("BEGIN;\nSELECT pg_advisory_xact_lock(836493);\nSELECT 'ready';\n");
  const release=async()=>{
    if(!locker.stdin.writableEnded)locker.stdin.end("COMMIT;\n\\q\n");
    assert.equal((await unlocked)[0],0);
  };
  try{
    await eventually(()=>output.includes('ready'),'Could not hold the publication barrier');
    await callback(release);
  }finally{
    await release();
    sql(`DROP TRIGGER hold_worker_publication ON ${table}; DROP FUNCTION hold_worker_publication()`);
  }
}

async function checkWorkerCrash(){
  const directory=join(root,'.contextplay','objects');
  const scope='["sandbox","studio"]';
  const scratch=join(directory,'.execution-scratch',createHash('sha256').update(scope).digest('hex'));
  const pointer=()=>sql("SELECT object_id FROM cp_projects WHERE scope LIKE '%sandbox%'");
  const before=await request(author,'workspace');
  const old=pointer();
  const other=await request(outsider,'workspace');
  // An unregistered filename is outside collector ownership, even if it looks like a blob.
  const unmanaged=randomUUID();
  writeFileSync(join(directory,unmanaged),'backup sentinel');
  try{
    const queued=await request(author,'jobs',{scope:'workflow'},202);
    let abandoned;
    await publicationBarrier('cp_requests','INSERT',"NEW.request_key LIKE 'job-%'",async()=>{
      const worker=spawn(bin,['worker','--team',auth,'--once'],{env,stdio:['ignore','ignore','inherit']});
      const done=once(worker,'exit');
      try{
        await eventually(()=>sql("SELECT count(*) FROM pg_stat_activity WHERE wait_event='advisory' AND query LIKE 'INSERT INTO cp_requests%'")==='1',
          'Worker did not reach its receipt after syncing the snapshot');
        abandoned=sql("SELECT object_id FROM cp_snapshot_objects WHERE scope LIKE '%sandbox%' AND has_scratch");
        assert.match(abandoned,/^[\da-f-]{36}$/);
        assert.equal(pointer(),old);
        assert.ok(existsSync(join(directory,abandoned)));
        assert.match(readFileSync(join(scratch,abandoned,'state.sqlite3')).subarray(0,15).toString(),/^SQLite format 3$/);
        await request(outsider,'drafts',{instruction:'Write a question.'});
        assert.ok(existsSync(join(directory,abandoned)));
      }finally{
        worker.kill('SIGKILL');
        assert.deepEqual(await done,[null,'SIGKILL']);
      }
    });
    assert.equal(pointer(),old);
    assert.equal(sql(`SELECT count(*) FROM cp_requests WHERE request_key='job-${queued.id}'`),'0');
    assert.deepEqual(await request(author,'jobs/'+queued.id),{id:queued.id,state:'running',attempt:1,result:null});
    assert.ok(existsSync(join(scratch,abandoned,'state.sqlite3')));
    await stop();
    await start();
    sql(`UPDATE cp_jobs SET lease_until=now()-interval '1 second' WHERE id='${queued.id}'`);
    run(bin,'worker','--team',auth,'--once');
    const recovered=await request(author,'jobs/'+queued.id);
    assert.equal(recovered.attempt,2);
    assert.equal(recovered.state,'complete');
    assert.equal(sql(`SELECT count(*) FROM cp_requests WHERE request_key='job-${queued.id}'`),'1');
    assert.ok(!existsSync(join(directory,abandoned)) && !existsSync(join(scratch,abandoned)));
    assert.ok(!existsSync(join(directory,old)));
    assert.equal((await request(author,'workspace')).experiments.length,before.experiments.length+1);
    const otherAfter=await request(outsider,'workspace');
    assert.deepEqual(otherAfter.channel,other.channel);
    assert.deepEqual(otherAfter.experiments,other.experiments);

    // Lose the worker after COMMIT, while its cleanup transaction is still awaiting confirmation.
    const committed=await request(author,'jobs',{scope:'workflow'},202);
    let live;
    await publicationBarrier('cp_snapshot_objects','UPDATE','OLD.has_scratch AND NOT NEW.has_scratch',async()=>{
      const worker=spawn(bin,['worker','--team',auth,'--once'],{env,stdio:['ignore','ignore','inherit']});
      const done=once(worker,'exit');
      try{
        await eventually(()=>sql("SELECT count(*) FROM pg_stat_activity WHERE wait_event='advisory' AND query LIKE 'UPDATE cp_snapshot_objects%'")==='1',
          'Worker did not reach post-commit recovery');
        live=pointer();
        assert.equal(sql(`SELECT state FROM cp_jobs WHERE id='${committed.id}'`),'complete');
        assert.ok(existsSync(join(directory,live)));
      }finally{
        worker.kill('SIGKILL');
        assert.deepEqual(await done,[null,'SIGKILL']);
      }
    });
    run(bin,'worker','--team',auth,'--once');
    assert.equal(pointer(),live);
    assert.ok(existsSync(join(directory,live)));
    assert.equal(sql(`SELECT count(*) FROM cp_requests WHERE request_key='job-${committed.id}'`),'1');
    assert.equal((await request(author,'workspace')).experiments.length,before.experiments.length+2);
    assert.ok(existsSync(join(directory,unmanaged)));
    assert.deepEqual(readdirSync(scratch),[]);
  }finally{
    rmSync(join(directory,unmanaged),{force:true});
  }
}

async function checkLateGrantWithdrawal(){
  const before=await request(author,'workspace');
  const queued=await request(author,'jobs',{scope:'workflow'},202);
  let done;
  try{
    await publicationBarrier('cp_requests','INSERT',"NEW.request_key LIKE 'job-%'",async(release)=>{
      const worker=spawn(bin,['worker','--team',auth,'--once'],{env,stdio:['ignore','ignore','inherit']});
      done=once(worker,'exit');
      await eventually(()=>sql("SELECT count(*) FROM pg_stat_activity WHERE wait_event='advisory' AND query LIKE 'INSERT INTO cp_requests%'")==='1',
        'Worker did not reach the final source admission check');
      grantAccess('test-local',undefined,false);
      await release();
      assert.equal((await done)[0],0);
    });
  }finally{
    if(done)await done;
    grantAccess();
  }
  const job=await request(author,'jobs/'+queued.id);
  assert.equal(job.state,'failed');
  assert.equal(job.result.code,'SOURCE_DENIED');
  assert.equal(sql(`SELECT count(*) FROM cp_requests WHERE request_key='job-${queued.id}'`),'0');
  assert.deepEqual((await request(author,'workspace')).experiments,before.experiments);
}

async function checkJobCancellation(queue,input,history){
  const before=await history();
  const initialCount=(await request(observer,'operations')).jobs.cancelled;
  const queued=await request(author,queue,input,202);
  await cancelJob('invalid',queued.id,401);
  await cancelJob(reviewer,queued.id,403);
  await cancelJob(peer,queued.id,404);
  await cancelJob(outsider,queued.id,404);
  await request(author,'jobs/'+queued.id+'/cancel',{reason:'not accepted'},400);

  const jobStream=(id)=>fetch(url+'/v1/projects/studio/jobs/'+id+'/events',{
    headers:{Authorization:'Bearer '+author},signal:AbortSignal.timeout(30000)
  });
  // Receiving headers does not imply the first event was authorized yet.
  // Observe the initial queued state before withdrawing access. Keep access
  // withdrawn until the server actually closes this stream.
  const revoked=await jobStream(queued.id);
  assert.equal(revoked.status,200);
  const reader=revoked.body.pipeThrough(new TextDecoderStream()).getReader();
  let initial="";
  while(!initial.includes("\n\n")){
    const {done,value}=await reader.read();
    assert.equal(done,false,"Stream closed before the initial job event");
    initial+=value;
  }
  assert.match(initial,/"state":"queued"/);
  grantAccess('elsewhere');
  try{
    assert.equal((await cancelJob(author,queued.id,403)).code,'SOURCE_DENIED');
    assert.equal((await jobStream(queued.id)).status,403);
    const end=await reader.read();
    assert.equal(end.done,true,"The stream must end on source withdrawal");
  }finally{
    grantAccess();
  }
  const stream=await jobStream(queued.id);
  assert.equal(stream.status,200);
  const accepted=await Promise.all([cancelJob(author,queued.id),cancelJob(author,queued.id)]);
  assert.deepEqual(accepted,[{id:queued.id,state:'cancelled',attempt:0},{id:queued.id,state:'cancelled',attempt:0}]);
  const queuedProgress=await stream.text();
  assert.match(queuedProgress,/"state":"queued"/);
  assert.match(queuedProgress,/"state":"cancelled"/);
  assert.deepEqual(await request(author,'jobs/'+queued.id),{...accepted[0],result:null});

  const running=await request(author,queue,input,202);
  const shortLeaseAuth=join(root,'short-lease-team.yaml');
  writeFileSync(shortLeaseAuth,readFileSync(auth,'utf8').replace(/^lease_seconds: \d+$/m,'lease_seconds: 3'));
  const objects=join(root,'.contextplay','objects');
  const filesBefore=objectFiles(objects);
  // Block the worker's final receipt insert after execution, while it holds the project lock.
  sql(`CREATE FUNCTION hold_worker_receipt() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF NEW.request_key LIKE 'job-%' THEN PERFORM pg_advisory_xact_lock(836492); END IF;
      RETURN NEW;
    END $$;
    CREATE TRIGGER hold_worker_receipt BEFORE INSERT ON cp_requests
      FOR EACH ROW EXECUTE FUNCTION hold_worker_receipt()`);
  const locker=spawn('psql',['-XAt',env.CONTEXTPLAY_DB_URL],{env,stdio:['pipe','pipe','inherit']});
  const unlocked=once(locker,'exit');
  let output='';
  locker.stdout.on('data',chunk=>output+=chunk);
  locker.stdin.write("BEGIN;\nSELECT pg_advisory_xact_lock(836492);\nSELECT 'ready';\n");
  let workerDone;
  try{
    await eventually(()=>output.includes('ready'),'Could not hold the receipt barrier');
    const worker=spawn(bin,['worker','--team',shortLeaseAuth,'--once'],{env,stdio:['ignore','ignore','inherit']});
    workerDone=once(worker,'exit');
    await eventually(()=>sql("SELECT count(*) FROM pg_stat_activity WHERE wait_event='advisory' AND query LIKE 'INSERT INTO cp_requests%'")==='1',
      'Worker did not finish execution and wait on the receipt write');
    const runningStream=await jobStream(running.id);
    assert.deepEqual(await cancelJob(author,running.id),{id:running.id,state:'cancelled',attempt:1});
    const runningProgress=await runningStream.text();
    assert.match(runningProgress,/"state":"running"/);
    assert.match(runningProgress,/"state":"cancelled"/);
    assert.doesNotMatch(runningProgress,/"result"|battery storage|Keyboard shortcuts/);
    // Hold the publication barrier past the next lease renewal to exercise late cleanup.
    await delay(1800);
  }finally{
    locker.stdin.end("COMMIT;\n\\q\n");
    assert.equal((await unlocked)[0],0);
    if(workerDone)assert.equal((await workerDone)[0],0);
    sql('DROP TRIGGER hold_worker_receipt ON cp_requests; DROP FUNCTION hold_worker_receipt()');
  }
  assert.deepEqual(objectFiles(objects),filesBefore);
  assert.deepEqual(await request(author,'jobs/'+running.id),{id:running.id,state:'cancelled',attempt:1,result:null});
  assert.equal((await request(observer,'operations')).jobs.cancelled,initialCount+2);
  run(bin,'worker','--team',auth,'--once');
  assert.deepEqual(await history(),before);
}

// Chapter 48. Two independent tenants reuse request keys with opposite scope orders.
async function checkSlideScopes(){
  const tokens=[author,outsider];
  const instructions=['Write a short title.','Write a question.'];
  const prior=await Promise.all(tokens.map(token=>request(token,'workspace')));
  const drafts=await Promise.all(tokens.map((token,i)=>
    request(token,'drafts',{instruction:instructions[i]},200,'shared-draft')));
  const input=(i,scope)=>({scope,draft_id:drafts[i].id,...(scope==='prompt'?
    {inputs:{topic:'Keyboard shortcuts',audience:'beginners'}}:
    {entry:{brief:'Keyboard shortcuts: Tips',audience:'beginners'}})});
  const execute=(i,scope,status=200)=>request(tokens[i],'experiments',input(i,scope),status,'shared-'+scope);
  const [a,b]=await Promise.all([execute(0,'workflow'),execute(1,'prompt')]);
  const [c,d]=await Promise.all([execute(0,'prompt'),execute(1,'workflow')]);
  for(const [wf,prompt] of [[a,c],[d,b]]){
    assert.equal(wf.candidate.result.title,prompt.candidate.result);
    assert.equal(wf.candidate.effective,prompt.candidate.effective);
    assert.equal(wf.candidate.counts.model,2);
    assert.equal(prompt.candidate.counts.model,1);
    assert.deepEqual(prompt.candidate.trace,['title']);
    assert.deepEqual(wf.candidate.trace,['outline','title','layout']);
    assert.deepEqual(wf.candidate.calls[1].request,prompt.candidate.calls[0].request);
    for(const report of [wf,prompt]){
      assert.equal(report.baseline,undefined);
      assert.equal(report.candidate.counts.write+report.candidate.counts.tool,0);
    }
  }
  assert.notEqual(a.candidate.result.title,d.candidate.result.title);
  assert.deepEqual(a.candidate.calls[0].request,d.candidate.calls[0].request);
  for(const [i,token] of tokens.entries()){
    const state=await request(token,'workspace');
    assert.deepEqual(state.channel,prior[i].channel);
    assert.deepEqual(state.audit,prior[i].audit);
    assert.equal(state.experiments.length,prior[i].experiments.length+2);
    assert.ok(state.experiments.slice(0,2).every(e=>e.candidate.effective===drafts[i].revision));
    await request(token,'drafts/'+drafts[1-i].id,undefined,404);
  }
  const pending=await request(author,'jobs',input(0,'workflow'),202);
  grantAccess('test-local',undefined,false);
  for(const scope of ['workflow','prompt']){
    assert.equal((await execute(0,scope,403)).code,'SOURCE_DENIED');
    assert.equal((await request(author,'experiments',input(0,scope),403)).code,'SOURCE_DENIED');
  }
  await request(author,'workspace',undefined,403);
  await request(author,'invocations/'+c.candidate.calls[0].id,undefined,403);
  await request(author,'channels/production/manifest',undefined,403);
  assert.deepEqual(await execute(1,'prompt'),b);
  run(bin,'worker','--team',auth,'--once');
  await request(author,'jobs/'+pending.id,undefined,403);
  grantAccess();
  const failed=await request(author,'jobs/'+pending.id);
  assert.equal(failed.state,'failed');
  assert.equal(failed.result.code,'SOURCE_DENIED');
  assert.equal((await request(author,'workspace')).experiments.length,prior[0].experiments.length+2);
  assert.equal((await request(author,'workspace')).channel.generation,1);
}
try {
  grantAccess();
  writeFileSync(auth,(process.env.CONTEXTPLAY_TEAM_BROWSER==='1' ? 'objectives: {enabled: true}\n' : '')+'region: test-local\nsource_grants: grants.yaml\nsubject_lineage: subject-lineage.json\n'+readFileSync('team.example.yaml','utf8').replace('[viewer, editor,','[viewer, editor, reviewer,')
    .replace('[viewer, payload, reviewer, publisher]', '[viewer, payload, reviewer, publisher, eraser]')+
    '      - actor: observer\n        token_env: CONTEXTPLAY_OBSERVER_TOKEN\n        roles: [viewer, operator]\n'+
    '      - actor: peer\n        token_env: CONTEXTPLAY_PEER_TOKEN\n        roles: [viewer, payload, replay]\n'+
    '  - name: second\n    key_env: CONTEXTPLAY_SECOND_KEY\n    members:\n      - actor: author\n        token_env: CONTEXTPLAY_OTHER_TOKEN\n        roles: [viewer, payload, editor, replay]\n');
  run('initdb','-U','contextplay','-D',cluster,'-A','trust','--no-locale','-E','UTF8');
  run('pg_ctl','-D',cluster,'-l',join(root,'postgres.log'),'-o',"-k "+root+" -c listen_addresses='' -c shared_buffers=16MB",'-w','start');
  dbStarted=true;
  await start();
  await request('invalid','workspace',undefined,401);
  const original=await request(author,'workspace');
  assert.equal(original.team.tenant,'sandbox');
  await request(observer,'workspace',undefined,403);
  await request(observer,'platform/workflows/research/runs',undefined,403);
  await request(observer,'platform/workflows/research/experiments',{},403);
  await request(author,'operations',undefined,403);
  const catalog=await request(observer,'platform/workflows');
  const metadata=catalog.items.find(item=>item.id==='research');
  assert.ok(metadata);
  assert.equal(metadata.manifest,undefined);
  assert.equal(metadata.discovery,undefined);
  const base='platform/workflows/research/';
  const flow=await request(author,base.slice(0,-1));
  assert.ok(flow.discovery.agents.some(agent=>agent.id==='analysis'));
  const event={format:1,id:'evt',run_id:'observed',invocation_id:'native',attempt:0,framework:'langgraph',
    kind:'agent',boundary:'framework_hook',fidelity:'metadata',path:['analysis'],status:'complete'};
  await request(author,base+'observations',{events:[event]});
  await request(author,base+'observations',{events:[event]});
  const captureMetrics=await request(observer,'operations');
  assert.deepEqual(captureMetrics.coverage,[{framework:'langgraph',complete:1,incomplete:0,events:1}]);
  assert.equal(captureMetrics.capture_batches,2);
  const graph=await request(observer,base+'graphs/observed');
  assert.equal(graph.nodes[0].id,'native');
  assert.equal(graph.declared,undefined);
  assert.equal((await request(observer,base+'graphs')).items[0].declared,undefined);
  assert.equal((await request(author,base+'graphs/observed')).declared.workflow_id,'research');
  for(const name of ['left','right'])await request(author,base+'branches',{name,version:flow.default_version});
  const firstPage=await request(observer,base+'branches?limit=1');
  assert.equal(firstPage.next_cursor,'right');
  await request(author,base+'branches',{name:'newer',version:flow.default_version});
  const rest=await request(observer,base+'branches?cursor='+firstPage.next_cursor);
  assert.deepEqual(rest.items.map(item=>item.id),['left','main']);
  assert.equal(rest.next_cursor,null);
  await request(observer,base+'branches?cursor=unknown',undefined,422);
  const planBody={candidate:flow.default_version,scope:'workflow',input:{query:'battery storage'}};
  const platformPlan=await request(author,base+'plans',planBody);
  const enqueue={operation:'runs',request:{plan:platformPlan.id}};
  await request(reviewer,base+'jobs',enqueue,403);
  await request(author,base+'jobs',{...enqueue,operation:'transitions'},409);
  const queued=await request(author,base+'jobs',enqueue,202,'queued-research');
  assert.equal((await request(author,base+'jobs',enqueue,202,'queued-research')).id,queued.id);
  assert.equal((await request(observer,'operations')).jobs.queued,1);
  const eventsURL=url+'/v1/projects/studio/jobs/'+queued.id+'/events';
  assert.equal((await fetch(eventsURL,{headers:{Authorization:'Bearer '+outsider}})).status,404);
  const stream=await fetch(eventsURL,{headers:{Authorization:'Bearer '+author},signal:AbortSignal.timeout(30000)});
  assert.match(stream.headers.get('content-type'),/text\/event-stream/);
  run(bin,'worker','--team',auth,'--once');
  const progress=await stream.text();
  assert.match(progress,/"state":"queued"/);
  assert.match(progress,/"state":"complete"/);
  assert.doesNotMatch(progress,/battery/);
  const report=await request(author,'jobs/'+queued.id);
  assert.equal(report.state,'complete',JSON.stringify(report.result).slice(0,500));
  assert.equal(report.result.candidate.calls.length,platformPlan.estimated_calls);
  assert.equal((await request(observer,'operations')).jobs.complete,1);
  assert.equal((await request(author,base+'runs/'+report.result.id)).id,report.result.id);
  assert.equal((await request(outsider,base+'runs')).items.length,0);
  if(process.env.CONTEXTPLAY_TEAM_BROWSER==='1'){
    execFileSync(process.env.PLAYWRIGHT_PYTHON || 'python3',['web/tests/team_browser.py'],{
      env:{...env,CONTEXTPLAY_WEB_URL:url,CONTEXTPLAY_TEAM_FILE:auth},stdio:'inherit',timeout:130000
    });
  }
  const resolveBody={environment:'production',cohort_key:'group-1'};
  const pending=await request(author,base+'jobs',enqueue,202);
  grantAccess('elsewhere');
  assert.equal((await request(author,'platform/workflows')).items.length,0);
  await request(author,base+'runs',undefined,403);
  for(const name of ['revoke','tombstone']){
    await request(author,base+'branches/'+name,undefined,403);
    await request(author,'platform/workflows/'+name,undefined,403);
  }
  await request(author,'jobs/'+queued.id,undefined,403);
  await request(author,base+'jobs',enqueue,403,'queued-research');
  grantAccess('test-local',1);
  run(bin,'worker','--team',auth,'--once');
  await request(author,'jobs/'+pending.id,undefined,403);
  writeFileSync(grants,'malformed: [');
  await request(author,base+'runs',undefined,403);
  grantAccess();
  const denied=await request(author,'jobs/'+pending.id);
  assert.equal(denied.state,'failed');
  assert.equal(denied.result.code,'SOURCE_DENIED');
  assert.equal((await cancelJob(author,pending.id,409)).code,'JOB_TERMINAL');
  assert.equal((await cancelJob(author,queued.id,409)).code,'JOB_TERMINAL');
  await checkJobCancellation(base+'jobs',enqueue,async()=>(await request(author,base+'runs')).items);
  assert.ok(Number(sql("SELECT count(*) FROM cp_access WHERE kind='job' AND workflow='research'"))>0);
  const resolve=await request(author,base+'resolve',resolveBody,200,'research-pin');
  assert.deepEqual(await request(author,base+'resolve',resolveBody,200,'research-pin'),resolve);
  assert.equal(resolve.attestation.payload.record.version,flow.default_version);
  const revokeBody={environment:'production',expected_generation:0,version:resolve.version,reason:'Emergency drill'};
  await request(author,base+'revoke',revokeBody,403);
  const revocation=await request(reviewer,base+'revoke',revokeBody);
  assert.equal(revocation.attestation.payload.kind,'revoke');
  const {attestation,...revokedRecord}=revocation;
  assert.deepEqual(attestation.payload.record,revokedRecord);
  await request(observer,'invalidations/research',undefined,403);
  assert.deepEqual((await request(outsider,'invalidations/research')).items,[]);
  const notices=await request(author,'invalidations/research?cursor=0&limit=1');
  assert.equal(notices.items.length,1);
  assert.equal(notices.items[0].kind,'revoke');
  assert.equal(notices.more,false);
  assert.doesNotMatch(JSON.stringify(notices),/Emergency drill|group-1|battery storage/);
  assert.deepEqual((await request(author,'invalidations/research?cursor='+notices.next_cursor)).items,[]);
  const pinFixture=JSON.stringify({workflow:flow,trust,resolve,revocation:notices.items[0]});
  const renderPin=(command,script)=>JSON.parse(execFileSync(command,[script],{
    env:{...env,PYTHONPATH:'sdk/python'},input:pinFixture,encoding:'utf8'
  }));
  assert.deepEqual(renderPin('node','tests/live-pins.mjs'),
    renderPin('.venv/bin/python','sdk/python/tests/live_pins.py'));
  assert.equal((await request(author,base+'resolve',resolveBody,422,'research-pin')).code,'VERSION_REVOKED');
  const operations=await request(observer,'operations');
  assert.equal(operations.stale_pins,1);
  assert.equal(operations.revocations,1);
  assert.ok(operations.blocked_effects>0);
  const manifest=await request(author,channel+'manifest');
  // Exercise a legacy unindexed but authenticated platform job and cached receipt.
  sql("UPDATE cp_jobs SET platform_workflow=NULL WHERE platform_workflow='research'");
  sql("UPDATE cp_requests SET platform_workflow=NULL WHERE request_key='research-pin'");
  const erasedPayload='synthetic-erasure-payload-'+randomUUID();
  await request(author,base+'datasets',{name:erasedPayload,split:'development',
    cases:[{id:'recovery-proof',input:{query:'battery storage'}}]});
  await request(author,base+'erasure-plan',{},403);
  const wholePlan=await request(reviewer,base+'erasure-plan',{});
  const beforeErase=operations.jobs.complete+operations.jobs.failed+operations.jobs.cancelled;
  assert.equal(wholePlan.inventory.team_jobs,beforeErase);
  await request(author,'platform/workflows',{
    id:controlWorkflow,manifest:{...flow.manifest,id:controlWorkflow},
  });
  const controlData=await request(author,controlBase+'datasets',{name:'Independent subject B fixture',
    split:'development',cases:[{id:'preserved',input:{query:'independent evidence'}}]});
  const controlPlan=await request(reviewer,controlBase+'erasure-plan',{});
  const attest=(subject,workflow,preview)=>({
    subject,workflow,tenant:'sandbox',project:'studio',inventory_sha256:preview.fingerprint,
    expires_at:Math.floor(Date.now()/1000)+600,
  });
  let rowA=attest(subjectA,'research',wholePlan);
  const rowB=attest(subjectB,controlWorkflow,controlPlan);
  const setLineage=(entries)=>{
    const next=lineage+'.next';
    writeFileSync(next,JSON.stringify({version:1,entries}));
    renameSync(next,lineage);
  };
  assert.equal((await request(reviewer,base+'subject-erasure-plan',{subject:subjectA},403)).code,
    'SUBJECT_LINEAGE_UNVERIFIED');
  setLineage([rowA,rowB,{...rowA,subject:randomUUID()}]);
  await request(reviewer,base+'subject-erasure-plan',{subject:subjectA},403);
  setLineage([rowA,rowB]);
  await request(reviewer,base+'subject-erasure-plan',{subject:subjectB},403);
  await request(reviewer,base+'subject-erasure-plan',{subject:subjectA,__team_subject_lineage:{}},422);
  const erasePlan=await request(reviewer,base+'subject-erasure-plan',{subject:subjectA});
  assert.notEqual(erasePlan.fingerprint,wholePlan.fingerprint);
  assert.ok(!JSON.stringify(erasePlan).includes(subjectA));
  const retiringBody=preview=>({plan:preview.id,confirm:'research',expected_digest:preview.fingerprint,
    subject:subjectA});
  const withoutSubject=retiringBody(erasePlan);
  delete withoutSubject.subject;
  assert.equal((await request(reviewer,base+'erase',withoutSubject,409)).code,'STALE_PLAN');
  const lateJob=await request(author,base+'jobs',enqueue,202,'queued-before-erasure');
  assert.equal((await request(reviewer,base+'subject-erase',retiringBody(erasePlan),409)).code,'STALE_PLAN');
  assert.equal((await request(reviewer,base+'subject-erasure-plan',{subject:subjectA},409)).code,'STALE_PLAN');
  rowA=attest(subjectA,'research',await request(reviewer,base+'erasure-plan',{}));
  setLineage([rowA,rowB]);
  const freshErasePlan=await request(reviewer,base+'subject-erasure-plan',{subject:subjectA});
  assert.equal(freshErasePlan.inventory.team_jobs,beforeErase+1);
  const secondVersion=await request(outsider,base+'versions',{context:{
    analysis:{analyze:{system_prompt:'Preserve this independent tenant revision.'}}
  }});
  const savedDraftBody={instruction:'Write a question.'};
  const savedDraft=await request(author,'drafts',savedDraftBody,200,'keep-slides-draft');
  const keepSlidesJob=await request(author,'jobs',{scope:'workflow'},202,'keep-slides-job');
  const signalCount="SELECT count(*) FROM cp_distribution_signals WHERE scope LIKE '%sandbox%' AND workflow='research'";
  sql(`INSERT INTO cp_distribution_signals
       SELECT scope,'research','production','test-local',decode(repeat('01',32),'hex'),
         decode(repeat('02',32),'hex'),0,0,clock_timestamp() FROM cp_projects WHERE scope LIKE '%sandbox%'`);
  assert.equal(sql(signalCount),'1');
  const erasedObject=sql("SELECT object_id FROM cp_projects WHERE scope LIKE '%sandbox%'");
  await stop();
  recovery('snapshot','postgres',['--backup',backupBeforeErase,'--objects',join(root,'.contextplay','objects')]);
  const previousCheckpointDigest=recovery('checkpoint','postgres',['--checkpoint',checkpointBeforeErase]);
  await start();
  await cancelJob(author,keepSlidesJob.id);
  await publicationBarrier('cp_outbox','INSERT',"NEW.event='platform/workflows/research/subject-erase'",async release=>{
    const pending=request(reviewer,base+'subject-erase',retiringBody(freshErasePlan),403,'withdrawn-authority');
    await eventually(()=>sql("SELECT count(*) FROM pg_stat_activity WHERE wait_event='advisory' AND query LIKE 'INSERT INTO cp_outbox%'")==='1',
      'Subject withdrawal did not reach the publication barrier');
    setLineage([rowB]);
    await release();
    assert.equal((await pending).code,'SUBJECT_LINEAGE_UNVERIFIED');
  });
  assert.equal(sql("SELECT count(*) FROM cp_platform_tombstones WHERE workflow='research'"),'0');
  assert.equal(sql(signalCount),'1');
  assert.equal((await request(author,base.slice(0,-1))).id,'research');
  setLineage([rowA,rowB]);
  const erased=await request(reviewer,base+'subject-erase',retiringBody(freshErasePlan),200,'erased-research');
  assert.equal(erased.status,'erased');
  assert.ok(!JSON.stringify(erased).includes(subjectA));
  assert.equal((await request(author,controlBase+'datasets/'+controlData.id)).id,controlData.id);
  assert.equal(sql(signalCount),'0');
  const afterErase=await request(author,'invalidations/research?cursor='+notices.next_cursor);
  assert.deepEqual(afterErase.items.map(item=>item.kind),['erase']);
  assert.deepEqual(await request(reviewer,base+'subject-erase',retiringBody(freshErasePlan),200,'erased-research'),erased);
  assert.deepEqual(await request(observer,base+'tombstone'),erased);
  assert.equal((await request(author,base+'resolve',resolveBody,409,'research-pin')).code,'WORKFLOW_ERASED');
  assert.equal((await request(author,base+'jobs',enqueue,409,'queued-before-erasure')).code,'WORKFLOW_ERASED');
  await request(author,'jobs/'+queued.id,undefined,404);
  await request(author,'jobs/'+lateJob.id,undefined,404);
  assert.equal((await request(outsider,base.slice(0,-1))).id,'research');

  assert.equal(manifest.payload.revision,original.channel.revision);
  const headers={Authorization:'Bearer '+author};
  const channelURL=url+'/v1/projects/studio/'+channel+'manifest';
  const tagged=await fetch(channelURL,{headers});
  const tag=tagged.headers.get('etag');
  assert.match(tag,/^"[a-f0-9]{64}"$/);
  const renewed=await fetch(channelURL,{headers:{...headers,'if-none-match':tag}});
  // A newly issued signature can cross the UTC second and renew its expiry.
  assert.equal(renewed.status,renewed.headers.get('etag')===tag?304:200);
  run('.venv/bin/python','-c',`from contextplay.manifest import ManifestCache, Scope
import sys,json
cache=ManifestCache(Scope("sandbox","studio"),sys.argv[1])
cache.refresh(json.loads(sys.argv[2]))
assert cache.resolve().generation==1`,trust,JSON.stringify(manifest));
  const cache=new ManifestCache({tenant:'sandbox',project:'studio',channel:'production'},trust);
  cache.refresh(manifest);
  const delivery=new Delivery(httpSink(url+'/v1/projects/studio/events:batch',author));
  const lab=new Lab(delivery,cache,'approved-fixtures');
  const sources={topic:'Keyboard shortcuts',audience:'beginners'};
  await lab.run(async pin=>{
    const client=lab.wrap({generate:async ()=>original.invocation.response});
    await client.generate(pin.render(binding,sources),{sources});
  },'sdk-test');
  await delivery.close();
  const captures=await request(author,'runs/sdk-test/calls');
  assert.equal(captures.length,1);
  assert.equal(captures[0].fidelity,'exact');
  if(process.env.CONTEXTPLAY_TEAM_BROWSER==='1'){
    let report=(await request(observer,'operations')).objectives;
    for(let i=0; i<100 && report.local_export.pending; i++){
      await delay(40);
      report=(await request(observer,'operations')).objectives;
    }
    assert.equal(report.summary.success,1);
    assert.equal(report.summary.on_time,1);
    assert.equal(report.summary.duplicates,0);
  }
  assert.deepEqual(await request(author,'runs/sdk-test/calls?path=slides%2Ftitle&fidelity=exact'),captures);
  assert.deepEqual(await request(author,'runs/sdk-test/calls?attempt=2'),[]);
  assert.deepEqual(captures[0].request,original.invocation.request);
  assert.equal((await request(outsider,'runs/sdk-test/calls')).length,0);
  const replay={scope:'prompt',inputs:{topic:'Colors',audience:'artists'}};
  const replayed=await request(author,'experiments',replay,200,'paired');
  assert.equal(replayed.candidate.result,'Colors for artists');
  assert.deepEqual(await request(author,'experiments',replay,200,'paired'),replayed);
  await request(author,'experiments',{...replay,compare:true},409,'paired');
  await request(reviewer,'experiments',replay,403);
  assert.equal((await request(outsider,'workspace')).experiments.length,0);
  await checkSlideScopes();
  const job=await request(author,'jobs',{scope:'workflow'},202);
  await request(outsider,'jobs/'+job.id,undefined,404);
  sql("UPDATE cp_jobs SET state='running',fence=1,lease_until=now()-interval '2 minutes' WHERE state='queued'");
  run(bin,'worker','--team',auth,'--once');
  const finished=await request(author,'jobs/'+job.id);
  assert.equal(finished.state,'complete',JSON.stringify(finished));
  assert.equal(finished.attempt,2);
  assert.equal(finished.result.candidate.result.characters,32);
  await checkJobCancellation('jobs',{scope:'workflow'},async()=>(await request(author,'workspace')).experiments);
  const draft=await request(author,'drafts',{instruction:'Write a short title.'});
  const version=await request(author,'versions',{draft_id:draft.id});
  const verdict=await request(author,'evaluations',{revision:version.revision});
  assert.equal(verdict.passed,3);
  assert.equal(sql("SELECT count(*) FROM cp_reviews WHERE score ? 'bundle'"),'0');
  const approval={evidence_id:verdict.id,revision:verdict.revision,expected_generation:1};
  const promotion={action:'promote',...approval};
  await request(author,channel+'transitions',promotion,403);
  await request(reviewer,channel+'transitions',promotion,409);
  await request(author,'approvals',approval,409);
  await request(reviewer,'approvals',approval);
  const staged=await request(reviewer,'channels/staging/manifest');
  assert.equal(staged.payload.revision,verdict.revision);
  assert.equal(staged.payload.channel,'staging');
  assert.equal(staged.payload.bundle.title.instruction,'Write a short title.');
  const initialAuthority=sql("SELECT epoch FROM cp_review_epochs WHERE scope LIKE '%sandbox%' AND workflow='@slides'");
  assert.match(initialAuthority,/^[a-f0-9-]{36}$/);
  const retainedRoles=readFileSync(auth,'utf8');
  await stop();
  const revokedRoles=retainedRoles.replace('payload, reviewer, publisher, eraser','payload, publisher, eraser');
  assert.notEqual(revokedRoles,retainedRoles);
  writeFileSync(auth,revokedRoles);
  await start();
  assert.notEqual(sql("SELECT epoch FROM cp_review_epochs WHERE scope LIKE '%sandbox%' AND workflow='@slides'"),initialAuthority);
  await request(reviewer,'approvals',approval,403);
  await request(author,'channels/staging/manifest',undefined,404);
  await request(reviewer,channel+'transitions',promotion,409);
  assert.equal((await request(author,'workspace')).channel.generation,1);
  await stop();
  writeFileSync(auth,retainedRoles);
  await start();
  await request(author,'channels/staging/manifest',undefined,404);
  await request(reviewer,channel+'transitions',promotion,409);
  await stop();
  const separateReviewer=retainedRoles.replace('roles: [viewer, payload, replay]','roles: [viewer, payload, replay, reviewer]');
  assert.notEqual(separateReviewer,retainedRoles);
  writeFileSync(auth,separateReviewer);
  await start();
  await request(author,'channels/staging/manifest',undefined,404);
  await request(reviewer,channel+'transitions',promotion,409);
  // The publisher keeps access while a separate signer's source grant is withdrawn mid-commit.
  const pendingReview=await request(author,'evaluations',{revision:version.revision});
  const separateApproval={...approval,evidence_id:pendingReview.id};
  const separatePromotion={action:'promote',...separateApproval};
  await request(peer,'approvals',separateApproval);
  // A request denied at source-grant admission must also persist the withdrawal.
  grantAccess('test-local',undefined,true,['author','reviewer','observer']);
  await request(peer,'approvals',separateApproval,403);
  grantAccess();
  await request(reviewer,channel+'transitions',separatePromotion,409);
  await request(author,'channels/staging/manifest',undefined,404);
  await request(peer,'approvals',separateApproval);
  await publicationBarrier('cp_outbox','INSERT',"NEW.event='channels/production/transitions'",async release=>{
    const pending=request(reviewer,channel+'transitions',separatePromotion,401);
    await eventually(()=>sql("SELECT count(*) FROM pg_stat_activity WHERE wait_event='advisory' AND query LIKE 'INSERT INTO cp_outbox%'")==='1',
      'Promotion did not reach the publication barrier');
    grantAccess('test-local',undefined,true,['author','reviewer','observer']);
    await release();
    await pending;
  });
  // Restore the grant before making another request. The rejected publication must
  // have durably observed the withdrawal on its own.
  grantAccess();
  assert.equal((await request(author,'workspace')).channel.generation,1);
  await request(author,'channels/staging/manifest',undefined,404);
  await request(reviewer,channel+'transitions',separatePromotion,409);
  await request(peer,'approvals',approval);
  assert.equal((await request(author,'channels/staging/manifest')).payload.revision,verdict.revision);
  // Even matching policy and holdout digests cannot replace encrypted evidence.
  sql("UPDATE cp_reviews SET score=jsonb_set(score,'{passed}','0')");
  await request(author,'channels/staging/manifest',undefined,404);
  await request(reviewer,channel+'transitions',promotion,409);
  assert.ok(!(await request(author,'workspace')).pending_reviews.some(r=>r.evidence_id===verdict.id));
  sql("UPDATE cp_reviews SET score=jsonb_set(score,'{passed}',score->'cases')");
  for(const field of ['policy','dataset_digest']){
    assert.match(verdict[field],/^[a-f0-9]{64}$/);
    sql(`UPDATE cp_reviews SET score=jsonb_set(score,'{${field}}','"obsolete"')`);
    await request(author,'channels/staging/manifest',undefined,404);
    sql(`UPDATE cp_reviews SET score=jsonb_set(score,'{${field}}','"${verdict[field]}"')`);
  }
  sql("UPDATE cp_reviews SET expires=now()-interval '1 second'");
  await request(author,'channels/staging/manifest',undefined,404);
  await request(reviewer,channel+'transitions',promotion,409);
  sql("UPDATE cp_reviews SET expires=now()+interval '1 minute'");
  assert.equal((await request(author,'channels/staging/manifest')).payload.revision,verdict.revision);
  assert.equal((await request(reviewer,channel+'manifest')).payload.generation,1);
  const attempts=await Promise.all([0,1].map(()=>fetch(url+'/v1/projects/studio/'+channel+'transitions',{
    method:'POST',headers:{Authorization:'Bearer '+reviewer,'Idempotency-Key':randomUUID(),'If-Match':'1','content-type':'application/json'},body:JSON.stringify(promotion)
  })));
  assert.deepEqual(attempts.map(r=>r.status).sort(),[200,409],JSON.stringify(await Promise.all(attempts.map(r=>r.json()))));
  await stop();
  assert.equal(cache.resolve().revision,original.channel.revision);
  assert.throws(()=>cache.resolve(manifest.payload.expires_at+1),/unexpired/);
  await start();
  assert.equal((await request(author,'workspace')).channel.revision,verdict.revision);
  await request(author,'channels/staging/manifest',undefined,404);
  assert.equal((await request(outsider,'workspace')).channel.generation,1);
  const restored=await request(reviewer,channel+'transitions',{action:'rollback',expected_generation:2});
  assert.equal(restored.generation,3);
  await request(author,'channels/staging/manifest',undefined,404);
  await request(reviewer,channel+'transitions',{...promotion,expected_generation:3},409);
  assert.equal(restored.revision,original.channel.revision);
  assert.equal(sql("SELECT count(*) FROM cp_outbox WHERE event='channels/production/transitions'"),'2');
  await checkWorkerCrash();
  await checkLateGrantWithdrawal();
  const objects=join(root,'.contextplay','objects');
  for(const id of objectFiles(objects)){
    const data=readFileSync(join(objects,id));
    assert.ok(!data.includes('SQLite format') && !data.includes('Keyboard shortcuts'));
  }
  const id=sql("SELECT object_id FROM cp_projects WHERE scope LIKE '%sandbox%'");
  const file=join(objects,id);
  const altered=readFileSync(file);
  await stop();
  const backup=join(root,'backup');
  const recovered=join(root,'recovered');
  const preErasureRestored=join(root,'recovered-pre-erasure');
  // Restore a legacy review index and inspect it before the API can migrate.
  sql("ALTER TABLE cp_reviews DROP CONSTRAINT cp_review_metadata_only");
  sql("DELETE FROM cp_schema_migrations");
  sql("UPDATE cp_reviews SET score=score||jsonb_build_object('bundle','retired copy')");
  assert.ok(Number(sql("SELECT count(*) FROM cp_reviews WHERE score ? 'bundle'"))>0);
  recovery('snapshot','postgres',['--backup',backup,'--objects',objects]);
  sql("UPDATE cp_reviews SET score=score-'bundle'");
  const currentDigest=recovery('checkpoint','postgres',['--checkpoint',currentCheckpoint]);
  const restoreArgs=(archive,directory,checkpoint=currentCheckpoint,digest=currentDigest)=>[
    '--backup',archive,'--objects',directory,'--checkpoint',checkpoint,'--expected-checkpoint-digest',digest,'--team',auth
  ];
  assert.throws(()=>recovery('restore','postgres',restoreArgs(backup,recovered)),/fresh, empty database/);
  sql('CREATE DATABASE restore_refused');
  const refused=join(root,'refused');
  assert.throws(()=>recovery('restore','restore_refused',restoreArgs(backupBeforeErase,refused).filter((_,index)=>![6,7].includes(index))),
    /expected-checkpoint-digest/);
  assert.throws(()=>recovery('restore','restore_refused',restoreArgs(backupBeforeErase,refused,join(root,'missing'))),
    /Expected a regular recovery metadata file/);
  assert.throws(()=>recovery('restore','restore_refused',restoreArgs(backupBeforeErase,refused,checkpointBeforeErase)),/checkpoint digest mismatch/);
  assert.throws(()=>recovery('restore','restore_refused',restoreArgs(backup,refused,checkpointBeforeErase,previousCheckpointDigest)),
    /stale|does not cover|rolls back/);
  const foreign=join(root,'deletions-foreign.json');
  const foreignDigest=recovery('checkpoint','postgres',['--checkpoint',foreign],{authority:randomUUID()});
  assert.throws(()=>recovery('restore','restore_refused',restoreArgs(backupBeforeErase,refused,foreign,foreignDigest)),/another recovery authority/);
  const damagedCheckpoint=join(root,'deletions-damaged.json');
  const damaged=JSON.parse(readFileSync(currentCheckpoint,'utf8'));
  damaged.mac=(damaged.mac[0]==='0'?'1':'0')+damaged.mac.slice(1);
  writeFileSync(damagedCheckpoint,JSON.stringify(damaged));
  const damagedDigest=createHash('sha256').update(readFileSync(damagedCheckpoint)).digest('hex');
  assert.throws(()=>recovery('restore','restore_refused',restoreArgs(backupBeforeErase,refused,damagedCheckpoint,damagedDigest)),
    /Untrusted recovery metadata/);
  assert.throws(()=>recovery('restore','restore_refused',restoreArgs(backupBeforeErase,refused),{sandboxKey:key()}),
    /authenticate affected recovery object/);
  assert.ok(!existsSync(refused));
  assert.equal(run('psql','-XAt','host='+root+' user=contextplay dbname=restore_refused','-c',
    "SELECT count(*) FROM pg_tables WHERE schemaname='public'").trim(),'0');

  sql('CREATE DATABASE recovered');
  recovery('restore','recovered',restoreArgs(backup,recovered));
  assert.equal(run('psql','-XAt','host='+root+' user=contextplay dbname=recovered','-c',
    "SELECT count(*) FROM cp_reviews WHERE score ? 'bundle'").trim(),'0');
  // Scrub a pre-erasure, pre-envelope backup with only the current KEK.
  // Neither the raw sandbox data key nor its first wrapping key reach recovery.
  env.OLD_KEK=key();
  env.CURRENT_KEK=key();
  const firstKey=join(root,'wrap-v1.json');
  const firstPin=JSON.parse(run('.venv/bin/python','scripts/team_keys.py','init',
    '--tenant','sandbox','--project','studio','--region','test-local','--key-id','v1',
    '--key-env','OLD_KEK','--import-key-env','CONTEXTPLAY_SANDBOX_KEY','--output',firstKey));
  const pin=JSON.parse(run('.venv/bin/python','scripts/team_keys.py','rewrap','--input',firstKey,
    '--sha256',firstPin.sha256,'--key-env','OLD_KEK','--new-key-env','CURRENT_KEK',
    '--new-key-id','v2','--output',join(root,'wrap-v2.json')));
  delete env.OLD_KEK;
  const wrappedAuth=join(root,'recovery-team.yaml');
  const wrappedSettings=readFileSync(auth,'utf8').replace('    key_env: CONTEXTPLAY_SANDBOX_KEY',
    '    envelope: '+JSON.stringify({...pin,key_env:'CURRENT_KEK',path:'wrap-v2.json'}));
  writeFileSync(wrappedAuth,wrappedSettings);
  const wrappedArgs=restoreArgs(backupBeforeErase,preErasureRestored);
  wrappedArgs[wrappedArgs.length-1]=wrappedAuth;
  assert.throws(()=>recovery('restore','restore_refused',wrappedArgs,{wrappingKey:key()}),/envelope|wrapped/i);
  assert.ok(!existsSync(preErasureRestored));
  sql('CREATE DATABASE recovered_pre_erasure');
  recovery('restore','recovered_pre_erasure',wrappedArgs,{wrappingKey:env.CURRENT_KEK});
  assert.ok(!existsSync(join(preErasureRestored,erasedObject)));
  await start();
  altered[30]^=1;
  writeFileSync(file,altered);
  await request(author,'workspace',undefined,500);
  await stop();
  env.CONTEXTPLAY_DB_URL='host='+root+' user=contextplay dbname=recovered';
  assert.equal(sql("SELECT count(*) FROM cp_review_epochs"),'0');
  writeFileSync(auth,readFileSync(auth,'utf8').replace('objects: .contextplay/objects','objects: recovered'));
  await start();
  assert.equal((await request(author,'workspace')).channel.generation,3);
  assert.deepEqual(await request(observer,base+'tombstone'),erased);
  assert.equal((await request(outsider,'workspace')).channel.generation,1);
  writeFileSync(join(backup,id),altered);
  assert.throws(()=>recovery('restore','recovered',restoreArgs(backup,join(root,'damaged'))),/digest mismatch/);
  await stop();
  env.CONTEXTPLAY_DB_URL='host='+root+' user=contextplay dbname=recovered_pre_erasure';
  writeFileSync(auth,wrappedSettings.replace('objects: .contextplay/objects','objects: recovered-pre-erasure'));
  const inspectionKey=env.CONTEXTPLAY_SANDBOX_KEY;
  delete env.CONTEXTPLAY_SANDBOX_KEY;
  await start();
  assert.equal(sql("SELECT epoch FROM cp_team_key_bindings WHERE scope LIKE '%sandbox%'"),'2');
  assert.equal(sql(signalCount),'0');
  const recoveredTombstone=await request(observer,base+'tombstone');
  assert.equal(recoveredTombstone.fingerprint,erased.fingerprint);
  assert.equal(recoveredTombstone.status,'erased');
  assert.equal((await request(author,controlBase+'datasets/'+controlData.id)).id,controlData.id);
  assert.ok(!(await request(author,'platform/workflows')).items.some(item=>item.id==='research'));
  await request(author,base+'runs',undefined,409);
  await request(author,base+'resolve',resolveBody,409,'research-pin');
  await request(author,base+'jobs',enqueue,409,'queued-before-erasure');
  await request(author,'jobs/'+lateJob.id,undefined,404);
  await request(author,'jobs/'+queued.id,undefined,404);
  assert.equal(sql("SELECT count(*) FROM cp_jobs WHERE scope LIKE '%sandbox%' AND (platform_workflow='research' OR platform_workflow IS NULL)"),'0');
  assert.equal(sql("SELECT count(*) FROM cp_requests WHERE scope LIKE '%sandbox%' AND request_key IN ('research-pin','queued-before-erasure')"),'0');
  assert.deepEqual((await request(author,'invalidations/research?cursor='+afterErase.next_cursor)).items.map(item=>item.kind),['erase']);
  const restoredSecond=await request(outsider,base+'versions/'+secondVersion.id);
  assert.deepEqual(restoredSecond,secondVersion);
  const recoveredObject=sql("SELECT object_id FROM cp_projects WHERE scope LIKE '%sandbox%'");
  execFileSync('.venv/bin/python',['-c',`
import base64, os, sys
from pathlib import Path
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
path = Path(sys.argv[1])
data = path.read_bytes()
key = base64.b64decode(os.environ["CONTEXTPLAY_SANDBOX_KEY"])
plain = AESGCM(key).decrypt(data[:12], data[12:], f'["sandbox","studio"]:{path.name}'.encode())
assert sys.argv[2].encode() not in plain
`,join(preErasureRestored,recoveredObject),erasedPayload],{
    env:{PATH:env.PATH,CONTEXTPLAY_SANDBOX_KEY:inspectionKey}
  });
  assert.deepEqual(await request(author,'drafts',savedDraftBody,200,'keep-slides-draft'),savedDraft);
  assert.equal((await request(author,'jobs/'+keepSlidesJob.id)).state,'queued');
  run(bin,'worker','--team',auth,'--once');
  assert.equal((await request(author,'jobs/'+keepSlidesJob.id)).state,'complete');
  await stop();
  await start();
  assert.ok(!(await request(author,'platform/workflows')).items.some(item=>item.id==='research'));
  assert.equal((await request(author,'experiments',{scope:'prompt',inputs:{topic:'Colors',audience:'artists'}})).candidate.result,'Colors for artists');
  process.stdout.write('Team checks passed · signed pins, lease recovery, worker crash recovery, cancellation, tenant isolation and release fencing\n');
} finally {
  await stop();
  if(dbStarted)run('pg_ctl','-D',cluster,'-m','fast','-w','stop');
  rmSync(root,{recursive:true,force:true});
}

// One transport fixture and one real, private team service per starting condition.
import assert from 'node:assert/strict';
import {spawn, execFileSync} from 'node:child_process';
import {createServer} from 'node:http';
import {randomBytes, randomUUID} from 'node:crypto';
import {once} from 'node:events';
import {mkdtempSync, readFileSync, rmSync, writeFileSync} from 'node:fs';
import {resolve, join} from 'node:path';
import {serviceOrigin, waitForService} from './ready.mjs';

const address = 'http://127.0.0.1:34567';
const banner = 'startup\nContextPlay at ' + address + '\n';
for (let offset = 0; offset < banner.length; offset++) {
  assert.equal(serviceOrigin(banner.slice(0,offset)),undefined);
}
assert.equal(serviceOrigin(banner),address);
assert.equal(serviceOrigin(banner.replaceAll('\n','\r\n')),address);

const classes = resolve(process.argv[2]);
const languages = {go: [join(classes, 'go')], java: ['java', '-cp', classes, 'Driver']};
const secret = () => randomBytes(32).toString('base64');
const fixture = JSON.parse(readFileSync('sdk/fixtures/slides.json'));
const accounts = Object.keys(languages).flatMap(language =>
  ['prompt', 'workflow'].map(first => ({language, first, token:secret(), reviewer:secret(), name:language+'_'+first})));

function client(url, {language, token}) {
  return async (method, body, {id='', key=randomUUID(), tag='', status=200, headers=false}={}) => {
    const [bin, ...args] = languages[language];
    const proc = spawn(bin, [...args, url, method, id], {
      env:{PATH:process.env.PATH, TEST_KEY:key, TEST_TAG:tag, TEST_TOKEN:token}, timeout:25000
    });
    let output='', errors='';
    proc.stdout.setEncoding('utf8').on('data', part => output+=part);
    proc.stderr.on('data', part => errors+=part);
    proc.stdin.end(JSON.stringify(body));
    const [code] = await once(proc, 'close');
    assert.equal(code, 0, language+' '+method+' '+errors);
    const pos = output.indexOf('\n');
    const [actual, etag] = output.slice(0,pos).split('\t');
    const value = JSON.parse(output.slice(pos+1));
    assert.equal(Number(actual), status, language+' '+method+' '+JSON.stringify(value).slice(0,300));
    return headers ? {value,etag} : value;
  };
}

async function reference(account) {
  const digest = '1'.repeat(64);
  const preview = {base:digest,edit:{binding:'title',slot:'system',operation:'replace',
    expected_digest:digest,value:'Short title'},compare:false,scope:'prompt',max_calls:1,
    effect_policy:'inert',input:{typed_input_id:'test'}};
  const plan = {id:'p1',digest,expires_at:'2030-01-01T00:00:00Z',max_calls:1};
  const submit = {plan_id:plan.id,digest};
  const queued = {id:'e1',state:'queued'};
  const completed = {id:'e1',state:'completed'};
  const channel = {channel:'test',manifest:digest,generation:1};
  const move = {operation:'rollback',manifest:digest,evidence_id:'lab'};
  const inputs = {base:digest,expected_digest:digest,build_digest:digest,
    typed_input_id:'title1',entry_id:'entry1'};
  const live = {id:'e1',live:true};
  const calls=[];
  const base='/v1/projects/studio/';
  const header='x-contextplay-contract';
  const expected=[
    ['POST',base+'plans',true,'p',undefined,preview,['kit-v1']],
    ['POST',base+'experiments',true,'s',undefined,submit,['kit-v1']],
    ['GET',base+'experiments/e1',true,undefined,undefined,undefined,['kit-v1']],
    ['GET',base+'channels/test',true,undefined,undefined,undefined,['kit-v1']],
    ['POST',base+'channels/test/transitions',true,'t','"v1"',move,['kit-v1']],
    ['GET',base+'plan-inputs',true,undefined,undefined,undefined,['kit-v1']],
    ['GET',base+'experiments/e1',true,undefined,undefined,undefined,undefined],
    ...Array.from({length:4},()=>[
      'GET',base+'experiments/e1',true,undefined,undefined,undefined,['kit-v1']
    ]),
    ['GET',base+'experiments/e1',true,undefined,undefined,undefined,undefined]
  ];
  const replies=[plan,queued,completed,channel,{...channel,generation:2},inputs,live,
    completed,completed,completed,completed,live];
  const responseProfile=[...Array(6).fill('kit-v1'),undefined,undefined,'wrong-v1',
    ['kit-v1','kit-v1'],'kit-v1, kit-v1',undefined];
  const peer=createServer(async (req,res)=>{
    let body='';
    for await (const part of req) body+=part;
    const index = calls.length;
    const profile = req.headersDistinct[header];
    calls.push([req.method,req.url,req.headers.authorization==='Bearer '+account.token,
      req.headers['idempotency-key'],req.headers['if-match'],body ? JSON.parse(body) : undefined,profile]);
    if (JSON.stringify(profile) !== JSON.stringify(expected[index]?.at(-1))) {
      res.writeHead(400,{'Content-Type':'application/json'});
      res.end(JSON.stringify({code:'PROFILE_REQUIRED'}));
      return;
    }
    const headers={'Content-Type':'application/json',ETag:'"v1"'};
    if(responseProfile[index]!==undefined)headers[header]=responseProfile[index];
    res.writeHead(index===1 ? 202 : 200,headers);
    res.end(JSON.stringify(replies[index]));
  });
  peer.listen(0,'127.0.0.1');
  await once(peer,'listening');
  try {
    const call=client('http://127.0.0.1:'+peer.address().port,account);
    assert.deepEqual(await call('referencePreview',preview,{key:'p'}),plan);
    assert.deepEqual(await call('referenceSubmit',submit,{key:'s',status:202}),queued);
    assert.deepEqual(await call('referenceStatus',undefined,{id:'e1'}),completed);
    const {value,etag}=await call('referenceChannel',undefined,{id:'test',headers:true});
    assert.deepEqual(value,channel);
    assert.equal(etag,'"v1"');
    assert.equal((await call('referenceTransition',move,{id:'test',key:'t',tag:etag})).generation,2);
    assert.deepEqual(await call('referenceInputs'),inputs);
    assert.deepEqual(await call('experiment',undefined,{id:'e1'}),live);
    for(const fault of ['missing','wrong','duplicate','comma-joined']) {
      await assert.rejects(call('referenceStatus',undefined,{id:'e1'}),
        /response does not match the operation contract/, fault+' response profile');
    }
    assert.deepEqual(await call('experiment',undefined,{id:'e1'}),live);
    assert.deepEqual(calls,expected);
  } finally { peer.close(); }
}

async function exercise(url, account, saved) {
  const call=client(url,account);
  const initial=await call('workspace');
  assert.equal(initial.invocations.length,Number(saved));
  if (!saved) assert.equal(initial.invocation,null);
  else assert.deepEqual(initial.invocation.request,fixture.invocation.request);
  const instruction='Write a short title.';
  const draft=await call('draft',{instruction},{key:'draft'});
  assert.deepEqual(await call('draft',{instruction},{key:'draft'}),draft);
  await call('draft',{instruction:'Changed'},{key:'draft',status:409});
  const request = scope => ({draft_id:draft.id,scope,...(scope==='prompt'
    ? saved ? {invocation_id:'demo-title'} : {inputs:fixture.invocation.inputs} : {})});
  const titles=[];
  for(const scope of [account.first,account.first==='prompt'?'workflow':'prompt']) {
    const input=request(scope);
    const plan=await call('preview',input);
    assert.match(plan.plan_digest,/^[a-f0-9]{64}$/);
    const body={...input,expected_plan_digest:plan.plan_digest};
    assert.equal((await call('run',{...body,compare:true},{status:409})).code,'STALE_PLAN');
    const result=await call('run',body,{key:scope});
    assert.deepEqual(await call('run',body,{key:scope}),result);
    assert.equal(result.baseline,undefined);
    const arm=result.candidate;
    const single=scope==='prompt';
    assert.deepEqual(arm.trace,single?['title']:['outline','title','layout']);
    assert.deepEqual(arm.counts,{model:single?1:2,fixture_read:0,tool:0,write:0});
    assert.equal(arm.effective,draft.revision);
    assert.equal(single?arm.result:arm.result.title,'Keyboard shortcuts for beginners');
    const title=arm.calls[single?0:1].request;
    assert.equal(title.messages[0].content,instruction);
    titles.push(title);
    assert.equal((await call('experiment',undefined,{id:result.id})).id,result.id);
  }
  assert.deepEqual(titles[0],titles[1]);
  const pair=await call('run',{...request('workflow'),compare:true});
  assert.equal(pair.first_divergence,'title');
  assert.deepEqual(pair.baseline.calls[0].request,pair.candidate.calls[0].request);
  assert.equal(pair.baseline.result.layout,'wrap');
  assert.equal(pair.candidate.result.layout,'single line');
  const {id}=await call('enqueue',request('workflow'),{status:202});
  assert.equal((await call('cancel',{},{id})).state,'cancelled');
  assert.equal((await call('job',undefined,{id})).state,'cancelled');
  const flow=await call('workflow');
  const plan=await call('planWorkflow',{candidate:flow.default_version,scope:'workflow',
    input:{query:'battery storage'}});
  await call('runWorkflow',{plan:plan.id,expected_plan_digest:'0'.repeat(64)},{status:409});
  const run=await call('runWorkflow',{plan:plan.id,expected_plan_digest:plan.plan_digest});
  assert.equal(run.candidate.calls.length,plan.estimated_calls);
  assert.equal((await call('getRun',undefined,{id:run.id})).id,run.id);
  const queued=await call('enqueueWorkflow',{operation:'runs',
    request:{plan:plan.id,expected_plan_digest:plan.plan_digest}},{status:202});
  assert.equal((await call('cancel',{},{id:queued.id})).state,'cancelled');
  const metadata={path:'slides/title',status:'complete',turn:1,attempt:1,
    run_id:'synthetic',step:'title',fidelity:'metadata'};
  assert.equal((await call('capture',{events:[{id:'remote.test',invocation:metadata}]})).accepted,1);
  assert.equal((await call('invocation',undefined,{id:'remote.test'})).fidelity,'metadata');
  const version=await call('version',{draft_id:draft.id});
  assert.equal((await call('evaluate',{revision:version.revision})).passed,3);
  const {value,etag}=await call('manifest',undefined,{headers:true});
  const generation=value.payload.generation;
  assert.equal(generation,initial.channel.generation);
  assert.equal(value.payload.tenant,account.name);
  const change={expected_generation:generation,action:'promote',revision:version.revision,evidence_id:'missing'};
  const reviewer=client(url,{...account,token:account.reviewer});
  // A lease validator is not a channel generation. A correct generation still requires approval.
  const tag=String(generation);
  await call('transition',change,{tag,status:403});
  assert.equal((await reviewer('transition',change,{tag:etag,status:428})).code,'GENERATION_REQUIRED');
  assert.equal((await reviewer('transition',change,{tag,status:409})).code,'APPROVAL_REQUIRED');
  const after=await call('workspace');
  assert.equal(after.experiments.length,3);
  assert.deepEqual(after.audit,initial.audit);
  assert.deepEqual(after.channel,initial.channel);
  return {id,title:titles[0]};
}

async function live(saved) {
  const root=mkdtempSync('/tmp/cp-remote-');
  const config=join(root,'config.yaml'), team=join(root,'team.yaml'), cluster=join(root,'db');
  const env={PATH:process.env.PATH,HOME:root,TMPDIR:root,LC_ALL:'C',CONTEXTPLAY_SIGNING_KEY:secret(),
    CONTEXTPLAY_DB_URL:'host='+root+' user=contextplay dbname=postgres'};
  const run=(cmd,...args)=>execFileSync(cmd,args,{env,stdio:['ignore','ignore','inherit']});
  let server,started=false;
  try {
    const settings=readFileSync('config.yaml','utf8').replace('seed_demo_invocation: true','seed_demo_invocation: '+saved)
      .replace(/(research: |executable: |pythonpath: |web_dir: )(workflows\/research.yaml|\.venv\/bin\/python|sdk\/python|web\/dist)/g,
        (_,prefix,path)=>prefix+resolve(path));
    writeFileSync(config,settings);
    const tenants=accounts.map(({token,name,reviewer},i)=>{
      env['TENANT_'+i]=secret();
      env['TOKEN_'+i]=token;
      env['REVIEWER_'+i]=reviewer;
      return {name,key_env:'TENANT_'+i,members:[{actor:'author',token_env:'TOKEN_'+i,
        roles:['viewer','editor','payload','replay','labeler']},
        {actor:'reviewer',token_env:'REVIEWER_'+i,roles:['viewer','payload','reviewer','publisher']}]};
    });
    writeFileSync(team,JSON.stringify({database_env:'CONTEXTPLAY_DB_URL',signing_key_env:'CONTEXTPLAY_SIGNING_KEY',
      objects:join(root,'objects'),manifest_seconds:300,review_seconds:3600,lease_seconds:60,poll_ms:500,tenants}));
    run('initdb','-U','contextplay','-D',cluster,'-A','trust','--no-locale','-E','UTF8');
    run('pg_ctl','-D',cluster,'-l',join(root,'postgres.log'),'-o',"-k "+root+" -c listen_addresses='' -c shared_buffers=16MB",'-w','start');
    started=true;
    server=spawn('target/debug/contextplay',['--config',config,'serve','--team',team,'--listen','127.0.0.1:0'],
      {env,stdio:['ignore','ignore','pipe']});
    const url = await waitForService(server);
    // Pair opposite orders across SDKs. Four concurrent cold worker pools can
    // starve the Go header deadline on a small runner before it receives a reply.
    const results=[];
    for(const first of ['prompt','workflow']) {
      const pair=accounts.filter(account=>(account.language==='go')===(account.first===first));
      assert.deepEqual(pair.map(a=>a.language),['go','java']);
      assert.notEqual(pair[0].first,pair[1].first);
      const settled=await Promise.allSettled(pair.map(account=>exercise(url,account,saved)));
      for(const [i,result] of settled.entries()) {
        if(result.status==='rejected')throw result.reason;
        results[accounts.indexOf(pair[i])]=result;
      }
    }
    assert.equal(results.filter(Boolean).length,accounts.length);
    for(const [i,result] of results.entries()){
      assert.deepEqual(result.value.title,results[0].value.title);
      await client(url,accounts[(i+1)%accounts.length])('job',undefined,{id:result.value.id,status:404});
    }
    console.log('Remote team verified',saved?'saved':'explicit','· Go and Java, both orders, isolated jobs and unchanged releases');
  } finally {
    if(!started && server===undefined) {
      try { console.error(readFileSync(join(root,'postgres.log'),'utf8')); } catch { /* initialization failed */ }
    }
    if(server?.exitCode===null && !server.signalCode) {const done=once(server,'exit');server.kill();await done;}
    if(started)run('pg_ctl','-D',cluster,'-m','fast','-w','stop');
    rmSync(root,{recursive:true,force:true});
  }
}
await Promise.all(accounts.filter(a=>a.first==='prompt').map(reference));
await live(false);
await live(true);
console.log('Remote clients passed · five kit routes on a fixture and eight live PostgreSQL scenarios');

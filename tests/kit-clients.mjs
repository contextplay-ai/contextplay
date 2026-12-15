// Exercise the published kit-shaped operations through generated clients and a private worker.
import assert from 'node:assert/strict';
import {execFileSync, spawn} from 'node:child_process';
import {createPrivateKey, createPublicKey, randomBytes, randomUUID} from 'node:crypto';
import {once} from 'node:events';
import {mkdtempSync, readFileSync, rmSync, writeFileSync} from 'node:fs';
import {join, resolve} from 'node:path';
import {waitForService} from './remote/ready.mjs';

assert.ok(process.argv[2], 'Supply the compiled Go and Java driver directory');
const classes = resolve(process.argv[2]);
const drivers = {
  go: [join(classes, 'go')],
  java: ['java', '-cp', classes, 'Driver']
};
const secret = () => randomBytes(32).toString('base64');

function fixturePublicKey(seed) {
  const prefix = Buffer.from('302e020100300506032b657004220420','hex');
  const privateKey = createPrivateKey({type:'pkcs8',format:'der',
    key:Buffer.concat([prefix,Buffer.from(seed,'base64')])});
  return createPublicKey(privateKey).export({type:'spki',format:'der'}).subarray(-32).toString('base64');
}
const digest = /^[0-9a-f]{64}$/;
const titleInstruction = 'Write a short title.';
const slides = JSON.parse(readFileSync('sdk/fixtures/slides.json'));
const baselineInstruction = slides.release.title.instruction;

function client(url, language, token) {
  const [binary, ...args] = drivers[language];
  return async (operation, body, {id='', key=randomUUID(), tag='', status=200, verification}={}) => {
    const child = spawn(binary, [...args, url, operation, id], {
      env:{PATH:process.env.PATH, TEST_TOKEN:token, TEST_TAG:tag, TEST_KEY:key,
        ...(verification && {TEST_SIGNATURE_KEY:verification.key,
          TEST_SIGNATURE_TENANT:verification.tenant,TEST_SIGNATURE_PROJECT:verification.project,
          TEST_SIGNATURE_EXPECT:verification.expect})},
      timeout:25000
    });
    let output='', errors='';
    child.stdout.setEncoding('utf8').on('data', part => output+=part);
    child.stderr.setEncoding('utf8').on('data', part => errors+=part);
    child.stdin.end(JSON.stringify(body));
    const [code] = await once(child,'close');
    assert.equal(code,0,language+' '+operation+' '+errors);
    const newline = output.indexOf('\n');
    const [actual, etag] = output.slice(0,newline).split('\t');
    const value = JSON.parse(output.slice(newline+1));
    assert.equal(Number(actual),status,language+' '+operation+' '+JSON.stringify(value).slice(0,500));
    return {value,etag};
  };
}

function checkArm(arm, scope, instruction) {
  const prompt = scope === 'prompt';
  assert.deepEqual(arm.trace, prompt ? ['title'] : ['outline','title','layout']);
  assert.deepEqual(arm.counts,{model:prompt?1:2,fixture_read:0,tool:0,write:0});
  const request = arm.calls[prompt ? 0 : 1].request;
  assert.equal(request.messages[0].content,instruction);
  return request;
}

async function suite(url, account, other, saved, pinnedKey, runWorker) {
  const author = client(url,account.language,account.author);
  const reviewer = client(url,account.language,account.reviewer);
  const outsider = client(url,other.language,other.author);
  const initial = (await author('workspace')).value;
  assert.equal(initial.invocations.length,Number(saved));
  const discovery = (await author('referenceInputs')).value;
  assert.deepEqual(Object.keys(discovery).sort(),
    ['base','build_digest','entry_id','expected_digest','typed_input_id']);
  const {base, expected_digest, build_digest, typed_input_id, entry_id} = discovery;
  for (const field of [base,expected_digest,build_digest]) assert.match(field,digest);
  for (const field of [typed_input_id,entry_id]) assert.match(field,/^[A-Za-z0-9_-]+$/);

  const verification = {key:pinnedKey,tenant:'kit_'+account.language,project:'studio',expect:'valid'};
  const channel = await author('referenceChannel',undefined,{id:'production',verification});
  for (const change of [{key:fixturePublicKey(secret())},{tenant:'kit_'+other.language},{project:'other'}]) {
    await author('referenceChannel',undefined,{id:'production',
      verification:{...verification,...change,expect:'invalid'}});
  }
  assert.deepEqual(channel.value,{channel:'production',generation:1,manifest:base});
  assert.equal(channel.etag,'"generation-1"');

  const first = (account.language==='go') !== saved ? 'prompt' : 'workflow';
  const requests = [first,first==='prompt'?'workflow':'prompt'].map((scope,index) => ({
    base,
    edit:{binding:'slides/title',slot:'instruction',operation:'replace',
      expected_digest,value:titleInstruction},
    compare:index===1,scope,max_calls:index===1 ? 4 : 2,effect_policy:'inert',
    input:scope==='prompt'
      ? saved ? {snapshot_id:'demo-title'} : {typed_input_id}
      : {entry_id,build_digest}
  }));
  const titles = [];
  for (const request of requests) {
    const key = 'preview-'+request.scope;
    const plan = (await author('referencePreview',request,{key})).value;
    assert.deepEqual((await author('referencePreview',request,{key})).value,plan);
    assert.match(plan.id,/^[A-Za-z0-9_-]+$/);
    assert.match(plan.digest,digest);
    assert.ok(Date.parse(plan.expires_at)>Date.now(),'preview must retain a usable expiry');

    const submission = {plan_id:plan.id,digest:plan.digest};
    const submit = {key:'submit-'+request.scope,status:202};
    const queued = (await author('referenceSubmit',submission,submit)).value;
    assert.equal(queued.state,'queued');
    assert.deepEqual((await author('referenceSubmit',submission,submit)).value,queued);
    assert.deepEqual((await author('referenceStatus',undefined,{id:queued.id})).value,queued);
    await outsider('referenceStatus',undefined,{id:queued.id,status:404});
    const pending = (await author('job',undefined,{id:queued.id})).value;
    assert.equal(pending.state,'queued');
    assert.equal(pending.result,null);

    runWorker();

    const completed = (await author('referenceStatus',undefined,{id:queued.id})).value;
    assert.equal(completed.id,queued.id);
    assert.equal(completed.state,'completed');
    const actual = (await author('job',undefined,{id:queued.id})).value;
    assert.equal(actual.state,'complete',JSON.stringify(actual.result).slice(0,500));
    assert.equal(actual.attempt,1);
    const {candidate,baseline} = actual.result;
    titles.push(checkArm(candidate,request.scope,titleInstruction));
    assert.deepEqual(titles.at(-1),slides.candidate_request);
    assert.equal(request.scope==='prompt' ? candidate.result : candidate.result.title,
      'Keyboard shortcuts for beginners');
    if (request.compare) {
      checkArm(baseline,request.scope,baselineInstruction);
      assert.equal(actual.result.first_divergence,'title');
      if (request.scope==='workflow') {
        assert.equal(baseline.result.layout,'wrap');
        assert.equal(candidate.result.layout,'single line');
      }
    } else {
      assert.equal(baseline,undefined);
    }
  }
  assert.deepEqual(titles[0],titles[1]);
  const move = {operation:'promote',manifest:base,evidence_id:'missing'};
  const stale = await reviewer('referenceTransition',move,{id:'production',tag:'"generation-2"',status:412});
  assert.equal(stale.value.code,'STALE_GENERATION');
  const missing = await reviewer('referenceTransition',move,{id:'production',tag:channel.etag,status:409});
  assert.equal(missing.value.code,'APPROVAL_REQUIRED');
  assert.deepEqual(await author('referenceChannel',undefined,{id:'production'}),channel);
  const final = (await author('workspace')).value;
  assert.deepEqual(final.channel,initial.channel);
  assert.deepEqual(final.audit,initial.audit);
}

async function verify(saved) {
  const root = mkdtempSync('/tmp/cp-kit-');
  const config = join(root,'config.yaml'), team = join(root,'team.yaml'), db = join(root,'db');
  const env = {PATH:process.env.PATH, HOME:root, TMPDIR:root, LC_ALL:'C',
    CONTEXTPLAY_SIGNING_KEY:secret(),
    CONTEXTPLAY_DB_URL:'host='+root+' user=contextplay dbname=postgres'};
  const bin = resolve('target/debug/contextplay');
  const run = (binary,...args) =>
    execFileSync(binary,args,{env,timeout:60000,stdio:['ignore','ignore','inherit']});
  let server, started=false;
  try {
    const configText = readFileSync('config.yaml','utf8')
      .replace('seed_demo_invocation: true','seed_demo_invocation: '+saved)
      .replace(/(research: |executable: |pythonpath: |web_dir: )(workflows\/research.yaml|\.venv\/bin\/python|sdk\/python|web\/dist)/g,
        (_,prefix,path)=>prefix+resolve(path));
    writeFileSync(config,configText);
    const accounts = Object.keys(drivers).map(language=>({language,author:secret(),reviewer:secret()}));
    const tenants = accounts.map(({language,author,reviewer},index)=>{
      env['KIT_ENCRYPTION_'+index]=secret();
      env['KIT_AUTHOR_'+index]=author;
      env['KIT_REVIEWER_'+index]=reviewer;
      return {name:'kit_'+language,key_env:'KIT_ENCRYPTION_'+index,members:[
        {actor:'author',token_env:'KIT_AUTHOR_'+index,roles:['viewer','payload','editor','replay']},
        {actor:'reviewer',token_env:'KIT_REVIEWER_'+index,roles:['viewer','payload','reviewer','publisher']}
      ]};
    });
    writeFileSync(team,JSON.stringify({database_env:'CONTEXTPLAY_DB_URL',
      signing_key_env:'CONTEXTPLAY_SIGNING_KEY',objects:join(root,'objects'),manifest_seconds:300,
      review_seconds:3600,lease_seconds:60,poll_ms:500,tenants}));
    run('initdb','-U','contextplay','-D',db,'-A','trust','--no-locale','-E','UTF8');
    run('pg_ctl','-D',db,'-l',join(root,'postgres.log'),'-o',
      "-k "+root+" -c listen_addresses='' -c shared_buffers=16MB",'-w','start');
    started=true;
    server=spawn(bin,['--config',config,'serve','--team',team,'--listen','127.0.0.1:0'],
      {env,stdio:['ignore','ignore','pipe']});
    const url = await waitForService(server);
    for(const [index,account] of accounts.entries()) {
      await suite(url,account,accounts[1-index],saved,fixturePublicKey(env.CONTEXTPLAY_SIGNING_KEY),
        ()=>run(bin,'--config',config,'worker','--team',team,'--once'));
    }
  } finally {
    if(server?.exitCode===null && server.signalCode===null){
      const exited=once(server,'exit');
      server.kill();
      await exited;
    }
    try {
      if(started)run('pg_ctl','-D',db,'-m','fast','-w','stop');
    } finally {
      rmSync(root,{recursive:true,force:true});
    }
  }
}

await verify(false);
await verify(true);
console.log('Kit clients verified with Go and Java against private team services and leased workers');

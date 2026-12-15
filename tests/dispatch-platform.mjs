// Real service, Python workers, and local provider. Each CLI request reopens both databases.
import {deepEqual, equal, match, ok} from 'node:assert/strict';
import {execFileSync, spawn, spawnSync} from 'node:child_process';
import {createHash, generateKeyPairSync, randomUUID} from 'node:crypto';
import {once} from 'node:events';
import {mkdtempSync, readFileSync, rmSync, writeFileSync} from 'node:fs';
import {createServer} from 'node:http';
import {tmpdir} from 'node:os';
import {join, resolve} from 'node:path';
import {digest} from '../sdk/typescript/dist/index.js';
import {provision} from './dispatch-recovery.mjs';

const installed = process.argv.slice(2).includes('--installed-ollama');
const directory = mkdtempSync(join(tmpdir(), 'cp-registered-accounting-'));
const {publicKey} = generateKeyPairSync('ed25519');
const env = {PATH:process.env.PATH, HOME:directory,
  CONTEXTPLAY_RECONCILE_PUBLIC_KEY:publicKey.export({type:'spki',format:'der'}).subarray(-32).toString('base64')};
const executable = resolve('target/debug/contextplay-dispatch');
const file = join(directory,'policy.yaml');
const config = join(directory,'config.yaml');
const model = 'qwen2.5:0.5b';
const sends = [];
let postgres;
let drop = false;
let failAt;
let crashParent;
let wrongModel = false;
const provider = createServer(async (req,res) => {
  const chunks = [];
  for await (const chunk of req) chunks.push(chunk);
  const raw = Buffer.concat(chunks);
  const body = JSON.parse(raw);
  sends.push({intent:req.headers['x-contextplay-intent'], hash:createHash('sha256').update(raw).digest('hex'),body,bytes:raw.length});
  if (crashParent) {
    // Let the provider succeed, but only after the CLI can no longer commit the study.
    const parent = crashParent;
    crashParent = undefined;
    const exited = once(parent,'exit');
    ok(parent.kill('SIGKILL'));
    await exited;
  }
  if (drop || sends.length === failAt) { res.destroy(); return; }
  const content = body.messages[0].content === 'Outline' ? 'Keyboard shortcuts' : 'Short title';
  res.end(JSON.stringify({model:wrongModel ? "unexpected:1" : model,done:true,message:{role:'assistant',content},prompt_eval_count:12,eval_count:4}));
});

function authority(command, code) {
  const response = spawnSync(executable,['--config',file],{env,input:JSON.stringify(command),encoding:'utf8'});
  equal(response.status,code ? 2 : 0,response.stdout);
  if (code) deepEqual(JSON.parse(response.stdout),{ok:false,code});
  return JSON.parse(response.stdout);
}
async function command(args, request, key=randomUUID(), exit=0) {
  const child = spawn(resolve('target/debug/contextplay'),['--config',config,'--key',key,...args],
    {env,cwd:directory,timeout:30_000});
  let stdout = '', stderr = '';
  child.stdout.on('data', chunk => { stdout += chunk; });
  child.stderr.on('data', chunk => { stderr += chunk; });
  if (exit === 'crash') crashParent = child;
  child.stdin.end(JSON.stringify(request));
  const [code,signal] = await once(child,'close');
  if (exit === 'crash') {
    equal(signal,'SIGKILL');
    equal(crashParent,undefined);
    return;
  }
  equal(code,exit,args.join(' ')+' '+stderr.slice(0,450));
  return JSON.parse(stdout || stderr);
}
const submit = (route,...args) => command(['api','platform/workflows/brief/'+route,'-'],...args);
const write = (path,data) => writeFileSync(path,typeof data === 'string' ? data : JSON.stringify(data),{mode:0o600});
const call = (id,system_prompt,user_prompt) => ({id,context:{system_prompt,user_prompt,
  model:{id:'local',max_output_tokens:64},context_window:{max_tokens:2048}},offline_output:'unused'});
async function exercise() {
  provider.listen(0,'127.0.0.1');
  await once(provider,'listening');
  let endpoint = 'http://127.0.0.1:'+provider.address().port+'/api/chat';
  if (installed) {
    const origin = 'http://127.0.0.1:11434';
    const tags = await fetch(origin+'/api/tags',{redirect:'error',signal:AbortSignal.timeout(3000)});
    ok(tags.ok);
    ok((await tags.json()).models.some(item=>item.name===model && item.size>0 &&
      !item.remote_host && !item.remote_model),'An installed local model is required');
    endpoint = origin+'/api/chat';
  }
  const sqlite = readFileSync('sdk/dispatch.example.yaml','utf8')
    .replace('workflow: slides','workflow: brief').replace('./receipts/','./')
    .replace('http://127.0.0.1:11434/api/chat',endpoint)
    .replace('max_calls: 20',installed ? 'max_calls: 4' : 'max_calls: 20');
  if (process.argv.slice(2).includes('--postgres')) {
    postgres = provision();
    postgres.query(`INSERT INTO contextplay_dispatch.quotas(tenant,bytes_per_minute,max_concurrency)
      VALUES ('sandbox',1000000,4);
      INSERT INTO contextplay_dispatch.quotas(campaign,bytes_per_minute) VALUES ('throttled',1)`);
    postgres.metadata.quota_sha256 = postgres.query('SELECT quota_sha256 FROM contextplay_dispatch.quota_pin');
  }
  const policy = postgres
    ? sqlite.replace('database: ./campaign.sqlite3','postgres: '+JSON.stringify(postgres.metadata))
    : sqlite;
  write(file,policy);
  authority({op:'init'});
  const app = readFileSync('config.yaml','utf8')
    .replace('executable: .venv','executable: '+resolve('.venv'))
    .replace('pythonpath: sdk/python','pythonpath: '+resolve('sdk/python'))
    .replace('research: workflows/research.yaml','brief: brief.json')
    .replace('allow_ollama: false','allow_ollama: true');
  const config_sha256 = postgres ? createHash('sha256').update(policy).digest('hex') : undefined;
  const guarded = app.replace('allow_ollama: true','allow_ollama: true\n  dispatch: '+
    JSON.stringify({tenant:'sandbox',executable,config:file,config_sha256}));
  write(config,guarded);
  write(join(directory,'brief.json'),{id:'brief',format:1,entry_schema:{type:'object'},
    models:{local:{provider:'ollama',name:model}},output_agent:'title',agents:[
      {id:'outline',calls:[call('extract',installed ? 'Repeat the two-word topic verbatim. Return only the topic.' : 'Outline','{{ entry.topic }}')]},
      {id:'title',depends_on:['outline'],calls:[call('write','Long title','{{ upstream.outline }}')]},
    ]});
  const baseline = (await command(['platform','show','brief'])).default_version;
  const instruction = installed ? 'Return only a four-word slide title for beginners. No explanation.' : 'Short title';
  const candidate = (await submit('versions',{context:{title:{write:{system_prompt:instruction}}}})).id;
  const input = {topic:installed ? 'Color themes' : 'Keyboard shortcuts'};
  const prompt = {candidate,input,scope:'prompt',target:'title',call:'write',direct_upstream:{outline:input.topic}};
  const workflow = {candidate,input,scope:'workflow'};
  if (postgres) {
    write(config,guarded.replace(',"config_sha256":"'+config_sha256+'"',''));
    equal((await submit('plans',prompt,randomUUID(),1)).code,'POLICY_DENIED');
    write(config,guarded);
    write(file,sqlite);
    equal((await submit('plans',prompt,randomUUID(),1)).code,'POLICY_DENIED');
    write(file,policy);
  }
  const first = await submit('plans',prompt);
  const full = await submit('plans',workflow);
  equal(sends.length,0);
  equal(authority({op:'status'}).totals.attempts,0);
  match(full.dispatch_digest,/^[0-9a-f]{64}$/);
  const run = (plan,key,exit) => submit('runs',{plan:plan.id,expected_plan_digest:plan.plan_digest},key,exit);
  if (installed) {
    // The model can choose a different outline from the explicit test value.
    // Reuse its recorded output and require byte identity for that title request.
    const before = await run(first,'explicit');
    equal(before.status,'completed',JSON.stringify(before.candidate.error));
    const fresh = await run(full,'fresh');
    equal(fresh.status,'completed',JSON.stringify(fresh.candidate.error));
    const replay = await submit('plans',{candidate,input,scope:'prompt',target:'title',call:'write',
      boundary_run:fresh.id});
    const saved = await run(replay,'reuse');
    equal(saved.status,'completed',JSON.stringify(saved.candidate.error));
    deepEqual([before,fresh,saved].map(result=>result.actual_calls),[1,2,1]);
    for (const report of [before,fresh,saved]) {
      equal(report.baseline,null);
      deepEqual(report.candidate.effects,[]);
      ok(report.candidate.calls.every(c=>c.response.usage.source==='provider'));
    }
    deepEqual(await run(replay,'reuse'),saved);
    const {attempts,totals} = authority({op:'status'});
    equal(attempts.length,4);
    ok(attempts.every(row=>row.state==='completed'));
    equal(attempts[2].request_digest,attempts[3].request_digest);
    equal(totals.consumed_units,attempts.reduce((sum,row)=>sum+row.input_tokens+4*row.output_tokens,0));
    equal((await command(['platform','show','brief','environments'])).items.length,0);
    console.log(JSON.stringify({model,scopes:[1,2,1],saved_request_match:true,totals}));
    return;
  }
  if (postgres) {
    await postgres.restore({directory,first,run,authority,sends});
  } else {
    const one = await run(first,'prompt-key');
    equal(one.status,'completed',JSON.stringify(one.candidate.error));
    const evidence = one.provider_evidence;
    equal(evidence.format,'contextplay-local-provider-evidence-v1');
    equal(evidence.release_eligible,false);
    equal(evidence.profile_digest,first.dispatch_digest);
    equal(evidence.plan_digest,first.plan_digest);
    const [attempt] = evidence.attempts;
    equal(attempt.requested_model,model);
    equal(attempt.observed_model,model);
    equal(attempt.request_digest,sends[0].hash);
    equal(attempt.usage.source,'provider');
    equal(sends.length,1);
    deepEqual(await run(first,'prompt-key'),one);
  }
  equal((await run(first,'duplicate')).candidate.error.code,'DISPATCH_BLOCKED');
  equal(sends.length,1);
  const both = await run(full);
  equal(both.status,'completed',JSON.stringify(both.candidate.error));
  equal(sends.length,3);
  deepEqual(sends[2].body,sends[0].body);
  const saved = await submit('plans',{candidate,input,scope:'prompt',target:'title',call:'write',boundary_run:both.id});
  equal((await run(saved)).status,'completed');
  deepEqual(sends[3].body,sends[0].body);
  const pending = await submit('plans',workflow);
  write(config,app);
  equal((await run(pending,randomUUID(),1)).code,'STALE_PLAN');
  write(config,guarded);
  write(file,policy.replace('max_calls: 20','max_calls: 21'));
  equal((await run(pending,randomUUID(),1)).code,postgres ? 'POLICY_DENIED' : 'STALE_PLAN');
  write(file,policy);
  equal(sends.length,4);
  const dataset = await submit('datasets',{name:'Metered pairs',split:'development',cases:[
    {id:'one',input,group:'fixture',checks:[{path:'',equals:'Short title'}]}]});
  const study = {dataset:dataset.id,baseline,scope:'workflow',repeats:2,
    dimensions:[{path:'/title/write/system_prompt',values:['Short title']}]};
  const result = await submit('experiments',study,'study-one');
  equal(result.actual_calls,8,JSON.stringify(result.variants[0].trials));
  equal(result.evidence,null);
  deepEqual(await submit('experiments',study,'study-one'),result);
  equal(sends.length,12);
  const snapshot = authority({op:'status'});
  equal(snapshot.totals.consumed_units,12*(12+4*4));
  equal(snapshot.totals.pending_units,0);
  const tests = snapshot.attempts.filter(item=>item.run_id.startsWith('study.'));
  equal(tests.length,8);
  equal(tests.filter(item=>item.arm==='baseline').length,4);
  equal(new Set(tests.map(item=>item.step)).size,4);
  equal(new Set(tests.map(item=>item.run_digest)).size,1);
  for (const [index,attempt] of snapshot.attempts.entries()) {
    equal(attempt.intent,sends[index].intent);
    equal(attempt.request_digest,sends[index].hash);
    equal(attempt.request_digest,digest(sends[index].body));
    equal(attempt.state,'completed');
  }
  drop = true;
  const refused = await submit('experiments',study,'study-unknown');
  equal(refused.winner,null);
  equal(refused.call_count_complete,false);
  equal(refused.evidence,null);
  equal(sends.length,13);
  const unpaid = authority({op:'status',state:'uncertain'});
  equal(unpaid.attempts.length,1);
  equal(unpaid.totals.pending_units,2048+64*4);
  ok(!JSON.stringify(refused).includes(file));
  drop = false;
  await submit('experiments',study,'lost-study','crash');
  const retried = await submit('experiments',study,'lost-study');
  equal(retried.winner,null);
  equal(retried.evidence,null);
  equal(retried.call_count_complete,false);
  equal(sends.length,14);
  const afterCrash = authority({op:'status'});
  equal(afterCrash.totals.attempts,14);
  equal(afterCrash.totals.reserved_units + afterCrash.totals.pending_units,2*(2048+64*4));
  equal(afterCrash.attempts.at(-1).intent,sends.at(-1).intent);
  // An earlier variant can score well before a later attempt loses its response.
  // Never advance to fresh selection calls after a partial comparison.
  const selection = await submit('datasets',{name:'Fresh cases',split:'selection',cases:[
    {id:'two',input:{topic:'Other shortcuts'},group:'new',checks:[{path:'',equals:'Short title'}]}]});
  failAt = 19;
  const partial = await submit('experiments',{...study,repeats:1,selection:selection.id,
    dimensions:[{path:'/title/write/system_prompt',values:['Short title','Other title']}]},'partial-study');
  equal(partial.variants[0].eligible,true);
  equal(partial.call_count_complete,false);
  equal(partial.winner,null);
  equal(partial.evidence,null);
  equal(sends.length,failAt);
  ok(partial.release_decision.reasons.includes('INCOMPLETE_DISPATCH'));
  equal((await command(['platform','show','brief','environments'])).items.length,0);
  if (postgres) {
    execFileSync('.venv/bin/python',['tests/dispatch-witness.py',file],{env:{...env,LC_ALL:'C'},stdio:'inherit'});
    equal(sends.length,19);
    const charges = postgres.query('SELECT request_bytes FROM contextplay_dispatch.quota_admissions ORDER BY sequence');
    deepEqual(charges.split('\n').map(Number),[...sends.map(item=>item.bytes),128]);
    // Move to an independently approved policy whose byte rule disallows this request.
    const tight = policy.replace('campaign: local-evidence-1','campaign: throttled');
    write(file,tight);
    write(config,guarded.replace(config_sha256,createHash('sha256').update(tight).digest('hex')));
    authority({op:'init'});
    const denied = await run(await submit('plans',prompt));
    equal(denied.candidate.error.code,'BUDGET_EXCEEDED');
    const blockedStudy = await submit('experiments',study,'study-throttled');
    equal(blockedStudy.winner,null);
    equal(blockedStudy.evidence,null);
    ok(blockedStudy.release_decision.reasons.includes('INCOMPLETE_DISPATCH'));
    equal(authority({op:'status'}).totals.attempts,0);
    equal(sends.length,19);
    equal((await command(['platform','show','brief','environments'])).items.length,0);
    console.log('Registered quota checks passed · provider byte counts, blocked prompt and withheld study');
  }
  if (!postgres) {
    wrongModel = true;
    const mismatch = await run(await submit('plans', {
      ...prompt,input:{topic:'Different topic'},direct_upstream:{outline:'Different topic'},
    }));
    equal(mismatch.candidate.error.code,'DISPATCH_UNCERTAIN');
    equal(mismatch.provider_evidence,undefined);
    equal(sends.length,20);
    const last = authority({op:'status'}).attempts.at(-1);
    equal(last.intent,sends.at(-1).intent);
    equal(last.state,'uncertain');
  }
  if (postgres) console.log('Registered PostgreSQL restore passed · old project, lagging witness, old primary, missing witness and recovery');
  console.log('Registered dispatch passed · plans, scope reuse, policy change, paired studies, withheld evidence after loss, orphan shutdown and stable retry order');
}
try {
  await exercise();
} finally {
  postgres?.close();
  provider.closeAllConnections();
  provider.close();
  rmSync(directory,{recursive:true,force:true});
}

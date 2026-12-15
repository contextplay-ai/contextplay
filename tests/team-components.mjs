// Exercise component visibility and publication against a private PostgreSQL team.
import assert from 'node:assert/strict';
import {execFileSync, spawn} from 'node:child_process';
import {generateKeyPairSync, randomBytes, randomUUID, sign} from 'node:crypto';
import {once} from 'node:events';
import {closeSync, constants, mkdtempSync, openSync, readFileSync, renameSync, rmSync, writeFileSync} from 'node:fs';
import {join, resolve} from 'node:path';
import {setTimeout as delay} from 'node:timers/promises';
import {serviceOrigin} from './remote/ready.mjs';

const root = mkdtempSync('/tmp/cp-team-components-');
const db = join(root,'db'), team = join(root,'team.yaml'), config = join(root,'config.yaml');
const grants = join(root,'grants.yaml');
const bin = resolve('target/debug/contextplay');
const secret = () => randomBytes(32).toString('base64');
const env = {PATH:process.env.PATH, HOME:root, TMPDIR:root, LC_ALL:'C',
  TEST_DB:'host='+root+' user=contextplay dbname=postgres',
  TEST_SIGNER:secret(), TEST_PRIMARY:secret(), TEST_OUTSIDER:secret()};
const roles = {
  owner:['viewer','payload','editor','eraser'],
  author:['viewer','payload','editor'],
  viewer:['viewer'],
  observer:['viewer','payload'],
  editor:['editor'],
  writer:['editor','payload'],
  payload:['payload'],
  outsider:['viewer','payload','editor']
};
for(const name of Object.keys(roles)) env['TOKEN_'+name]=secret();
const actor = name => ({actor:name==='outsider'?'author':name,token_env:'TOKEN_'+name,roles:roles[name]});
const tenants = [
  {name:'primary',key_env:'TEST_PRIMARY',members:Object.keys(roles).filter(n=>n!=='outsider').map(actor)},
  {name:'outsider',key_env:'TEST_OUTSIDER',members:[actor('outsider')]}
];
const settings={database_env:'TEST_DB',signing_key_env:'TEST_SIGNER',
  region:'test-local',source_grants:grants,objects:join(root,'objects'),manifest_seconds:300,
  review_seconds:3600,lease_seconds:60,poll_ms:500,tenants};
let started = false, server, url;
const workflows = 'platform/workflows';
const impact = 'platform/components/title-style/impact';
const sha = /^[0-9a-f]{64}$/;

function run(command,...args) {
  return execFileSync(command,args,{env,encoding:'utf8',stdio:['ignore','pipe','inherit'],timeout:30000});
}

function sql(query) {
  return run('psql','-XAt',env.TEST_DB,'-c',query).trim();
}

function permit({authorAlpha=true,authorBeta=false}={}) {
  const record = (tenant,workflow,actors) => ({tenant,project:'studio',workflow,actors,
    region:'test-local',expires_at:Math.floor(Date.now()/1000)+600});
  const authors = ['owner','observer','viewer','payload','editor','writer'];
  writeFileSync(grants+'.new',JSON.stringify({grants:[
    record('primary','alpha',authorAlpha?[...authors,'author']:authors),
    record('primary','beta',authorBeta?['owner','author']:['owner']),
    record('outsider','alpha',['author'])
  ]}));
  renameSync(grants+'.new',grants);
}

async function fetchRoute(who,path,body,key,{raw=false}={}) {
  const headers={Authorization:'Bearer '+env['TOKEN_'+who]};
  if(body!==undefined) {
    headers['content-type']='application/json';
    headers['idempotency-key']=key ?? randomUUID();
  }
  const response=await fetch(url+'/v1/projects/studio/'+path,{
    method:body===undefined?'GET':'POST',headers,body:raw?body:JSON.stringify(body),signal:AbortSignal.timeout(15000)
  });
  if(path.includes('/component-sources/')) {
    assert.equal(response.headers.get('cache-control'),'private, no-store');
  }
  return {status:response.status,value:await response.json()};
}

async function route(who,path,body,status=200,key) {
  const result=await fetchRoute(who,path,body,key);
  assert.equal(result.status,status,path+' '+JSON.stringify(result.value).slice(0,500));
  return result.value;
}

function manifest(id,tone) {
  return {format:1,id,entry_schema:{type:'object',required:['name'],properties:{name:{type:'string'}}},
    fragments:{tone,wrapper:{$include:'tone'},unrelated:'Do not disclose this unrelated fragment.'},
    component_ids:{tone:'title-style'},
    models:{offline:{provider:'offline',name:'component-fixture:1'}},output_agent:'writer',
    agents:[{id:'writer',calls:[{id:'title',context:{system_prompt:{$include:'wrapper'},
      user_prompt:'{{ entry.name }}',model:{id:'offline'}},offline_output:'{{ context.user_prompt }}'}]}]};
}

async function start() {
  let stderr='';
  server=spawn(bin,['--config',config,'serve','--team',team,'--listen','127.0.0.1:0'],
    {env,stdio:['ignore','ignore','pipe']});
  server.stderr.setEncoding('utf8').on('data',part=>stderr+=part);
  for(let i=0;i<200&&!serviceOrigin(stderr)&&server.exitCode===null;i++)await delay(30);
  url=serviceOrigin(stderr);
  assert.ok(url,stderr);
}

async function stop() {
  if(server?.exitCode===null && server.signalCode===null) {
    const exited=once(server,'exit');
    server.kill();
    await exited;
  }
}

function writeConfig(hidden=false) {
  const template=readFileSync('config.yaml','utf8')
    .replace(/(executable: |pythonpath: |web_dir: )(\.venv\/bin\/python|sdk\/python|web\/dist)/g,
      (_,prefix,path)=>prefix+resolve(path))
    .replace('    research: workflows/research.yaml',
      hidden ? '    hidden-autoload: missing-private-workflow.yaml' : '    {}');
  writeFileSync(config,template);
}

function accessCount(kind='catalog') {
  return Number(sql(`SELECT count(*) FROM cp_access WHERE scope='["primary","studio"]' AND actor='author' AND kind='${kind}'`));
}

async function withdrawalDuringAudit(path=impact, kind='catalog') {
  const prior=accessCount(kind);
  const lock=spawn('psql',['-XAt',env.TEST_DB],{env,stdio:['pipe','pipe','inherit']});
  const exited=once(lock,'exit');
  let output='';
  lock.stdout.on('data',part=>output+=part);
  lock.stdin.write("BEGIN;\nLOCK TABLE cp_access IN ACCESS EXCLUSIVE MODE;\nSELECT 'ready';\n");
  let pending;
  try {
    for(let i=0;i<100&&!output.includes('ready');i++)await delay(30);
    assert.match(output,/ready/);
    pending=fetchRoute('author',path);
    pending.catch(()=>{});
    // Wait until the actual response is blocked at its transactional read audit.
    let waiting=false;
    for(let i=0;i<120&&!waiting;i++) {
      waiting=sql("SELECT EXISTS(SELECT 1 FROM pg_stat_activity WHERE wait_event_type='Lock' AND query LIKE 'INSERT INTO cp_access%')")==='t';
      if(!waiting)await delay(25);
    }
    assert.ok(waiting,'component read did not reach the read audit');
    permit({authorAlpha:false});
  } finally {
    lock.stdin.end('COMMIT;\n\\q\n');
    assert.equal((await exited)[0],0);
  }
  const denied=await pending;
  assert.equal(denied.status,403);
  assert.equal(denied.value.code,'SOURCE_DENIED');
  assert.equal(denied.value.source_json,undefined);
  assert.equal(accessCount(kind),prior,'unauthorized disclosure must roll back its read audit');
  if(path===impact)assert.deepEqual((await route('author',path)).items,[]);
  else assert.equal((await route('author',path,undefined,403)).code,'SOURCE_DENIED');
  permit();
}

async function until(condition,message) {
  for(let i=0;i<120;i++) {
    if(condition()) return;
    await delay(25);
  }
  assert.fail(message);
}

async function cachedExpiry(path,body,key) {
  await stop();
  const authority='component-fixture', cell='component-cell';
  const keys=generateKeyPairSync('ed25519');
  const publicKey=keys.publicKey.export({format:'der',type:'spki'}).subarray(-32).toString('base64');
  const now=Math.floor(Date.now()/1000), expiry=now+9;
  const routes='routes.json';
  const envelopes=tenants.map(tenant=>{
    const payload=Buffer.from(JSON.stringify({format:1,authority,tenant:tenant.name,project:'studio',
      region:settings.region,cell,legal_regions:[settings.region],epoch:1,state:'active',
      previous_sha256:null,issued_at:now-1,expires_at:tenant.name==='primary'?expiry:now+300}));
    const signature=sign(null,Buffer.concat([Buffer.from('contextplay.placement.v1\0'),payload]),
      keys.privateKey);
    return {payload:payload.toString('base64'),signature:signature.toString('base64')};
  });
  writeFileSync(join(root,routes),JSON.stringify(envelopes));
  writeFileSync(team,JSON.stringify({...settings,placement:{cell,public_key:publicKey,authority,routes}}));
  run(bin,'--config',config,'placement','--team',team);
  await start();
  await route('owner',path,body,200,key); // Establish the receipt works under placement before delaying it.

  const locker=spawn('psql',['-XAt',env.TEST_DB],
    {env,stdio:['pipe','pipe','inherit']});
  const unlocked=once(locker,'exit');
  let lockReady=false, writer, writerExit, held=true, pending, swapped=false;
  locker.stdout.on('data',part=>{if(part.includes('ready'))lockReady=true;});
  locker.stdin.write("BEGIN;\nLOCK TABLE cp_requests IN ACCESS EXCLUSIVE MODE;\nSELECT 'ready';\n");
  try {
    await until(()=>lockReady,'could not lock the cached receipt table');
    pending=fetchRoute('owner',path,body,key);
    pending.catch(()=>{});
    await until(()=>sql("SELECT EXISTS(SELECT 1 FROM pg_stat_activity WHERE wait_event_type='Lock' AND query LIKE 'SELECT digest,response FROM cp_requests%')")==='t',
      'cached request did not reach the receipt read');
    renameSync(grants,grants+'.saved');
    swapped=true;
    run('mkfifo',grants);
    locker.stdin.end('COMMIT;\n\\q\n');
    held=false;
    assert.equal((await unlocked)[0],0);

    // FIFO open completes as soon as the server starts its second grant read.
    // Do not release real grant bytes until after the signed deadline.
    writer=spawn(process.execPath,['-e',
      'const fs=require("node:fs"); const fd=fs.openSync(process.argv[1],"w");'+
      'process.stdout.write("ready"); process.stdin.once("data",()=>{'+
      'fs.writeFileSync(fd,fs.readFileSync(process.argv[2]));fs.closeSync(fd);});',
      grants,grants+'.saved'],{env,stdio:['pipe','pipe','inherit']});
    writerExit=once(writer,'exit');
    let open=false;
    writer.stdout.on('data',part=>{if(part.includes('ready'))open=true;});
    await until(()=>open,'cached request did not start the final grant read');
    assert.ok(Date.now()<expiry*1000,'grant wait did not begin before signed expiry');
    await delay(Math.max(0,expiry*1000-Date.now())+250);
    writer.stdin.end('release');
    assert.equal((await writerExit)[0],0);
    const stale=await pending;
    assert.equal(stale.status,503);
    assert.equal(stale.value.code,'PLACEMENT_UNAVAILABLE');
    // Distinguish a transactional refusal from the outer HTTP routing fallback.
    assert.equal(stale.value.message,'Placement expired before publication');
    assert.equal(stale.value.preview_digest,undefined);
  } finally {
    if(held) locker.stdin.end('ROLLBACK;\n\\q\n');
    await unlocked;
    if(writer && writer.exitCode===null && writer.signalCode===null) writer.kill();
    if(writerExit) await writerExit;
    if(swapped) {
      // Unblock an outstanding FIFO open even when an earlier assertion failed.
      try {
        closeSync(openSync(grants,constants.O_WRONLY|constants.O_NONBLOCK));
      } catch(error) {
        if(!['ENXIO','ENOENT'].includes(error.code))throw error;
      }
      renameSync(grants+'.saved',grants);
    }
  }
}

try {
  permit();
  writeConfig();
  writeFileSync(team,JSON.stringify(settings));
  run('initdb','-U','contextplay','-D',db,'-A','trust','--no-locale','-E','UTF8');
  run('pg_ctl','-D',db,'-l',join(root,'postgres.log'),'-o',
    "-k "+root+" -c listen_addresses='' -c shared_buffers=16MB",'-w','start');
  started=true;
  await start();

  const alphaManifest=manifest('alpha','Use the approved title style.');
  const registration={id:'alpha',manifest:alphaManifest};
  const encoded=JSON.stringify(registration);
  const registerKey='register-alpha';
  for(const ambiguous of [
    '{"id":"beta",'+encoded.slice(1),
    encoded.replace('"fragments":{','"fragments":{"tone":"discarded duplicate",')
  ]) {
    assert.notEqual(ambiguous,encoded);
    const result=await fetchRoute('owner',workflows,ambiguous,registerKey,{raw:true});
    assert.equal(result.status,400);
    assert.equal(result.value.code,'INVALID_INPUT');
  }
  const alpha=await route('owner',workflows,registration,200,registerKey);
  const beta=await route('owner',workflows,{id:'beta',manifest:manifest('beta','Hidden alternate voice.')});
  const base=alpha.lock.components['title-style'];
  assert.match(base.revision,sha);
  assert.notEqual(base.revision,beta.lock.components['title-style'].revision);
  for(const actor of ['viewer','editor','writer','payload']) await route(actor,impact,undefined,403);
  assert.deepEqual((await route('outsider',impact)).items,[]);
  const prior=accessCount();
  const visible=await route('author',impact);
  assert.deepEqual(Object.keys(visible).sort(),['component','items','scope']);
  assert.equal(visible.component,'title-style');
  assert.equal(visible.scope,'visible_workflows');
  assert.deepEqual(visible.items.map(i=>i.id),['alpha']);
  assert.equal(visible.items[0].revision,base.revision);
  assert.deepEqual(visible.items[0].bindings,{'writer/title':['system_prompt']});
  assert.deepEqual(visible.items[0].downstream_agents,['writer']);
  assert.equal(accessCount(),prior+1);
  assert.equal(sql("SELECT count(*) FROM cp_access WHERE actor='author' AND kind='catalog' AND workflow='beta'"),'0');
  assert.deepEqual((await route('owner',impact)).items.map(i=>i.id),['alpha','beta']);

  const revision=workflows+'/alpha/component-revisions';
  const states=workflows+'/alpha/component-states/';
  const source=(version,component='title-style')=>workflows+'/alpha/component-sources/'+version+'/'+component;
  const pinnedSource=source(alpha.default_version);
  const body={component:'title-style',expected_revision:base.revision,branch:'main',
    expected_generation:1,replacement:'Use a concise title.',preview:true};
  for(const actor of ['viewer','editor','observer']) await route(actor,revision,body,403);
  await route('viewer',states+alpha.default_version,undefined,403);
  const savedBase=await route('observer',states+alpha.default_version);
  assert.equal(savedBase.components['title-style'].revision,base.revision);
  for(const actor of ['viewer','editor','writer','payload'])await route(actor,pinnedSource,undefined,403);
  await route('outsider',pinnedSource,undefined,404);
  const resourceReads=accessCount('resource');
  const raw=await route('author',pinnedSource);
  assert.deepEqual(Object.keys(raw).sort(),['basis','component','fragment','revision','source_json','version']);
  assert.equal(raw.component,'title-style');
  assert.equal(raw.fragment,'tone');
  assert.equal(raw.basis,'registration');
  assert.equal(raw.version,alpha.default_version);
  assert.equal(raw.revision,base.revision);
  assert.equal(JSON.parse(raw.source_json),alphaManifest.fragments.tone);
  assert.equal(accessCount('resource'),resourceReads+1);
  await route('author',source(alpha.default_version,'unknown-component'),undefined,404);
  const denied=await route('author',workflows+'/beta/component-revisions',body,403);
  assert.equal(denied.code,'SOURCE_DENIED');

  const preview=await route('author',revision,body,200,'preview');
  assert.match(preview.preview_digest,sha);
  assert.notEqual(preview.revision,base.revision);
  assert.equal(preview.generation,1);
  assert.deepEqual(await route('author',revision,body,200,'preview'),preview);
  const {replacement,...proposal}=body;
  const textProposal={...proposal,replacement_json:JSON.stringify(replacement)};
  assert.deepEqual(await route('author',revision,textProposal,200,'preview'),preview);
  await route('author',revision,{...body,replacement_json:JSON.stringify(replacement)},400);
  await route('author',revision,{...proposal,replacement_json:'{"key":1,"key":2}'},400);
  const writerPreview=await route('writer',revision,body);
  assert.notEqual(writerPreview.preview_digest,preview.preview_digest);

  const other=await route('outsider',workflows,{id:'alpha',manifest:alphaManifest});
  assert.equal(other.default_version,alpha.default_version);
  const otherPreview=await route('outsider',revision,body,200,'preview');
  assert.notEqual(otherPreview.preview_digest,preview.preview_digest);
  const save={...body,preview:false,expected_preview:preview.preview_digest};
  assert.equal((await route('outsider',revision,save,409)).code,'STALE_PLAN');

  await withdrawalDuringAudit();
  await withdrawalDuringAudit(pinnedSource,'resource');
  permit({authorAlpha:false});
  assert.equal((await route('author',revision,body,403,'preview')).code,'SOURCE_DENIED');
  await route('author',states+alpha.default_version,undefined,403);
  permit();
  const saved=await route('author',revision,save,200,'save');
  assert.equal(saved.generation,2);
  assert.equal(saved.version.parent_version,alpha.default_version);
  assert.equal(saved.version.effective_context.writer.title.system_prompt,body.replacement);
  assert.deepEqual(await route('author',revision,save,200,'save'),saved);
  const state=await route('author',states+saved.version.id);
  assert.equal(state.components['title-style'].revision,preview.revision);
  assert.equal((await route('author',revision,save,409)).code,'STALE_GENERATION');
  const savedSource=await route('author',source(saved.version.id));
  assert.equal(JSON.parse(savedSource.source_json),body.replacement);
  assert.equal(savedSource.revision,preview.revision);
  assert.equal(savedSource.basis,'component_revision');
  assert.deepEqual(await route('author',pinnedSource),raw);
  await route('outsider',source(saved.version.id),undefined,404);

  if(process.env.CONTEXTPLAY_COMPONENT_BROWSER==='1') {
    execFileSync(process.env.PLAYWRIGHT_PYTHON || 'python3',['web/tests/component_team.py'],{
      env:{PATH:process.env.PATH,HOME:process.env.HOME,TMPDIR:root,
        ...(process.env.PLAYWRIGHT_BROWSERS_PATH
          ? {PLAYWRIGHT_BROWSERS_PATH:process.env.PLAYWRIGHT_BROWSERS_PATH} : {}),
        CONTEXTPLAY_COMPONENT_URL:url,CONTEXTPLAY_COMPONENT_PROJECT:'studio',
        CONTEXTPLAY_COMPONENT_TOKEN:env.TOKEN_author,CONTEXTPLAY_COMPONENT_VIEWER_TOKEN:env.TOKEN_viewer,
        CONTEXTPLAY_COMPONENT_WORKFLOW:'alpha',CONTEXTPLAY_COMPONENT_ID:'title-style',
        CONTEXTPLAY_COMPONENT_BASE_VERSION:alpha.default_version,CONTEXTPLAY_COMPONENT_VERSION:saved.version.id,
        CONTEXTPLAY_COMPONENT_REVISION:preview.revision,CONTEXTPLAY_COMPONENT_SOURCE:body.replacement},
      stdio:'inherit',timeout:130000
    });
  }

  const erasure=await route('owner',workflows+'/alpha/erasure-plan',{});
  await route('owner',workflows+'/alpha/erase',
    {plan:erasure.id,confirm:'alpha',expected_digest:erasure.fingerprint});
  assert.deepEqual((await route('owner',impact)).items.map(i=>i.id),['beta']);
  assert.deepEqual((await route('author',impact)).items,[]);
  assert.equal((await route('author',revision,save,409,'save')).code,'WORKFLOW_ERASED');
  assert.equal((await route('author',pinnedSource,undefined,409)).code,'WORKFLOW_ERASED');
  assert.equal(JSON.parse((await route('outsider',pinnedSource)).source_json),alphaManifest.fragments.tone);
  assert.deepEqual((await route('outsider',impact)).items.map(i=>i.id),['alpha']);

  // An ungranted configured workflow must never surface its autoload failure.
  await stop();
  writeConfig(true);
  await start();
  assert.deepEqual((await route('author',impact)).items,[]);
  assert.deepEqual((await route('owner',impact)).items.map(i=>i.id),['beta']);
  assert.deepEqual((await route('outsider',impact)).items.map(i=>i.id),['alpha']);
  const betaState=await route('owner',workflows+'/beta/component-states/'+beta.default_version);
  assert.equal(betaState.components['title-style'].revision,beta.lock.components['title-style'].revision);
  const betaSource=workflows+'/beta/component-sources/'+beta.default_version+'/title-style';
  assert.equal(JSON.parse((await route('owner',betaSource)).source_json),'Hidden alternate voice.');
  const betaRevision=workflows+'/beta/component-revisions';
  const betaBody={...body,expected_revision:betaState.components['title-style'].revision};
  const betaPreview=await route('owner',betaRevision,betaBody,200,'beta-preview');
  assert.match(betaPreview.preview_digest,sha);
  await cachedExpiry(betaRevision,betaBody,'beta-preview');
  const fencedSource=await route('owner',betaSource,undefined,503);
  assert.equal(fencedSource.code,'PLACEMENT_UNAVAILABLE');
  assert.equal(fencedSource.source_json,undefined);
  console.log('Team components verified: source reads, role gates, tenant previews, live grants, placement and erasure');
} finally {
  await stop();
  try {
    if(started)run('pg_ctl','-D',db,'-m','fast','-w','stop');
  } finally {
    rmSync(root,{recursive:true,force:true});
  }
}

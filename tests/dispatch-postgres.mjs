// Exercise the Rust authority and both SDKs against an isolated PostgreSQL instance.
import assert from 'node:assert/strict';
import {execFile, spawn, spawnSync} from 'node:child_process';
import {createHash, generateKeyPairSync, randomUUID, sign} from 'node:crypto';
import {once} from 'node:events';
import {copyFileSync, mkdtempSync, mkdirSync, readFileSync, readdirSync, realpathSync, rmSync, writeFileSync} from 'node:fs';
import {createServer} from 'node:http';
import {join, resolve} from 'node:path';
import {setTimeout as delay} from 'node:timers/promises';
import {promisify} from 'node:util';
import {DispatchLedger} from '../sdk/typescript/dist/dispatch.js';
import {canonical, digest} from '../sdk/typescript/dist/index.js';
import {assertQuotas, provisionQuotas} from './dispatch-quotas.mjs';

const exec = promisify(execFile);
const directory = realpathSync(mkdtempSync('/tmp/cp-dpg-'));
const cluster = join(directory, 'pg');
const sockets = join(directory, 'socket');
const port = 5432; // The cluster listens only on its own private socket.
const authorityId = randomUUID();
const dbname = 'postgres';
const admin = 'dispatch_admin';
const runtime = 'dispatch_runtime';
const reconcileKeyEnv = 'CONTEXTPLAY_RECONCILE_PUBLIC_KEY';
const {publicKey, privateKey} = generateKeyPairSync('ed25519');
const publicBytes = publicKey.export({type:'spki',format:'der'}).subarray(-32).toString('base64');
const authorityEnv = {[reconcileKeyEnv]:publicBytes};
const pgEnv = {PATH:process.env.PATH,LC_ALL:'C'};
process.env[reconcileKeyEnv] = publicBytes;
const executable = resolve('target/debug/contextplay-dispatch');
const python = resolve('.venv/bin/python');
const template = readFileSync('sdk/dispatch.example.yaml','utf8');
const tenant = 'sandbox';
const model = 'qwen2.5:0.5b';
const provider = 'ollama-loopback';
const body = {model,messages:[{role:'user',content:'PRIVATE-PROMPT-Z5F 雪🧪'}]};
const plan = {scope:'prompt',campaign:'synthetic'};
const reply = {value:'PRIVATE-RESPONSE-D9A', inputTokens:15, outputTokens:3};
const sends = [];
const server = createServer(async (request, response) => {
  const chunks = [];
  for await (const chunk of request) chunks.push(chunk);
  sends.push({body:JSON.parse(Buffer.concat(chunks)), intent:request.headers['x-contextplay-intent']});
  response.setHeader('Content-Type','application/json');
  response.end(JSON.stringify(reply));
});
let endpoint;
let started = false;

function shell(bin, args, options = {}) {
  const result = spawnSync(bin, args, {encoding:'utf8', timeout:20_000, ...options});
  assert.ifError(result.error);
  return result;
}
function checked(bin, args) {
  const result = shell(bin, args, {env:pgEnv});
  assert.equal(result.status,0,result.stderr);
  return result.stdout;
}
function pg(action) {
  const args = ['-D',cluster,'-w'];
  if (action === 'start') {
    args.push('-l',join(directory,'postgres.log'),'-o',
      `-p ${port} -k "${sockets}" -c listen_addresses='' -c shared_buffers=16MB`);
  } else {
    args.push('-m','fast');
  }
  const result = shell('pg_ctl',[...args,action],{env:pgEnv});
  if (result.status !== 0) {
    const log = readFileSync(join(directory,'postgres.log'),'utf8');
    throw new Error(result.stderr + log);
  }
  started = action === 'start';
}
const psqlArgs = (user, database) => ['-X','-v','ON_ERROR_STOP=1',
  '-h',sockets,'-p',String(port),'-U',user,'-d',database];
function psql(args, user = admin, expected = 0, database = dbname) {
  const result = shell('psql',[...psqlArgs(user,database),...args],{env:pgEnv});
  assert.equal(result.status,expected,result.stderr);
  return result;
}
function postgres(options = {}) {
  return {socket_dir:sockets,port,dbname,user:runtime,authority_id:authorityId,...options};
}
function assertQuotaUpgrade() {
  const database = 'dispatch_upgrade';
  const authority = randomUUID();
  psql(['-c',`CREATE DATABASE ${database}`]);
  const script = readFileSync('scripts/dispatch-postgres.sql','utf8');
  const marker = '\\set dispatch_provision_transaction true';
  assert.ok(script.includes(marker),'fresh provisioning includes the separate upgrade');
  const legacyPath = join(directory,'schema-v1.sql');
  writeFileSync(legacyPath,script.split(marker)[0]+'COMMIT;\n',{mode:0o600});
  const sql = (args,expected = 0) => psql(args,admin,expected,database);
  const runtimeArg = ['-v',`runtime_role=${runtime}`];
  sql([...runtimeArg,'-v',`authority_id=${authority}`,'-f',legacyPath]);
  assert.equal(sql(['-Atc','SELECT schema_version FROM contextplay_dispatch.authority']).stdout.trim(),'1');
  sql(['-c',`INSERT INTO contextplay_dispatch.campaigns
    (tenant, project, workflow, campaign, fingerprint, latest_time)
    VALUES ('legacy-tenant','legacy-project','legacy-workflow','legacy-campaign','legacy-fingerprint',1)`]);
  const upgrade = [...runtimeArg,'-f','scripts/dispatch-quotas.sql'];
  sql(upgrade);
  assert.equal(sql(['-Atc',`SELECT schema_version, authority_id, region,
    (SELECT fingerprint FROM contextplay_dispatch.campaigns)
    FROM contextplay_dispatch.authority`]).stdout.trim(),`2|${authority}|local|legacy-fingerprint`);
  assert.match(sql(upgrade,3).stderr,/requires authority schema v1/);

  const path = join(directory,'upgraded.yaml');
  policy(path,{store:postgres({dbname:database,authority_id:authority}),campaign:'upgraded'});
  command(path,{op:'init'});
  const pending = command(path,reservation('upgrade-drain'));
  const newRule = ['-c',`INSERT INTO contextplay_dispatch.quotas (tenant, max_concurrency)
    VALUES ('upgrade-rule', 1)`];
  assert.match(sql(newRule,1).stderr,/requires all campaigns to drain/);
  command(path,settlement(pending));
  assert.match(sql(newRule,1).stderr,/requires all campaigns to drain/);
  // Backdate only the synthetic campaign, then check installation after the quiet window.
  sql(['-c',`UPDATE contextplay_dispatch.campaigns SET latest_time =
    floor(extract(epoch FROM clock_timestamp()))::bigint - 61 WHERE campaign = 'upgraded'`]);
  sql(newRule);
}
function policy(path, {
  store = postgres(), scope = tenant, campaign = 'local-evidence-1',
  maxCalls = 20, maxTokens = 50_000, maxUnits = 65_000, lease = 90
} = {}) {
  const storage = typeof store === 'string' ? `database: ${JSON.stringify(store)}`
    : `postgres: ${JSON.stringify(store)}`;
  const contents = template.replace('database: ./receipts/campaign.sqlite3', storage)
    .replace('tenant: sandbox', `tenant: ${scope}`)
    .replace('campaign: local-evidence-1', `campaign: ${campaign}`)
    .replace('max_calls: 20', `max_calls: ${maxCalls}`)
    .replace('max_tokens: 50000', `max_tokens: ${maxTokens}`)
    .replace('max_units: 65000', `max_units: ${maxUnits}`)
    .replace('lease_seconds: 90', `lease_seconds: ${lease}`)
    .replace('http://127.0.0.1:11434/api/chat',endpoint);
  writeFileSync(path,contents,{mode:0o600});
}
const args = (path, sha256) => ['--config',path,
  ...(sha256 ? ['--expected-config-sha256',sha256] : [])];
function command(path, operation, code, sha256) {
  const result = shell(executable,args(path,sha256),{input:JSON.stringify(operation),env:authorityEnv});
  assert.equal(result.stderr,'');
  assert.equal(result.status,code ? 2 : 0,`${operation.op}: ${result.stdout}`);
  const output = JSON.parse(result.stdout);
  if (code) assert.deepEqual(output,{ok:false,code});
  else assert.equal(output.ok,true);
  return output;
}
function asyncCommand(path, operation, accepted) {
  return new Promise((resolve, reject) => {
    const child = execFile(executable,args(path),{
      encoding:'utf8',env:authorityEnv,timeout:5000
    },(error,stdout,stderr) => {
      if (stderr || !accepted.includes(error?.code ?? 0)) {
        reject(new Error(`${operation.op} failed: ${stdout} ${stderr}`,{cause:error}));
      } else {
        resolve(stdout);
      }
    });
    child.stdin.on('error',reject);
    child.stdin.end(JSON.stringify(operation));
  }).then(JSON.parse);
}
const status = (path, query) => command(path,{op:'status',...query});
const reservation = (run_id, extra = {}) => ({
  op:'reserve',run_id,scope:'prompt',arm:'candidate',step:'title',visit:1,
  run_digest:digest(plan),request_digest:digest(body),provider,model,endpoint,
  max_input_tokens:100,max_output_tokens:25,...extra
});
const settlement = ({intent,fence},input_tokens = 15,output_tokens = 3) =>
  ({op:'complete',intent,fence,input_tokens,output_tokens});
const uncertainty = ({intent,fence}) => ({op:'uncertain',intent,fence});
function proof(intent, evidence, outcome = 'completed', tokens = [10,2], campaign = 'local-evidence-1') {
  const item = {
    format:'contextplay.dispatch-reconciliation.v1',tenant,project:'studio',
    workflow:'slides',campaign,intent,evidence,outcome,
    input_tokens:tokens[0],output_tokens:tokens[1],
  };
  return {op:'reconcile',proof:item,signature:sign(null,Buffer.from(canonical(item)),privateKey).toString('base64')};
}
const policyHash = path => createHash('sha256').update(readFileSync(path)).digest('hex');
const nodeClient = (path, configSha256) =>
  new DispatchLedger({config:path,configSha256,executable,reconcileKeyEnv,provider,model,endpoint});
const call = runId => ({runId,plan,scope:'prompt',arm:'candidate',step:'title',visit:1,
  maxInputTokens:100,maxOutputTokens:25});
async function send(snapshot, signal, intent) {
  const response = await fetch(endpoint,{method:'POST',body:canonical(snapshot),signal,
    redirect:'error',headers:{'Content-Type':'application/json','X-ContextPlay-Intent':intent}});
  assert.equal(response.status,200);
  return response.json();
}
async function pythonClient(path, runId, configSha256, {measureBody = false} = {}) {
  const code = `
import json
import sys
from urllib.request import Request, urlopen

from contextplay.dispatch import DispatchConfig, DispatchError, DispatchLedger

data = json.loads(sys.argv[1])
operation = data["operation"]
operation.pop("op")
if data["measureBody"]:
    operation["request_bytes"] = len(data["body"].encode("utf-8"))
try:
    ledger = DispatchLedger(DispatchConfig(executable=data["executable"], config=data["config"],
        config_sha256=data.get("configSha256")))
    permit = ledger.reserve(**operation)
    request = Request(operation["endpoint"], data=data["body"].encode(),
        headers={"Content-Type": "application/json", "X-ContextPlay-Intent": permit.intent})
    with urlopen(request, timeout=3) as response:
        usage = json.load(response)
    ledger.complete(permit, input_tokens=usage["inputTokens"], output_tokens=usage["outputTokens"])
    sys.stdout.write(usage["value"])
except DispatchError as error:
    sys.stdout.write(error.code)
`;
  const {stdout,stderr} = await exec(python,['-c',code,JSON.stringify({
    executable,config:path,configSha256,operation:reservation(runId),body:canonical(body),measureBody
  })],{env:authorityEnv,encoding:'utf8',timeout:10_000});
  assert.equal(stderr,'');
  return stdout;
}

function parityStream(path) {
  const samples = [];
  const sample = query => {
    const record = status(path,query);
    record.attempts = record.attempts.map(({intent,expires_at,...facts}) => facts);
    samples.push(record);
    return record;
  };
  command(path,{op:'init'});
  const request = reservation('first');
  const first = command(path,request);
  sample();
  command(path,request,'DISPATCH_BLOCKED');
  command(path,settlement({...first,fence:'0'.repeat(64)}),'STALE_FENCE');
  command(path,settlement(first));
  command(path,settlement(first),'STALE_FENCE');
  command(path,{...request,request_digest:'0'.repeat(64)},'REQUEST_MISMATCH');
  command(path,{...request,run_digest:'0'.repeat(64)},'RUN_MISMATCH');
  const second = command(path,reservation('second'));
  command(path,uncertainty(second));
  command(path,settlement(second),'STALE_FENCE');
  sample({state:'uncertain'});
  const reconciled = proof(second.intent,'PRIVATE-EVIDENCE-K4M');
  command(path,{...reconciled,proof:{...reconciled.proof,output_tokens:1}},'INVALID_PROOF');
  assert.equal(command(path,reconciled).state,'completed');
  command(path,reservation('second'),'DISPATCH_BLOCKED');
  const third = command(path,reservation('third'));
  command(path,uncertainty(third));
  command(path,proof(third.intent,'PRIVATE-EVIDENCE-K4M','absent',[0,0]),'EVIDENCE_REUSED');
  assert.equal(command(path,proof(third.intent,'PRIVATE-ABSENCE-Q7V','absent',[0,0])).state,'absent');
  const retry = command(path,reservation('third'));
  command(path,settlement(third),'STALE_FENCE');
  command(path,settlement(retry));
  const page = sample({limit:2});
  assert.equal(page.next,2);
  assert.equal(sample({after:page.next}).next,null);
  const last = sample({run_id:'third'});
  assert.deepEqual(last.attempts.map(attempt => attempt.state),['absent','completed']);
  assert.deepEqual(last.totals,{attempts:4,reserved_tokens:0,reserved_units:0,
    pending_tokens:0,pending_units:0,consumed_tokens:48,consumed_units:72,
    released_tokens:452,released_units:728});
  return {samples, fence:first.fence};
}

async function assertCap(campaign, blockedCode, settings, sameVisit = false) {
  const path = join(directory,`${campaign}.yaml`);
  policy(path,{campaign,...settings});
  command(path,{op:'init'});
  const results = await Promise.all(Array.from({length:8},(_,index) =>
    asyncCommand(path,reservation(sameVisit ? 'race' : `race-${index}`),[0,2])));
  const admitted = results.filter(result => result.ok);
  assert.equal(admitted.length,1,JSON.stringify(results.map(result => result.code)));
  for (const refusal of results.filter(result => !result.ok)) {
    assert.deepEqual(refusal,{ok:false,code:blockedCode});
  }
  const initial = status(path);
  assert.equal(initial.totals.attempts,1);
  assert.equal(initial.totals.reserved_units,200);
  command(path,uncertainty(admitted[0]));
  assert.equal(status(path).totals.pending_units,200);
  if (!sameVisit) command(path,reservation('fresh'),'BUDGET_EXHAUSTED');
}

async function settlementPastExpiry() {
  const path = join(directory,'blocked-settlement.yaml');
  policy(path,{campaign:'blocked-settlement',lease:4});
  command(path,{op:'init'});
  const permit = command(path,reservation('blocked-settlement'));
  const locker = spawn('psql',psqlArgs(admin,dbname),{
    env:{...pgEnv,PGAPPNAME:'dispatch-expiry-locker'},stdio:['pipe','ignore','pipe'],timeout:8000,
  });
  const lockerExit = once(locker,'close');
  let lockerError = '';
  locker.stderr.on('data',chunk => { lockerError += chunk; });
  try {
    locker.stdin.write(`BEGIN;
      SELECT intent FROM contextplay_dispatch.attempts WHERE intent = '${permit.intent}' FOR UPDATE;
`);
    let rowLocked = false;
    for (let attempt = 0; attempt < 30 && !rowLocked; attempt++) {
      rowLocked = psql(['-Atc',`SELECT EXISTS (SELECT 1 FROM pg_stat_activity
        WHERE application_name = 'dispatch-expiry-locker' AND state = 'idle in transaction'
        AND query LIKE '%FOR UPDATE%')`]).stdout.trim() === 't';
      if (!rowLocked) await delay(20);
    }
    assert.ok(rowLocked,lockerError || 'admin did not lock the attempt row');

    // Align to the database clock and start within the two-second lock timeout.
    psql(['-Atc',`SELECT pg_sleep(GREATEST(0, ${permit.expires_at} - 1.1
      - extract(epoch FROM clock_timestamp()))::double precision)`]);
    const settlementOutcome = Promise.allSettled([asyncCommand(path,settlement(permit),[2])]);
    let waitingBeforeExpiry = false;
    for (let attempt = 0; attempt < 30 && !waitingBeforeExpiry; attempt++) {
      const [beforeExpiry,waiting] = psql(['-Atc',`
        SELECT extract(epoch FROM clock_timestamp()) < ${permit.expires_at},
          EXISTS (SELECT 1 FROM pg_stat_activity WHERE application_name = 'contextplay-dispatch'
          AND wait_event_type = 'Lock' AND query LIKE 'SELECT max_input, max_output, units, expires_at%')
      `]).stdout.trim().split('|');
      if (beforeExpiry !== 't') break;
      waitingBeforeExpiry = waiting === 't';
      if (!waitingBeforeExpiry) await delay(20);
    }

    locker.stdin.end(`SELECT pg_sleep(GREATEST(0, ${permit.expires_at} + 0.05
      - extract(epoch FROM clock_timestamp()))::double precision); COMMIT;
`);
    const [exit] = await lockerExit;
    const [outcome] = await settlementOutcome;
    assert.equal(exit,0,lockerError);
    assert.ok(waitingBeforeExpiry,'settlement did not wait on the attempt row before lease expiry');
    assert.equal(outcome.status,'fulfilled',String(outcome.reason));
    assert.deepEqual(outcome.value,{ok:false,code:'STALE_FENCE'});
    const {attempts,totals} = status(path);
    assert.deepEqual(attempts.map(attempt => attempt.state),['uncertain']);
    assert.equal(totals.pending_tokens,125);
    assert.equal(totals.pending_units,200);
    assert.equal(totals.consumed_units,0);
  } finally {
    if (locker.exitCode === null) locker.kill();
    await lockerExit;
  }
}

try {
  mkdirSync(sockets,{mode:0o700});
  checked('initdb',['-U',admin,'-D',cluster,'-A','trust','--no-locale','-E','UTF8']);
  pg('start');
  server.listen(0,'127.0.0.1');
  await once(server,'listening');
  endpoint = `http://127.0.0.1:${server.address().port}/api/chat`;

  const path = join(directory,'postgres.yaml');
  const sqlitePolicy = join(directory,'sqlite','policy.yaml');
  mkdirSync(join(directory,'sqlite'),{mode:0o700});
  policy(sqlitePolicy,{store:'ledger.sqlite'});
  const sqlite = parityStream(sqlitePolicy);
  policy(path);
  psql(['-c',`CREATE ROLE ${runtime} LOGIN; CREATE ROLE dispatch_denied LOGIN;`]);
  command(path,reservation('unprovisioned'),'STORAGE_ERROR');
  assertQuotaUpgrade();
  psql(['-v',`authority_id=${authorityId}`,'-v',`runtime_role=${runtime}`,'-f','scripts/dispatch-postgres.sql']);
  command(path,reservation('missing-campaign'),'LEDGER_MISSING');
  const bodyBytes = Buffer.byteLength(canonical(body));
  const quotas = provisionQuotas({directory,provider,model,bodyBytes,psql,policy,postgres,command});

  const pgEvidence = parityStream(path);
  assert.deepEqual(pgEvidence.samples,sqlite.samples);
  command(path,{op:'init'},'LEDGER_EXISTS');
  const denied = join(directory,'denied.yaml');
  policy(denied,{store:postgres({user:'dispatch_denied'})});
  command(denied,reservation('no-authority-grants'),'STORAGE_ERROR');
  const owner = join(directory,'owner.yaml');
  policy(owner,{store:postgres({user:admin})});
  command(owner,reservation('authority-owner'),'STORAGE_ERROR');
  assert.match(psql(['-c','UPDATE contextplay_dispatch.authority SET schema_version = 99'],runtime,1).stderr,/permission denied/);
  assert.match(psql(['-c','DROP SCHEMA contextplay_dispatch CASCADE'],runtime,1).stderr,/must be owner|permission denied/);

  const wrongAuthority = join(directory,'wrong-authority.yaml');
  policy(wrongAuthority,{store:postgres({authority_id:randomUUID()})});
  command(wrongAuthority,reservation('wrong-authority'),'POLICY_MISMATCH');
  command(wrongAuthority,{op:'init'},'POLICY_MISMATCH');
  // A template copy contains the right UUID and an earlier copy of every campaign.
  psql(['-c','CREATE DATABASE dispatch_clone TEMPLATE postgres'],admin,0,'template1');
  const copiedDatabase = join(directory,'copied-database.yaml');
  policy(copiedDatabase,{store:postgres({dbname:'dispatch_clone'})});
  command(copiedDatabase,reservation('wrong-database'),'POLICY_MISMATCH');
  command(copiedDatabase,{op:'init'},'POLICY_MISMATCH');
  const wrongPolicy = join(directory,'wrong-policy.yaml');
  policy(wrongPolicy,{maxCalls:21});
  command(wrongPolicy,reservation('wrong-policy'),'POLICY_MISMATCH');
  command(wrongPolicy,{op:'init'},'LEDGER_EXISTS');
  const mixed = join(directory,'mixed.yaml');
  writeFileSync(mixed,readFileSync(path,'utf8')+'\ndatabase: ./fallback.sqlite\n',{mode:0o600});
  command(mixed,reservation('mixed'),'INVALID_CONFIG');

  const copyDir = join(directory,'operator-copy');
  mkdirSync(copyDir,{mode:0o700});
  const copied = join(copyDir,'restored.yaml');
  copyFileSync(path,copied); // Snapshot local operator files before any SDK dispatch.
  const pinnedHash = policyHash(copied);
  const sdkOutcomes = await Promise.all([
    nodeClient(path,pinnedHash).invoke(call('sdk-race'),body,send).catch(error => error.code),
    pythonClient(copied,'sdk-race',pinnedHash),
  ]);
  assert.deepEqual(sdkOutcomes.sort(),['DISPATCH_BLOCKED',reply.value].sort());
  assert.equal(sends.length,1);
  assert.deepEqual(sends[0].body,body);
  assert.equal(status(path,{run_id:'sdk-race'}).attempts[0].intent,sends[0].intent);

  const other = join(directory,'other-tenant.yaml');
  policy(other,{scope:'sandbox-other'});
  command(other,{op:'init'});
  assert.equal(status(other).totals.attempts,0);
  assert.equal(status(other,{run_id:'sdk-race'}).attempts.length,0);
  const swap = join(directory,'swapped.yaml');
  copyFileSync(path,swap);
  const pinnedNode = nodeClient(swap,policyHash(swap));
  copyFileSync(other,swap); // A valid policy for another initialized campaign.
  command(swap,reservation('swapped'),'POLICY_MISMATCH',pinnedHash);
  await assert.rejects(pinnedNode.invoke(call('swapped'),body,send),{code:'POLICY_MISMATCH'});
  assert.equal(await pythonClient(swap,'swapped',pinnedHash),'POLICY_MISMATCH');
  assert.equal(sends.length,1);
  assert.equal(status(other).totals.attempts,0);
  assert.equal(await pythonClient(other,'sdk-race'),reply.value);
  assert.equal(status(other).totals.attempts,1);
  assert.equal(status(path,{run_id:'sdk-race'}).attempts.length,1);
  assert.notEqual(sends[0].intent,sends[1].intent);
  command(other,proof(sends[0].intent,'wrong-tenant'),'INVALID_PROOF');
  const isolated = command(path,reservation('isolated'));
  command(other,settlement(isolated),'STALE_FENCE');
  command(path,settlement(isolated));

  await assertCap('one-visit','DISPATCH_BLOCKED',{},true);
  await assertCap('call-cap','BUDGET_EXHAUSTED',{maxCalls:1});
  await assertCap('token-cap','BUDGET_EXHAUSTED',{maxTokens:125});
  await assertCap('units-cap','BUDGET_EXHAUSTED',{maxUnits:200});

  await settlementPastExpiry();

  await assertQuotas({directory,runtime,body,bodyBytes,quotas,
    reply,sends,psql,policy,command,asyncCommand,reservation,settlement,uncertainty,proof,status,
    nodeClient,pythonClient,call,send});

  const expiry = join(directory,'expiry.yaml');
  policy(expiry,{campaign:'expiry',lease:2});
  command(expiry,{op:'init'});
  const pending = command(expiry,reservation('in-flight'));
  const sendsBeforeOutage = sends.length;
  await assert.rejects(nodeClient(path).invoke(call('settlement-outage'),body,async (...request) => {
    const result = await send(...request);
    pg('stop');
    return result;
  }),{code:'DISPATCH_UNCERTAIN'});
  assert.equal(started,false);
  await assert.rejects(nodeClient(path).invoke(call('new-while-down'),body,send),{code:'STORAGE_ERROR'});
  assert.equal(await pythonClient(path,'new-while-down'),'STORAGE_ERROR');
  command(expiry,settlement(pending),'STORAGE_ERROR');
  assert.equal(sends.length,sendsBeforeOutage+1);
  assert.deepEqual(readdirSync(copyDir),['restored.yaml']);
  assert.equal(readdirSync(directory).some(name => /sqlite|checkpoint/.test(name) && name !== 'sqlite'),false);
  await delay(Math.max(0,pending.expires_at * 1000 - Date.now() + 100));
  pg('start');
  command(expiry,settlement(pending),'STALE_FENCE');
  command(expiry,reservation('in-flight'),'DISPATCH_BLOCKED');
  assert.equal(status(expiry,{state:'uncertain'}).totals.pending_units,200);
  const unsettled = status(path,{run_id:'settlement-outage'}).attempts;
  assert.equal(unsettled.length,1);
  assert.equal(unsettled[0].intent,sends.at(-1).intent);
  assert.ok(['pending','uncertain'].includes(unsettled[0].state));
  await assert.rejects(nodeClient(copied).invoke(call('settlement-outage'),body,send),{code:'DISPATCH_BLOCKED'});
  await assert.rejects(nodeClient(copied).invoke(call('sdk-race'),body,send),{code:'DISPATCH_BLOCKED'});
  assert.equal(await pythonClient(path,'fresh-after-restart'),reply.value);
  assert.equal(sends.length,sendsBeforeOutage+2);

  const dump = checked('pg_dump',['-h',sockets,'-p',String(port),'-U',admin,'-d',dbname,
    '--schema=contextplay_dispatch','--data-only']);
  assert.ok(dump.includes(sends[0].intent),'the dump contains real authority records');
  assert.ok(dump.includes(digest(body)),'the authority persists the request digest');
  const publicStatus = JSON.stringify(status(path));
  for (const secret of [pgEvidence.fence,pending.fence,body.messages[0].content,reply.value,
    'PRIVATE-EVIDENCE-K4M','PRIVATE-ABSENCE-Q7V']) {
    assert.equal(dump.includes(secret),false,'the authority dump contains private data');
    assert.equal(publicStatus.includes(secret),false,'status contains private data');
  }
  console.log('PostgreSQL dispatch passed · SQLite parity, SDK races, quota intersections, cap isolation, signed settlement, outages and operator-file restore');
} finally {
  server.closeAllConnections();
  server.close();
  try {
    if (started) pg('stop');
  } finally {
    rmSync(directory,{recursive:true,force:true});
  }
}

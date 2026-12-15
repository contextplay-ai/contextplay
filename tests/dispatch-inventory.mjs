// Simulate a restore that leaves B intact but loses A's shared quota consumption.
import {deepEqual, equal} from 'node:assert/strict';
import {spawnSync} from 'node:child_process';
import {createHash, generateKeyPairSync} from 'node:crypto';
import {mkdtempSync, readFileSync, rmSync, writeFileSync} from 'node:fs';
import {join} from 'node:path';
import {provision} from './dispatch-recovery.mjs';

const digest = data => createHash('sha256').update(data).digest('hex');
const env = {CONTEXTPLAY_RECONCILE_PUBLIC_KEY:generateKeyPairSync('ed25519').publicKey
  .export({type:'spki',format:'der'}).subarray(-32).toString('base64')};
const store = provision();
const root = mkdtempSync('/tmp/cp-inventory-');
const entries = [];
function put(config,bytes) {
  writeFileSync(join(root,config),bytes,{mode:0o600});
  return {config,sha256:digest(bytes)};
}
function invoke(entry, request, code) {
  const args = ['--config',join(root,entry.config),'--expected-config-sha256',entry.sha256];
  if (!request) args.push('--verify-recovery');
  const result = spawnSync('target/debug/contextplay-dispatch',args,
    {env,encoding:'utf8',input:JSON.stringify(request),timeout:10000});
  equal(result.status,code ? 2 : 0,result.stdout+result.stderr);
  const parsed = JSON.parse(result.stdout);
  if (code) deepEqual(parsed,{ok:false,code});
  return parsed;
}
const inventory = campaigns => put('inventory.yaml',JSON.stringify({campaigns}));
const generations = () => store.query('SELECT count(*) FROM contextplay_dispatch.checkpoints');
const reserve = {op:'reserve',run_id:'r1',arm:'candidate',step:'title',scope:'prompt',visit:1,
  run_digest:'e'.repeat(64),request_digest:'f'.repeat(64),request_bytes:150,
  max_input_tokens:128,max_output_tokens:16,model:'qwen2.5:0.5b',provider:'ollama-loopback',
  endpoint:'http://127.0.0.1:11434/api/chat'};
try {
  store.query("INSERT INTO contextplay_dispatch.quotas(tenant,max_concurrency) VALUES ('sandbox',1)");
  const quota_sha256 = store.query('SELECT quota_sha256 FROM contextplay_dispatch.quota_pin');
  for (const name of ['a','b']) {
    const policy = readFileSync('sdk/dispatch.example.yaml','utf8')
      .replace('database: ./receipts/campaign.sqlite3','postgres: '+JSON.stringify({...store.metadata,quota_sha256}))
      .replace('campaign: local-evidence-1','campaign: '+name);
    const entry = put(name+'.yaml',policy);
    invoke(entry,{op:'init'});
    entries.push(entry);
  }
  const [a,b] = entries;
  invoke(inventory([b]),null,'POLICY_MISMATCH');
  invoke(inventory([a,a]),null,'INVALID_CONFIG');
  invoke(inventory([a,{...b,sha256:'a'.repeat(64)}]),null,'POLICY_MISMATCH');
  const full = inventory(entries);
  invoke({...full,sha256:'0'.repeat(64)},null,'POLICY_MISMATCH');
  const verify = () => deepEqual(invoke(full,null),{ok:true,state:'checkpoints_verified',campaigns:2});
  verify();
  equal(generations(),'2');
  store.withStaleSnapshot(()=>{
    invoke(a,reserve);
    verify();
    equal(generations(),'3');
  },()=>{
    // Only A moved. B's checkpoint would pass an individual history check.
    equal(generations(),'2');
    equal(store.query('SELECT count(*) FROM contextplay_dispatch.quota_admissions'),'0');
    invoke(full,null,'STORAGE_ERROR');
    equal(generations(),'2');
  });
  verify();
  equal(generations(),'3');
  invoke(b,reserve,'RATE_LIMITED');
  equal(store.query('SELECT count(*) FROM contextplay_dispatch.quota_admissions WHERE active'),'1');
  console.log('Inventory recovery passed · two campaigns, one lost admission detected, unresolved slot retained');
} finally {
  store.close();
  rmSync(root,{recursive:true,force:true});
}

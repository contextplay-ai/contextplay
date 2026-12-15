/** Real Rust accounting authority shared by two independently started SDK clients. */
import {deepEqual, equal, rejects} from 'node:assert/strict';
import {spawnSync} from 'node:child_process';
import {generateKeyPairSync} from 'node:crypto';
import {mkdtempSync, mkdirSync, readFileSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join, resolve} from 'node:path';
import {DispatchLedger} from '../sdk/typescript/dist/dispatch.js';
import {digest} from '../sdk/typescript/dist/index.js';

const root = mkdtempSync(join(tmpdir(), 'contextplay-dispatch-'));
const {publicKey,privateKey} = generateKeyPairSync('ed25519');
const reconcileKeyEnv = 'CONTEXTPLAY_RECONCILE_PUBLIC_KEY';
const key = publicKey.export({type:'spki',format:'der'}).subarray(-32).toString('base64');
const seed = privateKey.export({type:'pkcs8',format:'der'}).subarray(-32).toString('base64');
process.env[reconcileKeyEnv] = key;
const executable = resolve('target/debug/contextplay-dispatch');
const python = resolve('.venv/bin/python');
const config = join(root,'ledger.yaml');
const endpoint = 'http://127.0.0.1:11434/api/chat';
const host = {config, executable, reconcileKeyEnv, provider:'ollama-loopback', model:'qwen2.5:0.5b', endpoint};
const ledger = new DispatchLedger(host);
const plan = {scope:'prompt', comparison:false, draft:'Title\u2014é', audience:'示例'};
const body = {model:host.model, messages:[{role:'user',content:'PRIVATE-CONTENT-🚲'}]};
const call = {plan, runId:'integration', scope:'prompt', arm:'candidate', step:'title',
  visit:1, maxInputTokens:100, maxOutputTokens:25};
const invoke = (bin, args, input, expected = 0) => {
  const result = spawnSync(bin, args, {input, encoding:'utf8', env:{[reconcileKeyEnv]:key}, timeout:10_000});
  equal(result.status, expected, result.stderr);
  return result.stdout;
};
const run = (command, code) => {
  const output = JSON.parse(invoke(executable, ['--config',config], JSON.stringify(command),code ? 2 : 0));
  if (code) deepEqual(output,{ok:false,code});
  return output;
};
const inspect = id => run({op:'status',run_id:id});
function pythonClient(runId) {
  const code = `
import json, sys
from contextplay.dispatch import DispatchConfig, DispatchLedger, DispatchError
from contextplay.render import digest
data = json.load(sys.stdin)
ledger = DispatchLedger(DispatchConfig(**data["operator"]))
try:
    permit = ledger.reserve(run_id=data["id"], scope="prompt", arm="candidate", step="title", visit=1,
        run_digest=digest(data["plan"]), request_digest=digest(data["body"]), provider="ollama-loopback",
        model=data["body"]["model"], endpoint=data["endpoint"], max_input_tokens=100, max_output_tokens=25)
    ledger.complete(permit, input_tokens=15, output_tokens=3)
    sys.stdout.write("completed")
except DispatchError as error:
    sys.stdout.write(error.code)
`;
  return invoke(python, ['-c',code], JSON.stringify({operator:{executable,config},id:runId,plan,body,endpoint}));
}

function signed(intent, outcome, receipt, input_tokens=0, output_tokens=0) {
  const path = join(root,'receipt.json');
  const args = ['scripts/sign-reconciliation.py',path];
  writeFileSync(path, JSON.stringify({tenant:'sandbox',project:'studio',workflow:'slides',
    campaign:'local-evidence-1',intent,evidence:receipt,outcome,input_tokens,output_tokens}));
  if (outcome === 'absent') {
    equal(invoke(python,args,seed,2),'');
    args.push('--confirm-final-absence');
  }
  return JSON.parse(invoke(python,args,seed));
}

try {
  mkdirSync(join(root,'receipts'),{mode:0o700});
  writeFileSync(config,readFileSync('sdk/dispatch.example.yaml','utf8')
    .replace('max_units: 65000','max_units: 240'),{mode:0o600});
  run({op:'init'});
  let sends = 0;
  const timeout = async (_, signal, intent) => {
    equal(inspect(call.runId).attempts[0].intent,intent);
    sends++;
    equal(inspect(call.runId).totals.reserved_units,200);
    throw new Error('synthetic lost result');
  };
  await rejects(ledger.invoke(call,body,timeout),{code:'DISPATCH_UNCERTAIN'});
  const [attempt] = inspect(call.runId).attempts;
  equal(attempt.state,'uncertain');
  equal(attempt.request_digest,digest(body));
  equal(attempt.run_digest,digest(plan));
  equal(Object.hasOwn(attempt,'fence'),false);
  equal(pythonClient(call.runId),'DISPATCH_BLOCKED');
  equal(pythonClient('other'),'BUDGET_EXHAUSTED');
  await rejects(ledger.invoke(call,{...body,stream:true}, timeout),{code:'REQUEST_MISMATCH'});
  const settled = signed(attempt.intent, 'completed', 'bill-1', 10, 2);
  run({...settled,proof:{...settled.proof,output_tokens:1}},'INVALID_PROOF');
  equal(run(settled).state,'completed');
  equal(inspect(call.runId).totals.consumed_units,18);
  equal(pythonClient(call.runId),'DISPATCH_BLOCKED');
  const abort = new AbortController();
  const next = {...call,runId:'second'};
  await rejects(ledger.invoke(next, body, async (_,signal) => {
    sends++;
    abort.abort();
    equal(signal.aborted,true);
    return {value:'late result',inputTokens:14,outputTokens:1};
  },abort.signal),{name:'AbortError'});
  const [lost] = inspect(next.runId).attempts;
  equal(lost.state,'uncertain');
  equal(pythonClient(next.runId),'DISPATCH_BLOCKED');
  run(signed(lost.intent,'absent','bill-1'),'EVIDENCE_REUSED');
  const absent = signed(lost.intent,'absent','absence-2');
  equal(run(absent).state,'absent');
  equal(pythonClient(next.runId),'completed');
  await rejects(ledger.invoke(next,body,timeout),{code:'DISPATCH_BLOCKED'});
  equal(sends,2);
  const status = inspect(next.runId);
  deepEqual(status.attempts.map(row=>row.state),['absent','completed']);
  equal(status.totals.consumed_units,45);
  equal(status.totals.pending_units,0);
  equal(status.totals.released_units,555);
  const final = {...call,runId:'last',maxInputTokens:50,maxOutputTokens:12};
  const request = structuredClone(body);
  const pending = ledger.invoke(final,request, async (snapshot,signal,intent) => {
    equal(signal.aborted,false);
    equal(inspect('last').attempts[0].intent,intent);
    deepEqual(snapshot,body);
    return {value:'approved',inputTokens:10,outputTokens:4};
  });
  request.messages[0].content = 'mutated';
  equal(await pending,'approved');
  equal(inspect('last').totals.consumed_units,71);
  equal(inspect('last').attempts[0].state,'completed');
  equal(readFileSync(join(root,'receipts/campaign.sqlite3')).includes('PRIVATE-CONTENT'),false);
  console.log('Dispatch passed · one ledger, signed reconciliation, stale requests, cancellation and cross-SDK cost caps');
} finally {
  rmSync(root,{recursive:true,force:true});
}

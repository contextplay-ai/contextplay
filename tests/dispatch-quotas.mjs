// Run against the disposable authority and loopback provider in dispatch-postgres.mjs.
import assert from 'node:assert/strict';
import {join} from 'node:path';

export function provisionQuotas({directory, provider, model, bodyBytes, psql, policy, postgres, command}) {
  const query = sql => psql(['-qAtc',sql]).stdout.trim();
  const provision = (columns, values) =>
    query(`INSERT INTO contextplay_dispatch.quotas (${columns}) VALUES (${values}) RETURNING id`);
  const catalogHash = () => query('SELECT quota_sha256 FROM contextplay_dispatch.quota_pin');

  assert.equal(query('SELECT schema_version FROM contextplay_dispatch.authority'),'2');
  const baseline = catalogHash();
  assert.match(baseline,/^[0-9a-f]{64}$/);
  const pinned = join(directory,'quota-pin.yaml');
  policy(pinned,{store:postgres({quota_sha256:baseline}),campaign:'quota-pinned'});
  const wrong = join(directory,'quota-pin-wrong.yaml');
  policy(wrong,{store:postgres({quota_sha256:'0'.repeat(64)}),campaign:'quota-pin-wrong'});
  command(wrong,{op:'init'},'POLICY_MISMATCH');

  const exact = provision('tenant, project, workflow, campaign, requests_per_minute',
    "'quota-tenant', 'studio', 'slides', 'quota-overlap', 1");
  const shared = provision('tenant, provider, model, region, requests_per_minute',
    `'quota-tenant', '${provider}', '${model}', 'local', 3`);
  provision('region, requests_per_minute',"'quota-other-region', 0");
  provision('provider, requests_per_minute',"'quota-other-provider', 0");
  provision('model, requests_per_minute',"'quota-other-model', 0");
  const tokens = provision('campaign, tokens_per_minute',"'quota-tokens', 200");
  const concurrency = provision('campaign, max_concurrency',"'quota-slots', 1");
  const bytes = provision('tenant, bytes_per_minute',`'quota-bytes', ${2 * bodyBytes}`);
  assert.notEqual(catalogHash(),baseline);
  command(pinned,{op:'init'},'POLICY_MISMATCH');
  const current = join(directory,'quota-pin-current.yaml');
  policy(current,{store:postgres({quota_sha256:catalogHash()}),campaign:'quota-pin-current'});
  command(current,{op:'init'});
  assert.equal(command(current,{op:'status'}).totals.attempts,0);
  assert.match(psql(['-c',`INSERT INTO contextplay_dispatch.quotas (tenant, max_concurrency)
    VALUES ('late-install', 1)`],undefined,1).stderr,/catalog is pinned/);
  assert.equal(command(current,{op:'status'}).totals.attempts,0);
  return {exact,shared,tokens,concurrency,bytes};
}

export async function assertQuotas({
  directory, runtime, body, bodyBytes, reply, sends, psql, policy, quotas,
  command, asyncCommand, reservation, settlement, uncertainty, proof, status,
  nodeClient, pythonClient, call, send,
}) {
  const {exact,shared,tokens,concurrency,bytes} = quotas;
  const query = sql => psql(['-qAtc',sql]).stdout.trim();
  const open = (campaign, settings = {}) => {
    const path = join(directory,`${campaign}-${settings.scope ?? 'sandbox'}.yaml`);
    policy(path,{campaign,...settings});
    command(path,{op:'init'});
    return path;
  };
  const reserve = (path, run, code, fields) => command(path,reservation(run,fields),code);
  const admissions = quota => Number(query(
    `SELECT count(*) FROM contextplay_dispatch.quota_admissions WHERE quota_id = ${quota}`
  ));

  const overlap = open('quota-overlap',{scope:'quota-tenant'});
  const adjacent = open('quota-adjacent',{scope:'quota-tenant'});
  const third = open('quota-third',{scope:'quota-tenant'});
  const independent = open('quota-overlap',{scope:'quota-independent'});
  const independentPermit = reserve(independent,'same-name');
  command(independent,settlement(independentPermit));
  assert.equal(admissions(shared),0,'the provider match must also honor tenant');
  const first = reserve(overlap,'first');
  reserve(overlap,'first','DISPATCH_BLOCKED');
  reserve(overlap,'narrow-limit','RATE_LIMITED');
  assert.equal(admissions(exact),1);
  assert.equal(admissions(shared),1,'refusals consume no shared capacity');
  for (const path of [overlap,adjacent,third]) {
    assert.equal(status(path,{run_id:'narrow-limit'}).attempts.length,0);
  }

  const contenders = Array.from({length:8},(_,index) => ({
    path:index % 2 ? adjacent : third,
    operation:reservation(`race-${index}`),
  }));
  const outcomes = await Promise.all(contenders.map(({path,operation}) =>
    asyncCommand(path,operation,[0,2])));
  assert.equal(outcomes.filter(result => result.ok).length,2);
  for (const refused of outcomes.filter(result => !result.ok)) {
    assert.deepEqual(refused,{ok:false,code:'RATE_LIMITED'});
  }
  assert.equal(admissions(shared),3);
  command(overlap,settlement(first,0,1));
  reserve(adjacent,'after-settlement','RATE_LIMITED');
  assert.equal(status(adjacent).totals.attempts+status(third).totals.attempts,2);
  assert.equal(query(`SELECT count(*) FROM contextplay_dispatch.runs
    WHERE campaign_id IN (SELECT id FROM contextplay_dispatch.campaigns
      WHERE tenant = 'quota-tenant')`),'3','refusals leave no run records');

  const tokenPath = open('quota-tokens');
  const tokenPermit = reserve(tokenPath,'maximum');
  command(tokenPath,settlement(tokenPermit,0,1));
  reserve(tokenPath,'rate-uses-maximum','RATE_LIMITED');
  assert.equal(admissions(tokens),1);
  // Backdate only the disposable admission. The authority still supplies the clock now.
  const age = quota => query(`UPDATE contextplay_dispatch.quota_admissions SET admitted_at =
    (extract(epoch FROM clock_timestamp() - interval '61 seconds') * 1000000)::bigint
    WHERE quota_id = ${quota}`);
  age(tokens);
  const fresh = reserve(tokenPath,'rate-uses-maximum');
  command(tokenPath,settlement(fresh));
  reserve(tokenPath,'fresh-window-counts','RATE_LIMITED');
  query(`UPDATE contextplay_dispatch.quota_clocks SET latest_time_us = latest_time_us + 120000000
    WHERE quota_id = ${tokens}`);
  reserve(tokenPath,'clock-regression','STORAGE_ERROR');
  assert.equal(status(tokenPath).totals.attempts,2);
  assert.equal(admissions(tokens),2);

  const slotPath = open('quota-slots');
  const inFlight = reserve(slotPath,'ambiguous');
  reserve(slotPath,'pending-holds-slot','RATE_LIMITED');
  command(slotPath,uncertainty(inFlight));
  age(concurrency);
  reserve(slotPath,'uncertain-holds-slot','RATE_LIMITED');
  command(slotPath,settlement(inFlight),'STALE_FENCE');
  command(slotPath,proof(inFlight.intent,'quota-absence','absent',[0,0],'quota-slots'));
  const retried = reserve(slotPath,'ambiguous');
  command(slotPath,settlement(retried));
  assert.equal(admissions(concurrency),2);
  assert.equal(query(`SELECT count(*) FROM contextplay_dispatch.quota_admissions
    WHERE quota_id = ${concurrency} AND active`),'0');

  const nodePath = open('quota-bytes-node',{scope:'quota-bytes'});
  const pythonPath = open('quota-bytes-python',{scope:'quota-bytes'});
  reserve(nodePath,'no-length','INVALID_REQUEST');
  reserve(nodePath,'zero-length','INVALID_REQUEST',{request_bytes:0});
  reserve(nodePath,'over-by-one','RATE_LIMITED',{request_bytes:2 * bodyBytes+1});
  assert.equal(admissions(bytes),0);
  const before = sends.length;
  const sdkResults = await Promise.all([
    nodeClient(nodePath).invoke(call('unicode'),body,send).catch(error => error.code),
    pythonClient(pythonPath,'unicode',undefined,{measureBody:true}),
  ]);
  assert.deepEqual(sdkResults,[reply.value,reply.value]);
  await assert.rejects(nodeClient(nodePath).invoke(call('byte-limited'),body,send),{code:'RATE_LIMITED'});
  assert.equal(await pythonClient(pythonPath,'byte-limited',undefined,{measureBody:true}),'RATE_LIMITED');
  assert.equal(sends.length,before+2);
  assert.deepEqual(sends.slice(before).map(request => request.body),[body,body]);
  assert.equal(query(`SELECT request_bytes FROM contextplay_dispatch.quota_admissions
    WHERE quota_id = ${bytes}`),[bodyBytes,bodyBytes].join('\n'));
  assert.equal(status(nodePath).totals.attempts+status(pythonPath).totals.attempts,2);

  assert.match(psql(['-c',
    `UPDATE contextplay_dispatch.quotas SET requests_per_minute = 1000 WHERE id = ${shared}`
  ],runtime,1).stderr,/permission denied/);
  assert.match(psql(['-c',
    `UPDATE contextplay_dispatch.quotas SET requests_per_minute = 1000 WHERE id = ${shared}`
  ],undefined,1).stderr,/rules are immutable/);
  assert.match(psql(['-c',
    `DELETE FROM contextplay_dispatch.quota_admissions WHERE quota_id = ${shared}`
  ],runtime,1).stderr,/permission denied/);
}

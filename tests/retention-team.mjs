// Authenticated revision collection against the disposable governed binding fixture.
import assert from "node:assert/strict";
import {spawn,spawnSync} from "node:child_process";
import {randomUUID} from "node:crypto";
import {existsSync,readFileSync,renameSync,writeFileSync} from "node:fs";
import {join} from "node:path";
import {once} from "node:events";
import {setTimeout as sleep} from "node:timers/promises";

async function until(test, label) {
  for (let attempt=0;attempt<150;attempt++) {
    if (test()) return;
    await sleep(30);
  }
  assert.fail(label);
}

async function expiresDuringPublication({sql,env,grants,now,waitUntil,collect,mark,scope}) {
  const lock = 836801;
  sql("CREATE FUNCTION hold_retention_publication() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "+
    "IF NEW.scope = "+scope+" AND NEW.event='platform/workflows/research/revision-collect' "+
    "THEN PERFORM pg_advisory_xact_lock("+lock+"); END IF; RETURN NEW; END $$; "+
    "CREATE TRIGGER hold_retention_publication BEFORE INSERT ON cp_outbox "+
    "FOR EACH ROW EXECUTE FUNCTION hold_retention_publication()");
  const locker = spawn("psql",["-XAt","-v","ON_ERROR_STOP=1",env.DATABASE],
    {env,stdio:["pipe","pipe","inherit"]});
  const done = once(locker,"exit");
  let output = "";
  locker.stdout.on("data",bytes=>{output += bytes;});
  locker.stdin.write("BEGIN;\nSELECT pg_advisory_xact_lock("+lock+");\nSELECT 'ready';\n");
  const original = readFileSync(grants);
  const id = randomUUID();
  let result;
  const writeGrant = contents => {
    writeFileSync(grants+".retention",contents);
    renameSync(grants+".retention",grants);
  };
  try {
    await until(()=>output.includes("ready"),"could not hold the retention publication trigger");
    result = collect(mark,[401,403],id);
    result.catch(()=>{});
    await until(()=>sql("SELECT EXISTS(SELECT 1 FROM pg_stat_activity "+
      "WHERE wait_event='advisory' AND query LIKE 'INSERT INTO cp_outbox%')")==="t",
    "collection did not reach the publication barrier");
    const altered = JSON.parse(original);
    const expiry = now()+1;
    altered.grants.find(row=>row.tenant==="studio-a" && row.workflow==="research").expires_at = expiry;
    writeGrant(JSON.stringify(altered));
    await waitUntil(expiry);
    locker.stdin.end("COMMIT;\n\\q\n");
    assert.equal((await done)[0],0);
    assert.ok(["SOURCE_DENIED","ACCESS_REVOKED"].includes((await result).code));
    assert.equal(sql("SELECT count(*) FROM cp_requests WHERE scope="+scope+" AND request_key='"+id+"'"),"0");
  } finally {
    if (!locker.stdin.writableEnded) locker.stdin.end("ROLLBACK;\n\\q\n");
    await done;
    if (result) await result.catch(()=>{});
    writeGrant(original);
    sql("DROP TRIGGER hold_retention_publication ON cp_outbox; DROP FUNCTION hold_retention_publication()");
  }
}

export async function checkRetention({
  api,request,queue,getJob,worker,permit,input,baseline,waitUntil,env,root,config,
  team,bin,settings,sql,start,stop,snapshot,recover,grants,now,
}) {
  const create = (title,key,actor="author",status=200) =>
    api("versions",{context:{analysis:{analyze:{system_prompt:title}}}},status,actor,key);
  const scan = (version,status=200,actor="author",key) =>
    api("revision-scan",{version},status,actor,key);
  const collect = (plan,status=200,key) =>
    api("revision-collect",{version:plan.version,plan:plan.id,expected_digest:plan.fingerprint},status,"author",key);
  const choose = candidate => ({scope:"prompt",candidate,input,target:"research",call:"gather"});
  const firstScope = "'[\"studio-a\",\"studio\"]'";
  const peerScope = "'[\"studio-b\",\"studio\"]'";
  const title = "Synthetic detached candidate for retirement.";
  const createKey = randomUUID();
  const candidate = await create(title,createKey);
  assert.equal(candidate.parent_version,baseline);
  assert.deepEqual(await create(title,createKey),candidate);
  const peer = await create(title,createKey,"peer_author");
  assert.equal(peer.id,candidate.id,"the fixture must exercise equal version IDs across tenant scopes");
  assert.deepEqual(await create(title,createKey,"peer_author"),peer);

  assert.deepEqual(settings.tenants[0].members.find(member=>member.actor==="viewer").roles,["viewer","eraser"]);
  for (const actor of ["owner","viewer"]) {
    await scan(candidate.id,403,actor);
    await api("revision-collect",{version:candidate.id,plan:"0".repeat(64),expected_digest:"0".repeat(64)},403,actor);
  }
  assert.equal((await request("author","platform/workflows/second/revision-scan",
    {version:candidate.id},403)).code,"POLICY_DENIED");
  await api("revision-scan",{version:candidate.id,__team_retention:{}},[400,422]);
  assert.equal((await scan(baseline,409)).code,"REVISION_IN_USE");

  const unrelatedPlan = await api("plans",choose(baseline));
  const unrelated = await queue("runs",{plan:unrelatedPlan.id,expected_plan_digest:unrelatedPlan.plan_digest});
  assert.equal((await scan(candidate.id,409)).code,"REVISION_IN_USE");
  worker();
  const complete = await getJob(unrelated);
  assert.equal(complete.state,"complete");
  const jobFilter = "scope="+firstScope+" AND id='"+unrelated.id+"'";
  sql("UPDATE cp_jobs SET platform_workflow=NULL WHERE "+jobFilter);
  assert.equal((await scan(candidate.id,409)).code,"REVISION_IN_USE");
  sql("UPDATE cp_jobs SET platform_workflow='research' WHERE "+jobFilter);
  sql("INSERT INTO cp_study_pages(scope,job_id,page,checkpoint) VALUES("+
    firstScope+",'"+unrelated.id+"',0,decode('7f','hex'))");
  assert.equal((await scan(candidate.id,409)).code,"REVISION_IN_USE");
  sql("DELETE FROM cp_study_pages WHERE scope="+firstScope+" AND job_id='"+unrelated.id+"'");

  const receiptFilter = "scope="+firstScope+" AND actor='author' AND request_key='"+createKey+"'";
  const originalCiphertext = sql("SELECT encode(response,'hex') FROM cp_requests WHERE "+receiptFilter);
  sql("UPDATE cp_requests SET platform_workflow=NULL WHERE "+receiptFilter);
  assert.equal((await scan(candidate.id,409)).code,"REVISION_IN_USE");
  sql("UPDATE cp_requests SET platform_workflow='research',response=("+
    "SELECT response FROM cp_requests WHERE scope="+peerScope+" AND actor='author' AND request_key='"+createKey+
    "') WHERE "+receiptFilter);
  assert.equal((await scan(candidate.id,409)).code,"REVISION_IN_USE");
  sql("UPDATE cp_requests SET response=decode(repeat('ab',2097152),'hex') WHERE "+receiptFilter);
  assert.equal((await scan(candidate.id,422)).code,"BUDGET_EXCEEDED");
  sql("UPDATE cp_requests SET response=decode('"+originalCiphertext+"','hex') WHERE "+receiptFilter);

  const referenced = await create("Late reference fixture.");
  const beforeReference = await scan(referenced.id);
  await api("plans",choose(referenced.id));
  await waitUntil(beforeReference.eligible_at);
  assert.equal((await collect(beforeReference,409)).code,"REVISION_IN_USE");
  assert.equal((await api("versions/"+referenced.id)).id,referenced.id);

  const firstScan = await scan(candidate.id);
  assert.equal((await collect(firstScan,409)).code,"RETENTION_PENDING");
  const secondCreateKey = randomUUID();
  assert.deepEqual(await create(title,secondCreateKey),candidate);
  const receiptDigests = () => sql("SELECT request_key || ':' || encode(digest,'hex') FROM cp_requests"+
    " WHERE scope="+firstScope+" AND actor='author' AND request_key IN ('"+createKey+"','"+secondCreateKey+"') ORDER BY request_key");
  const originalDigests = receiptDigests();
  assert.equal(originalDigests.split("\n").length,2);
  assert.equal((await collect(firstScan,409)).code,"STALE_PLAN");
  const markKey = randomUUID();
  const mark = await scan(candidate.id,200,"author",markKey);
  assert.notEqual(mark.fingerprint,firstScan.fingerprint);
  permit("author");
  assert.equal((await scan(candidate.id,403,"author",markKey)).code,"SOURCE_DENIED");
  permit();
  assert.deepEqual(await scan(candidate.id,200,"author",markKey),mark);
  await waitUntil(mark.eligible_at);
  const priorObject = sql("SELECT object_id FROM cp_projects WHERE scope="+firstScope);
  await expiresDuringPublication({sql,env,grants,now,waitUntil,collect,mark,scope:firstScope});
  assert.equal(sql("SELECT object_id FROM cp_projects WHERE scope="+firstScope),priorObject);
  assert.equal(sql("SELECT encode(response,'hex') FROM cp_requests WHERE "+receiptFilter),originalCiphertext);
  assert.deepEqual(await create(title,createKey),candidate);


  await stop();
  const before = join(root,"retention-before");
  snapshot(before);
  await start();
  assert.deepEqual(await getJob(unrelated),complete);

  const keys = [randomUUID(),randomUUID()];
  const race = await Promise.all(keys.map(key=>collect(mark,[200,409],key)));
  const winner = race.findIndex(value=>value.format==="contextplay-revision-collect-v1");
  assert.ok(winner >= 0);
  assert.equal(race[1-winner].code,"REVISION_IN_USE");
  const tombstone = race[winner];
  assert.equal(tombstone.id,candidate.id);
  assert.equal(tombstone.retired_receipts,2);
  assert.equal(receiptDigests(),originalDigests);
  assert.notEqual(sql("SELECT encode(response,'hex') FROM cp_requests WHERE "+receiptFilter),originalCiphertext);
  assert.deepEqual(await collect(mark,200,keys[winner]),tombstone);
  assert.equal((await create(title,createKey,"author",410)).code,"RECEIPT_RETIRED");
  assert.equal((await create(title,secondCreateKey,"author",410)).code,"RECEIPT_RETIRED");
  assert.equal((await create("Different input.",createKey,"author",409)).code,"KEY_REUSED");
  assert.equal((await create(title,randomUUID(),"author",410)).code,"REVISION_RETIRED");
  assert.equal((await api("versions/"+candidate.id,undefined,404)).code,"NOT_FOUND");
  assert.deepEqual(await api("versions/"+candidate.id,undefined,200,"peer_author"),peer);
  assert.deepEqual(await create(title,createKey,"peer_author"),peer);
  assert.deepEqual(await getJob(unrelated),complete);

  await stop();
  const lower = join(root,"retention-disabled.yaml");
  const enrolled = readFileSync(config,"utf8");
  writeFileSync(lower,enrolled.replace(/^  revision_retention:.*\n/m,""));
  const replacements = Object.fromEntries(JSON.parse(sql(
    "SELECT json_agg(json_build_array(scope::jsonb->>0,policy_sha256)) FROM cp_governance_scopes"
  )));
  const rotated = {enabled:true,epoch:2,replaces:replacements};
  const lowerTeam = join(root,"retention-lower-team.yaml");
  const ungoverned = join(root,"ungoverned.yaml");
  writeFileSync(lowerTeam,JSON.stringify({...settings,governance:rotated}));
  writeFileSync(ungoverned,JSON.stringify({...settings,governance:{enabled:false}}));
  for (const [source,teamFile] of [[lower,team],[lower,lowerTeam],[config,ungoverned]]) {
    const denied = spawnSync(bin,["--config",source,"serve","--team",teamFile,"--listen","127.0.0.1:0"],
      {env,encoding:"utf8",timeout:8000});
    assert.equal(denied.error,undefined);
    assert.notEqual(denied.status,0,denied.stderr);
    assert.match(denied.stderr,/governance|retention/i);
    assert.doesNotMatch(denied.stderr,/ContextPlay at http:/);
  }
  await start();
  assert.deepEqual(await collect(mark,200,keys[winner]),tombstone);
  assert.equal((await collect(mark,409,randomUUID())).code,"REVISION_IN_USE");
  assert.equal((await create(title,createKey,"author",410)).code,"RECEIPT_RETIRED");

  await stop();
  const latest = join(root,"retention-latest"), checkpoint = join(root,"retention-checkpoint.json");
  snapshot(latest);
  const digest = recover("checkpoint","postgres","--checkpoint",checkpoint);
  const restore = (archive,database,volume) => recover("restore",database,"--backup",archive,
    "--objects",volume,"--team",team,"--checkpoint",checkpoint,"--expected-checkpoint-digest",digest);
  sql("CREATE DATABASE retention_refused");
  const refused = join(root,"retention-refused");
  assert.throws(()=>restore(before,"retention_refused",refused),/governance/i);
  assert.equal(existsSync(refused),false);
  sql("CREATE DATABASE retention_restored");
  const restored = join(root,"retention-restored");
  restore(latest,"retention_restored",restored);
  await start(env.DATABASE.replace("dbname=postgres","dbname=retention_restored"),restored);
  assert.deepEqual(await collect(mark,200,keys[winner]),tombstone);
  assert.equal((await api("versions/"+candidate.id,undefined,404)).code,"NOT_FOUND");
  assert.equal((await create(title,secondCreateKey,"author",410)).code,"RECEIPT_RETIRED");
  assert.deepEqual(await create(title,createKey,"peer_author"),peer);
  assert.deepEqual(await getJob(unrelated),complete);
  // An authorized pause preserves enrollment and still denies cached control receipts.
  await stop();
  writeFileSync(config,enrolled.replace('"workflows":["research"]','"workflows":[]'));
  settings.governance = rotated;
  await start(env.DATABASE.replace("dbname=postgres","dbname=retention_restored"),restored);
  assert.equal((await scan(candidate.id,403,"author",markKey)).code,"POLICY_DENIED");
  assert.equal((await collect(mark,403,keys[winner])).code,"POLICY_DENIED");
  assert.equal((await create(title,secondCreateKey,"author",410)).code,"RECEIPT_RETIRED");
  assert.deepEqual(await getJob(unrelated),complete);
  console.log("Team revision retention passed · live grants, job and receipt fences, scoped retries, governance pause, downgrade and restore");
}

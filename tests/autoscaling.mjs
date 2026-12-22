// Autoscale the real persistent worker against a disposable PostgreSQL queue.
import assert from "node:assert/strict";
import {execFileSync, spawn, spawnSync} from "node:child_process";
import {randomBytes, randomUUID} from "node:crypto";
import {once} from "node:events";
import {mkdtempSync, realpathSync, rmSync, writeFileSync} from "node:fs";
import {join} from "node:path";
import {setTimeout as sleep} from "node:timers/promises";

const root = realpathSync(mkdtempSync("/tmp/cp-autoscaling-"));
const cluster = join(root,"db");
const team = join(root,"team.yaml");
const bin = "target/debug/contextplay";
const key = () => randomBytes(32).toString("base64");
const env = {...process.env, CONTEXTPLAY_DB_URL:"host="+root+" user=contextplay dbname=postgres",
  CONTEXTPLAY_SIGNING_KEY:key()};
for (const setting of ["URL","CONFIG","TOKEN","OLLAMA_ENDPOINT","PLANNER_PYTHON_NATIVE"]) {
  delete env["CONTEXTPLAY_" + setting];
}
const names = ["alpha","bravo","charlie","delta","echo"];
const tokens = {};
const tenants = names.map(name => {
  const key_env = "CP_POOL_KEY_" + name.toUpperCase(), token_env = "CP_POOL_TOKEN_" + name.toUpperCase();
  env[key_env] = key();
  tokens[name] = env[token_env] = key();
  return {name,key_env,members:[{actor:name,token_env,roles:["viewer","editor","payload","replay","operator"]}]};
});
const config = {
  database_env:"CONTEXTPLAY_DB_URL",signing_key_env:"CONTEXTPLAY_SIGNING_KEY",objects:join(root,"objects"),
  manifest_seconds:300,review_seconds:3600,lease_seconds:3,poll_ms:100,
  queue:{calls_per_minute:4,running:6,running_per_tenant:1,running_batch:2},
  autoscaling:{enabled:true,max_slots:3,scale_up_step:2,idle_ms:500},
  tenants,
};
const run = (cmd,...args) => execFileSync(cmd,args,{env,encoding:"utf8",timeout:30000,
  stdio:["ignore","pipe","inherit"]}).trim();
const sql = query => run("psql","-XAt","-v","ON_ERROR_STOP=1",env.CONTEXTPLAY_DB_URL,"-c",query);
const children = [];
let dbStarted = false;
let base;

async function eventually(predicate,message) {
  const until = Date.now() + 12000;
  while (Date.now() < until) {
    if (await predicate()) return;
    await sleep(25);
  }
  assert.fail(message);
}

async function api(actor,path,body,status=200,id=randomUUID()) {
  const response = await fetch(base+path,{method:body === undefined ? "GET" : "POST",
    body:JSON.stringify(body),headers:{authorization:"Bearer "+tokens[actor],"content-type":"application/json",
      "idempotency-key":id},signal:AbortSignal.timeout(10000)});
  const result = await response.json();
  assert.equal(response.status,status,path+" "+JSON.stringify(result));
  return result;
}
const enqueue = actor => api(actor,"jobs",{scope:"prompt"},202);
const lookup = (actor,job) => api(actor,"jobs/"+job.id);
const cancel = (actor,job) => api(actor,"jobs/"+job.id+"/cancel",{});
const dbJob = job => sql(`SELECT state || ':' || fence FROM cp_jobs WHERE id='${job.id}'`);
const receipts = job => Number(sql(`SELECT count(*) FROM cp_requests WHERE request_key='job-${job.id}'`));
const chargeCounts = actor => sql(`SELECT count(*) || ':' ||
  count(*) FILTER (WHERE actual IS NOT NULL) || ':' || coalesce(sum(actual),0) FROM cp_queue_charges
  WHERE scope::json->>0='${actor}'`);

function startWorker() {
  const child = spawn(bin,["worker","--team",team],{env,stdio:["ignore","ignore","pipe"]});
  children.push(child);
  const exited = once(child,"close");
  const events = [];
  let log = "";
  let pending = "";
  child.stderr.on("data", chunk => {
    log += chunk;
    pending += chunk;
    const lines = pending.split("\n");
    pending = lines.pop();
    for (const line of lines) {
      try {
        const event = JSON.parse(line);
        if (event.event === "worker_pool") events.push(event);
      } catch {
        // Traditional diagnostics share stderr with lifecycle records.
      }
    }
  });
  return {child,exited,events,log:()=>log};
}

async function waitEvent(worker,predicate,message) {
  await eventually(() => worker.events.some(predicate) || worker.child.exitCode !== null || worker.child.signalCode !== null,
    message);
  assert.ok(worker.events.some(predicate),message+"\n"+worker.log());
}

async function hold(statement) {
  const holder = spawn("psql",["-XAt","-v","ON_ERROR_STOP=1",env.CONTEXTPLAY_DB_URL],
    {env,stdio:["pipe","pipe","inherit"]});
  const done = once(holder,"exit");
  let output = "";
  holder.stdout.on("data",value => { output += value; });
  holder.stdin.write(`BEGIN; ${statement}; SELECT 'ready';\n`);
  let released = false;
  const release = async () => {
    if (!released) {
      released = true;
      holder.stdin.end("COMMIT;\n\\q\n");
      assert.deepEqual(await done,[0,null]);
    }
  };
  try {
    await eventually(() => output.includes("ready"),"Could not establish disposable database barrier");
    return release;
  } catch (error) {
    await release();
    throw error;
  }
}
async function locked(statement,exercise) {
  const release = await hold(statement);
  try { await exercise(); }
  finally { await release(); }
}
const scheduler = "SELECT project FROM cp_queue_schedule WHERE project='studio' FOR UPDATE";
const lockedProjects = (names, exercise) => locked(
  `SELECT scope FROM cp_projects WHERE scope::json->>0 IN (${names.map(name => "'" + name + "'").join(",")})
    ORDER BY scope FOR UPDATE`,exercise);
const leaseTime = job => Number(sql(`SELECT floor(extract(epoch FROM lease_until)*1000)::bigint
  FROM cp_jobs WHERE id='${job.id}'`));

try {
  run("initdb","-U","contextplay","-D",cluster,"-A","trust","--no-locale","-E","UTF8");
  run("pg_ctl","-D",cluster,"-l",join(root,"postgres.log"),"-o",
    "-k "+root+" -c listen_addresses='' -c shared_buffers=16MB","-w","start");
  dbStarted = true;
  writeFileSync(team,JSON.stringify(config));
  const server = spawn(bin,["serve","--team",team,"--listen","127.0.0.1:0"],{env,stdio:["ignore","ignore","pipe"]});
  children.push(server);
  let serverLog = "";
  server.stderr.on("data",chunk => { serverLog += chunk; });
  await eventually(() => /http:\/\/127\.0\.0\.1:\d+/.test(serverLog) || server.exitCode !== null,
    "The control listener did not start");
  const url = serverLog.match(/http:\/\/127\.0\.0\.1:\d+/)?.[0];
  assert.ok(url,serverLog);
  base = url+"/v1/projects/studio/";

  for (const [name,override,reason] of [
    ["zero_slots",{max_slots:0},/Invalid autoscaling slot limits/],
    ["zero_step",{scale_up_step:0},/Invalid autoscaling slot limits/],
    ["unknown",{unbounded:true},/unknown field `unbounded`/],
  ]) {
    const path = join(root,name+".yaml");
    writeFileSync(path,JSON.stringify({...config,autoscaling:{...config.autoscaling,...override}}));
    const rejected = spawnSync(bin,["worker","--team",path,"--once"],{env,encoding:"utf8",timeout:15000});
    assert.equal(rejected.error,undefined);
    assert.ok(rejected.status > 0,rejected.stderr);
    assert.match(rejected.stderr,reason,name);
  }

  const alpha = await enqueue("alpha");
  const alphaNext = await enqueue("alpha");
  const bravo = await enqueue("bravo");
  const charlie = await enqueue("charlie");
  const deferred = await enqueue("echo");
  sql(`INSERT INTO cp_queue_charges(id,scope,reserved) VALUES('test-quota','["echo","studio"]',4)`);
  let pool;
  await lockedProjects(["alpha","bravo","charlie"],async () => {
    pool = startWorker();
    await waitEvent(pool,event => event.state === "ready" && event.slots === 1 && event.busy === 0,
      "Pool did not announce one warm slot");
    await eventually(() => [alpha,bravo,charlie].every(job => dbJob(job) === "running:1"),
      "One process did not claim three separate tenants while behind project locks");
    await waitEvent(pool,event => event.state === "scaled" && event.slots === 3 && event.busy >= 2,
      "No expansion to three admitted slots");
    assert.equal(dbJob(alphaNext),"queued:0");
    assert.equal(dbJob(deferred),"queued:0");
    const held = [alpha,bravo,charlie];
    const firstLeases = held.map(leaseTime);
    await sleep(Math.max(0,Math.max(...firstLeases) - Date.now()) + 120);
    for (const [index,job] of held.entries()) {
      assert.equal(dbJob(job),"running:1");
      assert.ok(leaseTime(job) > firstLeases[index] && leaseTime(job) > Date.now(), "Blocked lease was not renewed");
      assert.equal(receipts(job),0);
    }
    assert.equal(chargeCounts("alpha"),"1:0:0");
    assert.equal(chargeCounts("bravo"),"1:0:0");
    assert.equal(chargeCounts("charlie"),"1:0:0");
    assert.equal((await cancel("bravo",bravo)).state,"cancelled");
    assert.equal(dbJob(bravo),"cancelled:1");
  });
  await eventually(() => [alpha,alphaNext,charlie].every(job => dbJob(job) === "complete:1"),
    "Uncancelled jobs did not complete after releasing project locks");
  assert.equal(dbJob(deferred),"queued:0");
  assert.equal(receipts(bravo),0);
  assert.equal(chargeCounts("alpha"),"2:2:2");
  assert.equal(chargeCounts("bravo"),"1:0:0");
  assert.equal(chargeCounts("charlie"),"1:1:1");
  assert.equal(chargeCounts("echo"),"1:0:0");
  sql("DELETE FROM cp_queue_charges WHERE id='test-quota'");
  await eventually(() => dbJob(deferred) === "complete:1","Quota-eligible job was not reconsidered");
  assert.equal(receipts(deferred),1);
  assert.equal(chargeCounts("echo"),"1:1:1");

  let unauthorized;
  await locked(scheduler,async () => {
    unauthorized = await enqueue("bravo");
    sql(`UPDATE cp_jobs SET call_ceiling=2 WHERE id='${unauthorized.id}'`);
  });
  await eventually(() => dbJob(unauthorized) === "failed:1","Pool did not reject a changed sealed allowance");
  assert.equal((await lookup("bravo",unauthorized)).result.code,"INVALID_JOB");
  assert.equal(receipts(unauthorized),0);
  assert.equal(chargeCounts("bravo"),"2:0:0");
  // The last shrink can land while the final job is still busy, and the pool reports nothing when that job ends.
  await waitEvent(pool,event => event.state === "scaled" && event.slots === 1,
    "Idle pool did not return to one warm slot");
  for (const [index,event] of pool.events.entries()) {
    assert.equal(event.max_slots,3);
    assert.ok(Number.isInteger(event.slots) && Number.isInteger(event.busy));
    assert.ok(event.busy >= 0 && event.busy <= event.slots && event.slots <= 3);
    if (index && event.state === "scaled") assert.ok(event.slots - pool.events[index-1].slots <= 2);
  }

  const releaseScheduler = await hold(scheduler);
  let draining, leftQueued;
  try {
    draining = await enqueue("delta");
    await lockedProjects(["delta"],async () => {
      await releaseScheduler();
      await eventually(() => dbJob(draining) === "running:1","Drain fixture was not leased");
      assert.ok(pool.child.kill("SIGTERM"));
      await waitEvent(pool,event => event.state === "draining" && event.busy === 1,
        "Pool did not enter draining with a blocked lease");
      leftQueued = await enqueue("echo");
      await sleep(350);
      assert.equal(pool.child.exitCode,null,"Worker exited before its admitted attempt completed");
      assert.equal(dbJob(leftQueued),"queued:0");
    });
  } finally {
    await releaseScheduler();
  }
  assert.deepEqual(await pool.exited,[0,null],pool.log());
  await waitEvent(pool,event => event.state === "stopped" && event.slots === 0 && event.busy === 0,
    "Pool did not finish its drain");
  assert.equal(dbJob(draining),"complete:1");
  assert.equal(dbJob(leftQueued),"queued:0");
  assert.equal(receipts(leftQueued),0);

  const onceJob = await enqueue("charlie");
  const single = spawnSync(bin,["worker","--team",team,"--once"],{env,encoding:"utf8",timeout:30000});
  assert.equal(single.error,undefined);
  assert.equal(single.status,0,single.stderr);
  assert.doesNotMatch(single.stderr,/worker_pool/);
  assert.deepEqual([dbJob(leftQueued),dbJob(onceJob)].sort(),["complete:1","queued:0"]);
  run(bin,"worker","--team",team,"--once");
  assert.equal((await lookup("echo",leftQueued)).state,"complete");
  assert.equal((await lookup("charlie",onceJob)).state,"complete");
  assert.equal(receipts(leftQueued),1);
  assert.equal(receipts(onceJob),1);

  const recovering = await enqueue("delta");
  const previousCharges = chargeCounts("delta");
  assert.equal(previousCharges,"1:1:1");
  await lockedProjects(["delta"],async () => {
    const interrupted = startWorker();
    await eventually(() => dbJob(recovering) === "running:1","Recovery fixture did not obtain its first lease");
    interrupted.child.kill("SIGKILL");
    assert.deepEqual(await interrupted.exited,[null,"SIGKILL"]);
    assert.equal(receipts(recovering),0);
    assert.equal(dbJob(recovering),"running:1");
  });
  assert.equal(chargeCounts("delta"),"2:1:1");
  sql(`UPDATE cp_jobs SET lease_until=now()-interval '1 second' WHERE id='${recovering.id}'`);
  run(bin,"worker","--team",team,"--once");
  assert.equal(dbJob(recovering),"complete:2");
  assert.equal(receipts(recovering),1);
  assert.equal(chargeCounts("delta"),"3:2:2");
  // Hold the scheduler itself before an otherwise eligible job is enqueued.
  // SIGTERM must cancel the pending admission even if the SQL lock is released.
  const waiting = startWorker();
  await waitEvent(waiting,event => event.state === "ready","Scheduler drain fixture was not ready");
  let unclaimed;
  await locked(scheduler, async () => {
    unclaimed = await enqueue("echo");
    await eventually(() => sql(`SELECT count(*)>0 FROM pg_stat_activity
      WHERE wait_event_type='Lock' AND query LIKE '%cp_queue_schedule%'`) === "t",
    "Worker did not wait on the held scheduler row");
    assert.ok(waiting.child.kill("SIGTERM"));
    await waitEvent(waiting,event => event.state === "draining","Scheduler wait did not react to SIGTERM");
    assert.equal(dbJob(unclaimed),"queued:0");
  });
  assert.deepEqual(await waiting.exited,[0,null],waiting.log());
  assert.equal(dbJob(unclaimed),"queued:0");
  assert.equal(receipts(unclaimed),0);
  run(bin,"worker","--team",team,"--once");
  assert.equal(dbJob(unclaimed),"complete:1");
  assert.equal(receipts(unclaimed),1);

  console.log("Autoscaling passed · concurrent tenants, quota, scale-down, drain and fenced lease recovery");
} finally {
  await Promise.all(children.map(async child => {
    if (child.exitCode === null && child.signalCode === null) {
      const done = once(child,"exit");
      child.kill("SIGKILL");
      await done;
    }
  }));
  if (dbStarted) run("pg_ctl","-D",cluster,"-m","fast","-w","stop");
  rmSync(root,{recursive:true,force:true});
}

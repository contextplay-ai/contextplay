// Called from queue.mjs on its disposable two-tenant cluster.
import assert from "node:assert/strict";
import {spawn, spawnSync} from "node:child_process";
import {once} from "node:events";
import {writeFileSync} from "node:fs";
import {join} from "node:path";
import {setTimeout as sleep} from "node:timers/promises";

export async function checkReplicas({root,bin,env,config,sql,locked,start,eventually,
  api,usage,enqueue,a,b,flow,request}) {
  const pool=config.replace("poll_ms: 500","poll_ms: 50\nautoscaling: {enabled: true, idle_ms: 500}")
    .replace("lease_seconds: 60","lease_seconds: 6");
  const [settings,tenants]=pool.split("\ntenants:\n");
  const [sandbox,second]=tenants.split("\n  - name: second\n");
  const configs=[sandbox,"  - name: second\n"+second].map((tenant,index)=>{
    const file=join(root,"replica-"+index+".yaml");
    writeFileSync(file,settings+"\ntenants:\n"+tenant);
    return file;
  });
  const workers=[];
  const launch=async file=>{
    const child=spawn(bin,["worker","--team",file],{env:{...env,
      CONTEXTPLAY_DB_URL:env.CONTEXTPLAY_DB_URL+" application_name=cp_pool_probe"},
      stdio:["ignore","ignore","pipe"]});
    let log="";
    child.stderr.on("data",chunk=>log+=chunk);
    workers.push({child,exit:once(child,"exit"),log:()=>log});
    await eventually(()=>log.includes('"ready"')||child.exitCode!==null);
    assert.ok(log.includes('"ready"'),log);
  };
  const drain=async()=>{
    for(const {child} of workers) child.kill("SIGTERM");
    for(const {exit} of workers.splice(0)) assert.deepEqual(await exit,[0,null]);
  };
  const leased=(job,state)=>sql("SELECT state FROM cp_jobs WHERE id='"+job.id+"'")===state;
  const single=pool.replace("running: 2","running: 1");
  const limitOne=configs.map((_,i)=>{
    const file=join(root,"single-"+i+".yaml");
    writeFileSync(file,single.split("\ntenants:\n")[0]+"\ntenants:\n"+
      (i?"  - name: second\n"+second:sandbox));
    return file;
  });
  const jobs=[a,b];
  try {
    sql("UPDATE cp_queue_charges SET created=now()-interval '61 seconds'");
    await start(pool);
    // Each worker is allowed to open only its own tenant. Both jobs are real sealed studies.
    const baseline=(await api(b,flow.slice(0,-1))).default_version;
    const dataset=await api(b,flow+"datasets",{name:"replica",split:"development",cases:[
      {id:"replica",group:"offline",input:{query:"storage"},checks:[{path:"/report",contains:"storage"}]}
    ]});
    const batches=await Promise.all(jobs.map((token,i)=>api(token,flow+"jobs",{
      operation:"experiments",request:i?{...request,baseline,dataset:dataset.id}:request
    },202)));
    const prompt=await enqueue(b);
    await locked("SELECT scope FROM cp_projects FOR UPDATE",async()=>{
      await launch(configs[0]);
      await eventually(()=>leased(batches[0],"running"));
      await launch(configs[1]);
      await eventually(()=>leased(prompt,"running")||leased(batches[1],"running"));
      assert.ok(leased(prompt,"running")&&leased(batches[1],"queued"),"shared batch lane exceeded");
      const conflict=spawnSync(bin,["worker","--team",limitOne[1],"--once"],
        {env,encoding:"utf8",timeout:5000});
      assert.notEqual(conflict.status,0);
      assert.match(conflict.stderr,/Conflicting queue limits/);
    });
    await eventually(()=>batches.every(job=>leased(job,"complete"))&&leased(prompt,"complete"));
    await drain();
    // Change policy after drain. A renewal is held across the prior deadline.
    await start(single);
    assert.deepEqual((await usage(a)).autoscaling,{enabled:true,idle_ms:500,max_slots:1,scale_up_step:2});
    sql(`CREATE FUNCTION pause_renewal() RETURNS trigger LANGUAGE plpgsql AS $$
         BEGIN PERFORM pg_advisory_xact_lock(72103); RETURN NEW; END; $$;
         CREATE TRIGGER delay_lease BEFORE UPDATE OF lease_until ON cp_jobs
           FOR EACH ROW WHEN (OLD.state='running' AND NEW.state='running' AND NEW.fence=OLD.fence)
           EXECUTE FUNCTION pause_renewal()`);
    const [first,next]=await Promise.all(jobs.map(token=>enqueue(token)));
    await locked("SELECT scope FROM cp_projects WHERE scope::json->>0='sandbox' FOR UPDATE",async()=>{
      await locked("SELECT pg_advisory_xact_lock(72103)",async()=>{
        await launch(limitOne[0]);
        await eventually(()=>leased(first,"running"));
        await launch(limitOne[1]);
        await eventually(()=>sql("SELECT count(*) FROM pg_locks WHERE objid=72103 AND NOT granted")==="1");
        const peer=await usage(b);
        assert.deepEqual(peer.leases,{active:0,active_batch:0,expired:0});
        assert.equal(peer.outstanding_jobs,1);
        assert.ok(leased(next,"queued"),"peer bypassed project capacity");
        await eventually(()=>sql("SELECT count(*) FROM cp_jobs WHERE state='running' AND lease_until<now()")==="1");
        await sleep(150);
        assert.ok(leased(next,"queued"),"peer bypassed a pending renewal");
      });
      await eventually(()=>sql("SELECT count(*) FROM cp_jobs WHERE state='running' AND lease_until>now()")==="1");
      assert.ok(leased(first,"running")&&leased(next,"queued"));
    });
    await eventually(()=>leased(first,"complete")&&leased(next,"complete"));
    await drain();
    assert.equal(sql("SELECT count(*) FROM cp_jobs WHERE fence=1 AND id IN ('"+first.id+"','"+next.id+"')"),"2");
    sql("DROP TRIGGER delay_lease ON cp_jobs; DROP FUNCTION pause_renewal()");
    // Hold an uncommitted scheduler attempt. Terminate just the process key
    // session, leaving the scheduler connected and a genuine job ready.
    const guardJob=await enqueue(a);
    const charges=()=>sql("SELECT count(*) FROM cp_queue_charges");
    const before=charges();
    const sessions="FROM pg_stat_activity WHERE application_name='cp_pool_probe'";
    await eventually(()=>sql("SELECT count(*) "+sessions)==="0");
    await locked("SELECT project FROM cp_queue_schedule FOR UPDATE",async()=>{
      await launch(limitOne[0]);
      await eventually(()=>sql("SELECT count(*) "+sessions+
        " AND wait_event_type='Lock' AND query LIKE '%cursor_scope%'")==="1");
      assert.equal(sql("SELECT pg_terminate_backend(pid) "+sessions+" ORDER BY backend_start,pid LIMIT 1"),"t");
      await eventually(()=>workers[0].log().includes("lost its database connection"));
    });
    await eventually(()=>workers[0].child.exitCode!==null);
    const stopped=workers.shift();
    assert.notEqual((await stopped.exit)[0],0);
    assert.match(stopped.log(),/Restart after losing the team key session/);
    assert.ok(leased(guardJob,"queued"));
    assert.equal(charges(),before);
    // A lost scheduler or crashed worker must not enable a policy switch
    // while an admitted lease can still publish.
    await locked("SELECT scope FROM cp_projects FOR UPDATE",async()=>{
      await launch(limitOne[0]);
      await eventually(()=>leased(guardJob,"running"));
      const crashed=workers.shift();
      crashed.child.kill("SIGKILL");
      assert.deepEqual(await crashed.exit,[null,"SIGKILL"]);
      // A blocked project reader can outlive its disconnected client.
      // Only the coordinator policy lock must be gone for this test.
      await eventually(()=>sql("SELECT pg_try_advisory_xact_lock(hashtextextended('contextplay.workers:studio',0))")==="t");
      const changed=spawnSync(bin,["worker","--team",configs[1],"--once"],
        {env,encoding:"utf8",timeout:5000});
      assert.match(changed.stderr,/Conflicting queue limits/);
    });
    sql("UPDATE cp_jobs SET lease_until=now()-interval '1 second' WHERE id='"+guardJob.id+"'");
    const recovered=spawnSync(bin,["worker","--team",configs[0],"--once"],{env,encoding:"utf8",timeout:5000});
    assert.equal(recovered.status,0,recovered.stderr);
    assert.ok(leased(guardJob,"complete"));
    // One local slot with two available project leases. Make the very first
    // renewal fail in PostgreSQL while execution still waits for its project.
    await start(pool);
    const slow=await enqueue(a),waiting=await enqueue(b);
    const local=join(root,"one-local.yaml");
    writeFileSync(local,pool.replace("idle_ms: 500","idle_ms: 500, max_slots: 1"));
    sql(`CREATE SEQUENCE renewal_failure;
         CREATE FUNCTION reject_renewal() RETURNS trigger LANGUAGE plpgsql AS $$
         BEGIN PERFORM nextval('renewal_failure'); RAISE EXCEPTION 'renewal fixture'; END; $$;
         CREATE TRIGGER fail_lease BEFORE UPDATE OF lease_until ON cp_jobs
           FOR EACH ROW WHEN (OLD.state='running' AND NEW.state='running' AND NEW.fence=OLD.fence)
           EXECUTE FUNCTION reject_renewal();
         UPDATE cp_queue_schedule SET cursor_scope='', credits='{}'`);
    await locked("SELECT scope FROM cp_projects WHERE scope::json->>0='sandbox' FOR UPDATE",async()=>{
      await launch(local);
      await eventually(()=>leased(slow,"running"));
      await eventually(()=>sql("SELECT is_called FROM renewal_failure")==="t");
      await sleep(250);
      assert.ok(leased(waiting,"queued"),"local slot was released before execution finished");
    });
    await eventually(()=>leased(slow,"complete")&&leased(waiting,"complete"));
    await drain();
    assert.equal(sql("SELECT count(*) FROM cp_requests WHERE request_key='job-"+slow.id+"'"),"1");
    console.log("Worker failure checks passed · key session loss, policy change after crash, local slot retained on renewal failure");
    console.log("Worker replicas passed · disjoint tenants, shared batch and project caps, policy drain and renewal across expiry");
  } finally {
    for(const {child} of workers) child.kill("SIGKILL");
    await Promise.all(workers.map(worker=>worker.exit));
  }
}

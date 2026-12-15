// Replay no application data. Exercise actual packaged observers, clients and team storage.
import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {randomUUID} from 'node:crypto';
import {join} from 'node:path';

const run = 'stream-demo';
const outcomes = {
  complete: ['complete', 3, true, true, true],
  early: ['incomplete', 1, true, false, false],
  missing: ['incomplete', 3, true, false, true],
  gap: ['incomplete', 3, false, true, true],
  cancel: ['cancelled', 1, true, false, false],
  failure: ['error', 1, true, false, false],
};
const common = ['format','id','run_id','invocation_id','attempt','framework',
  'kind','boundary','fidelity','path','status','duration_ms'];
const provider = [...common, 'stream'].sort();
common.sort();

function sample(classes, language, scenario) {
  const [program,...args] = language === 'go' ?
    [join(classes,'stream-go')] : ['java','-ea','-cp',classes,'StreamMuseum'];
  const output=execFileSync(program,[...args,scenario],{
    env:{PATH:process.env.PATH,HOME:classes},cwd:classes,encoding:'utf8',timeout:15000,
  });
  const object = JSON.parse(output);
  assert.deepEqual(Object.keys(object),['events']);
  const events = object.events;
  const model = events.find(e=>e.kind==='model');
  assert.deepEqual(Object.keys(model).sort(),common);
  assert.equal(model.attempt,0);
  assert.equal(model.boundary,'framework_hook');
  assert.equal(model.status,'complete'); // The demo handles expected errors in the model hook.
  const expected = scenario==='retry' ? ['failure','complete'] : [scenario];
  assert.equal(events.length,expected.length+1);
  const attempts=events.filter(e=>e.kind==='provider').sort((a,b)=>a.attempt-b.attempt);
  assert.equal(attempts.length,expected.length);
  for(const event of events) {
    assert.equal(event.format,1);
    assert.equal(event.framework,language);
    assert.equal(event.run_id,run);
    assert.deepEqual(event.path,['answer']);
    assert.equal(event.fidelity,'metadata');
    assert.equal(event.invocation_id,model.invocation_id);
  }
  for(const [i,attempt] of attempts.entries()) {
    const [status,chunks,sequence_ok,final_seen,exhausted] = outcomes[expected[i]];
    assert.deepEqual(Object.keys(attempt).sort(),provider);
    assert.equal(attempt.boundary,'client_request');
    assert.equal(attempt.attempt,i+1);
    assert.equal(attempt.status,status,language+' '+scenario);
    assert.deepEqual(attempt.stream,{chunks,sequence_ok,final_seen,exhausted});
  }
  return {events,id:model.invocation_id,attempts};
}

export async function streamChecks(classes, language, invoke, read) {
  // Seven independent demo invocations under one synthetic run and tenant.
  const before=await read(language,'editor','workspace');
  const samples=[...Object.keys(outcomes),'retry'].map(name=>sample(classes,language,name));
  const events=samples.flatMap(s=>s.events);
  assert.equal(new Set(events.map(e=>e.id)).size,15);
  assert.equal(new Set(samples.map(s=>s.id)).size,7);
  const body=JSON.stringify({events});
  const submit=(actor,key,bytes=body,status=200)=>invoke(language,actor,'observeWorkflow',bytes,status,key);
  const key=randomUUID();
  await submit('reader',randomUUID(),body,403);
  const invalid=JSON.parse(body);
  invalid.events.find(e=>e.status==='incomplete').status='complete';
  const refused=await submit('collector',randomUUID(),JSON.stringify(invalid),422);
  assert.equal(refused.code,'INVALID_INPUT');
  const graph=(status=200)=>invoke(language,'reader','observedGraph','',status,randomUUID(),run);
  await graph(404);
  const receipt=await submit('collector',key);
  assert.equal(receipt.accepted,15);
  assert.deepEqual(receipt.coverage,{[language]:[15,9]});
  assert.deepEqual(await submit('collector',key),receipt);
  assert.equal((await submit('collector',randomUUID())).duplicate,15);
  const collision=JSON.parse(body);
  collision.events.find(e=>e.stream && e.status==='complete').stream.chunks++;
  await submit('collector',randomUUID(),JSON.stringify(collision),409);
  const verify=async()=>{
    const projection=await graph();
    assert.equal(projection.nodes.length,7);
    assert.equal(projection.replay_eligible,false);
    assert.equal(projection.declared,undefined);
    for(const {id,attempts} of samples) {
      const node=projection.nodes.find(n=>n.id===id);
      assert.equal(node.correlation,'explicit');
      assert.equal(node.replay_eligible,false);
      assert.deepEqual(node.attempts,attempts.map(({id,attempt,status,stream})=>
        ({attempt,events:[id],status,stream})));
    }
    const metrics=await read(language,'reader','operations');
    // Includes the original five unary events (four complete) from this tenant.
    assert.deepEqual(metrics.coverage,[{framework:language,events:20,complete:13,incomplete:7}]);
    const after=await read(language,'editor','workspace');
    for(const field of ['audit','channel','experiments']) assert.deepEqual(after[field],before[field]);
  };
  await verify();
  return {verify,body,key,graph};
}

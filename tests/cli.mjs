// Exercise the executable against a disposable studio, independent of the application directory.
import {strict as assert} from 'node:assert';
import {spawnSync} from 'node:child_process';
import {mkdtempSync,readFileSync,writeFileSync,rmSync} from 'node:fs';
import {join,resolve} from 'node:path';
import {tmpdir} from 'node:os';

const dir=mkdtempSync(join(tmpdir(),'contextplay-'));
const config=join(dir,'settings.yaml');
const fixture=JSON.parse(readFileSync('sdk/fixtures/slides.json'));
const call=(args,{input,exit=0}={})=>{
  const result=spawnSync(resolve('target/debug/contextplay'),['--config',config,...args],{
    cwd:dir, encoding:'utf8',input,env:{PATH:process.env.PATH,HOME:process.env.HOME}});
  assert.equal(result.status,exit,args.join(' ')+' '+result.stderr+' '+result.stdout.slice(0,500));
  return JSON.parse(exit && !result.stdout ? result.stderr : result.stdout);
};
try {
  writeFileSync(config,readFileSync('config.yaml','utf8')
    .replace('executable: .venv','executable: '+resolve('.venv'))
    .replace('pythonpath: sdk/python','pythonpath: '+resolve('sdk/python')));
  const seed=call(['workspace']);
  assert.equal(seed.channel.revision,fixture.invocation.release);
  assert.deepEqual(seed.invocation.request,fixture.invocation.request);
  assert.equal(call(['calls','--run','demo-slides','--path','slides/title']).length,1);
  assert.equal(call(['calls','--run','demo-slides','--path','slides/title','--visit','1']).length,1);
  const run=call(['replay']);
  assert.equal(run.candidate.result,'Keyboard shortcuts for beginners');
  assert.equal(run.baseline,undefined);
  assert.deepEqual(run.candidate.counts,{model:1,fixture_read:0,write:0,tool:0});
  assert.equal(call(['replay','--inputs','-'],{input:'topic: Colors\naudience: artists\n'}).candidate.result,'Colors for artists');
  const expectedSlot=seed.invocation.slots[0].hash;
  assert.equal(call(['replay','--dry-run','--expected-slot-hash',expectedSlot]).inferences,1);
  assert.equal(call(['replay','--dry-run','--expected-slot-hash','0'.repeat(64)],{exit:1}).code,'STALE_SLOT');
  assert.equal(call(['replay','--mode','workflow','--expected-slot-hash',expectedSlot]).candidate.counts.model,2);
  assert.equal(call(['replay','--mode','workflow','--expected-slot-hash','0'.repeat(64)],{exit:1}).code,'STALE_SLOT');
  const question=call(['replay','--file','-'],{input:'Write a question.\n'});
  assert.equal(question.candidate.result,'How do you use keyboard shortcuts for beginners?');
  assert.equal(call(['replay','--include-audience','false']).candidate.result,'A practical introduction to keyboard shortcuts');
  assert.equal(call(['replay','--mode','call','--include-audience','false'],{exit:1}).code,'REBUILD_REQUIRED');
  const preview=call(['replay','--dry-run']);
  const confirmed=['replay','--expected-plan-digest',preview.plan_digest];
  assert.equal(call(confirmed).candidate.result,run.candidate.result);
  assert.equal(call([...confirmed,'--compare'],{exit:1}).code,'STALE_PLAN');
  const plan=call(['run','--scope','workflow','--compare','--dry-run']);
  assert.equal(plan.inferences,4);
  assert.equal(plan.live_writes,0);
  const entry='brief: Colors\naudience: artists\ntitle_visits: 2\n';
  const selectedArgs=['replay','--mode','workflow','--target-visit','2','--entry','-'];
  const selectedPlan=call([...selectedArgs,'--dry-run'],{input:entry});
  assert.equal(selectedPlan.target_visit,2);
  const selected=call([...selectedArgs,'--expected-plan-digest',selectedPlan.plan_digest],{input:entry});
  assert.equal(selected.candidate.result.title,'Colors for artists');
  assert.equal(selected.candidate.visits,1);
  const selectedCalls=call(['calls','--run',selected.candidate.run_id,'--path','slides/title','--visit','2','--attempt','1']);
  assert.equal(selectedCalls.length,1);
  assert.equal(selectedCalls[0].targeted,true);
  const draft=call(['draft','--instruction','Write a short title.']);
  const workflowFirst=call(['replay','--mode','workflow','--draft',draft.id]);
  const capturedAfter=call(['replay','--mode','prompt','--draft',draft.id]);
  const directFirst=call(['replay','--mode','prompt','--draft',draft.id,'--inputs','-'],
    {input:'topic: Keyboard shortcuts\naudience: beginners\n'});
  const workflowAfter=call(['replay','--mode','workflow','--draft',draft.id]);
  for (const result of [workflowFirst,capturedAfter,directFirst,workflowAfter]) {
    assert.equal(result.baseline,undefined);
    assert.equal(result.candidate.counts.tool,0);
    assert.equal(result.candidate.counts.write,0);
  }
  for (const prompt of [capturedAfter,directFirst]) {
    assert.deepEqual(prompt.candidate.trace,['title']);
    assert.equal(prompt.candidate.counts.model,1);
    assert.equal(prompt.candidate.result,'Keyboard shortcuts for beginners');
    assert.deepEqual(prompt.candidate.calls[0].request.messages.slice(1),
      seed.invocation.request.messages.slice(1));
  }
  for (const workflow of [workflowFirst,workflowAfter]) {
    assert.deepEqual(workflow.candidate.trace,['outline','title','layout']);
    assert.equal(workflow.candidate.counts.model,2);
    assert.equal(workflow.candidate.result.layout,'single line');
    assert.deepEqual(workflow.candidate.calls[1].request,directFirst.candidate.calls[0].request);
  }
  const paired=call(['replay','--mode','workflow','--draft',draft.id,'--compare']);
  assert.deepEqual(paired.baseline.result,{characters:60,title:seed.invocation.response,layout:'wrap'});
  assert.deepEqual(paired.candidate.result,{characters:32,title:run.candidate.result,layout:'single line'});
  assert.deepEqual(paired.baseline.calls[0].request,paired.candidate.calls[0].request);
  assert.notEqual(paired.baseline.run_id,paired.candidate.run_id);
  assert.equal(paired.first_divergence,'title');
  assert.equal(call(['workspace']).channel.generation,1);
  const score=call(['search']);
  assert.deepEqual(score.trials.map(t=>t.passed),[0,0,3,0]);
  const locked=call(['version',draft.id]);
  assert.equal(locked.revision,score.winner.revision);
  const failed=call(['evaluate','--prompt','Write a short title.','--include-audience','false','--check'],{exit:1});
  assert.equal(failed.passed,0);
  const good=call(['evaluate','--revision',locked.revision,'--check']);
  assert.equal(good.passed,3);
  const promote=['promote',locked.revision,'--generation','1','--evidence'];
  call([...promote,failed.id],{exit:1});
  assert.equal(call([...promote,good.id]).generation,2);
  assert.equal(call(confirmed,{exit:1}).code,'STALE_PLAN');
  assert.equal(call(['rollback','--generation','2']).revision,seed.channel.revision);
  call([...promote,good.id],{exit:1});
  const current=call(['workspace']);
  assert.equal(current.audit.length,3);
  assert.equal(current.channel.generation,3);
  process.stdout.write('CLI passed · reference parity, scopes, paired workflow, development grid, holdout, CAS and rollback\n');
} finally {rmSync(dir,{recursive:true,force:true})}

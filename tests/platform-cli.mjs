// The CLI must work from a different working directory and on a fresh process per operation.
import {strict as assert} from 'node:assert';
import {spawnSync,execFileSync} from 'node:child_process';
import {mkdtempSync,readFileSync,writeFileSync,rmSync} from 'node:fs';
import {join,resolve} from 'node:path';
import {tmpdir} from 'node:os';

const cwd=mkdtempSync(join(tmpdir(),'contextplay-platform-'));
const env={PATH:process.env.PATH,HOME:cwd};
const config=join(cwd,'config.yaml');
const bin=resolve('target/debug/contextplay');
const invoke=(args,body,exit=0)=>{
  const result=spawnSync(bin,['--config',config,'platform',...args],{
    cwd,env,encoding:'utf8',maxBuffer:8*1024*1024,input:body===undefined?undefined:JSON.stringify(body),
  });
  assert.equal(result.status,exit,args.join(' ')+' '+result.stderr+' '+result.stdout?.slice(0,280));
  return JSON.parse(result.stdout||result.stderr);
};
try {
  writeFileSync(config,readFileSync('config.yaml','utf8')
    .replace('executable: .venv','executable: '+resolve('.venv'))
    .replace('pythonpath: sdk/python','pythonpath: '+resolve('sdk/python'))
    .replace('research: workflows','research: '+resolve('workflows')));
  const git=(...args)=>execFileSync('git',args,{cwd,encoding:'utf8',env}).trim();
  git('init','--quiet');
  const sample={
    id:'portrait',format:1,entry_schema:{type:'object',required:['name'],properties:{name:{type:'string'}}},
    fragments:{intro:'Describe the person.',policy:{$include:'intro'}},
    models:{classic:{provider:'offline',name:'sample:1'}},output_agent:'writer',
    agents:[{id:'writer',calls:[{id:'bio',context:{system_prompt:{$include:'policy'},user_prompt:'{{ entry.name }}',model:{id:'classic'}},offline_output:'{{ context.user_prompt }}'}]}]
  };
  writeFileSync(join(cwd,'bio.yaml'),JSON.stringify(sample));
  git('add','bio.yaml');
  git('-c','user.name=ContextPlay Test','-c','user.email=studio@example.invalid','commit','--quiet','-m','Local acceptance fixture');
  const hash=git('rev-parse','HEAD');
  writeFileSync(join(cwd,'bio.yaml'),'invalid: worktree edits');
  const imported=invoke(['import','bio.yaml','--commit',hash]);
  assert.equal(imported.origin.commit,hash);
  assert.equal(imported.manifest.agents[0].calls[0].context.system_prompt,'Describe the person.');
  assert.deepEqual(imported.lock.fragments[0].consumers,['fragment/policy']);
  const isolated=invoke(['plan','portrait',imported.default_version,'--scope','prompt','--target','writer','--call','bio','--input','-'],{name:'Reese'});
  assert.equal(isolated.decision.action.kind,'infer_one');
  assert.equal(isolated.decision.action.occurrence.call,'bio');
  assert.match(isolated.plan_digest,/^[a-f0-9]{64}$/);
  assert.equal(invoke(['run','portrait',isolated.id,'--expected-plan-digest','bad'],undefined,1).code,'STALE_PLAN');
  const bio=invoke(['run','portrait',isolated.id,'--expected-plan-digest',isolated.plan_digest]);
  assert.equal(bio.plan_digest,isolated.plan_digest);
  assert.ok(JSON.stringify(bio.candidate.output).includes('Reese'));
  const root=invoke(['show','research']);
  const base=root.default_version;
  const version=(edits,branch)=>invoke(['version','research','-','--branch',branch,'--generation','1'],{analysis:{analyze:edits}});
  for(const name of ['tone','sources','collision'])invoke(['branch','research',name,base]);
  const a=version({system_prompt:'Separate observations from assumptions.'},'tone');
  const b=version({memory:[]},'sources');
  const c=version({system_prompt:'Just report the facts.'},'collision');
  const merge={branch:'tone',source:b.id,base,expected_generation:2,preview:true};
  const command=['submit','research','merge','-'];
  const preview=invoke(command,merge);
  assert.deepEqual(preview.context.analysis.analyze.memory,[]);
  const merged=invoke(command,{...merge,preview:false});
  assert.equal(merged.branch.generation,3);
  assert.equal(merged.merge_parent,b.id);
  assert.equal(merged.context.analysis.analyze.system_prompt,a.context.analysis.analyze.system_prompt);
  assert.equal(invoke(command,merge,1).code,'STALE_GENERATION');
  const conflict=invoke(command,{...merge,source:c.id,expected_generation:3,preview:false},1);
  assert.equal(conflict.code,'CONFLICT');
  assert.ok(conflict.message.includes('analysis/analyze/system_prompt'));
  assert.equal(invoke(['show','research','branches','tone']).version,merged.id);
  const changes=invoke(['diff','research',base,merged.id]).changes;
  assert.ok(changes.some(item=>item.path.endsWith('system_prompt')));
  const inputs={query:'battery storage'};
  const direct={research:{finding:'Reversible storage',evidence:'Synthetic source.'},source_review:'Small sample.'};
  writeFileSync(join(cwd,'direct.json'),JSON.stringify(direct));
  const transient=invoke(['plan','research',merged.id,'--scope','agent','--target','analysis','--input','-','--direct-upstream','direct.json'],inputs);
  const isolatedAnalysis=invoke(['run','research',transient.id]);
  assert.match(isolatedAnalysis.candidate.output.analysis,/Reversible storage/);
  assert.equal(isolatedAnalysis.actual_calls,2);
  assert.equal(invoke(['show','research','versions',merged.id]).context.analysis.analyze.upstream,undefined);
  let boundary;
  for(const [scope,count] of [['workflow',8],['prompt',1],['agent',2],['downstream',4]]){
    const args=['plan','research',merged.id,'--scope',scope,'--input','-','--target','analysis','--call','analyze','--baseline',base];
    if(boundary)args.push('--boundary-run',boundary);
    const plan=invoke(args,inputs);
    assert.equal(plan.estimated_calls,count*2,scope);
    const run=invoke(['run','research',plan.id]);
    assert.equal(run.actual_calls,count*2,scope);
    assert.equal(run.candidate.calls.length,count);
    assert.ok(run.diff.length>0,scope);
    boundary??=run.id;
  }
  const repeat=['plan','research',merged.id,'--scope','prompt','--target','source_review',
    '--call','review','--input','-','--boundary-run',boundary,'--visit'];
  const second=invoke([...repeat,'2'],inputs);
  assert.equal(second.visit,2);
  const selected=invoke(['run','research',second.id]);
  assert.equal(selected.actual_calls,1);
  assert.equal(selected.candidate.calls[0].visit,2);
  assert.equal(selected.candidate.calls[0].source_inputs.internal.review.visit,1);
  assert.equal(invoke([...repeat,'0'],inputs,1).code,'INVALID_INPUT');
  assert.equal(invoke([...repeat,'3'],inputs,1).code,'UNKNOWN_TARGET');
  // A visit edit inherits the chosen version everywhere except its single target.
  const draft=invoke(['version','research','-','--parent',merged.id],
    {...merged.context,source_review:{review:{system_prompt:'Check {{ entry.query }} now.',model:{id:'compact'}}}});
  const selector={base:merged.id,agent:'source_review',call:'review',visit:2};
  const scoped=['plan','research',draft.id,'--input','-','--edit-scope','edit.json'];
  const promptArgs=['--scope','prompt','--target','source_review','--call','review','--visit','2','--boundary-run'];
  const edit=value=>writeFileSync(join(cwd,'edit.json'),JSON.stringify(value));
  edit(selector);
  const promptPlan=invoke([...scoped,...promptArgs,boundary],inputs);
  const one=invoke(['run','research',promptPlan.id]);
  assert.equal(one.actual_calls,1);
  assert.equal(one.candidate.calls[0].request.messages[0].content,'Check battery storage now.');
  const full=invoke([...scoped,'--scope','workflow'],inputs);
  assert.equal(full.estimated_calls,8);
  assert.deepEqual(full.edit_evidence.dimensions,['model','system_prompt']);
  const fullRun=invoke(['run','research',full.id]);
  assert.equal(fullRun.baseline,null);
  assert.equal(fullRun.candidate.target_attempts,1);
  const reviews=fullRun.candidate.calls.filter(item=>item.agent==='source_review');
  assert.deepEqual(reviews.map(item=>item.targeted),[false,true]);
  assert.deepEqual(reviews[1].request,one.candidate.calls[0].request);
  assert.equal(reviews[0].request.model.id,'offline');
  assert.equal(fullRun.candidate.counts.write,0);
  assert.equal(fullRun.candidate.effects[0].status,'staged');
  const again=invoke([...scoped,...promptArgs,fullRun.id],inputs);
  assert.deepEqual(invoke(['run','research',again.id]).candidate.calls[0].request,reviews[1].request);
  const paired=invoke([...scoped,'--scope','workflow','--baseline',merged.id],inputs);
  const comparison=invoke(['run','research',paired.id]);
  assert.equal(comparison.actual_calls,16);
  assert.equal(comparison.first_divergence.visit,2);
  assert.equal(comparison.baseline.calls.some(item=>item.targeted),false);
  assert.equal(invoke([...scoped,'--scope','workflow','--baseline',base],inputs,1).code,'INVALID_INPUT');
  edit({...selector,visit:3});
  assert.equal(invoke([...scoped,'--scope','workflow'],inputs,1).code,'UNKNOWN_TARGET');
  edit({...selector,visit:1});
  assert.equal(invoke([...scoped,...promptArgs,boundary],inputs,1).code,'UNKNOWN_TARGET');
  edit({...selector,base});
  assert.equal(invoke([...scoped,'--scope','workflow'],inputs,1).code,'INVALID_INPUT');
  assert.equal(invoke(['experiment','research','-'],{edit_scope:selector},1).code,'INVALID_INPUT');
  assert.equal(invoke(['show','research','branches','tone']).version,merged.id);
  const dataset=(split,query)=>invoke(['dataset','research','-'],{split,name:'synthetic-'+split,cases:[{id:split,input:{query},checks:[{path:'/report',contains:'Separate observations'}]}]});
  const dev=dataset('development','battery storage');
  const holdout=dataset('holdout','heat pumps');
  assert.equal(holdout.cases,undefined);
  const study={baseline:base,scope:'workflow',dataset:dev.id,dimensions:[{path:'/analysis/analyze/system_prompt',values:['Separate observations from assumptions.','Ignore qualifications.']}]};
  const ci=['experiment','research','-','--optimize','--check'];
  assert.equal(invoke(ci,study,1).evidence,null);
  const verdict=invoke(ci,{...study,holdout:holdout.id});
  assert.equal(verdict.evidence.claim.holdout,holdout.id);
  assert.equal(verdict.holdout.metrics.quality,1);
  assert.equal(invoke(['show','research','environments']).items.length,0);
  process.stdout.write('Platform CLI passed · committed Git source, fragment locking, two applications, merge, conflict, four paired scopes, matrix, independent CI gate\n');
} finally {rmSync(cwd,{recursive:true,force:true});}

// Compare the two standalone programs after linking only against distributed artifacts.
import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {resolve,join} from 'node:path';

const out=resolve(process.argv[2]);
const runners=[
  ['go',join(out,'museum-go'),[]],
  ['jvm','java',['-cp',out,'Museum']],
];
for (const [lang,program,args] of runners) {
  const execute=lesson=>JSON.parse(execFileSync(program,[...args,...(lesson ? [lesson] : [])],{
    env:{PATH:process.env.PATH,HOME:out},encoding:'utf8',cwd:out,timeout:15000,
  }));
  for(const lesson of ['prompt','chain','tools','team',undefined]) {
    const result=execute(lesson);
    const name=lesson??'team';
    assert.equal(result.lesson,name);
    assert.equal(result.answer,'Today: Orbit opens at 10:30 in Hall B.');
    const reads=Number(['tools','team'].includes(name));
    const models=['chain','team'].includes(name)?2:1;
    assert.equal(result.catalog_reads,reads);
    assert.equal(result.messages_staged,Number(name==='team'));
    const {events}=result;
    assert.ok(!/Orbit|10:30|Hall B/.test(JSON.stringify(events)));
    assert.ok(events.every(e=>e.framework===lang && e.status==='complete' && e.fidelity==='metadata'));
    const select=kind=>events.filter(e=>e.kind===kind);
    assert.equal(select('tool').length,reads);
    assert.equal(select('model').length,models);
    assert.equal(select('provider').length,models);
    for(const model of select('model')){
      const requests=select('provider').filter(event=>event.invocation_id===model.invocation_id);
      assert.equal(requests.length,1);
      assert.equal(requests[0].attempt,1);
      assert.deepEqual(requests[0].path,model.path);
    }
    if(name==='team'){
      const agents=select('agent');
      assert.equal(agents.length,2);
      const owners=new Set(agents.map(e=>e.invocation_id));
      assert.ok(owners.has(select('tool')[0].parent_id));
      assert.deepEqual(new Set(select('model').map(e=>e.parent_id)),owners);
    }
  }
  console.log(lang+' museum passed · prompt, chain, tools and team with offline provider attempts');
}

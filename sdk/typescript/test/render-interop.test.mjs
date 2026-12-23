import {deepStrictEqual, equal, throws} from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {createRequire} from 'node:module';
import {test} from 'node:test';
import {canonical, digest, renderResolvedRequest} from 'contextplay';
import {PlannerUnavailable} from 'contextplay/planner';
import {renderRegisteredSync} from 'contextplay/renderer';

const {base,cases} = JSON.parse(readFileSync(new URL('../../fixtures/renderer.json', import.meta.url)));
const invalid = {format:base.format,ok:false,code:'INVALID_INPUT'};
function check(host) {
  for (const {name,context,provider=base.provider,tool_choice=base.tool_choice,code,report_sha256} of cases) {
    const document = {...base,provider,tool_choice,context:{...base.context,...context}};
    const report = renderRegisteredSync(document,host);
    if (code) {
      deepStrictEqual(report,{...invalid,code},name);
      throws(()=>renderResolvedRequest(document.context,provider,tool_choice,document.sources),{code},name);
    } else {
      equal(digest(report),report_sha256,name);
    }
  }
  for (const style of ['compact','detailed']) {
    equal(renderRegisteredSync({...base,provider:{...base.provider,style}},host).ok,true,style);
  }
  deepStrictEqual(renderRegisteredSync({...base,provider:{...base.provider,style:'fancy'}},host),invalid);
  const duplicate = canonical(base).replace('"system_prompt":','"system_prompt":"shadow","system_prompt":');
  for (const raw of [Buffer.from(duplicate),Buffer.from([255]),Buffer.alloc(262145),Buffer.from(canonical(base)+'{}')]) {
    deepStrictEqual(renderRegisteredSync(raw,host),invalid);
  }
}
const exe = process.env.CONTEXTPLAY_PLANNER_EXECUTABLE;
const extension = process.env.CONTEXTPLAY_PLANNER_NODE_NATIVE;
test('registered rendering via CLI matches the SDK and fixtures', {skip:!exe}, ()=>check(exe));
test('registered rendering via Node-API matches the SDK and fixtures', {skip:!extension}, ()=>{
  check(createRequire(import.meta.url)(extension).render);
});
test('invalid host reports fail closed', ()=>{
  const transport={messages:[null]};
  const reply={format:base.format,ok:true,normalized:transport,transport,
    provenance:{request_digest:digest(transport),parts:[false]}};
  throws(()=>renderRegisteredSync(base,()=>Buffer.from(canonical(reply))),PlannerUnavailable);
  throws(()=>renderRegisteredSync(base,'relative'),TypeError);
});

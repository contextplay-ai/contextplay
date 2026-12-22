// Run from an isolated npm installation alongside the copied golden fixtures.
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {Sidecar} from "contextplay/sidecar";
import {PlannerUnavailable} from "contextplay/planner";
import {digest} from "contextplay";

const [socket, probe] = process.argv.slice(2);
const key = Buffer.from(process.env.CP_TEST_KEY, "base64");
const client = new Sidecar(socket, key);
const plans = JSON.parse(readFileSync("planner.json"));
const {base,cases} = JSON.parse(readFileSync("renderer.json"));
assert.throws(()=>new Sidecar("relative",key),TypeError);
assert.throws(()=>new Sidecar(socket,key.subarray(1)),TypeError);
for (const entry of plans) {
  const raw = entry.raw===undefined ? entry.input : Buffer.from(entry.raw);
  assert.deepEqual(await client.plan(raw),entry.expected);
}
for (const {context,provider=base.provider,tool_choice=base.tool_choice,code,report_sha256} of cases) {
  const reply = await client.render({...base,provider,tool_choice,context:{...base.context,...context}});
  assert.equal(reply.code??null,code);
  if (!code) assert.equal(digest(reply),report_sha256);
}
assert.equal((await client.plan(Buffer.alloc(262145))).code,"INVALID_INPUT");
await assert.rejects(new Sidecar(socket,Buffer.alloc(32)).plan(plans[0].input),PlannerUnavailable);
await Promise.all(plans.slice(0,4).map(async entry=>{
  assert.deepEqual(await client.plan(entry.input),entry.expected);
}));
const fake = new Sidecar(probe,key);
for (const test of ["invalid challenge","bad tag","oversized","trailing","malformed","wrong protocol"]) {
  await assert.rejects(fake.plan(plans[0].input),PlannerUnavailable,test);
}
await assert.rejects(new Sidecar(probe,key,150).plan(plans[0].input),PlannerUnavailable);
const controller = new AbortController();
const pending = fake.plan(plans[0].input,controller.signal);
setTimeout(()=>controller.abort(),100);
await assert.rejects(pending,{name:"AbortError"});
await assert.rejects(fake.plan(plans[0].input,controller.signal),{name:"AbortError"});
// The unmodified frame must be accepted, or every refusal above proves nothing.
assert.deepEqual(await fake.plan(plans[0].input),plans[0].expected);
assert.deepEqual(await client.plan(plans[0].input),plans[0].expected);

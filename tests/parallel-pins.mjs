// The Python issuer supplies only the public key, signed claims and expected request digests.
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {digest,PlatformAuthority} from "../sdk/typescript/dist/index.js";

const {key,manifest,pins,original,inputs,expected}=JSON.parse(readFileSync(0,"utf8"));
const scope={tenant:"test",project:"studio",workflow:"research",environment:"production",workflowDigest:digest(manifest)};
const authority=new PlatformAuthority(scope,key);
const current=authority.install(original,101);
const gates=Array.from({length:50},()=>Promise.withResolvers());
const order=[];
const tasks=gates.map((gate,i)=>authority.run(async active=>{
  const first=active.render(manifest,"research","gather",{entry:inputs.entry},101);
  await gate.promise;
  const calls=[digest(first.transport)];
  for(const attempt of [1,2]){
    await Promise.resolve();
    authority.run(nested=>{
      assert.equal(nested.pin,active.pin);
      const request=nested.render(manifest,"research","synthesize",inputs,101+attempt);
      calls.push(digest(request.transport));
    },{now:101+attempt});
  }
  order.push(i);
  return calls;
},{envelope:pins[i%2],now:101}));
for(const gate of [...gates].reverse())gate.resolve();
assert.deepEqual(await Promise.all(tasks),expected);
assert.deepEqual(order,gates.map((_,i)=>i).reverse());
assert.equal(authority.resolve(105),current);

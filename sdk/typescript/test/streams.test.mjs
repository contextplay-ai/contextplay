import test from "node:test";
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {Delivery, StreamObserver, httpSink} from "../dist/index.js";
const vector = JSON.parse(readFileSync(new URL("../../fixtures/stream.json",import.meta.url)));
const key = Buffer.from(Array.from({length:32},(_,i)=>i));

test("whole-run HMAC decisions and coalesced metadata agree with Python",async()=>{
  const events = [], capture = new StreamObserver(new Delivery(async rows=>events.push(...rows)),vector.policy,key);
  assert.deepEqual(vector.sampled.map((_,i)=>capture.sampled("run/"+i)),vector.sampled);
  const chunks=[Symbol(), {credential:"secret"}, "secret"];
  for(const i of [0,2]){
    async function* source(){yield* chunks;}
    const values=[];
    for await(const chunk of capture.stream({run:"run/"+i,invocation:"step"},source()))values.push(chunk);
    assert.deepEqual(values,chunks);
  }
  await capture.delivery.close();
  assert.deepEqual(events.map(e=>e.kind),vector.kinds);
  assert.deepEqual(events.map(e=>e.seq),[1,2,3,4]);
  assert.ok(events.every(e=>e.policy===vector.digest));
  assert.doesNotMatch(JSON.stringify(events),/secret/);
  assert.throws(()=>httpSink("http://example.org/events:batch"));
});

test("closing a stream disposes its producer and overload stays observable",async()=>{
  let closed=0;
  const events=[],delivery=new Delivery(async batch=>events.push(...batch));
  const observer=new StreamObserver(delivery,vector.policy,key);
  async function* chunks(){
    try {yield "private"; throw new Error("sensitive");}
    finally {closed++;}
  }
  const first=observer.stream({run:"run/0",invocation:"step"},chunks());
  await first.next();
  await first.return();
  const second=observer.stream({run:"run/0",invocation:"step",attempt:2},chunks());
  await second.next();
  await assert.rejects(second.next(),/sensitive/);
  await delivery.close();
  assert.equal(closed,2);
  assert.deepEqual(events.map(e=>e.kind),["request","part","cancelled","request","part","failed"]);
  assert.doesNotMatch(JSON.stringify(events),/private|sensitive/);
  const full=new Delivery(async()=>{throw new Error("down");},1,1);
  assert.equal(full.offer(events[0]),true);
  assert.equal(full.offer(events[1]),false);
  await full.close();
  assert.deepEqual(full.metrics(),{queue_events:0,metadata_dropped:1,export_failed:1,delivered:0});
});

test("next rejection closes a native iterator once and preserves the primary error",async()=>{
  for(const name of ["AbortError","ProviderFailure"]){
    for(const run of ["run/0","run/2"]){
      let closed=0;
      const primary=Object.assign(new Error("failed"),{name});
      const source={
        [Symbol.asyncIterator](){return this;},
        async next(){throw primary;},
        async return(){closed++;throw new Error("cleanup");}
      };
      const events=[], delivery=new Delivery(async batch=>events.push(...batch));
      const capture=new StreamObserver(delivery,vector.policy,key);
      await assert.rejects(capture.stream({run,invocation:"step"},source).next(),e=>e===primary);
      await delivery.close();
      assert.equal(closed,1);
      assert.deepEqual(events.map(e=>e.kind),run==="run/2"?[]:["request",name==="AbortError"?"cancelled":"failed"]);
    }
  }
});

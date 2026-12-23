import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import test from "node:test";
import {Delivery, StreamObserver} from "../dist/index.js";

const packet = (id, {content, ...fields} = {}) => ({id, invocation: {
  run_id: "synthetic-run", path: "demo", step: "demo", status: "complete", fidelity: "metadata", ...fields,
  ...(content !== undefined && {fidelity: "exact", request: {messages: [{content}]}}),
}});

/** Offer events to a fresh queue and return admission results, delivered events and counters. */
async function send(events, policy) {
  const delivered = [];
  const delivery = new Delivery(async (batch) => { delivered.push(...batch); }, 64, 8, policy);
  const admitted = events.map((event) => delivery.offer(event));
  await delivery.close();
  return {admitted, delivered, metrics: delivery.metrics()};
}

function nested(depth) {
  let value = 1;
  for (let i = 0; i < depth; i++) value = [value];
  return value;
}

test("plain events are delivered as detached copies with unchanged metrics", async () => {
  const event = packet("plain", {task: undefined, turn: 1});
  const delivered = [];
  const delivery = new Delivery((batch) => { delivered.push(...batch); });
  assert.equal(delivery.offer(event), true);
  event.invocation.path = "sk-abcdefghijklmnop";
  await delivery.close();
  assert.equal(JSON.stringify(delivered), JSON.stringify([packet("plain", {turn: 1})]));
  assert.deepEqual(delivery.metrics(), {queue_events: 0, metadata_dropped: 0, export_failed: 0, delivered: 1});
});

test("unsafe, opaque and oversized events are rejected without throwing", async () => {
  const cyclic = {};
  cyclic.self = cyclic;
  const unsafe = [
    packet("sk-abcdefghijklmnop"), packet("run", {run_id: "a Bearer value"}), packet("parent", {parents: ["AIza" + "a".repeat(20)]}),
    packet("extra", {content_type: "not metadata"}), {...packet("sibling"), note: "not metadata"},
    {id: "bad", fidelity: "metadata", content: "arbitrary prompt"},
    // A credential after a non-ASCII letter, including the two that fold to ASCII letters under /iu.
    {value: "\u65e5\u672csk-abcdefghijklmnop"}, {value: "\u017fsk-abcdefghijklmnop"}, {value: "\u212ask-abcdefghijklmnop"},
    {value: "xsk-aaaaaaaaaaaa sk-abcdefghijklmnop"},
    {apiKey: 1}, {"API-Key": 1}, {thoughtSignature: 1}, {type: "reasoning.text"}, {parts: [{type: "redacted_thinking"}]},
    {value: NaN}, {value: Infinity}, {value: 1n}, {value: () => {}}, {value: new Date(0)}, {value: [undefined]},
    {value: "\ud800"}, {["\udc00"]: 1}, {["k".repeat(129)]: 1}, {value: nested(12)}, {value: Array(257).fill(0)},
    {value: Array(256).fill(Array(16).fill(0))}, Object.fromEntries(Array.from({length: 257}, (_, i) => ["k" + i, 0])),
    {value: "x".repeat(65_536)}, {value: "é".repeat(32_768)}, {get value() { throw new Error("private"); }},
    {value: Object.assign([], {toJSON: () => "sk-abcdefghijklmnop"})}, cyclic,
  ];
  // The array is a plain list once copied, so its serialization hook never runs.
  const hooked = unsafe.length - 2;
  const {admitted, delivered, metrics} = await send(unsafe);
  assert.deepEqual(admitted, unsafe.map((_, index) => index === hooked));
  assert.deepEqual(delivered, [{value: []}]);
  assert.equal(metrics.rejected_unsafe_or_oversize, unsafe.length - 1);
  assert.equal(metrics.metadata_dropped, 0);
  const limits = [{["k".repeat(128)]: 1}, {["🚲".repeat(128)]: 1}, {value: nested(11)}, {value: Array(256).fill(0)},
    {value: "x".repeat(65_536 - 12)}];
  assert.deepEqual((await send(limits)).admitted, limits.map(() => true));
});

test("an unsafe or oversized exact event falls back to its metadata", async () => {
  const {admitted, delivered, metrics} = await send([
    packet("credential", {content: "use Bearer value"}), packet("large", {content: "x".repeat(2000)}),
    packet("kept", {content: "plain"}), packet("identity", {content: "plain", task: "Bearer value"}),
  ], {max_event_bytes: 1024});
  assert.deepEqual(admitted, [true, true, true, false]);
  assert.deepEqual(delivered, [packet("credential"), packet("large"), packet("kept", {content: "plain"})]);
  assert.equal(metrics.payload_shed, 2);
  assert.equal(metrics.rejected_unsafe_or_oversize, 1);
});

test("queue and batch byte limits shed payloads before metadata", async () => {
  const batches = [];
  const delivery = new Delivery(async (batch) => { batches.push(batch); }, 64, 8,
    {max_event_bytes: 1024, max_queue_bytes: 1100, max_batch_bytes: 1024});
  assert.equal(delivery.offer(packet("payload", {content: "x".repeat(750)})), true);
  const admitted = Array.from({length: 9}, (_, i) => delivery.offer(packet("m" + i)));
  const kept = admitted.filter(Boolean).length;
  assert.ok(kept > 0 && kept < 9);
  assert.deepEqual(admitted, admitted.map((_, i) => i < kept));
  await delivery.close();
  assert.deepEqual(batches.flat(), [packet("payload"), ...Array.from({length: kept}, (_, i) => packet("m" + i))]);
  assert.ok(batches.every((batch) => Buffer.byteLength(batch.map((event) => JSON.stringify(event)).join("")) <= 1024));
  assert.equal(delivery.metrics().payload_shed, 1);
  assert.equal(delivery.metrics().metadata_dropped, 9 - kept);
  // Exported bytes leave the budget.
  const reused = new Delivery(async () => {}, 64, 8, {max_event_bytes: 256, max_queue_bytes: 256});
  for (let i = 0; i < 5; i++) {
    assert.equal(reused.offer(packet("again")), true);
    await new Promise((resolve) => setImmediate(resolve));
    await new Promise((resolve) => setImmediate(resolve));
  }
  await reused.close();
});

test("delivery policy bounds match Python and unknown settings fail", () => {
  for (const policy of [{max_event_bytes: 255}, {max_event_bytes: 524_289}, {max_event_bytes: 1024.5},
    {max_queue_bytes: 65_535}, {max_batch_bytes: 65_535}, {max_batch_bytes: 1_048_577}, {max_queue_bytes: 67_108_865},
    {required: true}]) {
    assert.throws(() => new Delivery(async () => {}, 64, 8, policy), /invalid delivery policy/);
  }
});

test("stream events with credential text inside a valid label are not exported", async () => {
  const delivered = [];
  const delivery = new Delivery(async (batch) => { delivered.push(...batch); });
  const observer = new StreamObserver(delivery, {sample_per_million: 1_000_000, chunks_per_part: 8}, Buffer.alloc(32));
  async function* source() { yield 1; }
  for (const invocation of ["title", "title/sk-abcdefghijklmnop"]) {
    for await (const chunk of observer.stream({run: "run", invocation}, source())) assert.equal(chunk, 1);
  }
  await delivery.close();
  assert.deepEqual(delivered.map(({invocation}) => invocation), ["title", "title", "title"]);
  assert.equal(delivery.metrics().rejected_unsafe_or_oversize, 3);
});

test("credential text matches the shared Python cases", async () => {
  const cases = JSON.parse(readFileSync(new URL("../../fixtures/private-text.json", import.meta.url)));
  for (const [verdict, texts] of Object.entries(cases)) {
    assert.deepEqual((await send(texts.map((value) => ({value})))).admitted, texts.map(() => verdict === "plain"), verdict);
  }
});

test("repeated credential prefixes are scanned in linear time", async () => {
  const value = "ask-".repeat(16_250);
  const started = performance.now();
  assert.deepEqual((await send(Array(8).fill({value}))).admitted, Array(8).fill(true));
  assert.ok(performance.now() - started < 1000);
});

import {deepStrictEqual, equal, throws} from "node:assert/strict";
import {generateKeyPairSync, sign} from "node:crypto";
import {readFileSync} from "node:fs";
import {setImmediate} from "node:timers/promises";
import {test} from "node:test";
import {binding, canonical, Delivery, digest, Experiment, Lab, ManifestCache, render} from "../dist/index.js";

const fixture = JSON.parse(readFileSync(new URL("../../fixtures/slides.json", import.meta.url), "utf8"));
const snap = fixture.invocation;
const infer = (_step, request) => request.messages[0].content === "Write a short title."
  ? "Keyboard shortcuts for beginners" : snap.response;

test("golden slide requests and portable experiment enforce reconstruction", () => {
  equal(digest(fixture.release), snap.release);
  equal(digest(fixture.edge), fixture.edge_digest);
  deepStrictEqual(render("title", fixture.release.title, snap.inputs), snap.request);
  const experiment = new Experiment(fixture.release, render, infer, (entry, invoke) => invoke("title", entry));
  const edit = {step: "title", field: "instruction", value: "Write a short title."};
  const {baseline, candidate} = experiment.run("prompt", edit, {snapshot: snap, compare: true});
  equal(candidate.revision, fixture.candidate_revision);
  deepStrictEqual(candidate.calls[0].request, fixture.candidate_request);
  equal(baseline.result, snap.response);
  throws(() => experiment.run("prompt", edit, {snapshot: {...snap, request: {model: "tampered"}}}),
    /cannot be reconstructed/);
  deepStrictEqual(Object.keys(experiment.run("workflow", edit, {entry: snap.inputs})), ["candidate"]);
});

test("experiment edits only one binding of a shared recipe", () => {
  const recipe = {instruction: "old"};
  const bundle = {outline: recipe, title: recipe};
  const experiment = new Experiment(bundle, (_, fields) => fields.instruction, (_, request) => request,
    (entry, invoke) => [invoke("outline", entry), invoke("title", entry)]);
  const {baseline, candidate} = experiment.run("workflow", {step: "title", field: "instruction", value: "new"},
    {entry: "topic", compare: true});
  deepStrictEqual(baseline.result, ["old", "old"]);
  deepStrictEqual(candidate.result, ["old", "new"]);
  equal(candidate.revision, digest({outline: recipe, title: {instruction: "new"}}));
  deepStrictEqual(experiment.release, {outline: {instruction: "old"}, title: {instruction: "old"}});
});

test("experiment rejects shared backing before dispatch and still copies ordinary binary values", () => {
  const bundle = {title: {}};
  const shared = new Uint8Array(new SharedArrayBuffer(1));
  const unsafe = {values: new Map([["bytes", new Set([shared])]])};
  unsafe.self = unsafe;
  let dispatches = 0;
  const experiment = new Experiment(bundle, (_, __, inputs) => inputs, (_, request) => {
    dispatches++;
    request.values[0][0] = 8;
    return request;
  }, (entry, invoke) => invoke("title", entry));
  throws(() => experiment.run("prompt", undefined, {snapshot: {step: "title", inputs: unsafe}}), /shared memory/);
  equal(dispatches, 0);
  for (const callback of [
    () => new SharedArrayBuffer(1),
    () => new DataView(shared.buffer),
    () => new WebAssembly.Memory({initial: 1, maximum: 1, shared: true}),
  ]) {
    const invalid = new Experiment(bundle, callback, () => dispatches++, () => {});
    throws(() => invalid.run("prompt", undefined, {snapshot: {step: "title", inputs: null}}), /shared memory/);
    equal(dispatches, 0);
  }
  const unsafeResponse = new Experiment(bundle, () => null, () => unsafe, () => {});
  throws(() => unsafeResponse.run("prompt", undefined, {snapshot: {step: "title", inputs: null}}), /shared memory/);
  const input = {values: [Buffer.from([1]), new Uint8Array([2])]};
  input.self = input;
  const {candidate} = experiment.run("workflow", undefined, {entry: input});
  equal(dispatches, 1);
  equal(input.values[0][0], 1);
  equal(candidate.calls[0].request.values[0][0], 1);
  equal(candidate.result.values[0][0], 8);
  equal(candidate.result.values[1][0], 2);
  equal(candidate.result.self, candidate.result);
});

test("experiment pins a saved prompt and uses its verified request without rerendering", () => {
  const bundle = {title: {instruction: "original"}, outline: {instruction: "other"}};
  const snapshot = {step: "title", inputs: {topic: "A"}, request: ["original", "A"], release: digest(bundle)};
  const edit = {step: "title", field: "instruction", value: "candidate"};
  const renders = [];
  const dispatches = [];
  const response = [];
  const experiment = new Experiment(bundle, (step, recipe, inputs) => {
    renders.push(step);
    const result = [recipe.instruction, inputs.topic];
    inputs.topic = "renderer mutation";
    return renders.length === 1 || result[0] !== "original" ? result : ["drift"];
  }, (step, request) => {
    dispatches.push([step, [...request]]);
    Object.assign(snapshot, {step: "outline", inputs: {topic: "B"}});
    edit.step = "outline";
    experiment.render = experiment.infer = () => { throw new Error("replaced callback"); };
    request.push("provider mutation");
    response.splice(0, response.length, ...request);
    return response;
  }, async () => { throw new Error("prompt ran the workflow"); });
  const arms = experiment.run("prompt", edit, {snapshot, compare: true});
  response.push("late mutation");
  deepStrictEqual(renders, ["title", "title"]);
  deepStrictEqual(dispatches, [["title", ["original", "A"]], ["title", ["candidate", "A"]]]);
  for (const [name, instruction] of [["baseline", "original"], ["candidate", "candidate"]]) {
    deepStrictEqual(arms[name].result, [instruction, "A", "provider mutation"]);
    deepStrictEqual(arms[name].calls[0].request, [instruction, "A"]);
    deepStrictEqual(arms[name].calls[0].inputs, {topic: "A"});
    equal(arms[name].visited, true);
  }
});

test("experiment closes stale invokes on success, timeout and cancellation", async () => {
  const bundle = {title: {instruction: "original"}};
  for (const failure of [null, new Error("provider timeout"), new DOMException("cancelled", "AbortError")]) {
    const retained = [];
    const dispatches = [];
    const entry = {topic: "A"};
    const experiment = new Experiment(bundle, (_, recipe, inputs) => recipe.instruction + inputs.topic,
      (_, payload) => {
        dispatches.push(payload);
        if (failure?.name === "Error") throw failure;
        return payload;
      }, (inputs, invoke) => {
        retained.push(invoke);
        try {
          invoke("title", inputs);
        } catch (error) {
          equal(error, failure);
        }
        if (failure?.name === "AbortError") throw failure;
        entry.topic = "mutation";
        return inputs;
      });
    const run = () => experiment.run("workflow", {step: "title", field: "instruction", value: "candidate"},
      {entry, compare: true});
    if (failure) {
      throws(run, (error) => error === failure);
      deepStrictEqual(dispatches, ["originalA"]);
    } else {
      const {baseline, candidate} = run();
      deepStrictEqual(dispatches, ["originalA", "candidateA"]);
      equal(baseline.calls.length, 1);
      equal(candidate.calls.length, 1);
    }
    const expected = [...dispatches];
    await setImmediate();
    for (const invoke of retained) throws(() => invoke("title", entry), /arm is closed/);
    deepStrictEqual(dispatches, expected);
  }
});

test("nested invokes succeed and a caught inner failure fences the outer render", () => {
  const bundle = {outer: {}, inner: {}};
  const failure = new Error("inner failure");
  const calls = [];
  let invoke;
  let fail = false;
  const experiment = new Experiment(bundle, (step, _, entry) => {
    if (step === "outer") {
      try {
        return invoke("inner", entry);
      } catch (error) {
        equal(error, failure);
      }
    }
    return entry;
  }, (step, request) => {
    calls.push(step);
    if (fail) throw failure;
    return request;
  }, (entry, call) => {
    invoke = call;
    return invoke("outer", entry);
  });
  deepStrictEqual(experiment.run("workflow", undefined, {entry: 1}).candidate.calls.map(({step}) => step),
    ["inner", "outer"]);
  calls.length = 0;
  fail = true;
  throws(() => experiment.run("workflow", undefined, {entry: 1, compare: true}), (error) => error === failure);
  deepStrictEqual(calls, ["inner"]);
});

test("experiment preflights callbacks and rejects deferred results at every boundary", async () => {
  const bundle = {title: {}};
  const called = [];
  const callbacks = [
    () => { called.push("render"); return 1; },
    () => { called.push("infer"); return 1; },
    (entry, invoke) => invoke("title", entry),
  ];
  for (const [index, name] of ["render", "infer", "workflow"].entries()) {
    for (const deferred of [async () => {}, function* () {}, (async function* () {}).bind(null)]) {
      const args = [...callbacks];
      args[index] = deferred;
      const experiment = new Experiment(bundle, ...args);
      throws(() => experiment.run("workflow", undefined, {entry: 1, compare: true}),
        new RegExp(`${name} must be a synchronous callback`));
      deepStrictEqual(called, []);
    }
    const args = [...callbacks];
    args[index] = () => Promise.reject(new Error("deferred rejection"));
    const experiment = new Experiment(bundle, ...args);
    throws(() => experiment.run("workflow", undefined, {entry: 1, compare: true}),
      new RegExp(`${name} must return a synchronous result`));
    throws(() => experiment.run("workflow", undefined, {entry: 1, compare: 1}), /compare must be a boolean/);
    called.length = 0;
  }
  const cold = new Experiment(bundle, () => ({then() { called.push("then"); }}), ...callbacks.slice(1));
  throws(() => cold.run("workflow", undefined, {entry: 1}), /render must return a synchronous result/);
  await setImmediate();
  deepStrictEqual(called, []);
});

test("verified cache pins an existing run, with metadata capture as the default", async () => {
  const scope = {tenant: "local", project: "studio", channel: "production"};
  const key = generateKeyPairSync("ed25519");
  const publicKey = key.publicKey.export({format: "der", type: "spki"}).subarray(-32).toString("base64");
  const envelope = (bundle, generation, claims = scope) => {
    const payload = {...claims, bundle, generation, revision: digest(bundle), expires_at: 4102444800};
    const signature = sign(null, Buffer.from(canonical(payload)), key.privateKey).toString("base64");
    return {payload, signature};
  };
  const cache = new ManifestCache(scope, publicKey);
  cache.refresh(envelope(fixture.release, 1));
  throws(() => cache.refresh(envelope(fixture.release, 2, {...scope, project: "foreign"})), /scope mismatch/);
  const events = [];
  const delivery = new Delivery(async (batch) => {events.push(...batch);});
  const exact = new Lab(delivery, cache, "approved-fixtures");
  const metadata = new Lab(delivery);
  const provider = {generate: async (request) => infer("title", request)};
  await exact.run(async (pin) => {
    cache.refresh(envelope(fixture.candidate, 2));
    deepStrictEqual(exact.run((nested) => nested.render(binding, snap.inputs)), snap.request);
    equal(await exact.wrap(provider).generate(pin.render(binding, snap.inputs), {sources: snap.inputs}), snap.response);
    await metadata.run(() => metadata.wrap(provider).generate(snap.request), "other");
  }, "run-1");
  throws(() => cache.refresh(envelope(fixture.release, 1)), /regressed/);
  await delivery.close();
  const [first, second] = events.map((event) => event.invocation);
  equal(first.run_id, "run-1");
  equal(first.fidelity, "exact");
  equal(first.slots[0].hash, digest(fixture.release.title.instruction));
  equal(second.run_id, "other");
  equal(second.fidelity, "metadata");
  equal(second.release, "");
  equal(Object.hasOwn(second, "request"), false);

  // Credential text in exact fixtures falls back to metadata, matching Python's private_text.
  const leaks = [];
  const guarded = new Lab(new Delivery(async (batch) => {leaks.push(...batch);}), cache, "approved-fixtures");
  for (const [topic, response] of [["Use sk-abcdefghijklmnop", "ok"], ["Plain", "AIza" + "a".repeat(20)],
    ["x Bearer abc", "ok"]]) {
    const sources = {...snap.inputs, topic};
    await guarded.run((pin) => guarded.wrap({generate: async () => response})
      .generate(pin.render(binding, sources), {sources}));
  }
  // Private keys, reasoning blocks and budgets also drop the request hash, as in Python _safe.
  const plain = {generate: async () => "ok"};
  for (const request of [{thought: "x"}, {thoughtSignature: "x"}, {m: [{type: "reasoning"}]},
    {["k".repeat(129)]: 1}, {m: Array(9).fill("a".repeat(8000))}, {m: Array(64).fill(Array(64).fill(0))}]) {
    await guarded.wrap(plain).generate(request);
  }
  // Credential text in caller identity drops the whole event.
  await guarded.observe({task: "sk-abcdefghijklmnop"}, () => guarded.wrap(plain).generate({}));
  await guarded.observe({path: "a/Bearer xyz"}, () => guarded.wrap(plain).generate({}));
  await guarded.observe({parents: ["ok", "Bearer xyz"]}, () => guarded.wrap(plain).generate({}));
  await guarded.run(() => guarded.wrap(plain).generate({}), "sk-abcdefghijklmnop");
  // An exact event has a metadata fallback, which must not carry the identity either.
  await guarded.run((pin) => guarded.wrap(plain).generate(pin.render(binding, snap.inputs),
    {sources: snap.inputs, invocation: {task: "Bearer xyz"}}));
  await guarded.delivery.close();
  equal(guarded.delivery.metrics().rejected_unsafe_or_oversize, 5);
  deepStrictEqual(leaks.slice(0, 3).map(({invocation}) => [invocation.fidelity, Object.hasOwn(invocation, "request")]),
    Array(3).fill(["metadata", false]));
  equal(leaks.slice(3).length, 6);
  equal(leaks.slice(3).some(({invocation}) => Object.hasOwn(invocation, "request_hash")), false);
});

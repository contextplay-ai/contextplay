import {AsyncLocalStorage, AsyncResource} from "node:async_hooks";
import assert from "node:assert/strict";
import {getEventListeners} from "node:events";
import {readFileSync} from "node:fs";
import test from "node:test";
import {Delivery, StreamObserver} from "../dist/index.js";

const vector = JSON.parse(readFileSync(new URL("../../fixtures/stream.json", import.meta.url)));
const key = Buffer.from(Array.from({length: 32}, (_, i) => i));
const identity = {run: "run/0", invocation: "title"};

function capture(capacity = 64) {
  const events = [];
  const delivery = new Delivery(async (batch) => events.push(...batch), capacity);
  const observer = new StreamObserver(delivery, vector.policy, key);
  return {observer, events, close: () => delivery.close()};
}

async function rejectsWith(operation, original) {
  await operation.then(
    () => assert.fail("subscription should reject"),
    (error) => assert.equal(error, original),
  );
}

test("push snapshots identity and uses the shared sampling and coalescing policy", async () => {
  const {observer, events, close} = capture();
  assert.deepEqual(vector.sampled.map((_, index) => observer.sampled(`run/${index}`)), vector.sampled);
  const opaque = new Proxy({}, {
    get() { assert.fail("observer inspected a native chunk"); },
    ownKeys() { assert.fail("observer enumerated a native chunk"); },
  });
  const chunks = [Symbol("private"), opaque, {tool: "private"}];
  let subscriptions = 0;
  let disposals = 0;
  for (const run of ["run/0", "run/2"]) {
    const mutable = {run, invocation: "title", attempt: 2, parents: ["outline"]};
    const values = [];
    const result = await observer.push(mutable, (hooks) => {
      subscriptions++;
      mutable.run = "modified";
      mutable.invocation = "modified";
      mutable.attempt = 3;
      mutable.parents.push("modified");
      chunks.forEach((chunk, index) => assert.equal(hooks.next(chunk, index + 1, index === 2), true));
      hooks.end();
      assert.equal(hooks.next("late", 4, false), false);
      hooks.error(new Error("late"));
      return () => {
        disposals++;
        assert.equal(hooks.next("late cleanup", 5, false), false);
        hooks.end();
      };
    }, (value) => values.push(value));
    assert.equal(result, "complete");
    assert.deepEqual(values, chunks);
  }
  await close();
  assert.equal(subscriptions, 2);
  assert.equal(disposals, 2);
  assert.deepEqual(events.map((event) => event.kind), vector.kinds);
  assert.deepEqual(events.map((event) => event.seq), [1, 2, 3, 4]);
  assert.equal(new Set(events.map((event) => event.id)).size, 4);
  for (const {id, seq, kind, ...fields} of events) {
    assert.deepEqual(fields, {
      protocol: "1.0", run: "run/0", invocation: "title", attempt: 2, parents: ["outline"],
      boundary: "client", fidelity: "opaque", policy: vector.digest, artifact: null,
    });
  }
  assert.doesNotMatch(JSON.stringify(events), /private|modified|late/);
});

test("invalid identities and known async functions never subscribe", async () => {
  const {observer, events, close} = capture();
  const unexpected = () => assert.fail("invalid input ran application code");
  for (const invalid of [
    {run: "sk-secret"}, {invocation: "with space"}, {attempt: 0}, {attempt: 1_000_000_001},
    {parents: ["title"]}, {parents: ["outline", "outline"]}, {parents: ["AIzaSecret"]},
    {parents: Array.from({length: 129}, (_, i) => `parent/${i}`)}, {parents: "outline"},
  ]) {
    await assert.rejects(observer.push({...identity, ...invalid}, unexpected, unexpected), /invalid.*identity/);
  }
  await assert.rejects(observer.push(identity, async () => unexpected(), unexpected), /synchronous/);
  await assert.rejects(observer.push(identity, unexpected, async () => unexpected()), /synchronous/);
  await assert.rejects(observer.push(identity, unexpected, function* () { unexpected(); }), /synchronous/);
  await close();
  assert.deepEqual(events, []);
});

test("malformed framing stays incomplete, flushes the tail and passes every native value through", async () => {
  for (const frames of [
    [], [[1, false]], [[1, false], [3, false], [3, true]], [[1, true], [2, false]],
    [[-1, false], [2, true]], [[1.5, false], [2, true]], [[Infinity, false], [2, true]],
    [[1_000_000_001, false], [2, true]], [["1", false], [2, true]], [[NaN, false], [2, true]],
    [[1, 1], [2, true]], [[1, undefined]],
  ]) {
    const {observer, events, close} = capture();
    const values = [];
    let disposals = 0;
    const result = await observer.push(identity, (hooks) => {
      frames.forEach(([seq, final], i) => assert.equal(hooks.next(i, seq, final), true));
      hooks.end();
      return () => { disposals++; };
    }, (value) => { values.push(value); });
    await close();
    assert.equal(result, "incomplete");
    assert.equal(disposals, 1);
    assert.deepEqual(values, frames.map((_, i) => i));
    assert.deepEqual(events.map((event) => event.kind), ["request", ...Array(Math.ceil(frames.length / 2)).fill("part")]);
  }
});

test("consumer stop and reentrant end keep caller control and teardown only once", async () => {
  const {observer, events, close} = capture();
  const items = [];
  let disposals = 0;
  for (const decision of [false, undefined]) {
    let hooks;
    const result = await observer.push(identity, (callbacks) => {
      hooks = callbacks;
      assert.equal(hooks.next("final", 1, true), false);
      assert.equal(hooks.next("late", 2, false), false);
      hooks.end();
      return () => { disposals++; };
    }, (value) => {
      items.push(value);
      hooks.end();
      hooks.error(new Error("late provider failure"));
      return decision;
    });
    assert.equal(result, decision === false ? "cancelled" : "complete");
  }
  await close();
  assert.deepEqual(items, ["final", "final"]);
  assert.equal(disposals, 2);
  assert.deepEqual(events.map((event) => event.kind), ["request", "part", "cancelled", "request", "part", "complete"]);
});

test("reentrant next fails without delivering the nested chunk", async () => {
  const {observer, events, close} = capture();
  const values = [];
  let hooks;
  let disposals = 0;
  const done = observer.push(identity, (callbacks) => {
    hooks = callbacks;
    return () => { disposals++; };
  }, (value) => {
    values.push(value);
    assert.equal(hooks.next("nested", 2, true), false);
  });
  assert.equal(hooks.next("outer", 1, false), false);
  hooks.end();
  await assert.rejects(done, /reentrant stream next/);
  await close();
  assert.deepEqual(values, ["outer"]);
  assert.equal(disposals, 1);
  assert.deepEqual(events.map((event) => event.kind), ["request", "part", "failed"]);
});

test("provider and consumer failures keep original values when cleanup also fails", async () => {
  for (const original of [false, null, undefined, 0, "", new Error("private provider error")]) {
    for (const source of ["provider", "consumer"]) {
      const {observer, events, close} = capture();
      let disposals = 0;
      const operation = observer.push(identity, (hooks) => {
        assert.equal(hooks.next("private chunk", 1, false), source === "provider");
        hooks.error(original);
        return () => {
          disposals++;
          throw new Error("private cleanup error");
        };
      }, () => {
        if (source === "consumer") throw original;
      });
      await rejectsWith(operation, original);
      await close();
      assert.equal(disposals, 1);
      assert.deepEqual(events.map((event) => event.kind), ["request", "part", "failed"]);
      assert.doesNotMatch(JSON.stringify(events), /private/);
    }
  }
});

test("native abort errors keep their identity without invoking fault properties", async () => {
  const abort = new DOMException("private", "AbortError");
  const named = Object.assign(new Error("private"), {name: "AbortError"});
  const borrowed = Object.setPrototypeOf(new Error("private"), DOMException.prototype);
  const proxy = new Proxy(named, {
    get() { assert.fail("read a property of the provider error"); },
    getPrototypeOf() { assert.fail("read a prototype of the provider proxy error"); },
    getOwnPropertyDescriptor() { assert.fail("inspected the provider proxy error"); },
  });
  let nameReads = 0;
  const accessor = Object.defineProperty(new Error("private"), "name", {
    get() { nameReads++; throw new Error("private getter failure"); },
  });
  for (const original of [abort, named, borrowed, accessor, proxy, {name: "AbortError"}]) {
    for (const source of ["provider", "consumer", "setup", "teardown"]) {
      const {observer, events, close} = capture();
      const done = observer.push(identity, (hooks) => {
        if (source === "setup") throw original;
        hooks.next("chunk", 1, true);
        if (source === "provider") hooks.error(original);
        if (source === "teardown") hooks.end();
        return () => {
          if (source === "teardown") throw original;
        };
      }, () => {
        if (source === "consumer") throw original;
      });
      await rejectsWith(done, original);
      await close();
      assert.equal(events.at(-1).kind, original === abort || original === named ? "cancelled" : "failed");
    }
  }
  assert.equal(nameReads, 0);
});

test("setup and teardown faults prevent publication of a provisional success", async () => {
  const {observer, events, close} = capture();
  const setupFault = Symbol("setup");
  const finish = (hooks) => {
    assert.equal(hooks.next("final", 1, true), true);
    hooks.end();
  };
  await rejectsWith(observer.push(identity, (hooks) => {
    finish(hooks);
    throw setupFault;
  }, () => {}), setupFault);
  await rejectsWith(observer.push(identity, (hooks) => {
    hooks.error(undefined);
    throw setupFault;
  }, () => {}), undefined);
  for (const invalid of [undefined, async () => assert.fail("async teardown ran"), Promise.resolve(() => {})]) {
    await assert.rejects(observer.push(identity, (hooks) => {
      finish(hooks);
      return invalid;
    }, () => {}), /synchronous/);
  }
  let disposals = 0;
  const teardownFault = null;
  await rejectsWith(observer.push(identity, (hooks) => {
    finish(hooks);
    return () => {
      disposals++;
      throw teardownFault;
    };
  }, () => {}), teardownFault);
  assert.equal(disposals, 1);
  await close();
  assert.equal(events.filter((event) => event.kind === "failed").length, 6);
  assert.ok(events.every((event) => ["request", "part", "failed"].includes(event.kind)));
});

test("computed Promise and thenable returns fail without awaiting them", async () => {
  for (const callback of ["consumer", "subscription", "teardown"]) {
    const {observer, events, close} = capture();
    const wrong = () => Promise.reject(new Error("private async failure"));
    await assert.rejects(observer.push(identity, (hooks) => {
      hooks.next("chunk", 1, true);
      hooks.end();
      if (callback === "subscription") return wrong();
      return callback === "teardown" ? wrong : () => {};
    }, callback === "consumer" ? wrong : () => {}), /synchronous/);
    await close();
    assert.deepEqual(events.map((event) => event.kind), ["request", "part", "failed"]);
  }
  const {observer, close} = capture();
  await assert.rejects(observer.push(identity, (hooks) => {
    assert.equal(hooks.next("chunk", 1, false), false);
    return () => {};
  }, () => ({then() { assert.fail("the SDK invoked an invalid thenable"); }})), /synchronous/);
  await close();
});

test("abort skips a pre-aborted subscription and detaches an active listener", async () => {
  const {observer, events, close} = capture();
  const active = new AbortController();
  const preAborted = AbortSignal.abort(false);
  const unexpected = () => assert.fail("pre-abort ran application code");
  await rejectsWith(observer.push(identity, unexpected, unexpected, preAborted), false);
  assert.deepEqual(getEventListeners(preAborted, "abort"), []);

  let hooks;
  let disposals = 0;
  const done = observer.push(identity, (callbacks, signal) => {
    hooks = callbacks;
    assert.equal(signal, active.signal);
    return () => { disposals++; };
  }, () => {}, active.signal);
  assert.equal(getEventListeners(active.signal, "abort").length, 1);
  assert.equal(hooks.next("first", 1, false), true);
  const original = {private: "abort reason"};
  active.abort(original);
  assert.equal(hooks.next("late", 2, true), false);
  hooks.error(new Error("late fault"));
  await rejectsWith(done, original);
  assert.deepEqual(getEventListeners(active.signal, "abort"), []);
  assert.equal(disposals, 1);
  await close();
  assert.deepEqual(events.map((event) => event.kind), ["request", "cancelled", "request", "part", "cancelled"]);
});

test("provider callbacks from an earlier abort listener cannot pass after cancellation", async () => {
  for (const kind of ["next", "end", "error"]) {
    const {observer, events, close} = capture();
    const controller = new AbortController();
    const reason = new Error("original abort reason");
    let hooks;
    let consumed = 0;
    let continuation;
    controller.signal.addEventListener("abort", () => {
      if (kind === "next") continuation = hooks.next("late", 1, true);
      if (kind === "end") hooks.end();
      if (kind === "error") hooks.error(new Error("later provider fault"));
    }, {once: true});
    const done = observer.push(identity, (callbacks) => {
      hooks = callbacks;
      return () => {};
    }, () => { consumed++; }, controller.signal);
    controller.abort(reason);
    await rejectsWith(done, reason);
    assert.equal(consumed, 0);
    assert.equal(continuation, kind === "next" ? false : undefined);
    assert.deepEqual(getEventListeners(controller.signal, "abort"), []);
    await close();
    assert.deepEqual(events.map((event) => event.kind), ["request", "cancelled"]);
  }
});

test("abort races through setup, consume and teardown preserve the first primary fault", async () => {
  for (const when of ["setup", "consume", "teardown", "after-fault", "after-settlement"]) {
    const {observer, events, close} = capture();
    const controller = new AbortController();
    const reason = {message: "abort reason"};
    const primary = null;
    let disposals = 0;
    let hooks;
    const finished = observer.push(identity, (callbacks) => {
      hooks = callbacks;
      assert.equal(hooks.next("chunk", 1, true), when !== "consume");
      if (when === "after-fault") hooks.error(primary);
      else hooks.end();
      if (when === "setup" || when === "after-fault") controller.abort(reason);
      return () => {
        disposals++;
        if (when === "teardown") {
          controller.abort(reason);
          throw new Error("private cleanup fault");
        }
      };
    }, () => {
      if (when === "consume") {
        hooks.end();
        controller.abort(reason);
      }
    }, controller.signal);
    if (when === "after-settlement") {
      assert.equal(await finished, "complete");
      controller.abort(reason);
    } else {
      await rejectsWith(finished, when === "after-fault" ? primary : reason);
    }
    await close();
    assert.equal(disposals, 1);
    assert.deepEqual(getEventListeners(controller.signal, "abort"), []);
    const terminal = {"after-fault": "failed", "after-settlement": "complete"}[when] ?? "cancelled";
    assert.deepEqual(events.map((event) => event.kind), ["request", "part", terminal]);
  }
});

test("a saturated and failing exporter leaves push delivery and completion independent", {timeout: 3000}, async () => {
  let release;
  const held = new Promise((resolve) => { release = resolve; });
  const delivery = new Delivery(async () => {
    await held;
    throw new Error("offline sink");
  }, 1, 1);
  const observer = new StreamObserver(delivery, vector.policy, key);
  let chunks = 0;
  assert.equal(await observer.push(identity, (hooks) => {
    for (let seq = 1; seq <= 5; seq++) assert.equal(hooks.next(seq, seq, seq === 5), true);
    hooks.end();
    return () => {};
  }, () => { chunks++; }), "complete");
  assert.equal(chunks, 5);
  assert.equal(delivery.metrics().metadata_dropped, 4);
  release();
  await delivery.close();
  assert.deepEqual(delivery.metrics(), {queue_events: 0, metadata_dropped: 4, export_failed: 1, delivered: 0});
});

test("50 simultaneous subscriptions restore their own context across foreign callbacks", async () => {
  const {observer, events, close} = capture(512);
  const context = new AsyncLocalStorage();
  const foreign = context.run("foreign", () => new AsyncResource("provider"));
  const subscriptions = new Map();
  const received = new Map();
  const disposed = new Set();
  const operations = Array.from({length: 50}, (_, index) => context.run(index, () => observer.push(
    {...identity, invocation: `call/${index}`},
    (hooks) => {
      assert.equal(context.getStore(), index);
      subscriptions.set(index, hooks);
      return () => {
        assert.equal(context.getStore(), index);
        assert.equal(disposed.has(index), false);
        disposed.add(index);
      };
    },
    (value) => {
      assert.equal(context.getStore(), index);
      const values = received.get(index) ?? [];
      values.push(value);
      received.set(index, values);
    },
  )));
  await new Promise((resolve) => setImmediate(resolve));
  foreign.runInAsyncScope(() => {
    for (let index = 49; index >= 0; index--) {
      assert.equal(subscriptions.get(index).next(`${index}/1`, 1, false), true);
      assert.equal(context.getStore(), "foreign");
    }
    for (const [index, hooks] of subscriptions) {
      assert.equal(hooks.next(`${index}/2`, 2, true), true);
      hooks.end();
      assert.equal(context.getStore(), "foreign");
    }
  });
  foreign.emitDestroy();
  assert.equal(context.getStore(), undefined);
  assert.deepEqual(await Promise.all(operations), Array(50).fill("complete"));
  await close();
  assert.equal(disposed.size, 50);
  assert.equal(events.length, 150);
  for (let index = 0; index < 50; index++) {
    assert.deepEqual(received.get(index), [`${index}/1`, `${index}/2`]);
    const call = events.filter((event) => event.invocation === `call/${index}`);
    assert.deepEqual(call.map((event) => event.kind), ["request", "part", "complete"]);
    assert.deepEqual(call.map((event) => event.seq), [1, 2, 3]);
  }
});

test("callback context mutations stay inside each subscribe, consume and teardown call", async () => {
  const {observer, close} = capture();
  const context = new AsyncLocalStorage();
  const scopes = [];
  await context.run("caller", async () => {
    const done = observer.push(identity, (hooks) => {
      scopes.push(context.getStore());
      context.enterWith("subscribe");
      hooks.next("first", 1, false);
      scopes.push(context.getStore());
      hooks.next("second", 2, true);
      hooks.end();
      return () => {
        scopes.push(context.getStore());
        context.enterWith("teardown");
      };
    }, () => {
      scopes.push(context.getStore());
      context.enterWith("consume");
    });
    assert.equal(context.getStore(), "caller");
    assert.equal(await done, "complete");
    assert.equal(context.getStore(), "caller");
  });
  assert.deepEqual(scopes, ["caller", "caller", "subscribe", "caller", "caller"]);
  await close();
});

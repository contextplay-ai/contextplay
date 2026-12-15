// Check what a second process actually reads from the workflow collector.
import assert from "node:assert/strict";
import {randomBytes} from "node:crypto";
import {readFileSync} from "node:fs";
import {Delivery, StreamObserver, httpSink} from "../sdk/typescript/dist/index.js";
import {modes, run} from "../examples/streaming/push.mjs";

const outcomes = {
  complete: ["complete", 3],
  gap: ["incomplete", 3],
  missing: ["incomplete", 3],
  late: ["incomplete", 3],
  early: ["cancelled", 1],
  cancel: ["cancelled", 1],
  failure: ["failed", 1],
  retry: ["complete", 4],
};

export async function pushChecks(api, env, command) {
  const policy = JSON.parse(readFileSync("examples/streaming/config.yaml"));
  assert.deepEqual(modes, Object.keys(outcomes));
  const queue = new Delivery(httpSink(env.ENDPOINT, env.COLLECTOR, "push-node"));
  const observer = new StreamObserver(queue, policy, randomBytes(32));
  const node = {};
  try {
    for (const mode of modes) node[mode] = await run(observer, mode, "push/" + mode);
  } finally {
    await queue.close();
  }
  // Each tenant uses the same run, invocation and attempt IDs.
  const python = JSON.parse(command(".venv/bin/python", "-c", `
import asyncio, json, os, secrets
from pathlib import Path
from contextplay import Delivery, http_sink
from contextplay.streams import StreamObserver, StreamPolicy
from examples.streaming.push import MODES, run
async def exercise():
    policy = StreamPolicy.model_validate_json(Path("examples/streaming/config.yaml").read_text())
    queue = Delivery(http_sink(os.environ["ENDPOINT"], token=os.environ["OTHER"], producer="push-python"))
    observer = StreamObserver(queue, policy, secrets.token_bytes(32))
    try:
        results = {mode: await run(observer, mode, "push/" + mode) for mode in MODES}
    finally:
        assert await asyncio.to_thread(queue.close, 10)
    return {"reports":results, "metrics":queue.metrics()}
import sys
sys.stdout.write(json.dumps(asyncio.run(exercise())))
`));
  assert.deepEqual(python.reports, node);
  let accepted = 0;
  for (const [mode, [outcome, chunks]] of Object.entries(outcomes)) {
    const statuses = mode === "retry" ? ["failed", "complete"] : [outcome];
    assert.deepEqual(node[mode], {statuses, chunks, closed: statuses.length});
    const query = "?run=" + encodeURIComponent("push/" + mode);
    const records = [];
    for (const [reader, producer] of [[env.VIEWER, "push-node"], [env.OTHER, "push-python"]]) {
      const trace = await api(reader, "traces" + query);
      assert.equal(trace.outcome, outcome, mode);
      assert.equal(trace.sequence_complete, outcome !== "incomplete");
      assert.equal(trace.replay_eligible, false);
      assert.deepEqual(trace.nodes.map(n => n.id), ["answer"]);
      const attempts = trace.nodes[0].attempts;
      assert.deepEqual(attempts.map(a => a.terminal), statuses.map(s => s === "incomplete" ? null : s));
      assert.ok(attempts.every(a => a.producer === producer && !a.response_complete));
      const {items} = await api(reader, "fragments" + query);
      assert.equal(items.length, trace.event_count);
      assert.doesNotMatch(JSON.stringify([trace, items]), /Orbit|private provider detail|hall/);
      const normalized = items.map(({event}) => {
        assert.equal(event.fidelity, "opaque");
        assert.equal(event.artifact, null);
        const {id, ...rest} = event;
        return rest;
      });
      for (const [i, state] of statuses.entries()) {
        const group = normalized.filter(event => event.attempt === i + 1);
        const kinds = ["request", "part"];
        if (state === "complete" || state === "incomplete") kinds.push("part");
        if (state !== "incomplete") kinds.push(state);
        assert.deepEqual(group.map(e => e.seq), kinds.map((_, index) => index + 1));
        assert.deepEqual(group.map(e => e.kind), kinds);
      }
      records.push(normalized);
    }
    assert.deepEqual(...records);
    accepted += records[0].length;
  }
  for (const metrics of [queue.metrics(), python.metrics]) {
    assert.equal(metrics.delivered, accepted);
    assert.equal(metrics.metadata_dropped ?? 0, 0);
    assert.equal(metrics.export_failed ?? 0, 0);
  }
  console.log("Push collector passed · 8 scenarios in both tenants, " + accepted +
    " events each, matching opaque fragments, retry ordering and incomplete outcomes");
}

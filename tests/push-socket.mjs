// The local TCP provider sends nothing after frame 1 until the consumer acknowledges it.
import assert from "node:assert/strict";
import {randomBytes} from "node:crypto";
import {once} from "node:events";
import {createConnection, createServer} from "node:net";
import {Delivery, StreamObserver} from "@contextplay/sdk";

async function exercise(mode) {
  const events = [], seen = [];
  const queue = new Delivery(batch => events.push(...batch));
  const observer = new StreamObserver(queue, {sample_per_million:1000000, chunks_per_part:2}, randomBytes(32));
  const controller = new AbortController();
  const provider = createServer();
  provider.listen(0, "127.0.0.1");
  await once(provider, "listening");
  let client, peer, current, closed = 0, connections = 0, acks = "";
  provider.on("connection", socket => {
    assert.equal(++connections, 1);
    peer = socket;
    peer.on("data", bytes => {
      acks += bytes.toString();
      assert.equal(acks, "!");
      peer.end(Buffer.from(mode === "gap" ? [3] : [2, 3]));
    });
    peer.write(Buffer.from([1]));
  });
  const peerDone = once(provider, "connection").then(([socket]) => once(socket, "end"));
  function subscribe(hooks) {
    client = createConnection(provider.address().port, "127.0.0.1");
    client.on("data", data => {
      for (const number of data) {
        current = Buffer.from([number]);
        if (!hooks.next(current, number, number === 3)) return;
      }
    });
    client.once("end", () => hooks.end());
    client.on("error", error => hooks.error(error));
    return () => {
      closed++;
      client.destroy();
    };
  }
  function consume(value) {
    assert.equal(value, current);
    seen.push(value[0]);
    if (seen.length !== 1) return;
    if (mode === "early") return false;
    if (mode === "cancel") controller.abort();
    else client.write("!");
  }
  const timer = setTimeout(() => assert.fail("push socket timeout"), 8000);
  try {
    const state = await observer.push({run:mode, invocation:"answer"}, subscribe, consume, controller.signal)
      .catch(error => {
        assert.equal(mode, "cancel");
        assert.equal(error, controller.signal.reason);
        return "cancelled";
      });
    await peerDone;
    await queue.close();
    assert.equal(closed, 1);
    assert.equal(connections, 1);
    assert.equal(acks, ["early","cancel"].includes(mode) ? "" : "!");
    assert.deepEqual(seen, mode === "complete" ? [1,2,3] : mode === "gap" ? [1,3] : [1]);
    assert.equal(state, mode === "complete" ? "complete" : mode === "gap" ? "incomplete" : "cancelled");
    const kinds = ["request", "part"];
    if (mode === "complete") kinds.push("part", "complete");
    else if (mode !== "gap") kinds.push("cancelled");
    assert.deepEqual(events.map(e => e.kind), kinds);
  } finally {
    clearTimeout(timer);
    client?.destroy();
    peer?.destroy();
    provider.close();
  }
}
for (const mode of ["complete", "early", "cancel", "gap"]) await exercise(mode);
console.log("Node push socket checks passed");

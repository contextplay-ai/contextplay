// Run with node examples/streaming/push.mjs after building the TypeScript SDK.
import {strict as assert} from "node:assert";
import {randomBytes} from "node:crypto";
import {readFileSync} from "node:fs";
import {pathToFileURL} from "node:url";
import {Delivery, StreamObserver} from "../../sdk/typescript/dist/index.js";

export const modes = ["complete", "gap", "missing", "late", "early", "cancel", "failure", "retry"];

export async function run(observer, mode, runId) {
  const chunks = [[0, "Orbit"], [1, '{"hall":'], [1, '"B"}']];
  const report = {statuses: [], chunks: 0, closed: 0};
  const scenarios = mode === "retry" ? ["failure", "complete"] : [mode];
  for (const [index, scenario] of scenarios.entries()) {
    const controller = new AbortController();
    const failure = new Error("private provider detail");
    let delivered = 0;
    function subscribe(hooks) {
      // Replace this scheduler with your provider's event registration.
      function send(i) {
        if (i === 1 && scenario === "failure") return hooks.error(failure);
        if (i === 1 && scenario === "cancel") return controller.abort();
        if (i === chunks.length) return hooks.end();
        const seq = i + 1 + Number(scenario === "gap" && i > 0);
        const final = i === (scenario === "late" ? 1 : 2) && scenario !== "missing";
        if (hooks.next(chunks[i], seq, final)) handle = setImmediate(send, i + 1);
      }
      let handle = setImmediate(send, 0);
      return () => {
        clearImmediate(handle);
        report.closed++;
      };
    }
    function consume(value) {
      assert.equal(value, chunks[delivered++]);
      report.chunks++;
      return scenario !== "early";
    }
    const identity = {run: runId, invocation: "answer", attempt: index + 1};
    try {
      report.statuses.push(await observer.push(identity, subscribe, consume, controller.signal));
    } catch (error) {
      if (error === failure) report.statuses.push("failed");
      else if (controller.signal.aborted && error === controller.signal.reason) report.statuses.push("cancelled");
      else throw error;
    }
  }
  return report;
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  const mode = process.argv[2] ?? "complete";
  if (!modes.includes(mode)) throw new Error("Choose one of " + modes.join(", "));
  const policy = JSON.parse(readFileSync(new URL("config.yaml", import.meta.url)));
  const events = [];
  const delivery = new Delivery(batch => events.push(...batch));
  const observer = new StreamObserver(delivery, policy, randomBytes(32));
  const report = await run(observer, mode, "museum").finally(() => delivery.close());
  console.log(JSON.stringify({...report, events}, null, 2));
}

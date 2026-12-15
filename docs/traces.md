# Stream metadata and trace revisions

Use this collector to answer three questions. Which invocation ran first? Which attempt failed? Did a fragment go missing? The [original framework observations](integrations.md) and the Slides capture route remain independent. A trace never supplies inputs or permissions for replay.

```text
Provider iterator → SDK metadata queue → workflow events:batch
                                              ↓
                     immutable offsets + causal graph + search summaries
                                              ↓
                         traces (causal order) / fragments (arrival order)
```

## Try a correction

Start in a disposable local project with the default Research workflow. The following commands use the same HTTP contracts as the service. They write synthetic event metadata.

```sh
export PATH="$PWD/target/debug:$PATH"
contextplay platform submit research events:batch - <<'JSON'
{"producer":"probe","events":[
  {"protocol":"1.0","id":"end","run":"example/1","invocation":"title","attempt":1,"seq":3,"parents":[],"kind":"complete","boundary":"client","fidelity":"opaque","policy":"eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee","artifact":null},
  {"protocol":"1.0","id":"start","run":"example/1","invocation":"title","attempt":1,"seq":1,"parents":[],"kind":"request","boundary":"client","fidelity":"opaque","policy":"eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee","artifact":null}
]}
JSON
contextplay platform trace research --outcome incomplete
contextplay platform trace research example/1
contextplay platform submit research events:batch - <<'JSON'
{"producer":"probe","events":[
  {"protocol":"1.0","id":"middle","run":"example/1","invocation":"title","attempt":1,"seq":2,"parents":[],"kind":"part","boundary":"client","fidelity":"opaque","policy":"eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee","artifact":null}
]}
JSON
contextplay platform trace research example/1 --revision 1
contextplay platform trace research example/1
contextplay platform trace research example/1 --fragments --limit 2
```

Revision 1 retains the missing range `[[2,2]]`. Revision 2 lists `start`, `middle`, `end` in sequence order. The first page of arrival records still lists `end` then `start`. The opaque response has `response_complete: false` even after every event arrives. Repeating either batch with the exact same metadata leaves the revision unchanged.

## Collector contract

All routes below are relative to `/v1/projects/{project}/platform/workflows/{workflow}/`. In team mode, use a bearer token for the named tenant. Writers need the `collector` role. Readers need `viewer`. Current region and source grants also apply. The [team example](../team.example.yaml) does not grant collection by default.

| Request | Result |
| --- | --- |
| POST `events:batch` with an Idempotency-Key | Accepted and duplicate counts and IDs, plus a revision per changed run. An identical key and body returns the first receipt. |
| GET `traces` | One summary per run, newest accepted revision first. Optional filters are `workflow_version`, `binding`, `outcome`, `since` inclusive and `until` exclusive in server epoch seconds. |
| GET `traces?run=example%2F1` | Parent-before-child order. Optional `revision` reconstructs that version from retained events. |
| GET `fragments?run=example%2F1` | Arrival order. Optional `revision` fixes the upper revision. Artifact references always return as null. |
| GET project-level `operations` | Team operators can inspect committed `capture_batches`, `trace_events` and `trace_duplicates` without run labels. |

History and fragment queries take `limit` from 1 to 100, default 25. Pass `next_cursor` unchanged as `cursor` and repeat the same filters. For the CLI, use `--cursor "$next_cursor"` even when the value starts with one or two hyphens. The CLI forwards this value unchanged and the service authenticates it. Cursors use authenticated encryption and random keys scoped to the workflow history or individual run. History resolves the latest summary visible at the original high-water mark before applying filters. Corrections and inserts after page one cannot move a run into or out of the remaining pages.

The batch contains 1–128 strict [protocol 1.0 events](sources.md). Optional batch metadata includes `producer`, diagnostic `event_time_ms`, registered `workflow_version` and a `binding` label. Keep the version stable throughout a run and binding stable within an invocation. Omit both consistently when unavailable. The collector verifies version existence. Binding is a reported label. These values do not establish an execution attestation. Give each producer instance a distinct ID. If omitted the service derives a label from the authenticated actor. Use opaque IDs and keep secrets out of identifiers. A reference must be a bounded label or null and is never fetched.

* Sequence numbers start at one per invocation attempt. Only `request` occupies position one. Any number of `part` events can precede one `complete`, `failed` or `cancelled` terminal. A stream fixes producer, policy and boundary. Retries use a new one-based attempt. Missing positions and missing attempts are inclusive ranges. Missing parent invocations keep the run incomplete.
* A complete sequence has every request, terminal, intervening position, attempt and parent. An attempt reports response completeness only for contiguous successful events all marked complete by the producer. All results remain metadata-only and ineligible for replay. The run outcome summarizes the latest attempt per invocation, with failure taking precedence over cancellation. Incomplete sequences always show `incomplete`.
* Duplicate event IDs require identical metadata, including producer and diagnostic timestamp. Contradictory identities, conflicting positions, cycles or post-terminal events return `409 EVENT_CONFLICT`. New fragments filling gaps must arrive before the terminal's server acceptance time plus `platform.trace_grace_seconds`, default 300 and range 0–86400. Zero permits the original batch and exact retries. A later gap fill fails with `TRACE_WINDOW_CLOSED`. New attempts remain separate.
* One run can hold 4,096 envelopes, 8 MiB of stored records, 8,192 parent edges and 512 children per parent. A batch may require at most 16 MiB of input records for projection. Split larger batches by run. A failure rolls back all changes. SQLite commits event rows, offsets, graph, index and receipt together. Team mode publishes the encrypted project snapshot through its PostgreSQL transaction. Workflow erasure includes index history and cursor keys.

## SDK setup

Use a dedicated optional delivery queue. The [sample policy](../sdk/streams.example.yaml) is YAML written in JSON syntax for both runtimes. It selects all synthetic runs and coalesces up to 16 native chunks into each metadata part. Set `sample_per_million` in 0–1000000 and `chunks_per_part` in 1–4096. Supply the same private 32-byte or longer sampling key through the environment. Each SDK uses the first 32 bits of HMAC-SHA256 of the run ID for deterministic selection. The key never enters the policy digest or event.

```python
import os
from pathlib import Path
from uuid import uuid4
from contextplay import Delivery, http_sink
from contextplay.streams import StreamIdentity, StreamObserver, StreamPolicy

policy = StreamPolicy.model_validate_json(Path("sdk/streams.example.yaml").read_text())
delivery = Delivery(http_sink(os.environ["TRACE_ENDPOINT"], token=os.getenv("COLLECTOR_TOKEN"),
                              producer=str(uuid4())))
observer = StreamObserver(delivery, policy, bytes.fromhex(os.environ["SAMPLING_KEY_HEX"]))
chunks = list(observer.stream(StreamIdentity("demo", "outline"), iter(["one", "two"])))
delivery.close()
```

```ts
import {readFileSync} from "node:fs";
import {randomUUID} from "node:crypto";
import {Delivery, httpSink, StreamObserver, type StreamEvent} from "@contextplay/sdk";

const policy = JSON.parse(readFileSync("sdk/streams.example.yaml", "utf8"));
const sink = httpSink<StreamEvent>(process.env.TRACE_ENDPOINT!, process.env.COLLECTOR_TOKEN, randomUUID());
const queue = new Delivery(sink);
const observer = new StreamObserver(queue, policy, Buffer.from(process.env.SAMPLING_KEY_HEX!, "hex"));
async function* source() { yield "one"; yield "two"; }
const chunks = [];
for await (const chunk of observer.stream({run:"demo", invocation:"title", parents:["outline"]}, source())) {
  chunks.push(chunk);
}
await queue.close();
```

Choose a fresh run ID for each trial. The wrappers forward native values without buffering bodies. They emit opaque markers, preserve provider exceptions and close iterators on premature exit. Python also supports `astream`. Inspect `delivery.metrics()` or `queue.metrics()` for dropped events and export failures. A dropped terminal can leave a run incomplete. An entirely lost stream is visible only in local loss metrics.

## Callback providers

Use [the callback examples](../examples/streaming/README.md) when the provider delivers native values to listeners. With the observer and identity from the previous section, call `await observer.push(identity, subscribe, consume)` in Python or `await observer.push(identity, subscribe, consume, signal)` in Node. The Node signal is optional. Python exports `PushHooks` and `PushResult` from `contextplay.streams`. The Node package exports `StreamPushHooks` and `StreamPushResult`.

* Register exactly one source in a synchronous `subscribe(hooks)`. Node also passes the optional signal as a second argument. Return a synchronous unsubscribe function. The SDK invokes it once, including when callbacks finish during registration. Keep acquisition exception-safe when no teardown was returned.
* Deliver one native value per `hooks.next(value, seq, final)` on the subscription event loop. Use an integer from 1 through 1,000,000,000 and an explicit boolean. Content indices and tool fragments belong to the native value. Do not traverse or reassemble them for capture. Callbacks are serial. A nested delivery fails the subscription. Schedule Python callbacks from other threads onto the event loop with `call_soon_threadsafe`.
* The consumer runs synchronously in the subscriber's context. An explicit false stops consumption. Respect the continuation returned by `next`. Use an iterator for asynchronous demand. The wrapper neither buffers pending chunks nor waits for export. Queue loss can make the stored trace incomplete even after application success.
* Report provider errors with `hooks.error(original)`. On normal end call `hooks.end()`. Only contiguous positions starting at 1, exactly one final marker on the last chunk and a normal end can return `complete`. Invalid framing does not interrupt native delivery. A normally ended empty, gapped or unmarked stream returns `incomplete`. The SDK flushes remaining parts and omits the terminal because protocol 1.0 has no incomplete terminal kind. Missing telemetry can produce the same projection. A synthetic sequence counter cannot detect earlier loss.
* Early consumer stop returns `cancelled`. External task cancellation or abort propagates to the caller. A reported Python `CancelledError` or native Node `AbortError` also records cancellation and propagates. Other provider, registration or consumer errors propagate after teardown. An earlier failure survives a cleanup error. A cleanup failure alone prevents a successful terminal. Ignore callbacks after settlement. Apply an application deadline if the provider might never signal completion. A new attempt requires an explicit new call and attempt number.

Run `node tests/traces.mjs` after the SDK and service builds to compare Python and Node metadata from separate PostgreSQL tenants. Run `scripts/test-packages.sh` to check the [Python protocol](../tests/push-socket.py) and [Node socket](../tests/push-socket.mjs) with an installed wheel and npm package. The provider waits for first-chunk acknowledgment before sending the rest. On early stop and cancellation the peer must observe close without a second write.

## Verification boundary

Run `cargo test --locked --test traces --test observations` and, after building both SDKs and Rust, `node tests/traces.mjs`. The [independent review](acceptance-review.md#chapter-35--stream-ingestion-and-late-corrections) covers permutations, expiry after restart and competing submissions. The pilot keeps event IDs and revisions until workflow erasure. Separate replicated brokers, bounded retention, independently checkpointed consumers and regional recovery remain open.

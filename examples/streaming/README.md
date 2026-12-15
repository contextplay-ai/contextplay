# Follow a callback stream in Python and Node

**Advanced · two SDKs · no credentials**

A museum assistant emits a text part and two pieces of a proposed tool call. The application receives the original objects. ContextPlay counts delivery and reports opaque metadata. Nothing executes the proposal. You can stop after one chunk, cancel the subscription or retry a failed attempt.

```text
provider → hooks.next(native object, sequence, final) → application
                ↓                                         ↓
             counters                               continue or stop
                ↓
         bounded queue → in-memory event list
```

## Run the lesson

From the project root, use Python 3.11+ with uv or Node 20+ with npm. Dependency installation may need network access. The examples themselves run offline.

```sh
uv sync --locked
.venv/bin/python -m examples.streaming.push complete

npm ci --prefix sdk/typescript
npm run build --prefix sdk/typescript
node examples/streaming/push.mjs complete
```

Read [the Python adapter](push.py) or [the Node adapter](push.mjs) alongside the output. Start with `complete`, then change the final argument to `gap`. Both show three chunks and one cleanup. Look at `statuses` and the last entry of `events`. With the gap there is no terminal event, even though the source signalled end. A collector sees an incomplete attempt.

| Argument | What happens | Result in the example |
| --- | --- | --- |
| `complete` | Events 1, 2, 3 with a final marker on 3 and normal end | complete |
| `gap` | The provider skips sequence 2 | incomplete |
| `missing` | The provider ends without a final marker | incomplete |
| `late` | Chunk 3 arrives after the final marker on 2 | incomplete |
| `early` | The consumer returns false after the first chunk | cancelled |
| `cancel` | The application cancels its task or aborts its signal | cancelled |
| `failure` | The provider reports an error after one chunk | failed |
| `retry` | The application explicitly starts attempt 2 | failed, then complete |

Run `retry`. The two requests share an invocation ID and use different attempt numbers. Each attempt begins at metadata sequence 1. Four native chunks reach the application across both attempts. The example catches only the expected provider error and its own cancellation. Error text and content stay outside the event list.

## Change the experiment

[config.yaml](config.yaml) is YAML written in JSON syntax so both SDKs can read it directly. The tutorial uses a fresh random sampling key each time. For reproducible selection at intermediate rates, use an operator-managed secret key shared by both SDKs.

| Change | Prediction for `complete` |
| --- | --- |
| Set `chunks_per_part` to 1 | Three part events replace the default two |
| Set `chunks_per_part` to 16 | One part event flushes at end |
| Set `sample_per_million` to 0 | Three chunks still arrive and cleanup still runs, with no metadata |

Restore the checked-in settings before running the conformance tests. If Node cannot find the SDK, rebuild it. If your program waits forever, check that the provider calls `end` or `error`, and use a task deadline or abort signal. A final marker alone is insufficient. If no metadata arrives, inspect the sampling policy and delivery loss counters. If your provider calls from another thread, dispatch onto the original event loop. For asynchronous consumption use [the iterator APIs](../../docs/traces.md#sdk-setup).

## Replace the source

1. Replace the scheduler inside `subscribe` with provider event registration. Return a synchronous function that detaches listeners and closes that subscription. If setup throws before returning it, the adapter must release partially acquired resources.
2. Give every native object to `hooks.next(value, seq, final)` once. Use the provider's one-based stream position across all parts. Preserve the native content index separately inside the value. Stop on a false continuation. Signal natural exhaustion with `hooks.end()` or report the original exception with `hooks.error(error)`.
3. Consume synchronously. Keep effects separate. Leave retries with the application. For remote metadata capture, supply an explicit optional queue using the [collector setup](../../docs/traces.md#sdk-setup) and a fresh run ID per trial.

The [push API contract](../../docs/traces.md#callback-providers) explains how the SDK handles competing outcomes. The socket tests use real loopback traffic and a synthetic byte protocol. They do not certify a hosted provider.

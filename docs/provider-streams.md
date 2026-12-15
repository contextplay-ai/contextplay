# Observe a provider stream in Go or Java

You can see whether the application received a whole response without uploading the response. The adapter supplies the provider's sequence number and final marker. The application keeps its native chunk objects, including content indices and tool fragments. Nothing in a fragment is executed or serialized by the recorder.

## Try a broken stream

From the repository root, use Go 1.22 or newer. The [Go source](../examples/go/stream/main.go) uses an in-memory provider.

```sh
(cd sdk/go-client && GOWORK=off GOPROXY=off go run ../../examples/go/stream/main.go gap)
```

With JDK 25 or newer, the [Java example](../examples/jvm/stream/StreamMuseum.java) runs the same scenario. Use the [local build](remote-clients.md#build-client-packages) or substitute the JAR in the extracted delivery.

```sh
.venv/bin/python scripts/package-clients.py --output tmp/client-build
java -cp tmp/client-build/contextplay-jvm.jar examples/jvm/stream/StreamMuseum.java gap
```

Look for the provider event with attempt 1. The consumer received three chunks and a final marker, then reached end of stream. Sequence 2 never arrived. The event includes these fields.

```json
{
  "status": "incomplete",
  "stream": {"chunks": 3, "sequence_ok": false, "final_seen": true, "exhausted": true}
}
```

Run again with `retry`. The model calls the synthetic provider twice. Both attempts have the same invocation ID. An error on attempt 1 stays visible after attempt 2 succeeds. The model callback handles the error, so its own completion tells you only that the callback returned normally.

| Argument | What the consumer observes | Attempt status |
| --- | --- | --- |
| `complete` | 1, 2, 3 with final marker, then end of stream | complete |
| `early` | The consumer stops after one chunk | incomplete |
| `missing` | The source ends without a final marker | incomplete |
| `gap` | 1, 3, 4 with final marker, then end of stream | incomplete |
| `cancel` | The operation is cancelled after one chunk | cancelled |
| `failure` | The provider fails after one chunk | error |
| `retry` | The application starts a new attempt after a failure | error, then complete |

## Wrap a real application boundary

1. Open an observation run with a fresh opaque ID. Enter one model callback. Use [ObserveProviderStream](../sdk/go-client/README.md) or [providerStream](../sdk/jvm-client/README.md) once per attempt. Streamed and ordinary attempts share the model's numbering. The application owns retry policy.
2. In the opener, adapt the provider's next operation and cleanup method. In Go, pass the context into blocking operations and use a separate pull for `io.EOF`. In Java, signal EOF with `Optional.empty()` and use the pull handle on its owning thread inside the original callback. Join work before leaving the model. A stream that outlives the model loses its terminal observation.
3. Supply the original content object alongside a one-based sequence number and an explicit final bit. Count transport chunks across all content parts. Several fragments can belong to one part. For protocols without a trustworthy final signal, leave the bit false. Locally generated sequence numbers can only show the order observed at that adapter.
4. Consume chunks as they arrive. The wrappers never prefetch, retry or drain to prove completion. To report exhaustion, request the next item after the final chunk. Returning early even after seeing a final marker leaves an incomplete stream. The source must cooperate with interruption and cancellation for a blocking pull to stop promptly.
5. After cleanup, check local loss counters before submitting the detached snapshot. An operation that fails before the opener runs can record a cancelled attempt with zero chunks. Attempt numbers identify entries into the wrapper and do not establish provider billing.

## Service contract

The existing [workflow observation endpoint](api.md#application-observation) accepts a `stream` object only on a Go or JVM provider event at the `client_request` boundary with a positive attempt number and metadata fidelity. Supply exactly the four fields above. Omit this object on ordinary callbacks. Request and message digests are excluded from streamed observations. A malformed event rejects the entire batch. An earlier service can reject these batches with HTTP 422. Keep the original outcome and upgrade the collector before enabling stream uploads.

The counter saturates at 1,000,000,000. Overflow, a duplicate, any chunk following a final marker or any sequence discontinuity makes `sequence_ok` false permanently. Only a clean terminal with contiguous chunks, a final marker and observed end of stream may claim completion. Cancellation, provider, consumer or cleanup failure can still occur after exhaustion. The service validates reported consistency. It cannot prove a provider actually emitted a given sequence.

On a graph read, inspect `nodes[].attempts[].status` and `stream`. A disputed invocation returns only the event IDs and attempt numbers, with ambiguous correlation. An ordinary attempt retains its original shape. A later attempt never changes earlier outcomes. The summary carries no chunk bytes, tool arguments or error strings. It cannot reconstruct a response or authorize replay. For retained per-fragment sequencing and late corrections use the separate [protocol 1.0 trace collector](traces.md).

## Reproduce the checks

Build Rust and run `scripts/test-remote.sh --observers-only` with the [client prerequisites](remote-clients.md#regenerate-and-verify). The [shared test](../tests/remote/pull-streams.mjs) links both programs to packaged SDKs, submits all seven cases to isolated PostgreSQL tenants, checks grant withdrawal, duplicate receipts, rejected contradictions, encrypted restart and unchanged releases. Set `CONTEXTPLAY_PRE_STREAM_SERVER` to a trusted prior executable with ordinary Go and Java observation support for a separate compatibility check. The [Rust tests](../tests/observations.rs) cover atomic rejection, graph ambiguity and retries.

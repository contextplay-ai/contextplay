<img src="https://raw.githubusercontent.com/contextplay-ai/contextplay/main/website/brand/mark.svg" width="48" height="48" alt="ContextPlay">

# ContextPlay Go remote client

Use Go to preview a context change, run a comparison and inspect the workflow response. Keep the project and permissions scoped to each request.

[Documentation](https://contextplay-ai.github.io/contextplay/docs/) · [Examples](https://github.com/contextplay-ai/contextplay-examples)

The Go module provides generated project API operations and uses the standard
library. It accepts raw JSON request bytes and returns the original bounded
response body, HTTP status, and ETag. Request schemas and authorization rules
come from the server.

```go
client, err := contextplay.New("https://contextplay.example")
if err != nil {
    return err
}
ctx := client.WithScope(request.Context(), project, bearerToken)
response, err := client.Preview(ctx, planJSON, idempotencyKey)
```

Create a scoped context for each logical request. A scope is valid only with
the client that created it. Callers can share a client across goroutines, and
a child context can supply a different scope without changing its parent or siblings.
Cancellation and deadline errors are available through `errors.Is`.

Use an origin URL with HTTPS or with HTTP on loopback. The client disables
redirects and environment proxies. It bounds responses to 32 MiB and uses a
30-second overall HTTP deadline. Callers can set shorter deadlines through
their contexts.

For the live `Transition` method, pass the manifest's numeric
`payload.generation` as a decimal string. The manifest ETag identifies the
returned representation. The reference protocol uses its own strong ETag for
`ReferenceTransition`. A POST transport failure can leave its outcome
unknown. Any explicit retry should use the original idempotency key and body.

For an unexpected HTTP failure, `HTTPError` exposes the status. An unlisted
successful status yields `ErrProtocol`. In either case the response remains
available within the body limit. An unnegotiated reference success also yields
`ErrProtocol` and discards the response. Errors produced by the client omit
URLs, tokens, and response content. Treat the returned body as data authorized for
the caller when deciding what to log.

Reference methods explicitly send `X-ContextPlay-Contract: kit-v1`. A successful
reference response must echo that profile exactly once. Use `ReferenceInputs`
to discover plan inputs visible to the scoped caller. Live methods use the
default service profile, including on paths shared with reference operations.

A kit response exposes its detached `X-ContextPlay-Signature` in
`Response.Signature`. To authenticate a production channel response, pass a
trusted raw 32-byte Ed25519 public key and the independently expected tenant
and project identifiers.

```go
channel, err := client.ReferenceChannel(ctx, "production")
if err != nil {
    return err
}
if err := channel.VerifyKitChannel(pinnedPublicKey, tenant, project); err != nil {
    return err
}
// Read channel.Body and channel.ETag after verification succeeds.
```

Verification requires the original canonical response bytes, a matching strong
generation ETag, and one valid signature. It authenticates the signed scope and
generation. Separately check freshness using the application's trusted
generation state.

## Capture metadata from application callbacks

Use one `ObservationRun` per application run. Pass its context to
`Observe` around existing application, agent, tool, or model callbacks.
Propagate the callback context to nested work and goroutines. Wrap each
actual provider attempt with `ObserveProvider` inside its model callback.
The application owns any retry decision.

```go
run, err := contextplay.NewObservationRun(runID, contextplay.ObservationLimits{
    MaxEvents: 64,
    MaxBytes: 64 * 1024,
})
if err != nil {
    return err
}
answer, runErr := contextplay.Observe(run.Context(ctx), contextplay.ObservationAgent,
    "writer", func(ctx context.Context) (string, error) {
        return contextplay.Observe(ctx, contextplay.ObservationModel,
            "answer", func(ctx context.Context) (string, error) {
                return contextplay.ObserveProvider(ctx, existingProviderCall)
            })
    })
// Handle answer and runErr as usual. Join any application goroutines first.
batch, loss := run.Snapshot()
// Use loss to account for incomplete metadata. Submit only if policy permits.
if len(batch) != 0 {
    _, exportErr := client.ObserveWorkflow(ctx, workflowID, batch, idempotencyKey)
    // Handle exportErr independently of the application result.
}
```

The recorder calls the supplied function once and propagates its result,
error, or panic. Each admitted callback emits one terminal event. It records
cancellation when a callback returns a cancellation error or returns an error
from a cancelled context. Provider attempts share the model's invocation,
parent, and path. Attempt numbers follow entry order. Concurrent completions
can reach the batch out of order.

Use fresh non-sensitive run IDs and static callback labels, such as names from
the application configuration. Keep request text, tool values, credentials,
and exception messages out of labels. The recorder emits format 1 metadata
with framework `go` and omits application values and request digests. Invalid
labels and expired callback contexts drop observation metadata for that
callback tree while its application work continues.

Each run retains up to 128 terminal events and 256 KiB of encoded JSON,
including the envelope. Set lower limits with `ObservationLimits`. Snapshots
return detached bytes and cumulative loss counts. Snapshotting and HTTP
submission are explicit, and callbacks continue independently of export.
For an explicit transport retry, retain the same snapshot bytes and
idempotency key. Collected metadata can project an observed graph through
`ObservedGraph`. Native execution and replay require separate capabilities.

Run the Go checks from this directory.

```sh
go vet ./...
go test -race ./...
```

## Capture provider pull streams

Use `ObserveProviderStream` inside a model callback for one native stream
attempt. It shares the model's invocation, parent, path, and attempt counter
with `ObserveProvider`. Adapt the provider's open, pull, and close operations
to `ProviderStream[T]`. On each successful pull, return the original native
chunk and supply a one-based `StreamChunkMetadata.Sequence` and an explicit
`Final` marker. Return `io.EOF` from the pull adapter for normal exhaustion.

```go
return contextplay.ObserveProviderStream(ctx, openNativeStream,
    func(chunk *NativeChunk) (bool, error) {
        return handleNativeChunk(chunk)
    })
```

The consumer receives the original chunk, including native tool fragments and
part indexes. The observer reads only the supplied metadata. The callback can
return `false` to stop without another pull. The wrapper checks cancellation
before opening and before each pull. Open and pull should honor the supplied
context during I/O. A supplied close runs once, including on early return,
failure, or panic. A partially successful open can supply a close alongside its
error. An earlier application error or panic takes precedence over a cleanup
failure. The wrapper preserves cancellation already observed before cleanup.
Cancellation during close leaves an earlier application's error status intact.

After cleanup, the attempt emits one terminal provider event with `stream`
metadata. Keep the enclosing model callback active until the attempt returns,
including any cleanup. Late terminal events count as invalid observation loss.
`chunks` counts successful pulls up to one billion. `sequence_ok`
stays true for contiguous sequences until overflow or any chunk after the first
final marker. `final_seen` records whether a successful pull marked any chunk
final. `exhausted` records an explicit EOF. Complete evidence requires a
successful close, exhaustion, valid sequencing, and a final marker. Clean
early stops, missing final markers, and defective sequences are incomplete.
Cancellation and failures have their corresponding terminal status. No
per-chunk events or native chunk content enter the batch.

See the [offline pull-stream example](../../examples/go/stream/README.md) for
all seven scenarios.

<img src="https://raw.githubusercontent.com/contextplay-ai/contextplay/main/website/brand/mark.svg" width="48" height="48" alt="ContextPlay">

# ContextPlay JVM client

Preview a context edit and inspect its effect on a workflow from Java. Keep each comparison scoped to the project and caller that requested it.

[Documentation](https://contextplay-ai.github.io/contextplay/docs/) · [Examples](https://github.com/contextplay-ai/contextplay-examples)

Use JDK 25 or newer. The SDK invokes the project API using the generated operations in `ai.contextplay.Operations` and the standard Java HTTP client. It supports the Slides and registered workflow routes listed in the [project API guide](../../docs/api.md). For a hosted service, give the client a trusted HTTPS origin and a bearer that has the required project permissions. Local fixtures can use HTTP at `127.0.0.1` or `[::1]`.

```java
import ai.contextplay.Client;
import ai.contextplay.Response;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.Executors;

try (var client = new Client("https://contextplay.example")) {
    String bearer = System.getenv("CONTEXTPLAY_TOKEN");
    Response response = client.where("slides", bearer, client::workspace);
    if (response.isSuccessful()) {
        String workspaceJson = new String(response.body(), StandardCharsets.UTF_8);
        // Use workspaceJson within the application.
    }

    // Explicitly rebind the scope when a callback crosses executor threads.
    var readManifest = client.where("slides", bearer, () -> client.capture(client::manifest));
    try (var executor = Executors.newSingleThreadExecutor()) {
        Response manifest = executor.submit(readManifest).get();
        // Read payload.generation from the live manifest body for a transition.
    }
}
```

Use `client.where` for the duration of each scope. Each client has its own scope, including clients that share a service origin. A nested scope restores its caller's scope when it exits, including after an exception. A callback captured with `client.capture` carries the bearer and binds it for the callback's duration. Treat the callback as a credential and keep it within the intended task lifetime.

Supply UTF-8 JSON bytes and an idempotency key for writes. Keys can contain up to 128 visible ASCII characters without spaces. For a live `transition`, pass the decimal value of the live manifest’s `payload.generation` as `If-Match`. The live manifest’s HTTP ETag identifies the signed lease. The reference API’s `referenceTransition` accepts an opaque strong ETag of up to 128 characters from `referenceChannel`. Reference operations require a project identifier made of ASCII letters, digits, hyphens, and underscores. Live operations also accept interior dots. `Response` preserves the HTTP status, original body bytes and ETag, including HTTP error responses such as a stale generation. Read the service's JSON error envelope from `body()`. Transport errors and success statuses outside the operation contract raise `IOException`.

Reference methods explicitly send `X-ContextPlay-Contract: kit-v1`. A successful reference response must echo that profile exactly once. Use `referenceInputs()` to discover plan inputs visible to the scoped caller. Live methods use the default service profile, including on paths shared with reference operations.

A kit response exposes its detached `X-ContextPlay-Signature` through `Response.signature()`. Authenticate a production channel response with a trusted raw 32-byte Ed25519 public key and independently expected tenant and project identifiers.

```java
Response channel = client.where(project, bearer, () -> client.referenceChannel("production"));
if (!channel.verifyKitChannel(pinnedPublicKey, tenant, project)) {
    throw new SecurityException("Channel signature verification failed");
}
// Read channel.body() and channel.etag() after verification succeeds.
```

Verification requires the original canonical response bytes, a matching strong generation ETag, and one valid signature. It authenticates the signed scope and generation. Separately check freshness using the application's trusted generation state.

The client uses a five-second connection timeout, a 30-second deadline through the full response body and a 32 MiB response limit. It disables redirects and configured proxies. Interrupt the calling thread or cancel its executor future with `cancel(true)` to cancel transport work. A request may already have reached the service when transport is interrupted. Use the separate job cancellation operation when stopping a submitted job.

## Application observation

Create an `ObservationRecorder` for a run and call `where` around application code that opts in. The `graph`, `agent`, `task`, `tool`, and `model` wrappers call the supplied code directly and record its terminal status. Use `providerAttempt` around each actual request within a model callback. Repeated attempts share the model invocation and receive consecutive attempt numbers when they start. The application owns retries and cancellation.

```java
import ai.contextplay.Client;
import ai.contextplay.ObservationRecorder;

var observations = new ObservationRecorder("sample-run");
String result = observations.where(() -> ObservationRecorder.agent("writer", () -> {
    String fact = ObservationRecorder.tool("lookup", () -> "a synthetic fact");
    return ObservationRecorder.model("answer", () ->
            ObservationRecorder.providerAttempt(() -> "Answer using " + fact));
}));

// Optional export after the application callbacks finish.
var batch = observations.snapshot();
if (batch.isPresent()) {
    byte[] body = batch.orElseThrow();
    try (var client = new Client("http://127.0.0.1:8000")) {
        String bearer = System.getenv("CONTEXTPLAY_TOKEN");
        var response = client.where("studio", bearer,
                () -> client.observeWorkflow("research", body, "sample-observation-upload"));
        // Check the response status before consuming its body.
    }
}
```

All wrappers are pass-through outside an active observation scope. Pass static application labels and an opaque run identifier. The recorder holds terminal metadata with invocation and parent identities and elapsed time. Each callback retains its original result, exception, and interruption behavior. Invalid labels suppress observation for that callback and its descendants. Prompts, arguments, results, provider responses, exception text, and credentials stay in the application. Observed graphs are metadata and are ineligible as replay evidence.

To hand a callback to an executor, call `ObservationRecorder.capture` while the desired scope is active and submit the returned `Callable`. Join the task before its enclosing callback returns. A late callback still executes outside its expired observation scope. Observation capture carries the run and invocation context. Use the client's separate `capture` method when an executor callback also needs HTTP credentials.

Use the recorder constructor to lower the run limits from 128 events or 262,144 encoded bytes. `droppedEvents()` reports cumulative local loss. `loss()` gives separate counts for invalid observations, the event limit, and the byte limit. `snapshot()` returns detached JSON bytes for explicit upload and is empty when the run has no accepted observations. Calling it again after the callbacks finish yields the same bytes. Recording uses no network and does not wait for export.

### Provider pull streams

Use `ObservationRecorder.providerStream(open, consume)` inside a model callback. The opener returns a `StreamSource` with pull and close operations. Each pull returns an `Optional<StreamChunk<C>>` where `C` is the native chunk type. Supply its one-based sequence and an explicit final marker, then return `Optional.empty()` when the native source reports EOF. The consumer's pull returns the original chunk object in an optional.

```java
var result = ObservationRecorder.model("answer", () ->
    ObservationRecorder.providerStream(() -> {
        var nativeStream = openNativeStream();
        return new ObservationRecorder.StreamSource<>(
            () -> nativeStream.next().map(chunk -> new ObservationRecorder.StreamChunk<>(
                    chunk, chunk.sequence(), chunk.isFinal())),
            nativeStream::close);
    }, pull -> {
        for (var chunk = pull.next(); chunk.isPresent(); chunk = pull.next()) {
            if (!display(chunk.orElseThrow())) {
                break;
            }
        }
        return currentAnswer();
    }));
```

Pull only on the consumer thread, within the originating observation scope and before its callback returns. The wrapper closes the opened source once after consumption, including on early return or failure. Pull failures retain their original identity if propagated, and still count as failures if the consumer catches them. Further pulls after a failure are rejected before reaching the native source. If the consumer and close both throw, the consumer exception remains primary. An interrupted thread is cancelled before opening or making another pull, with its interrupt flag preserved. The wrapper does not pull beyond the consumer's requests.

Stream and unary provider attempts share the model invocation and numbering. The stream attempt emits one terminal observation with the chunk count, sequence validity, final marker presence, and EOF state. A complete observation requires sequential chunks, a final marker on the last chunk, explicit EOF, and successful cleanup. Early stop, missing final markers, and invalid sequence metadata produce incomplete observations. Application control flow and native chunk delivery stay independent of evidence completeness. For runnable fixtures, see the [offline stream example](../../examples/jvm/stream/README.md).

## Local conformance

Run from the repository root with `java` and `javac` from the same JDK.

```sh
build_dir=$(mktemp -d)
javac --release 25 -Xlint:all -Werror -d "$build_dir" \
  sdk/jvm-client/src/main/java/ai/contextplay/*.java \
  sdk/jvm-client/src/test/java/ai/contextplay/*.java
java -cp "$build_dir" ai.contextplay.ClientTest
java -ea -cp "$build_dir" ai.contextplay.ObserverTest
java -ea -cp "$build_dir" ai.contextplay.StreamTest
```

The suite uses an ephemeral loopback server with synthetic credentials. It overlaps 50 different project and draft scopes, releases replies in reverse order, and interrupts five calls while they are in flight. It also verifies scope restoration, explicit cross-thread capture, redirect handling, status and ETag preservation, and response limits.

The observation suite uses in-process synthetic callbacks. It checks metadata privacy, nested and concurrent invocations, provider retries that complete out of order, executor propagation, cancellation, and exact byte limits.

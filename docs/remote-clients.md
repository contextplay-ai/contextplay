# Go and JVM project clients

Use these clients to invoke ContextPlay from an existing application. The server still owns planning, validation, model access, jobs and releases. A request scope carries a project and a bearer for one client instance. A draft is explicit in the request. Neither client inspects framework state, captures prompts automatically, runs a local planner or installs a release. Both expose explicit verification for the signed kit channel index.

* [Go module](../sdk/go-client/README.md) uses the caller's context and returns a response alongside an HTTP error for rejected requests.
* [JVM sources](../sdk/jvm-client/README.md) use Java 25 scoped values. Use the client's capture method before submitting a callback to another thread. Check the returned status before consuming JSON.
* Provide a trusted service origin. Use HTTPS for remote connections and literal loopback HTTP for local tests. Keep scopes short. Never let an incoming request supply the service origin or insert credentials into a JSON body. A captured callback retains its credentials until released.

## Observe a local application

Start with the offline [Go](../examples/go/README.md) or [Java](../examples/jvm/README.md) museum example. The [Go recorder](../sdk/go-client/README.md) and [JVM recorder](../sdk/jvm-client/README.md) can be used without an HTTP client. Instrument only an approved run.

1. Allocate a fresh recorder and a non-sensitive run ID. Use 1 to 128 ASCII letters, digits, periods, underscores or hyphens, beginning with a letter or digit. Use the recorder for one workflow and tenant only. IDs in a graph are scoped by tenant, project and workflow.
2. Pass a Go child context or use Java's scoped `where` callback. Enclose application work in graph, agent, task, tool or model callbacks. Pass explicit context to goroutines. In Java, use `ObservationRecorder.capture` for executor handoff and join before returning. Adding HTTP credentials is a separate action.
3. Place one provider wrapper around each actual attempt inside a model callback. The application decides whether to retry. Attempt numbers follow entry order, even when completion order differs. The tool result, model messages, output and exception text stay in application memory. Never put private data into names.
4. After joining work, inspect local loss counters and take a snapshot. A recorder holds at most 128 terminal events and 262,144 encoded bytes including the envelope. Lower the limits in the constructor to match local policy. When capacity runs out, observation drops while application callbacks continue. An empty snapshot requires no POST. A nonempty snapshot can be partial.
5. For explicit delivery to a compatible service, use `ObserveWorkflow` in Go or `observeWorkflow` in Java. Keep the bytes and idempotency key together. A new snapshot with additional events needs a new key. A different batch key with identical event IDs and content reports duplicates. Inspect HTTP errors separately from application outcomes.
6. Retrieve the result with `ObservedGraph` or `observedGraph` and the same workflow and run ID. A collector credential alone cannot read it. Viewers without payload access see observed nodes and edges, while the declared workflow is withheld.

For example, the [shared callback test](../tests/remote/observations.mjs) runs a writer, a catalog tool and an answer model. The first synthetic provider attempt fails before dispatch. The second succeeds. Five terminal events produce three nodes, two parent edges and two attempts on the answer. The graph records metadata only. A completed hook does not establish complete execution evidence. The [provider stream wrappers](provider-streams.md) add terminal framing metadata. They leave the native chunks with your application. Automatic interception and local replay are outside these recorders.

## Build client packages

From the project root with the prerequisites below, generate and verify a Go module ZIP, a Java 25 JAR and a JSON compatibility manifest.

```sh
.venv/bin/python scripts/package-clients.py --output tmp/client-build
.venv/bin/python scripts/package-clients.py --output tmp/client-build --check
```

Extract `contextplay-go.zip` and point the consuming Go module's local replacement for `contextplay.dev/sdk/go-client` at the extracted `go-client` directory. Add `contextplay-jvm.jar` to the Java class path. The manifest records artifact hashes, runtime minima, contract hashes, supported callbacks and capture limits. Use the same JDK for byte checks. These are unsigned local development artifacts. Obtain trusted hashes independently before distributing packages.

`scripts/test-remote.sh --observers-only` runs the package, language, museum and observation checks. The full script adds the original transport and kit scenarios. Optionally set `CONTEXTPLAY_PRE_OBSERVER_SERVER` to a trusted, config-compatible previous executable. The test uses a separate database and object directory to check explicit rejection by the earlier server. There is no fallback to another framework label.

## Choose a contract before making a call

The [v1 route catalog](../contracts/remote.yaml) lists 21 live operations. Bodies and responses are raw JSON bytes so callers can use their own serialization. Both clients enforce required transport arguments and the expected successful status. Server authorization and request validation remain in effect. The catalog's required capabilities are checked at generation time. The kit methods require a matching response profile at runtime. There is no automatic downgrade or negotiation of individual features.

| Task | Default service profile | Team kit-v1 profile |
| --- | --- | --- |
| Preview | Slides `preview` sends a replay body to `replays:plan`. Registered `planWorkflow` uses the workflow plans route. | `referencePreview` posts to `plans` |
| Execute | Slides `run` sends the same body with `expected_plan_digest` to `experiments` for a synchronous 200. Registered `runWorkflow` takes `plan` and `expected_plan_digest`. | `referenceSubmit` sends `plan_id` and `digest` to `experiments` for a 202. `referenceStatus` reads the experiment. |
| Queue | `enqueue` and `enqueueWorkflow` return a job ID. Use `job` and `cancel` with that ID. | No separate job resource in the supplied subset |
| Observe a run | `observeWorkflow` posts a metadata batch. `observedGraph` reads one run. | No native observation route |
| Inspect a release | `manifest` returns signed team claims. Its ETag identifies the current lease representation. | `referenceChannel` reads the named channel and its strong ETag |
| Request a change | `transition` needs the decimal `payload.generation` as If-Match and the same number as `expected_generation`. Approval and permission checks still apply. | `referenceTransition` takes the channel ETag as If-Match |

Go capitalizes operation names. Five reference methods come from the pinned [kit operation catalog](../contracts/kit-v1.yaml). A sixth, `referenceInputs`, discovers the authorized input IDs. These methods explicitly select the [team kit contract](kit-api.md). A successful response must identify the same profile once. Both the live team service and a separate transport peer exercise the profile. Never retry a write under another profile after a protocol failure.

Use `VerifyKitChannel` in Go or `verifyKitChannel` in Java with an independently pinned key and the expected tenant and project. These helpers support ASCII letters, digits, dots, hyphens and underscores in identifiers of 1–128 characters, excluding dot navigation segments. Some broader tenant names accepted by team YAML need direct verification. Reading a response alone does not verify the signature. See the [client checks](kit-clients.md).

## Run the second call independently

Create a draft with `{"instruction":"Write a short title."}`. Reuse its returned ID in either of these JSON bodies.

```json
{"draft_id":"DRAFT","scope":"prompt","inputs":{"topic":"Keyboard shortcuts","audience":"beginners"}}
```

```json
{"draft_id":"DRAFT","scope":"workflow","entry":{"brief":"Keyboard shortcuts: Tips","audience":"beginners"}}
```

For saved input, replace `inputs` with `"invocation_id":"demo-title"` in a seeded tutorial workspace. Preview each body independently. Copy that preview's `plan_digest` into `expected_plan_digest` for the run. Set `compare` before previewing if you want a paired result. A changed comparison setting invalidates the preview. Use one idempotency key per logical POST. Reuse it only for an identical retry. Cancellation of a local context or interrupted wait does not establish remote cancellation. For queued work, request cancellation explicitly and read back the job state.

See the [Slides API](api.md), [registered workflows](platform-api.md) and [team setup](team.md) for schemas, permissions and execution policy.

## Regenerate and verify

Use the [repository prerequisites](../README.md#verify), Go 1.22 or later with the race detector and a C compiler, and JDK 25 or later on PATH. Run from the repository root.

```sh
.venv/bin/python scripts/generate-clients.py --check
cargo build --locked --workspace
scripts/test-remote.sh
```

Omit `--check` to write both generated files after a reviewed route change. The generator reads the live and kit operation catalogs in `contracts/`. The optional handoff check verifies the kit catalog against its pinned source archive. [Public kit contract](kit-public.md)

The test script builds in a temporary directory with Go module downloads disabled. It runs the language tests, the [shared conformance suite](../tests/remote/conformance.mjs), and temporary PostgreSQL services with synthetic tenants and offline model data. No deployed service or API key is required.

Each input source runs two concurrent tenants at a time, one in Go and one in Java. They start with opposite scopes and reverse orders in the next pair. The suite checks all eight scenarios, compares the edited requests and then tries to read each job with a different tenant. This bounds cold worker startup on small CI runners while keeping both SDKs' normal transport deadlines.

Both client suites and the team, queue, trace, key rotation and placement recovery tests use the same [startup parser](../tests/remote/ready.mjs). They wait for the complete loopback address line from the temporary server. A partial address, including a partial port, keeps the client waiting. The conformance test checks every incomplete prefix and both common line endings before launching the drivers.

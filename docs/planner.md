# Rust replay decisions

The [pure planner](../crates/contextplay-plan/src/lib.rs) admits the Slides Studio primary actions before execution. The caller verifies its snapshot, typed input, release and environment capabilities. The planner validates the binding, slot, expected original value, provider policy and inference budget. It emits exactly one inference or one root entry per arm. Compare emits the baseline first, followed by the candidate, and applies the budget to both arms. Plan preview performs validation and rendering without inference.

The isolated path and the full-workflow path accept the same title change independently. In the Slides sample, isolated replay runs the title call with a saved request or explicit topic and audience. Workflow replay starts with the brief, runs outline and title through the registered worker, then evaluates layout. A missing target is visible when the workflow route skips the title. Run receipts and release transitions still use the existing [Slides HTTP contract](api.md).

To prevent a stale edit, send `expected_slot_hash` with a replay plan or execution. The CLI flag is `--expected-slot-hash`. Use the original selected slot's SHA-256 digest from the invocation's `slots[].hash`, including the digest of the JSON string rather than its raw UTF-8 value. A changed value returns `STALE_SLOT` with HTTP 409, and malformed digests return `INVALID_SLOT`. Use `expected_plan_digest` for the separate check that covers the entire preview and its inputs.

## Conformance protocol

Build with `cargo build --locked -p contextplay-plan`. The executable expects one UTF-8 JSON document of up to 262,144 bytes on standard input. It writes a JSON decision on standard output. For example, the following verified direct input decides a single inference.

```json
{
  "format": "contextplay-plan-v1",
  "request": {
    "input": {"kind": "direct", "binding": "slides/title"},
    "patch": {
      "binding": "slides/title",
      "slot": "title.instruction",
      "expected": "base-v1",
      "value": "Write a short title."
    },
    "max_inferences": 4
  },
  "environment": {
    "bindings": [{"binding": "slides/title", "slot": "title.instruction", "current": "base-v1"}],
    "build": "slides-v1",
    "inert_provider": true,
    "isolated_root": true,
    "root_inferences": 2
  }
}
```

The response contains the format, `ok: true`, `inferences: 1` and one `infer_one` action with the patch. A `workflow` input supplies `build` instead of `binding` and yields `run_root`. A `captured` input includes `binding` and a verified `complete` flag. A rejected decision contains the format, `ok: false` and a stable `code`. The [goldens](../sdk/fixtures/planner.json) include failed admission, bad protocol version and duplicate keys.

The protocol consumes verified facts inside a trusted host. Treat a request from a client as intent and resolve authorization, input proof, build and effect policy independently before calling the planner. The wire version uses opaque equality tokens for previous values and builds to avoid prescribing storage or authentication. The Slides host supplies its canonical SHA-256 slot hash and the registered Slides worker contract identifier. The Rust service remains responsible for plan confirmation, execution limits, release checks, artifact access and audit. The registered workflow routes retain their manifest-based contract and use a separate [typed Rust decision](../crates/contextplay-plan/src/registered.rs). Prompt scope approves one binding and visit. Workflow scope approves a root entry with the static registered call occurrences. Agent and downstream retain their own scopes. The Python worker renders the preview without running inference. The host binds it to the approved entry and fixture data, candidate and optional baseline, worker and planner builds, budget, provider policy, and expiry. A single digest covers the plan, and successful arm evidence must match the decision before the service persists outputs. Matrix studies verify each ranking, selection and holdout arm before case-wise scoring. The worker returns compact digests of its known preview requests alongside execution evidence in the same batch process. [Registered workflow plans](platform-api.md).

## Optional SDK hosts

The [restricted host](restricted-host.md) supplies both operations asynchronously over CP01. It runs the same pure Rust functions as the process entry point. See the [Python and TypeScript clients](sidecar-sdk.md) for authentication, deadlines and cancellation.

- Python can call `contextplay.planner.plan_decision(document, executable=Path("/absolute/path/to/contextplay-plan"))`. It accepts a JSON object or serialized bytes. The host raises `PlannerUnavailable` on execution or protocol failures.
- Node can call `planDecisionSync(document, "/absolute/path/to/contextplay-plan")` from `@contextplay/sdk/planner`. The subpath uses the Node standard library and takes either an object or a `Uint8Array`. Use it from a control path or worker thread.
- For in-process builds, [the Python extension](../bindings/python/Cargo.toml) exposes `contextplay_plan_native.decide(bytes) -> bytes` through PyO3's CPython stable ABI. It bounds and owns its input before detaching from the interpreter. [The Node add-on](../bindings/node/Cargo.toml) exposes `decide(Buffer) -> Buffer` through Node-API. Both call the same Rust JSON boundary directly. [PyO3 ABI features](https://pyo3.rs/main/features.html) and [Node-API build documentation](https://napi.rs/docs/introduction/getting-started).

Run `bindings/test-local.sh` on macOS or Linux after `uv sync --locked` and `npm ci --prefix sdk/typescript`. The script builds the optional native libraries with their own lockfiles, runs the Rust cases and verifies the shared fixture through the subprocess and native adapters in both languages. It places development libraries under `target/planner-bindings`. Native extension distribution, signed wheel and npm artifacts, and a multi-platform compatibility matrix require separate release validation. The standard packages and offline server continue to work without either native extension.

Use `scripts/test-packages.sh` to build the ordinary Python wheel and npm archive, install each into a new isolated directory, reconstruct the saved slide request and run every planner vector using the built executable. Python dependencies come from `uv.lock`. This is a local installation test. It does not publish packages or exercise an external registry.

## Render an admitted request

Use [registered request rendering](render-core.md) for a resolved call. The same binary accepts `--render` and both native extensions export `render`. The input format is `contextplay-render-v1`. Admission, pin verification and authorization remain separate host operations. Both installation tests also run the renderer fixtures.

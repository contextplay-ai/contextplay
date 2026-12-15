# Registered request renderer

The Rust renderer assembles one registered request from a normalized context and sources the host has already resolved and authorized. It performs no network or file I/O. The host owns release and source authorization, manifest validation, inference and effects.

Build and run the process-isolated renderer with a synthetic contract document.

```sh
cargo build --locked -p contextplay-plan
target/debug/contextplay-plan --render < renderer-input.json
```

The document has `format: contextplay-render-v1`, a `context` with all eleven dimensions and nested defaults, a `provider` with its kind and name, a `tool_choice` of `auto` or `none`, and a `sources` object containing `entry`, `upstream`, `upstream_origins` and `internal` objects. Use explicit nulls for unused optional history metadata and output schema. The process and native bindings take one UTF-8 JSON document of at most 256 KiB and reject duplicate keys at every depth and integers outside JavaScript’s safe range. Trusted Rust hosts can pass a decoded JSON value after admission at their own boundary.

The response contains `normalized`, `transport` and `provenance` on success. The byte interface serializes every response with RFC 8785 canonical JSON. An error returns a stable code and omits input data. Template expressions perform literal dotted lookups. Exact expressions can supply nonstring JSON, and substitutions remain inert. Object values resolve in UTF-16 key order. Lexical retrieval uses pinned Unicode 16.0 full case folding and alphanumeric word classes, then ranks by score and candidate ID.

An assistant tool request and all of its corresponding contiguous tool replies form one history group. Replies may arrive in any order within that group. Every requested ID must have exactly one reply, and request IDs are unique across the entire rendered history. The renderer verifies the history before applying the context window. It preserves individual message metadata and does not dispatch tools from history.

Optional material drops in the configured dimension order. Retrieval drops the weakest selected group first. Other optional dimensions drop their oldest group first. The token estimator counts canonical UTF-8 bytes of the full provider envelope, then adds the output reservation. The renderer limits pre-trim group JSON and substitution expansion to 4 MiB, counts at most 32,768 content items, and caps the final canonical envelope at 16 MiB.

Provenance reports the selected and dropped groups, source reads, candidate rankings and the digest of the entire provider request. Each group has a `rendered_digest` over its message array. Retrieval and memory retain their historical source `digest`. A provenance row for each piece of content records its rendered digest, source revision, byte estimate, role, group offset and final message index. A dropped part has a null message index and a `context_window` reason.

The offline provider accepts verified PNG and PDF fixture descriptors within ordered content arrays. Each descriptor includes canonical padded base64 for at most 32 KiB, a matching raw-byte SHA-256, a nonblank revision and the `identity` transform. Signature checks distinguish PNG and PDF fixture bytes. They do not parse those files or grant permission to use their contents elsewhere. Ollama accepts string messages. Native media references to URLs or files are unavailable in both providers.

Run `cargo test --locked -p contextplay-plan --test render` to verify strict decoding, deterministic rendering, Unicode retrieval, atomic history, fixture identity and bounded expansion with synthetic inputs.

## Run a complete example

The repository includes [28 synthetic renderer cases](../sdk/fixtures/renderer.json). The base is a full input document. Each case replaces specific dimensions of that context and may override the provider or tool choice. Each positive case fixes the hash of the entire canonical response. Negative cases fix the refusal code.

From the checkout after the [local build](../README.md#run-locally), use the subprocess interface as follows.

```sh
cargo build --locked -p contextplay-plan
export CONTEXTPLAY_PLANNER_EXECUTABLE="$PWD/target/debug/contextplay-plan"
.venv/bin/python - <<'PY'
import json, os
from pathlib import Path
from contextplay.renderer import render_registered
from contextplay.render import digest
vectors = json.loads(Path("sdk/fixtures/renderer.json").read_text())
report = render_registered(vectors["base"], executable=Path(os.environ["CONTEXTPLAY_PLANNER_EXECUTABLE"]))
assert report["ok"] and digest(report) == vectors["cases"][0]["report_sha256"]
PY
npm run build --prefix sdk/typescript
(
  cd sdk/typescript
  node --input-type=module <<'JS'
import {readFileSync} from 'node:fs';
import {strict as assert} from 'node:assert';
import {digest} from '@contextplay/sdk';
import {renderRegisteredSync} from '@contextplay/sdk/renderer';
const {base,cases} = JSON.parse(readFileSync('../fixtures/renderer.json'));
const report = renderRegisteredSync(base,process.env.CONTEXTPLAY_PLANNER_EXECUTABLE);
assert.ok(report.ok);
assert.equal(digest(report),cases[0].report_sha256);
JS
)
```

To use an operator-built native module, pass `native=contextplay_plan_native.render` in Python or the Node add-on's `render` function as the second argument in JavaScript. Both clients require a single trusted host and independently rebuild successful responses. The synchronous process interface defaults to a five-second deadline. Use a worker thread in latency-sensitive Node applications. In-process calls have no process timeout. A missing executable, unsupported protocol, malformed response or disagreement on a success raises `PlannerUnavailable`. Neither client switches providers or tries a different renderer.

The renderer returns `INVALID_INPUT` for malformed wire documents, `SOURCE_MISSING` for an absent lookup, `INVALID_TEMPLATE` for invalid expressions, `INVALID_HISTORY` for inconsistent turns, `INVALID_MEDIA` for invalid fixtures, `PROVIDER_UNSUPPORTED` for unsupported representations and `CONTEXT_LIMIT` when material cannot fit. Explicit null values survive substitution. The public workflow API can reject a manifest or its inputs before rendering.

## What the service verifies

The service derives the provider and tool policy from the registered manifest. It checks normalized discovery against those declarations, reconstructs known entry requests and marks dependencies that require a future result. It repeats preview validation on a saved plan before execution. For each completed call, it rebuilds the approved inputs, exact messages, transport and provenance. Matrix workers use `registered-evidence-v2` with a complete provenance digest in the compact preview. A mismatch excludes the evidence from selection. The Rust host rejects duplicate JSON keys in worker replies, including contradictory nested reads. Host limits for the bounded worker channel are 2 MiB in and 8 MiB out. A valid standalone render can exceed the worker channel.

These checks protect admission and scoring. They cannot establish that an independent provider actually received the bytes or that a running worker is uncompromised. The [independent review](acceptance-review.md) covers observed failures and remaining requirements. Run `.venv/bin/python tests/render-host.py` after building the workspace for the disposable worker checks, `bindings/test-local.sh` for CLI and native interoperability, and `scripts/test-packages.sh` for installed clients.

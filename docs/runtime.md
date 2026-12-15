# Registered workflow runtime

The Python worker builds and executes versioned workflows from manifests. The Rust service owns registration, authentication, version and boundary lookup, experiment scheduling, and persistence. Each worker job receives the registered manifest as JSON. The worker evaluates a single arm in fresh state and returns a report for the service. The slide runner remains a separate registered integration.

## Try the synthetic research workflow

The [research manifest](../workflows/research.yaml) runs offline. It accepts an object with a `query` string of 1–160 characters. Try `battery storage`, `grid storage`, or `heat pumps` for a versioned synthetic catalog read. Other queries use the candidate pool and synthetic research response without a catalog read. The model is deterministic and its outputs are specified by the manifest.

```mermaid
flowchart LR
    I[Query] --> R[Research]
    I --> S[Source review]
    R --> A[Analysis]
    S --> A
    A --> W[Writing]
    W --> E[Editing]
    W --> F[Staged draft note]
```

Research runs `gather` and `synthesize`. Source review visits its `review` call twice. The analysis join waits for both agents, then runs `analyze` and `verify`. Writing and editing each run once. Full execution makes eight model calls and stages a draft note for inspection.

From the repository root, this sends a direct worker job using the same scope and context format as the Rust service. It is useful for debugging a manifest locally.

```bash
uv run python - <<'PY' | uv run python -m contextplay.runtime.worker
import json
from pathlib import Path
import yaml

workflow = yaml.safe_load(Path("workflows/research.yaml").read_text())
document = {
    "op": "execute",
    "workflow": workflow,
    "scope": "prompt",
    "target": "research",
    "call": "gather",
    "input": {"query": "battery storage"},
    "context": {
        "research": {
            "gather": {"system_prompt": "Prioritize evidence about cost."},
        },
    },
}
print(json.dumps(document))
PY
```

The response has `ok: true`, one item in `result.calls`, and zero executed tools. The offline model's catalog proposal appears in `result.calls[0].response.proposed_tools`. Set `scope` to `workflow` and remove `target` and `call` to evaluate the same version through the graph.

## Author a workflow

A manifest has `format: 1`, a stable `id`, an `entry_schema`, named `models`, an ordered list of `agents`, and an `output_agent`. Each agent has an `id`, optional `depends_on`, a nonempty ordered list of `calls`, and an optional `output_schema` for its final result. Each call has an `id`, a context object, its deterministic `offline_output`, optional `offline_tools`, and an optional `visits` count. Visits are numbered from one and bounded at eight. Keys beginning with letters and containing letters, digits, underscores, or hyphens serve as stable identifiers.

The graph supports static acyclic dependencies, multiple entry nodes, fan-out, and fan-in. In full and downstream scopes, native LangGraph runs the selected graph. A node with multiple included dependencies waits for each. Scoped agent execution uses the same ordered call implementation. Loop visits are declared within calls. Arbitrary graph cycles, application checkpoint migration, and automatic discovery of undocumented third-party application graphs are outside this manifest contract.

Templates use literal dotted lookups such as `{{ entry.query }}`, `{{ upstream.research.finding }}`, and `{{ internal.gather.output }}`. An entire expression preserves the resolved JSON type. Expressions inserted into other text serialize non-string values as canonical JSON. `internal.<call>.tools` contains results keyed by tool name and `internal.<call>.tool_results` preserves their proposal order. Offline output templates can also inspect assembled `context` fields such as `system_prompt`, `user_prompt`, `model`, `style`, `retrieved`, and `request_digest`. Forward references, unresolved paths, malformed expressions, and executable templates are rejected. Evidence and fixture content remains literal.

### Editable context

A version stores overrides as an agent → call → dimension mapping. A supplied dimension replaces the full value from the registered context. Omit the key to inherit the registered value.

| Dimension | Manifest field | Value |
| --- | --- | --- |
| System prompt | `system_prompt` | Instruction template |
| User prompt | `user_prompt` | Required input template |
| Few-shot examples | `few_shot` | Ordered user/assistant pairs |
| Retrieval | `rag` | Query template, top-k, minimum term-overlap score, and versioned inline candidate chunks |
| Memory | `memory` | Ordered items with key, version, and content |
| Tool definitions | `tools` | Function name, description and self-contained parameter schema |
| Conversation history | `history` | Ordered messages with roles and text or content parts |
| Model settings | `model` | Registered model ID, temperature, top-p, seed, and output cap |
| Upstream output | `upstream` | Explicit substitutes keyed by declared dependency |
| Output schema | `output_schema` | Self-contained JSON Schema Draft 2020-12, or `null` for a schema-less response |
| Context window | `context_window` | Budget, reject or drop behavior, and optional-source drop order |

Requests retain message order, role, content, parameters, model, tool choice, and output schema. The synthetic and Ollama transports use an object with ordered messages and an explicit model tag. The Ollama provider currently accepts text messages. Schema compilation rejects reference keywords to prevent reads outside the registered manifest.

The budget estimator counts canonical UTF-8 bytes of the transport JSON and reserves the configured output cap. This is a reproducible proxy for provider tokens. Candidate ranking uses distinct query-term overlap, then chunk ID for ties. The default reduction order drops low-ranked retrieval chunks followed by the oldest memory entries, messages and example pairs. Required messages and tool or output schemas are retained. A run also has model-call, tool-call, token and wall-clock limits.

### Fixture and effect boundaries

Function declarations are editable context. Tool authorization comes from the pinned manifest. A typed binding names the permitted `agent/call` paths, connector version, source snapshot, namespace and argument codec. The worker checks the binding and its optional `expires_at` UTC epoch second before each materialization. It uses a private HMAC index with a fresh arm key and discards the index after execution.

Adding explicit scope to the battery storage fixture in the research example uses this configuration.

```yaml
tool_bindings:
  catalog:
    mode: fixture
    allowed_calls: [research/gather]
    connector_version: inline-v1
    source_snapshot: research-catalog-v1
    namespace: synthetic-research
    argument_codec: canonical-json-v1
  draft_note: stage
fixtures:
  - agent: research
    call: gather
    name: catalog
    schema_digest: 6e713f3c66c3f95ed0571affbc63c3f9a343ba69f5f42338c2a949691f0143ac
    arguments: {topic: battery storage}
    visit: 1
    occurrence: 1
    connector_version: inline-v1
    source_snapshot: research-catalog-v1
    namespace: synthetic-research
    version: synthetic-catalog-v1
    result: "Synthetic catalog: storage economics depend on duty cycle and charging conditions."
```

Use matching scope fields on every fixture for a typed binding. The `fixture` and `stage` shorthands use `inline-v1`, `manifest-v1` and `synthetic` and authorize calls that include the tool in their original declaration. The `canonical-json-v1` codec uses RFC 8785. Object key order has no effect, omitted fields differ from explicit nulls, and array order is preserved. A fixture defaults to the first visit. Register each subsequent visit explicitly. Occurrence counts equal tool proposals with the same arguments within one visit.

A missing fixture returns `FIXTURE_MISS` with the registered tool, causal invocation and occurrence when an approved path lacks a matching record. The error omits argument values and fixture content. Duplicate identities return `FIXTURE_AMBIGUOUS` during registration. An expired matching record returns `FIXTURE_EXPIRED`. An unauthorized binding returns `POLICY_DENIED`. A developer can register revised fixtures under a new workflow ID for the next trial. Read evidence records the causal invocation, proposal index, argument and schema digests, scope, fixture version and result digest. The Rust service checks proposals against their ordered events and requires exact staged effect evidence before accepting the arm.

Staged mutations report `kind: tool_mutation`, `status: staged`, the proposed arguments and a stable effect ID. To simulate a response, add a `simulation` object to a typed stage binding with `version`, `call`, `schema_digest`, `arguments`, `response_schema` and `response`. The worker returns `simulated` only for matching call, schema and arguments. It validates the literal response against the declared schema. All registered tools use inline data and have zero external writes. The registered worker supports function declarations and rejects provider-hosted tools. Live integration connectors and external egress enforcement are outside this offline runtime.

Prompt scope returns proposed tools as data and does not load the graph runner. Agent scope executes the complete ordered call sequence using the fixture and staging bindings. Downstream scope runs the selected agent and its descendants. Inputs excluded by that boundary must come from server-verified prior outputs or explicit schema-validated substitutes. Workflow scope starts from entry input and recomputes all nodes.

The service supplies a prior boundary only from a trusted stored report. It includes matching workflow, entry and context digests plus output values, the originating context overrides and the prior tool evidence. When selecting a later prompt call or loop visit, include the captured prior calls from that report. This restores the captured `source_inputs.internal` before the selected call. Changes to earlier calls or dependencies invalidate that reuse. The worker also rechecks time-limited fixtures and bindings in the reused dependency path. Prior outputs and prepared call state supplied by an untrusted HTTP client are insufficient to establish evidence. For a one-off scoped test, supply `direct_upstream` with exactly the required external dependency keys. These values are schema-validated and labeled `direct_input`. A run cannot combine direct values with a prior boundary, a later call that requires internal state, or full-workflow execution.

## Worker envelope and reports

Invoke `python -m contextplay.runtime.worker` with one UTF-8 JSON object on stdin. The worker writes one JSON result on stdout and accepts at most 2 MiB of input. Rust is responsible for admitting manifest and case data and terminating the worker if its enclosing deadline expires. The deadline includes Python and framework startup. Per-arm latency starts after optional LangGraph import and includes graph compilation, request assembly, inference, tools and result handling. Isolated prompts and agents never import the graph runner.

| Operation | Additional input | Result |
| --- | --- | --- |
| `validate` | `workflow`, optional `context` | Discovery with schema, agents and calls, edges, models, dimensions and manifest digest |
| `plan` | `workflow` and run fields | Selected steps, `estimated_calls` and independently renderable boundary requests |
| `execute` | `workflow` and run fields | Run report |
| `batch` | One `workflow`, bounded `runs` array | Per-arm result or typed error, with `probe: true` for plan-only arms |

Run fields are `scope`, `target`, `call`, `visit`, `input`, `context` and optional trusted `boundary` or temporary `direct_upstream`. `allow_ollama` is reserved for operator-authorized invocations. A successful report includes output, agent outputs, executed steps, per-call request and response, native transport body, provenance, invocation and visit IDs, ordered traces, fixture and staging counts, effects, and metrics. The service can compare plan and elapsed measurements without treating the synthetic model as quality evidence.

The registered renderer validates an assistant tool request together with its immediately following tool replies before applying the context window. Each tool ID must match exactly once. A turn is kept or dropped as a unit. The legacy group digest still identifies its source where applicable. The additional rendered digest identifies the ordered messages from that group. Per-part provenance records the rendered digest, revision, position, selection reason and canonical UTF-8 estimate for each content item, including items dropped by the context window. Template reads follow UTF-16 key order. Word matching and case folding use Unicode 16.0 in each SDK. The renderer bounds pre-trim messages to 4 MiB and 32,768 content items.

The offline renderer verifies synthetic `fixture_media` descriptors for bounded, canonical base64 PNG or PDF bytes, a matching SHA-256, a revision and the `identity` transform. It reads no files or URLs. Opaque extensions stay inert in the offline fixture. Ollama accepts text messages only. For approved, already resolved inputs, TypeScript's `renderResolvedRequest` returns the normalized request, transport and provenance or raises `PlatformRenderError` with a stable code. The pinned `renderPlatformRequest` prepares approved inputs before calling the same renderer.

Requests record the digest of each editable dimension, template reads and substitution markers, candidate ranks and selected source versions, retention/truncation decisions, and the estimated context budget. They record requested and observed model IDs separately. Reports retain synthetic request content and scope inputs. Production data capture and retention require a separate policy.

## Optional local model

The `local` profile in the research workflow selects Ollama's `qwen2.5:0.5b` tag. Start Ollama with an installed local model, then explicitly enable `allow_ollama` in a trusted worker job and select `model: {"id": "local"}` for the desired call. The default operator endpoint is `http://127.0.0.1:11434/api/chat`. In a direct Python worker an operator can set `CONTEXTPLAY_OLLAMA_ENDPOINT` to another numeric loopback chat endpoint. The Rust service clears the worker environment and uses the default loopback destination unless the operator provisions a dispatch campaign. Manifests cannot supply an endpoint. The worker ignores proxy environment variables, rejects redirects and cloud-tagged models, and enforces response and time limits. Ollama-generated tool proposals follow the same fixture and staging policy. Local runs record returned usage, while offline runs record estimated usage. The value `cost_usd: 0` represents the absence of provider API charges.

With `platform.dispatch` enabled, the Rust service starts the worker with trusted campaign and arm metadata and marks the batch as requiring dispatch. Both are required. Before each local inference, the worker verifies the pinned operator policy and ledger executable, reserves the configured context and output limits, then rechecks operator files and saved input authorization. The worker verifies its original host process is still its parent before sending a request or accepting a reply. The worker sends canonical JSON and the opaque intent ID for correlation. The ledger must accept the reported model usage before the arm can use the reply. Probe runs never reserve or contact Ollama. Offline calls continue to use synthetic output. One uncertain or denied dispatch stops subsequent guarded sends in the batch. Provider replies that time out, report a different model or lack trustworthy usage leave the reservation held. Those arms do not produce execution evidence. See the [dispatch ledger operations guide](dispatch-ledger.md) for reconciliation.

Run the optional registered research smoke from the repository root.

```bash
uv run --no-sync python scripts/smoke-research-ollama.py --run
```

The smoke checks that the already-running daemon at `127.0.0.1:11434` lists `qwen2.5:0.5b`, then submits one synthetic `research/gather` prompt through the registered worker. It fails before inference if the model is absent. It checks that the requested and observed model match, Ollama reported usage, and the worker made one model call and zero tool calls or writes. The script uses a fixed numeric loopback destination and never downloads a model. The local verification observed 72 input tokens and 18 output tokens. This smoke provides local connectivity and scope evidence. [Ollama model inventory](https://docs.ollama.com/api/tags)

The worker uses the native [LangGraph Graph API](https://docs.langchain.com/oss/python/langgraph/graph-api), ordered roles and content as described in [LangChain messages](https://docs.langchain.com/oss/python/langchain/messages), and the native [Ollama chat API](https://docs.ollama.com/api/chat).

# SDKs and runtime adapters

Use Python or TypeScript to wrap an existing provider. The SDK forwards native request, response, error and stream objects. It uses a bounded background queue for capture. Production inference uses local run state and the application's provider. The registry and replay worker are outside that path.

## Experiments

Both SDKs expose `Experiment` over injected renderer, provider and workflow functions. A prompt run takes explicit inputs or a saved invocation. When the invocation contains an observed request, the runner checks its release digest and reproduces the observed request before testing an edit. A workflow starts from its entry input. Set `compare` to execute a separate baseline. The original configuration remains pinned within the experiment.

The SDKs share [the slide fixtures](../sdk/fixtures/slides.json) for RFC 8785 SHA-256 identities, including Unicode key ordering, nulls and arrays. The registered renderer uses `slides/title` and the editable slot `title.instruction`. In the slide profile the brief, topic and audience have limits of 512, 256 and 128 Unicode code points respectively.

## Runs, capture and signed pins

Provide a `Delivery` sink to `Lab`, then use `Lab.wrap` and a run scope. Python uses context variables and TypeScript uses AsyncLocalStorage. With a configured `ManifestCache`, call `refresh` with the `{payload,signature}` response before admitting new runs. The cache verifies the Ed25519 signature, scope, revision digest, expiry and monotonic generation. Run entry resolves the cached pin once, including through nested calls. Refresh is an application startup or background operation.

Capture defaults to metadata. Exact capture requires explicit `approved-fixtures` mode, a verified pin, typed title sources, a complete observed client request matching the pinned renderer and a complete text response. The envelope contains an invocation ID and the canonical title slot pointer and original value hash. Streaming and opaque payloads produce metadata. Open a named local run to connect its invocations in Studio. The sinks POST to the complete `/v1/projects/{project}/events:batch` URL with an idempotency key. Configure bearer tokens externally for authenticated deployments.

## Verified runtime coverage

| Runtime | Verified capability | Boundary |
| --- | --- | --- |
| Python 3.14 SDK | Managed pin, portable prompt and workflow, native provider wrappers | Structured capture at the client API boundary for the registered title renderer |
| Node 26 SDK | Managed pin, portable prompt and workflow, native provider wrappers | Same registered title capture as Python |
| LangGraph 1.3.3 | Registered synthetic slides graph, full workflow, repeated and skipped target, isolated node and branch | Branch reconstructs authorized title inputs and recomputes the title and layout inside a fresh checkpoint namespace |
| Ollama HTTP | Opt-in prompt and workflow on synthetic inputs | Loopback, text-only, no tools, capped attempts and output tokens |

The registered LangGraph worker uses `StateGraph`, conditional edges and a private in-memory checkpointer. Node executes title only. Branch runs title and its deterministic layout descendant. Native checkpoint import, cross-process framework object serialization, arbitrary tools, provider middleware and ADK, CrewAI or Deep Agents hooks are outside the current adapter coverage. [LangGraph graph API](https://docs.langchain.com/oss/python/langgraph/graph-api), [LangGraph persistence](https://docs.langchain.com/oss/python/langgraph/persistence).

## Opt-in local model experiment

Start your local Ollama service with the `qwen2.5:0.5b` model installed. The example profile accepts a numeric loopback chat endpoint and sends bounded text-only requests with proxy routing and redirects disabled. Preview reports the planned call and output-token ceilings without connecting to the service. The result checks topic retention against the original brief, audience retention and fit against the configured character limit for each lane. This runner is independent of the Studio worker and release registry. [Ollama chat API](https://docs.ollama.com/api/chat), [Ollama generation settings](https://docs.ollama.com/modelfile).

```sh
.venv/bin/python -m contextplay.local --config sdk/ollama.yaml prompt --dry-run
.venv/bin/python -m contextplay.local --config sdk/ollama.yaml prompt
.venv/bin/python -m contextplay.local --config sdk/ollama.yaml workflow --compare
.venv/bin/python -m contextplay.local --config sdk/ollama.yaml prompt --instruction 'Return one slide title under 36 characters.'
```

The loopback profile applies one deadline to the whole experiment. If an in-flight call times out, Python raises `ProviderTimeout` with its step and attempted count. The CLI returns exit status 2 and `PROVIDER_TIMEOUT` with status `uncertain`. It stops the experiment without advancing to layout or another arm. Check the provider outcome before initiating a new experiment. The automated test uses a local HTTP stub that stalls the title response in each scope.

### Durable loopback accounting

To opt in, provision a private campaign using `contextplay-dispatch`, then set `dispatch.executable` and `dispatch.config` in the loopback profile. Use absolute paths to the trusted Rust executable and the campaign YAML. The adapter passes the YAML's public reconciliation key to the ledger process. Guarded execution requires a stable `--run-id`. Use the same ID for a repeat of the same experiment invocation, including after a host restart. Distinct invocations get distinct IDs. Preview works without an ID and does not contact the ledger or the provider.

```sh
.venv/bin/python -m contextplay.local --config /absolute/path/ollama.yaml prompt --run-id slides-case-1
```

The Rust ledger durably reserves one attempt per arm, step and visit before the adapter opens a provider connection. The reservation binds the plan, rendered provider JSON, endpoint, model and maximum usage. The adapter sends the opaque intent ID in `X-ContextPlay-Intent` for correlation. The `num_ctx` limit conservatively bounds input tokens and `num_predict` bounds output tokens. Ollama's `prompt_eval_count` and `eval_count` settle the reservation. The adapter accepts text only after a matching, unexpired fence settles it. Missing or malformed usage, transport errors, cancellation and timeout stop execution with the reservation held. An expired intent remains held after a process crash. An already accounted visit blocks redispatch, and a changed plan using the same run ID is rejected. [Ollama chat API](https://docs.ollama.com/api/chat).

Python callers can use `contextplay.local.run(profile, scope, run_id=...)` or use `contextplay.dispatch.DispatchLedger` directly with independently verified request and run digests. Reserve through `reserve`, reconcile measured usage through `complete`, and mark unconfirmed attempts through `uncertain`. The ledger does not keep the text needed to resume a partially completed multi-call experiment. An operator can inspect outstanding attempts and apply a signed reconciliation after verifying the provider outcome and ruling out a live worker. A signed absence permits an explicit repeat of the same uncompleted visit. Ordinary timeouts do not establish absence.

With normal SIGINT handling, interrupting an in-flight guarded call returns `PROVIDER_CANCELLED` and leaves the reservation held. If a launcher starts the CLI with SIGINT ignored, the request still has its configured deadline and an unconfirmed timeout leaves the reservation held.

Guarded Ollama requests send RFC 8785 JSON bytes, so the ledger's `request_digest` matches the SHA-256 of the HTTP body. The reply must report the exact requested model tag before the adapter accepts its usage. A missing or different model leaves the reservation held and stops execution.

# Native observations and framework discovery

ContextPlay can observe application calls through framework hooks and through the native client that sends the provider request. These boundaries produce separate evidence for one logical invocation. Metadata captured by an observer does not grant permission to reconstruct a request or run a node. Register approved replay declarations through the platform workflow registry. [Registered workflow runtime](runtime.md)

## Quick start

Attach a bounded delivery queue at application startup and wrap the application's existing provider client. The application retains its provider credentials, result types, streaming behavior, and error handling. Queue delivery happens in a background thread. Close delivery on application shutdown.

```python
from contextplay.capture import Delivery, http_sink
from contextplay.integrations import InstrumentedClient, Observer, capabilities

endpoint = (
    "http://127.0.0.1:8000/v1/projects/studio/platform/workflows/"
    "research/observations"
)
delivery = Delivery(http_sink(endpoint), capacity=128, batch=16)
observer = Observer(delivery)
client = InstrumentedClient(observer, existing_client, provider="my-provider")

with observer.run("synthetic-example"):
    result = client.generate(model="local-example", messages=[
        {"role": "user", "content": "Summarize the synthetic example."},
    ])

delivery.close()
```

Use a separate collector token for an authenticated deployment. Local connections use the same route and schema. `capabilities("python", provider="my-provider", call_type="model")` advertises the adapter, installed package version, supported observation operations, fidelity, and available execution or replay capabilities. An adapter advertising a framework hook still needs to be installed in the actual application path.

### Envelope and correlation

Send `{"events": [...]}` with a unique Idempotency-Key to `POST /v1/projects/{project}/platform/workflows/{workflow}/observations`. Read `GET .../observations` for persisted events or `GET .../graphs/{run_id}` for the observed path and separately registered declared graph. Reusing an event ID with identical metadata is idempotent, including across batch retries. A conflicting event ID rejects the batch. The endpoint accepts 128 events per batch and 4,096 events per run.

A version 1 observation has `id`, `run_id`, `invocation_id`, `attempt`, `framework`, `kind`, `boundary`, `fidelity`, `path`, and `status`. Optional fields identify a native task, checkpoint, parent invocation, event, session, source or model. Model identity can distinguish requested from observed. Field values are bounded labels. HTTP headers, prompt bodies, tool arguments, tool results, exception bodies, and reasoning are excluded.

The Python client assigns monotonically increasing provider attempt numbers inside an explicitly active model span, including failed calls. One invocation can contain a framework event and multiple provider attempts. The service preserves competing observations for one attempt as ambiguous and reports missing parents. It does not infer relationships by timestamp, prompt text, or package name. `messages_digest` compares normalized ordered messages when both adapter boundaries expose the same representation. `request_digest` on a Python client observation fingerprints the complete observed argument object before the original client call. Provider adapters or transport layers can transform that object after capture. Neither digest recovers a request body.

Sync and async wraps preserve the native exception and result. The provider wrapper yields original stream chunks and records cancellation after disposal. Async execution inherits the current run and logical span through Python context variables. Threads require explicit context propagation or the native IDs provided by the framework. Consumer code may run while awaiting the next chunk. Stream contents are excluded from the metadata envelope. Sink overload sheds events without blocking model execution.

## Framework recipes

### LangChain

Install the package with the existing `langchain` project extra. Give the native agent `middleware=[CaptureMiddleware(observer, name="analysis"), ...]`. The middleware implements the sync and async model and tool wraps. A lower-level `InstrumentedClient` used inside the model invocation shares the same logical ID and owns each provider attempt. This lets you see a mutation made by middleware between the outer hook and the client. Start the graph under `observer.run(...)` to link tool call IDs to the model turn that proposed them. Where a framework or plugin handles the provider internally without the wrapper, capture remains framework metadata. [LangChain custom middleware](https://docs.langchain.com/oss/python/langchain/middleware/custom)

### LangGraph

`discover(compiled, workflow_id)` reads the compiled graph's public declaration without invoking it. `capture_node(observer, name, async_node)` wraps an explicit node and attaches its native task and checkpoint identifiers where present. `bind_manifest(compiled, manifest)` checks that safe replay declarations use matching graph nodes and unconditional edges. It fails closed for mismatched topology and conditional edges. It does not infer model recipes or export application code. `run_node(raw_entry, approved_state)` calls an explicitly supplied application port with an isolated copy. `fork_checkpoint(compiled, config)` copies a completed checkpoint into a fresh thread and rejects pending tasks or interrupts. Supply an approved graph with disposable backing storage for replay and independently stage external effects in application ports. [LangGraph Graph API](https://docs.langchain.com/oss/python/langgraph/graph-api), [persistence](https://docs.langchain.com/oss/python/langgraph/persistence)

### Deep Agents

Use `instrument(observer, children)` before constructing the parent. Pass the returned child declarations to `create_deep_agent` and install parent middleware independently. Declarative children receive their own middleware, while compiled child entries are reported as missing coverage unless instrumented separately. When a parent delegates through the native task tool, the child observation inherits that tool's logical invocation. Applications can record an authorized read identifier and version with `approved_read`; arbitrary file and memory contents never enter this collector. [Deep Agents subagents](https://docs.langchain.com/oss/python/deepagents/subagents)

### Google ADK

Attach the `Callbacks(observer)` methods to the corresponding `LlmAgent` model and tool callback slots. Passive before-model callbacks record attempted inference and after-model callbacks record a framework outcome of unknown provider origin. Wrap an existing short-circuiting policy with `wrap_guard` or `wrap_async_guard` to report confirmed synthetic responses while preserving the return value. Wrap the native runner's async iterator with `observe_events(stream, session_id=session.id)` to retain native event IDs and the invocation ID. This remains a framework observation. No explicit provider attempt is inferred from a successful ADK event. [ADK callback types](https://adk.dev/callbacks/types-of-callbacks/)

### CrewAI

Use `with listen(Listener(observer, run_id, sources)):` around application activity. Supply the fresh crew, its tasks and agents, and eligible model sources. Overlapping scopes share one set of native handlers. The final scope removes its own handlers and preserves the application's listeners. Crew, task, agent, model, and tool events carry explicit native identities and parent links where available. A hook denial records a framework error. Model lifecycle events and ordered message digests report what CrewAI observed, while an application's instrumented transport supplies the actual attempt. At the reviewed provider boundary, look up `listener.model_span(native_call_id)` and attach it to `InstrumentedClient` through `observer.attach(span)`. Require an explicit span before relying on correlation. All emitted observations are metadata. [CrewAI event listeners](https://docs.crewai.com/en/concepts/event-listener), [LLM hooks](https://docs.crewai.com/en/learn/llm-hooks), [tool hooks](https://docs.crewai.com/en/learn/tool-hooks)

CrewAI discovery reports declared tasks and explicit task-context links. For an isolated application trial, bind the edit to the registered task description, construct a fresh crew, disable tracing, memory, cache and external callbacks, and isolate the native task-output SQLite store per trial. The native task can execute from explicitly supplied context. Prompt replay requires separately authorized request inputs and an exact match for the original request. The native certification exercises that replay through a provider client alone. Event digests cannot reconstruct a prompt or authorize replay.

CrewAI 1.15.52 uses its internal inline event registration seam to preserve event order and capture kickoff's terminal event before the listener scope closes. Other versions use the public event bus for best-effort observation, with bounded draining when available. Immediate model-span availability and complete parent linkage require the verified inline seam. Hierarchical delegation, streaming, hosted tools, durable branch checkpoints and live providers remain unverified.

### Go and JVM application callbacks

Follow the [application recorder guide](remote-clients.md#observe-a-local-application) for Go contexts and Java scoped values. Use one recorder per run. A model hook and its provider attempts share a path, invocation ID and parent. Each wrapper emits one terminal event. The service marks incompatible native invocation identities, repeated hooks, competing attempts and contradictory paths as ambiguous. A disputed native parent cannot supply a graph edge. [Provider stream wrappers](provider-streams.md) forward native chunks and record one bounded summary per attempt. Internal retries and transformations after the wrapper remain invisible.

### OpenTelemetry

Pass a parsed OTLP/HTTP JSON document to `import_traces(document)`. The importer accepts trace/span IDs and explicit parent span IDs, status, safe span names and selected GenAI model/provider attributes. It discards attributes carrying prompts, responses, credentials or reasoning and gives imports stable observation IDs. Send translated events through the same collector. Unavailable trace IDs, span IDs or parent observations do not imply an executable replay target. [OTLP specification](https://opentelemetry.io/docs/specs/otlp/)

## Compatibility and verification

The test kit in [test_integrations.py](../sdk/python/tests/test_integrations.py) uses synthetic data. Run the local suite with `uv run pytest`. Install optional framework packages in a separate environment to exercise the additional native cases. Package installation and importing a vendor framework are separate from ContextPlay integration; metadata delivery only starts when the application supplies a sink.

| Framework | Evidence in this workspace | Capture boundary and call type |
| --- | --- | --- |
| Plain Python, Python 3.14.3 | Native sync and async fake-client methods, retry IDs, stream cancellation, privacy guard | Client request metadata |
| LangChain 1.7.0 | Native agent and model/tool middleware with a later mutation and explicit client attempts | Framework hook and client request metadata |
| LangGraph 1.3.3 | Native compiled graph, task/checkpoint identity, explicit node entry and isolated checkpoint copy | Declared graph plus task metadata |
| Deep Agents 0.7.53 | Native task delegation with isolated child middleware and opaque child coverage | Parent/child framework metadata |
| Google ADK 2.16.1 | Native in-memory runner with fake local BaseLlm and confirmed guard short-circuit | Callback and runner event metadata |
| CrewAI 1.15.52, CPython 3.13.12, macOS arm64, December 14, 2026 | Real sequential kickoff, independent provider-only replay, concurrent same-role drafts with separate SQLite stores, blocked model hook, transport timeout, isolated native task and staged tool intent using a synthetic OpenAI-compatible transport | Native lifecycle, model and tool metadata, plus explicit Chat Completions attempt correlation at the fixture transport |
| Go 1.22+ and Java 25+ | Application graph, agent, task, tool, model and provider wrappers | Manual terminal observations, pull stream framing and per-model attempt correlation |
| OpenTelemetry | OTLP/HTTP JSON import tests with explicit parent/span IDs and partial fields | Imported trace metadata |

The platform observation contract has a Rust integration test for event deduplication, conflicting ID rollback, explicit correlation, multiple provider attempts, ambiguity and rejection of request bodies. Existing managed slide capture is documented separately, including eligibility to recover fixtures. [Slide adapters](adapters.md)

For delivery queue configuration, acknowledgement behavior, and synthetic load measurements, see [Capture delivery](capture.md).

### Reproduce the optional native tests

These commands reproduce the isolated workspace harness from the repository root with CPython 3.14.3 for LangChain, LangGraph, Deep Agents and ADK. They install pinned upstream wheels into disposable paths under `tmp/`. The application and framework tests use synthetic providers. No vendor runtime files are bundled in ContextPlay. Use a fresh `tmp/framework-venv` to avoid modifying your active SDK environment.

```bash
UV_PROJECT_ENVIRONMENT="$PWD/tmp/framework-venv" uv sync --locked --python 3.14.3
uv pip install --no-cache --python tmp/framework-venv/bin/python \
  langchain==1.7.0 opentelemetry-api==1.46.1

uv pip install --no-cache --no-deps --target tmp/integration-env \
  deepagents==0.7.53 anthropic==2.21.0 bracex==3.2.4 docstring-parser==0.18.0 \
  filetype==1.2.0 google-auth==2.63.6 google-genai==3.9.0 jiter==0.19.0 \
  langchain-anthropic==1.9.1 langchain-google-genai==4.6.0 \
  pyasn1==0.6.5 pyasn1-modules==0.4.2 wcmatch==13.0

uv pip install --no-cache --no-deps --target tmp/adk-integration-env \
  google-adk==2.16.1 aiosqlite==0.22.1 annotated-doc==0.0.7 authlib==1.9.11 \
  click==8.5.1 fastapi==0.168.1 graphviz==0.21 joserfc==1.8.0 \
  opentelemetry-api==1.45.2 opentelemetry-sdk==1.45.2 \
  opentelemetry-semantic-conventions==0.66b2 python-dotenv==1.2.4 \
  python-multipart==0.0.34 starlette==1.10.0 tenacity==9.1.4 uvicorn==0.57.0 \
  watchdog==7.1.1 websockets==15.0.1
uv pip install --no-cache --no-deps --target tmp/adk-fastapi fastapi==0.135.0
```

The ADK FastAPI overlay takes precedence to avoid an incompatible telemetry API combination.

```bash
PYTHONPATH=tmp/adk-fastapi:tmp/adk-integration-env:tmp/integration-env \
  tmp/framework-venv/bin/python -m pytest -q sdk/python/tests/test_integrations.py
```

Remove the test path from the last command to run the full Python suite with those optional packages enabled. When the disposable paths already exist and `.venv` contains the pinned LangChain dependency, substitute `.venv/bin/python`.

Install CrewAI separately. The 1.15.52 package declares support for Python below 3.14. The native tests disable telemetry, block IP socket connections and place CrewAI's task-output storage under the pytest temporary directory.

```bash
uv venv --python 3.13.12 tmp/crewai-1.15.52-venv
uv pip install --python tmp/crewai-1.15.52-venv/bin/python \
  -e . crewai==1.15.52 openai==2.54.0 pytest==9.2.0 pytest-asyncio==1.5.0
CREWAI_DISABLE_TELEMETRY=true CREWAI_TRACING_ENABLED=false OTEL_SDK_DISABLED=true \
  tmp/crewai-1.15.52-venv/bin/python -m pytest -q \
  sdk/python/tests/test_crewai_native.py sdk/python/tests/test_integrations.py -k crewai
```

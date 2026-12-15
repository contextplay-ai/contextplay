# ContextPlay examples

**[Start with an unchanged workflow](standalone.md)**. Copy a single script, run it normally, then use the external observer. Each of the 24 files includes its own inputs, model and tool logic. No shared lesson code or ContextPlay imports are required.

| Framework | First prompt | Multi-agent workflow with a tool |
| --- | --- | --- |
| [LangGraph](langgraph/standalone/README.md) | [prompt.py](langgraph/standalone/prompt.py) | [team.py](langgraph/standalone/team.py) |
| [LangChain](langchain/standalone/README.md) | [prompt.py](langchain/standalone/prompt.py) | [team.py](langchain/standalone/team.py) |
| [Deep Agents](deepagents/standalone/README.md) | [prompt.py](deepagents/standalone/prompt.py) | [team.py](deepagents/standalone/team.py) |
| [Google ADK](adk/standalone/README.md) | [prompt.py](adk/standalone/prompt.py) | [team.py](adk/standalone/team.py) |
| [CrewAI](crewai/standalone/README.md) | [prompt.py](crewai/standalone/prompt.py) | [team.py](crewai/standalone/team.py) |
| [Plain Python](python/standalone/README.md) | [prompt.py](python/standalone/prompt.py) | [team.py](python/standalone/team.py) |

See the [full index](standalone.md#pick-one-independent-file) for chains, function calling, installation and how to observe your own script. The [parity checks](../docs/standalone-tests.md) run each file separately with and without observation.

## Optional lab for prompt editing and replay

The museum lab below deliberately shares a test harness so it can compare scoped edits across frameworks. Use it when you want to go beyond metadata and explicitly register a request for replay.

A visitor asks when **Orbit** opens. The research step finds the answer. You want to change how the writer introduces it. Can you try the new wording without running the researcher, calling a tool or sending a message?

Use the same small problem in six tracks. Each starts with a single prompt and ends with a researcher, a writer, a catalog tool and an in-memory message preview. The five framework tracks use their native runtimes with deterministic model responses. The Python track shows the same responsibilities as ordinary functions. No service, model key or provider account is needed.

## 1. Try your first edit

From the repository root, use Python 3.11 or later and uv. Installation may download packages. The lessons run offline.

```sh
uv sync --locked
.venv/bin/python -m examples.python.quickstart
```

Open [quickstart.py](python/quickstart.py) beside the results.

```text
Released answer    Visitor information: Orbit opens at 10:30 in Hall B.
One prompt         Today: Orbit opens at 10:30 in Hall B.
Full workflow      Today: Orbit opens at 10:30 in Hall B.
Saved input        Today: Orbit opens at 10:30 in Hall B.
Changed input      rejected before inference
```

The first prompt runs before a trace exists. The workflow then supplies a real saved call from the baseline. The example verifies that both inputs produce the same edited request. Finally it changes the saved input without updating the recorded request and checks that reconstruction fails.

## 2. Choose a framework

Read across a row in order. Follow the framework name for installation, diagrams, HTTP examples and troubleshooting. Each code link goes directly to a runnable lesson.

| Guide | Beginner · one prompt | Beginner · two steps | Intermediate · tool use | Advanced · orchestration |
| --- | --- | --- | --- | --- |
| [Python SDK](python/README.md) | [Call a binding](python/prompt.py) | [Pass a result](python/chain.py) | [Observe a function](python/tools.py) | [Split roles](python/team.py) |
| [LangGraph](langgraph/README.md) | [Wrap a node](langgraph/prompt.py) | [Discover edges](langgraph/chain.py) | [Dispatch a ToolNode](langgraph/tools.py) | [Fork subgraph output](langgraph/team.py) |
| [LangChain](langchain/README.md) | [Add middleware](langchain/prompt.py) | [Compose runnables](langchain/chain.py) | [Return a tool message](langchain/tools.py) | [Expose an agent as a tool](langchain/team.py) |
| [Deep Agents](deepagents/README.md) | [Observe a writer](deepagents/prompt.py) | [Isolate histories](deepagents/chain.py) | [Record a source](deepagents/tools.py) | [Delegate a task](deepagents/team.py) |
| [Google ADK](adk/README.md) | [Run an agent](adk/prompt.py) | [Pass session state](adk/chain.py) | [Call a function](adk/tools.py) | [Sequence agents](adk/team.py) |
| [CrewAI](crewai/README.md) | [Assign a task](crewai/prompt.py) | [Supply task context](crewai/chain.py) | [Enable a task tool](crewai/tools.py) | [Build a crew](crewai/team.py) |

Python and LangGraph work in the base environment. For the other frameworks use the individual guides or install the full set below. Use the explicit interpreter paths so the project environment stays unchanged.

```sh
uv venv --python 3.13 tmp/museum
uv pip install --python tmp/museum/bin/python -e . \
  -r examples/langgraph/requirements.txt -r examples/langchain/requirements.txt \
  -r examples/deepagents/requirements.txt -r examples/adk/requirements.txt fastapi uvicorn
uv venv --python 3.13 tmp/museum-crew
uv pip install --python tmp/museum-crew/bin/python -e . -r examples/crewai/requirements.txt fastapi uvicorn
```

### Go and Java observation examples

The [Go program](go/README.md) and [Java program](jvm/README.md) each offer four additional offline exercises. Choose `prompt`, `chain`, `tools` or `team` and inspect the metadata emitted by real application callbacks. Find the model invocation and its provider attempt by their shared ID. In the team lesson, confirm that the tool belongs to the researcher.

Use the six Python tracks for the two-scope editing exercises below. The Go and Java recorders demonstrate observation. Their [remote clients](../docs/remote-clients.md) can separately request a registered experiment from the service.

### Advanced streaming exercises

Follow [Python and Node callback delivery](streaming/README.md) to see native tool fragments, compare early stop with task cancellation, and inspect what an explicit retry records. Run `.venv/bin/python -m examples.streaming.push gap` or, after building the SDK, `node examples/streaming/push.mjs gap`.

Try the [Go](go/stream/README.md) and [Java](jvm/stream/README.md) pull streams. Compare a normal response with a sequence gap, a missing final marker, an early stop, cancellation, a failed pull and an explicit retry. The [walkthrough](../docs/provider-streams.md) shows how to read each result and how to connect a provider.

## 3. Compare two ways to run the same draft

```sh
.venv/bin/python -m examples.langgraph.api team --scope prompt --compare
.venv/bin/python -m examples.langgraph.api team --scope workflow --compare
```

The first argument selects a **lesson**. The **scope** controls which parts run. For example, `prompt --scope workflow` runs a native one-step application. In contrast, `team --scope prompt` calls only the answer binding with an explicit fact from YAML. Either command can come first. Omit `--compare` for the candidate alone.

| Lesson in workflow scope | Steps in each arm | Catalog reads | Messages staged |
| --- | --- | ---: | ---: |
| prompt | answer | 0 | 0 |
| chain | research → answer | 0 | 0 |
| tools | answer | 1 | 0 |
| team | research → answer | 1 | 1 |
| **Any lesson in prompt scope** | **answer** | **0** | **0** |

Read `arms.candidate.answer` and compare its `answer_request` digest across scopes. The same fact and edit should produce identical requests. Compare the digest with `arms.baseline.answer_request` to see the effect of the edit. The `release` digest stays fixed. Counts inside each arm describe that arm alone. The `observations` and `paths` fields summarize the entire run. A framework can emit several lifecycle events or a tool-selection turn for a single experiment step.

## 4. Make it yours

Use a single line of printable text for each exhibit and room, with no spaces at either end. The marker `[lesson-` is reserved for the CrewAI fixture. Every track validates these fields before a run so the same input works across frameworks.

1. Change only `draft` in the selected track's `config.yaml` to `"Doors open soon! "`. Repeat the comparison. Which answer changed?
2. Set `opening` to `"09:15"`. Compare the tool result with isolated input. Both paths should use the new time.
3. Run `tools` and `team` back to back. Find where the researcher hands off to the writer and where the message is staged.
4. In [shared.py](shared.py) follow `Experiment(release, render, infer, workflow)`. A recipe renders a request, the provider receives it, and only the workflow calls the native lesson. In your own application, keep those boundaries and make each model call through `invoke(step, inputs)`. Keep delivery outside the experiment.

The examples use synthetic data, a local provider and temporary state. They neither publish releases nor populate the studio database. Native integrations observe framework behavior. The isolated request targets the example's model interface and does not reconstruct a provider's full native wire payload. The CLI strips inherited credentials and uses a Python audit hook against socket access. This guard is for trusted example code, not an operating system sandbox.

## 5. Check your setup

Start with `.venv/bin/python -m examples.matrix langgraph` to inspect your installed version and hooks before running a lesson. Add `--exercise` to test both scopes. Follow the [compatibility table](STARTUP.md) for the other tracks and examples of an incompatible environment.

Check `observations` inside each arm to see what the framework reported for that run. The top-level `provider_evidence` field checks the terminal records against the actual ordered requests. A missing record leaves this field `incomplete` even if the model returned an answer.

```sh
.venv/bin/python -m examples.check python langgraph
tmp/museum/bin/python -m examples.check --http python langgraph langchain deepagents adk
tmp/museum-crew/bin/python -m examples.check --http crewai
```

[The checker](check.py) verifies both scopes in alternating order, the released recipe, the exact answer request, per-arm effects and native observations. It also verifies candidate-only team execution. The optional HTTP checks use FastAPI's test client and reject unsupported fields and unknown lesson names. The example HTTP factory is a local teaching aid. See [the platform API](../docs/platform-api.md) for persistent workflows.

## Replay without a shared harness

Each standalone chain supports [an external replay profile](replay.md). The command can isolate the final writer or exercise the entire chain. Try both before saving any input.

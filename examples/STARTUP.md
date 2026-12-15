# Museum adapter startup checks

Each native lesson checks its local package pin, Python version, required native symbols and observation hooks before the experiment can execute. The workflow check also verifies that the lesson runner accepts one positional lesson argument. It never starts the runner, registers listeners, creates a provider client or submits a model request. The independent prompt path continues to run without importing the selected native workflow or checking its framework installation.

```bash
.venv/bin/python -m examples.matrix python
tmp/museum/bin/python -m examples.matrix adk --exercise
tmp/museum-crew/bin/python -m examples.matrix crewai --exercise
.venv/bin/python -m unittest examples.test_startup examples.test_evidence
```

Use the [example installation guide](README.md) to set up the optional environments. The matrix emits the declared and installed versions, the hook omissions and per-capability results for all four lessons. `--exercise` also runs the real offline prompt and workflow comparison checks. The local configuration lives in [startup.yaml](startup.yaml). The museum checks `observe` and `workflow`. Call replay, rebuild, node execution, branch execution and promotion require their own evidence and are disabled in this startup report.

## Probe results · 2026-12-15

| Track | Package pin | Python checked | Result for prompt, chain, tools and team |
|---|---|---|---|
| Python | contextplay 0.1.0 | 3.13.12, 3.14.3 | Observe and workflow checks passed |
| LangGraph | langgraph 1.3.3 | 3.13.12, 3.14.3 | Observe and workflow checks passed |
| LangChain | langchain 1.7.0 | 3.13.12 | Observe and workflow checks passed |
| Deep Agents | deepagents 0.7.53, langchain 1.7.0 | 3.13.12 | Observe and workflow checks passed |
| Google ADK | google-adk 2.16.1 | 3.13.12 | Observe and workflow checks passed |
| CrewAI | crewai 1.15.52, openai 2.54.0 | 3.13.12 | Observe and workflow checks passed |

Each passing row also ran both scopes with comparison enabled, checking each arm's framework events, request digests, catalog reads and staged messages. The Python and LangGraph configurations also admit 3.11 and 3.12.

| Failed startup case | Workflow outcome | Prompt outcome |
|---|---|---|
| LangGraph 1.2.25 on Python 3.13.12 | `package_version_mismatch` | All four lessons passed |
| LangChain, Deep Agents, ADK or CrewAI absent on Python 3.13.12 | `package_missing` | All four lessons per track passed |
| Optional tracks above on Python 3.14.3 | `runtime_mismatch` before package inspection | All four lessons per track passed |

The optional fixtures use a 3.13 allowlist. These refusals describe the example policy and say nothing about general upstream Python support. The matrix exits with status 1 if any lesson is blocked. With `--exercise` a blocked case also checks that neither comparison arm called the model. Reproduce the older version and missing package cases in a separate environment.

```sh
uv venv --python 3.13 tmp/museum-older
uv pip install --python tmp/museum-older/bin/python -e . langgraph==1.2.25
tmp/museum-older/bin/python -m examples.matrix langgraph --exercise
tmp/museum-older/bin/python -m examples.matrix crewai --exercise
```

To use this pattern in your own application, start with [the Python gate](../docs/adapter-startup.md). Read the checks in [startup.py](startup.py) and the call site in [shared.py](shared.py). Removing a required sink blocks observation independently of the workflow check. The museum requires both. At runtime, a dropped terminal, a duplicate event ID, an incorrect run ID or a mismatched request digest makes provider evidence incomplete. The framework and provider counts remain separate.

These results cover the synthetic museum provider and model call type. Tool hooks are declared only for lessons that use them. The report describes the boundaries installed for the local example. Live framework adapters and production model credentials are outside the scope of these checks.

Framework interfaces used by the fixture are documented in the [LangGraph Graph API](https://docs.langchain.com/oss/python/langgraph/graph-api), [LangChain overview](https://docs.langchain.com/oss/python/langchain/overview), [Deep Agents overview](https://docs.langchain.com/oss/python/deepagents/overview), [ADK runtime guide](https://adk.dev/runtime/) and [CrewAI crew guide](https://docs.crewai.com/v1.15.52/en/concepts/crews).

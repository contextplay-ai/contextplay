# ADK repair shop workflows

Copy any one script into an empty folder. Install Google ADK 2.16.1 in a Python 3.13 virtual environment, then run the file directly.

```sh
python3.13 -m venv .venv
.venv/bin/python -m pip install google-adk==2.16.1
.venv/bin/python -I prompt.py
```

| File | What it teaches |
| --- | --- |
| `prompt.py` | Give a writer one repair request. |
| `chain.py` | Pass an extractor's draft to a writer using ADK session state. |
| `tools.py` | Ask ADK to run `lookup_supplier` and use the returned stock record. |
| `team.py` | Give tool access to a researcher and pass the findings to a writer. |

Each script includes its sample input and a deterministic `BaseLlm`. After installation, the examples run with an in-memory session and require no network or credentials. The pinned version may log a deprecation notice for the sequential agent used by the chain and team examples. [ADK sequential agents](https://adk.dev/agents/workflow-agents/sequential-agents/) · [ADK function tools](https://adk.dev/tools-custom/function-tools/)

In `chain.py`, `extract(entry)` prepares a reservation and `write(text)` formats the dispatch note. ADK session state carries the reservation between the model calls. Import `run` and call `run("Filter kit AB-17: 2")` to get `Dispatch note: Reserve two Filter kit AB-17 units.` The default entry produces `Dispatch note: Reserve two Gasket kit GX-42 units.`

## Observe the same file

From the project root, follow the [installation guide](../../standalone.md) for the SDK and this framework. Use the same interpreter for both commands.

```sh
python examples/adk/standalone/team.py
python scripts/observe.py adk examples/adk/standalone/team.py
```

Both runs produce the same answer. The second adds a summary of three model entries and one tool entry. To try a smaller workflow, replace `team.py` with `prompt.py`, `chain.py` or `tools.py`. The observer counts method entries. It does not collect prompt text, tool results or model responses.

# CrewAI repair shop workflows

Copy any one script into an empty folder. Install CrewAI 1.15.52 in a Python 3.13 virtual environment, then run the file directly.

```sh
python3.13 -m venv .venv
.venv/bin/python -m pip install crewai==1.15.52
.venv/bin/python -I prompt.py
```

| File | What it teaches |
| --- | --- |
| `prompt.py` | Give a writer one repair request. |
| `chain.py` | Pass an extraction task's output to a writer via task context. |
| `tools.py` | Issue a local `lookup_supplier` action through the CrewAI tool loop. |
| `team.py` | Give tool access to a researcher and pass the findings to a writer. |

The deterministic `BaseLLM` and sample input are in each file. After installation, the examples run without network access or credentials. Direct execution disables CrewAI telemetry and tracing. When importing instead of running a script, set `CREWAI_DISABLE_TELEMETRY=true` and `CREWAI_TRACING_ENABLED=false` in the host process before importing CrewAI. [Custom models](https://docs.crewai.com/en/learn/custom-llm) · [Custom tools](https://docs.crewai.com/en/learn/create-custom-tools) · [Telemetry](https://docs.crewai.com/en/telemetry)

In `chain.py`, `extract(entry)` prepares a reservation and `write(text)` formats the dispatch note. CrewAI task context carries the reservation between the model calls. Import `run` and call `run("Filter kit AB-17: 2")` to get `Dispatch note: Reserve two Filter kit AB-17 units.` The default entry produces `Dispatch note: Reserve two Gasket kit GX-42 units.`

## Observe the same file

From the project root, follow the [installation guide](../../standalone.md) for the SDK and this framework. Use the same interpreter for both commands.

```sh
python examples/crewai/standalone/team.py
python scripts/observe.py crewai examples/crewai/standalone/team.py
```

Both runs produce the same answer. The second adds a summary of three model entries and one tool entry. To try a smaller workflow, replace `team.py` with `prompt.py`, `chain.py` or `tools.py`. The observer counts method entries. It does not collect prompt text, tool results or model responses.

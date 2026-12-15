# Standalone LangGraph tide survey

Copy any one Python file from this directory and run it in a virtual environment with LangGraph installed. Each file contains a sample request and a deterministic offline chat model. The embedded tide reading is synthetic. The scripts require no credentials or repository files. Direct execution disables LangSmith tracing for the run, even if the shell enables it.

```sh
python -m pip install 'langgraph==1.3.3' 'langchain-core==1.9.5'
python -I prompt.py
```

| Script | Workflow | Expected output |
| --- | --- | --- |
| `prompt.py` | One model call drafts a reminder. | Check the tide board before opening North Pier. |
| `chain.py` | A second model call receives the time extracted by the first. | Open the survey gate at 06:40. |
| `tools.py` | The model requests `read_tide_board` and uses its returned reading. | North Pier: low tide at 06:40. |
| `team.py` | The survey agent calls the tool and the dispatch agent receives its result. | Field dispatch for North Pier: low tide at 06:40. |

The chain uses two offline providers, `extract(entry)` and `write(text, instruction="Open the survey gate")`. Import `run` from a copy of `chain.py` and call `run("North Pier low tide: 17:25.")` to get `Open the survey gate at 17:25.`. The entry must contain a valid 24-hour `HH:MM` reading.

Each file builds a native `StateGraph`. The tool examples use `ToolNode` and conditional routing. In the team, the survey agent loops through the tool node and the dispatch agent reads the tool message from graph state.

## Observe the same file

From the project root, follow the [installation guide](../../standalone.md) for the SDK and this framework. Use the same interpreter for both commands.

```sh
python examples/langgraph/standalone/team.py
python scripts/observe.py langgraph examples/langgraph/standalone/team.py
```

Both runs produce the same answer. The second adds a summary of three model entries and one tool entry. To try a smaller workflow, replace `team.py` with `prompt.py`, `chain.py` or `tools.py`. The observer counts method entries. It does not collect prompt text, tool results or model responses.

# Standalone LangChain tide survey

Copy any one Python file from this directory and run it in a virtual environment with LangChain installed. Each file contains a sample request and a deterministic offline chat model. The embedded tide reading is synthetic. The scripts require no credentials or repository files. Direct execution disables LangSmith tracing for the run, even if the shell enables it.

```sh
python -m pip install 'langchain==1.7.0' 'langchain-core==1.9.5'
python -I prompt.py
```

| Script | Workflow | Expected output |
| --- | --- | --- |
| `prompt.py` | One model call drafts a reminder. | Check the tide board before opening North Pier. |
| `chain.py` | A second model call receives the time extracted by the first. | Open the survey gate at 06:40. |
| `tools.py` | The model requests `read_tide_board` and uses its returned reading. | North Pier: low tide at 06:40. |
| `team.py` | The survey agent calls the tool and the dispatch agent receives its result. | Field dispatch for North Pier: low tide at 06:40. |

The chain uses two offline providers, `extract(entry)` and `write(text, instruction="Open the survey gate")`. Import `run` from a copy of `chain.py` and call `run("North Pier low tide: 17:25.")` to get `Open the survey gate at 17:25.`. The entry must contain a valid 24-hour `HH:MM` reading.

The first two files compose LangChain runnables with the LCEL pipe operator. The tool examples use `create_agent`. The team hands the survey agent's tool message to a second agent.

## Observe the same file

From the project root, follow the [installation guide](../../standalone.md) for the SDK and this framework. Use the same interpreter for both commands.

```sh
python examples/langchain/standalone/team.py
python scripts/observe.py langchain examples/langchain/standalone/team.py
```

Both runs produce the same answer. The second adds a summary of three model entries and one tool entry. To try a smaller workflow, replace `team.py` with `prompt.py`, `chain.py` or `tools.py`. The observer counts method entries. It does not collect prompt text, tool results or model responses.

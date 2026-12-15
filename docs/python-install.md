# Install only the Python integration you use

The ordinary SDK works with Python 3.11+ for capture, rendering, release verification and synchronous experiments. A source install uses the current checkout. A wheel install works outside the project. Choose one.

```sh
uv venv --python 3.13 .venv-app
uv pip install --python .venv-app/bin/python .
# Or install the base wheel from the unpacked release
uv pip install --python .venv-app/bin/python /path/to/contextplay-0.1.0-py3-none-any.whl
```

## Choose an integration

If your application already has the framework, you can install the base SDK and keep your own dependencies. To start from scratch, install the matching extra from the checkout. For example, run `uv pip install --python .venv-app/bin/python '.[langgraph]'`.

| Extra | Use it for | Tested package |
| --- | --- | --- |
| `worker` | The built-in slides and research workflow worker | LangGraph 1.3.3 |
| `langgraph` | Graph observation and checkpoint integrations | LangGraph 1.3.3 |
| `langchain` | Agent middleware | LangChain 1.7.0 |
| `deepagents` | Deep Agents and subagents | Deep Agents 0.7.53 |
| `adk` | Google ADK plugin | Google ADK 2.16.1 |
| `crewai` | CrewAI event hooks | CrewAI 1.15.52 on Python 3.13 |

Use separate environments for ADK and CrewAI because their telemetry dependencies conflict. The CrewAI extra uses a Python version marker and adds no packages on Python 3.14+. Select Python 3.13 for that track. See [the integration matrix](integrations.md) and [standalone instructions](../examples/standalone.md) for tested pins. Observation profiles check exact installed versions. A package can install successfully yet fall outside a profile's tested range.

## Upgrade a worker

If you previously installed only the base wheel and import `contextplay.worker` or `contextplay.runtime.graph`, add the worker extra. In a source checkout, `uv sync --locked` includes the development graph dependency. In a worker-only environment use `uv sync --locked --no-dev --extra worker`. For a packaged application, install the [release requirements](ci.md#test-an-extracted-application) together with its wheel. The private Compose build selects the same worker extra. A new worker build or lockfile requires a fresh review where [admission](worker-supply.md) is enabled.

Run `scripts/test-packages.sh` after the checkout setup to test an installed, framework-free wheel and npm package. Run `bash scripts/ci/frameworks.sh` to test the adapters with their native dependencies.

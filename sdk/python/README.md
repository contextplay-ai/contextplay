<img src="https://raw.githubusercontent.com/contextplay-ai/contextplay/main/website/brand/mark.svg" width="48" height="48" alt="ContextPlay">

# ContextPlay for Python

**Change the context. Keep the code.** Compare a prompt edit against the original on a fixed input, then test the same change across your Python workflow. Start locally with a synthetic model.

[Documentation](https://contextplay-ai.github.io/contextplay/docs/) | [Examples](https://contextplay-ai.github.io/contextplay/docs/handbook/examples-index.html)

## Install

Use Python 3.11 or later.

```sh
python -m pip install contextplay
```

The base installation has no agent-framework dependency. Select an extra
for the framework you use. For example, install `contextplay[langgraph]` for
LangGraph or `contextplay[worker]` for the built-in replay worker. Other
extras cover LangChain, Deep Agents, Google ADK and CrewAI. Use separate
environments for ADK and CrewAI. Check the [Python installation guide](https://github.com/contextplay-ai/contextplay-docs/blob/main/python-install.md)
for framework version requirements.

## Compare one prompt locally

This example uses a deterministic model function and requires no credentials.

```python
from contextplay import Edit, Experiment


def render(step, recipe, text):
    return {"prefix": recipe["prefix"], "text": text}


def infer(step, request):
    return request["prefix"] + request["text"]


def workflow(entry, invoke):
    return invoke("answer", entry)


experiment = Experiment({"answer": {"prefix": "Museum guide: "}}, render, infer, workflow)
arms = experiment.run(
    "prompt",
    Edit("answer", "prefix", "Today: "),
    snapshot={"step": "answer", "inputs": "Orbit opens at 10:30."},
    compare=True,
)
assert arms["candidate"]["result"] == "Today: Orbit opens at 10:30."
```

The wheel and source distribution contain the Python SDK and worker modules.
The Rust service and native planner bindings have separate release artifacts.
The [step-by-step examples](https://contextplay-ai.github.io/contextplay/docs/handbook/examples-index.html)
build small apps on a real Claude or OpenAI model in each framework. See also the
[handbook](https://contextplay-ai.github.io/contextplay/docs/handbook/).

## Check distributions

From the source repository, build the sdist and then build the wheel from it
using the locked build requirements. The archive check verifies that both
artifacts contain only Python distribution files and the expected metadata.

```sh
uv build --require-hashes --build-constraints scripts/ci/wheel-build-requirements.txt --out-dir dist
python tests/python-distribution.py dist
```

Distributed under the Apache License 2.0.

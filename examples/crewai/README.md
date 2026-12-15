# CrewAI museum guide

> **Pattern:** Prompt, chain, tool use, and multi-agent workflow | **Complexity:** Beginner to advanced

These lessons answer a visitor question about a synthetic museum exhibit.
They use native CrewAI task execution and a ContextPlay event listener.
CrewAI sends its Chat Completions requests to an in-process fixture, which
passes actual task inputs, prior outputs or tool results to the ContextPlay
experiment. The examples need no API key or network service.

## Architecture

```mermaid
flowchart LR
    Prompt[Prompt lesson] --> PAnswer[Answer task]
    Chain[Chain lesson] --> ChainResearch[Research task] --> ChainAnswer[Answer task]
    Tools[Tools lesson] --> Lookup[Native catalog lookup] --> ToolAnswer[Answer task]
    Team[Team lesson] --> Read[Researcher agent and lookup] --> Writer[Writer agent]
    Writer --> Stage[In-memory message staging]
```

The chain and team lessons pass upstream results through CrewAI's task
`context`. The tools and team lessons use a native `@tool` lookup. The
ContextPlay listener records metadata such as task, model and tool lifecycle
events. The tool-selection turn is observable even though only research and
answer steps count as ContextPlay experiment calls.
[CrewAI tasks](https://docs.crewai.com/v1.15.52/en/concepts/tasks) · [CrewAI tools](https://docs.crewai.com/v1.15.52/en/concepts/tools) · [CrewAI event listeners](https://docs.crewai.com/v1.15.52/en/concepts/event-listener)

## Prerequisites

Use Python 3.13 for CrewAI 1.15.52 and install the local ContextPlay SDK and
[the pinned framework requirements](requirements.txt). See the [examples
guide](../README.md) for the shared setup. Add FastAPI and Uvicorn only for
the optional HTTP example.

```sh
python3.13 -m venv .venv-crewai
. .venv-crewai/bin/activate
python -m pip install -e . -r examples/crewai/requirements.txt
```

## Project files

| File | Purpose |
| --- | --- |
| `config.yaml` | Approved exhibit name, room, opening time and answer prefixes |
| `api.py` | Shared CLI and optional local HTTP factory |
| `prompt.py` | One answer task |
| [native.py](native.py) | Shared task factory, listener and offline CrewAI transport |
| `chain.py` | Research followed by an answer using native task context |
| `tools.py` | One native catalog lookup followed by an answer |
| `team.py` | Independent researcher and writer agents followed by staging |

## Configure the exhibit

Edit [crewai/config.yaml](config.yaml) before running. Use one trimmed line for each exhibit and room and avoid reserved `[lesson-` markers. Keep the time quoted and preserve the space at the end of each prefix.

```yaml
# Synthetic input shared by both scopes. No service or key is required.
exhibit: Orbit
room: Hall B
opening: "10:30"  # Local museum time, HH:MM
prefix: "Visitor information: "  # Unchanged release
draft: "Today: "                 # Only the answer binding changes
```

The baseline reads `prefix`. An `Edit` replaces that field with `draft` only on the candidate's answer. The other fields supply the local catalog and the explicit input for isolated execution.

## Run the lessons

Run these from the repository root.

```sh
python -m examples.crewai.api prompt --scope workflow
python -m examples.crewai.api chain --scope workflow
python -m examples.crewai.api tools --scope workflow
python -m examples.crewai.api team --scope workflow --compare
python -m examples.crewai.api team --scope prompt --compare
```

Each candidate answers **Today: Orbit opens at 10:30 in Hall B.** With
`--compare`, the baseline uses the unchanged `Visitor information: ` prefix.
The response reports each arm separately.

| Lesson and scope | `steps` | `catalog_reads` | `messages_staged` |
| --- | --- | ---: | ---: |
| Prompt workflow | answer | 0 | 0 |
| Chain workflow | research, answer | 0 | 0 |
| Tools workflow | answer | 1 | 0 |
| Team workflow | research, answer | 1 | 1 |
| Team isolated prompt | answer | 0 | 0 |

Compare the two team commands. The candidate's `answer_request` digest
matches across scopes. The isolated prompt reuses the approved answer input
and leaves CrewAI, the lookup and staging out of that execution. The
`release` digest remains unchanged.

### Optional HTTP route

```sh
python -m pip install fastapi uvicorn
python -m uvicorn examples.crewai.api:create_app --factory --host 127.0.0.1 --port 8000
```

In another terminal, submit the team comparison.

```sh
curl -fsS http://127.0.0.1:8000/execute \
  -H 'Content-Type: application/json' \
  -d '{"lesson":"team","scope":"workflow","compare":true}'
```

The response includes this candidate, plus the baseline, the release and
request digests, and observed lifecycle counts.

```json
{
  "answer": "Today: Orbit opens at 10:30 in Hall B.",
  "steps": ["research", "answer"],
  "catalog_reads": 1,
  "messages_staged": 1
}
```

## Customize the example

- Change the exhibit, room or opening time in `config.yaml`, then verify
  the new fact appears in both scopes.
- Change only the draft prefix, run a comparison and confirm that the
  baseline's prefix is unchanged.
- Compare the tool and team workflows. Both read the same catalog
  record, while the team adds a research call and stages its answer once.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| CrewAI cannot be imported | Activate the Python 3.13 environment and install this track's requirements. |
| ContextPlay cannot be imported | Install the SDK from the repository root. |
| The process logs approximate token counts | CrewAI estimates tokens for the in-process fixture. The JSON report still appears on the final output line. |
| Model observations outnumber experiment steps | CrewAI emits start and end events, and tool selection also has its own model turn. |
| The isolated scope reports zero catalog reads and staged messages | Isolated execution uses the approved answer input directly. |
| Uvicorn or FastAPI cannot be imported | Install the optional HTTP dependencies in the active environment. |

Continue with the [examples guide](../README.md) for the other frameworks.

## Related examples

Compare [LangGraph subgraphs](../langgraph/team.py) with [LangChain delegation](../langchain/team.py).

# Google ADK exhibit guide

> **Pattern:** Prompt, sequence, tool use, and multi-agent workflow | **Complexity:** Beginner to advanced

The guide answers a question about an exhibit from a local fixture. Each lesson uses native Google ADK agents and an offline `BaseLlm` implementation that delegates the model steps to the ContextPlay experiment. The lessons need no model credentials.

ADK callbacks record model attempts, native events, and tool activity. In the tool lessons, the model turn that selects the lookup appears in the ADK observations. The ContextPlay experiment records only the research and answer steps that call its model port.

## Architecture

```mermaid
flowchart LR
    Prompt[Prompt] --> Answer[Writer]
    Chain[Chain] --> Research[Researcher] --> Answer
    Tools[Tools] --> Lookup[Native lookup] --> Answer
    Team[Team] --> TeamLookup[Researcher lookup] --> TeamResearch[Researcher output]
    TeamResearch --> TeamWriter[Writer] --> Stage[Stage message in memory]
```

The chain and team use ADK `output_key` to carry research forward in session state. In the team lesson, a deterministic agent reads the writer's answer from state and stages it once.

## Prerequisites and files

From the repository root, install the local SDK and [ADK requirements](requirements.txt). The final two dependencies support the optional HTTP lesson.

```sh
uv venv --python 3.13 tmp/museum-adk
. tmp/museum-adk/bin/activate
uv pip install -e . -r examples/adk/requirements.txt fastapi uvicorn
```

- `config.yaml` selects the synthetic exhibit fixture and the editable answer instructions.
- `api.py` exposes the shared CLI and optional HTTP entry point.
- `prompt.py`, `chain.py`, `tools.py`, and `team.py` contain the four native ADK workflows.

## Configure the exhibit

Edit [adk/config.yaml](config.yaml) before running. Keep the time quoted and preserve the space at the end of each prefix.

```yaml
# Synthetic input shared by both scopes. No service or key is required.
exhibit: Orbit
room: Hall B
opening: "10:30"  # Local museum time, HH:MM
prefix: "Visitor information: "  # Unchanged release
draft: "Today: "                 # Only the answer binding changes
```

The baseline reads `prefix`. An `Edit` replaces that field with `draft` only on the candidate's answer. The other fields supply the local catalog and the explicit input for isolated execution.

## Run from the repository root

```bash
python -m examples.adk.api prompt --scope workflow
python -m examples.adk.api chain --scope workflow
python -m examples.adk.api tools --scope workflow
python -m examples.adk.api team --scope workflow --compare
python -m examples.adk.api team --scope prompt --compare
```

With the default fixture, look for an answer based on Orbit opening at 10:30 in Hall B. The baseline keeps the released answer prefix. Only the candidate uses the draft.

| Lesson | Expected work per workflow arm |
| --- | --- |
| Prompt | One answer call |
| Chain | One research call and one answer call |
| Tools | One lookup and one answer call |
| Team | One lookup, one research call, one answer call, and one in-memory staged message |

Running the team lesson with prompt scope uses the explicit fixture input, so it executes one answer call per arm with zero lookups and zero staged messages.

## Try changing the fixture

- Change the exhibit and opening time in `config.yaml`. The native lookup should return the updated fixture fact.
- Change the approved answer edit, then run the team comparison to inspect the changed output.
- Compare the tool and team observations. The team adds a researcher call and a deterministic staging event.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| Python cannot import `google.adk` | Install this example's requirements into the active environment. |
| Python cannot import `contextplay` | Install the local Python SDK as described in the examples guide. |
| A lookup event appears without an extra experiment call | The native tool-selection model turn emits observations only. |
| No lookup or staging appears in prompt scope | Prompt scope executes only the explicit fixture input. |
| The chain cannot find the research output | Confirm the researcher writes the `research` state key and the writer reads that key. |

For the wider examples and setup, see the [examples guide](../README.md). For native state handoff and custom agents, see the [ADK custom agents guide](https://google.github.io/adk-docs/agents/custom-agents/).

## Optional local API

Launch the app with the same environment used by the CLI.

```bash
python -m uvicorn examples.adk.api:create_app --factory --host 127.0.0.1 --port 8000
```

In another terminal, send the request.

```sh
curl --fail-with-body http://127.0.0.1:8000/execute \
  -H 'Content-Type: application/json' \
  -d '{"lesson":"team","scope":"workflow","compare":true}'
```

The response contains `arms.baseline.answer` equal to `Visitor information: Orbit opens at 10:30 in Hall B.` and `arms.candidate.answer` equal to `Today: Orbit opens at 10:30 in Hall B.`. Each team arm reports one catalog read and one staged message.

Expected excerpt from `arms.candidate`

```json
{"steps":["research","answer"],"answer":"Today: Orbit opens at 10:30 in Hall B.","catalog_reads":1,"messages_staged":1}
```

## Related examples

Compare [LangGraph subgraphs](../langgraph/team.py) with [LangChain delegation](../langchain/team.py).

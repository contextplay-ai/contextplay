# Deep Agents museum guide

**Beginner to advanced** · Single prompt, chain, tool calling and multi-agent orchestration

Create a writer with `create_deep_agent` and attach ContextPlay middleware. Pass only the last result between two independent agent histories in the chain lesson.

The tools lesson records the digest of a successful read with `approved_read`. For the team, `instrument` installs child middleware before the parent is built. Check the coverage report before delegating through the built-in task tool.

## Architecture

```mermaid
flowchart LR
    Exhibit --> Parent --> Task_tool --> Research_subagent --> Lookup --> Parent_answer --> Preview
    Explicit_fact --> Isolated_answer
```

[shared.py](../shared.py) connects both paths to the same ContextPlay experiment. Only the top path executes the team. See [chat.py](../chat.py) for the deterministic chat model and tool-call messages.

## Prerequisites and setup

Run from the repository root. Use uv and Python 3.13 for this standalone setup. Installation may need a network connection. The lessons use a synthetic catalog and an offline model. No API keys or running services are required.

```sh
uv venv --python 3.13 tmp/museum-deepagents
. tmp/museum-deepagents/bin/activate
uv pip install -e . -r examples/deepagents/requirements.txt
```

## Project files

| File | What to look for |
| --- | --- |
| [prompt.py](prompt.py) | Observe a single response |
| [chain.py](chain.py) | Carry one fact across independent histories |
| [tools.py](tools.py) | Observe the digest of a successful read |
| [team.py](team.py) | Check child coverage and delegate through task |
| [api.py](api.py) | CLI and optional FastAPI factory |
| [requirements.txt](requirements.txt) | Extra packages for this track |

## Configure the exhibit

Edit [deepagents/config.yaml](config.yaml) before running. Keep the time quoted and preserve the space at the end of each prefix.

```yaml
# Synthetic input shared by both scopes. No service or key is required.
exhibit: Orbit
room: Hall B
opening: "10:30"  # Local museum time, HH:MM
prefix: "Visitor information: "  # Unchanged release
draft: "Today: "                 # Only the answer binding changes
```

The baseline reads `prefix`. An `Edit` replaces that field with `draft` only on the candidate's answer. The other fields supply the local catalog and the explicit input for isolated execution.

## Run each lesson

```sh
python -m examples.deepagents.api prompt
python -m examples.deepagents.api chain
python -m examples.deepagents.api tools
python -m examples.deepagents.api team --scope workflow --compare
python -m examples.deepagents.api team --scope prompt --compare
python -m examples.check deepagents
```

Read the last line of each lesson's output. The first three commands run just the candidate. Compare the two team reports. Each workflow arm runs research and answer, reads the catalog once and stages one message. Each isolated arm runs answer alone with zero reads and zero staged messages. The candidate request digest matches between the two reports. Nothing is sent.

## Optional local API

```sh
uv pip install fastapi uvicorn
python -m uvicorn examples.deepagents.api:create_app --factory --host 127.0.0.1 --port 8000
```

From a second terminal, request a comparison.

```sh
curl -fsS http://127.0.0.1:8000/execute \
  -H 'Content-Type: application/json' \
  -d '{"lesson":"team","scope":"workflow","compare":true}'
```

Expected fields in `arms.candidate` with the original YAML

```json
{"steps":["research","answer"],"answer":"Today: Orbit opens at 10:30 in Hall B.","catalog_reads":1,"messages_staged":1}
```

## Exercises

1. Set `draft` to `"Welcome! "`. Compare again and check that the baseline still starts with `Visitor information: `.
2. Change `room` to `Studio K`. Confirm that the lookup and the isolated answer both use the new room.
3. Compare `observations` for tools and team. Find the recorded source event in tools and the extra delegation in team. The researcher alone has the lookup tool in team.

## Troubleshooting

| Symptom | How to fix it |
| --- | --- |
| Cannot import examples | Run the module from the repository root. |
| Dependency missing | Activate the track environment and repeat the install command. |
| YAML validation error | Quote the time, use HH:MM and check the five field names. |
| Only one answer | Add `--compare` to request both arms. |
| No tool observations | Select the tools or team lesson in workflow scope. |
| HTTP 422 | Send only lesson, scope and a boolean compare flag. |

## Related reading

[Subagents](https://docs.langchain.com/oss/python/deepagents/subagents), [LangChain agents as tools](../langchain/README.md) and [ADK sessions](../adk/README.md). See [all six tracks](../README.md) to compare implementation styles.

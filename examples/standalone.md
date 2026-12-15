# Add ContextPlay without editing a workflow

Run one file normally. Then run **the same file** through ContextPlay. You can copy any of the 24 scripts into an empty directory. Each owns its inputs, model and tools. None imports ContextPlay, another example or a shared application component.

## Start with LangGraph

From the project or examples kit root, use CPython 3.13 and uv. A first install may download dependencies. These examples use offline answers and local tools.

```sh
uv venv --python 3.13 .venv-demo
uv pip install --python .venv-demo/bin/python 'langgraph==1.3.3' 'langchain-core==1.9.5'
.venv-demo/bin/python examples/langgraph/standalone/team.py
```

You should see **Field dispatch for North Pier: low tide at 06:40.** The survey agent requests a tide reading. A native ToolNode executes the lookup. A dispatch agent writes from the returned reading.

Install the SDK into that same environment. In the source checkout use the first command below. In the examples kit replace the final dot with `output/sdk/*.whl`.

```sh
uv pip install --python .venv-demo/bin/python .
.venv-demo/bin/python scripts/observe.py langgraph examples/langgraph/standalone/team.py
```

The answer stays the same. The extra line shows **graph=1, model=3, tool=1**. One model entry requests the tool, another reads its answer, and the last one writes the dispatch. The run ID changes each time. Add `--out team.json` before `langgraph` to keep a report. Choose a new filename each time.

## Pick one independent file

| Framework | Beginner · prompt | Beginner · chain | Intermediate · tool | Advanced · agents and tool |
| --- | --- | --- | --- | --- |
| [LangGraph](langgraph/standalone/README.md) | [prompt.py](langgraph/standalone/prompt.py) | [chain.py](langgraph/standalone/chain.py) | [tools.py](langgraph/standalone/tools.py) | [team.py](langgraph/standalone/team.py) |
| [LangChain](langchain/standalone/README.md) | [prompt.py](langchain/standalone/prompt.py) | [chain.py](langchain/standalone/chain.py) | [tools.py](langchain/standalone/tools.py) | [team.py](langchain/standalone/team.py) |
| [Deep Agents](deepagents/standalone/README.md) | [prompt.py](deepagents/standalone/prompt.py) | [chain.py](deepagents/standalone/chain.py) | [tools.py](deepagents/standalone/tools.py) | [team.py](deepagents/standalone/team.py) |
| [Google ADK](adk/standalone/README.md) | [prompt.py](adk/standalone/prompt.py) | [chain.py](adk/standalone/chain.py) | [tools.py](adk/standalone/tools.py) | [team.py](adk/standalone/team.py) |
| [CrewAI](crewai/standalone/README.md) | [prompt.py](crewai/standalone/prompt.py) | [chain.py](crewai/standalone/chain.py) | [tools.py](crewai/standalone/tools.py) | [team.py](crewai/standalone/team.py) |
| [Plain Python](python/standalone/README.md) | [prompt.py](python/standalone/prompt.py) | [chain.py](python/standalone/chain.py) | [tools.py](python/standalone/tools.py) | [team.py](python/standalone/team.py) |

For the five native tracks, the prompt, chain, tool and team examples respectively enter the model 1, 2, 2 and 3 times. Only the last two use a tool. The other counts describe each framework's own orchestration. For example, ADK also enters its sequential coordinator.

Use a new environment for each framework if their dependencies conflict. Install the SDK as above plus the packages in the matching row. In the examples kit the SDK wheel is under `output/sdk/`.

| Profile | Additional packages for the observed examples |
| --- | --- |
| `langgraph` | `langgraph==1.3.3 langchain-core==1.9.5` |
| `langchain` | `langchain==1.7.0 langchain-core==1.9.5` |
| `deepagents` | `deepagents==0.7.53 langchain==1.7.0 langgraph==1.3.3 langchain-core==1.9.5` |
| `adk` | `google-adk==2.16.1` |
| `crewai` | `crewai==1.15.52` |
| `python` | No framework required. The direct examples use only the standard library. |

## Try an existing application

Keep your working directory, Python environment and script arguments. Give the observer the profile and file. Use the absolute path to the launcher if your application lives outside this project.

```sh
# Your usual command
python app.py --region west

# The next time you want to run it with observation enabled
python /path/to/contextplay/scripts/observe.py --out run.json langchain app.py --region west
```

The launcher runs trusted code **once** with its usual permissions and effects. If the application sends emails or makes paid calls, use its own test mode. ContextPlay makes no automatic retries. No collector is contacted by default. Script logs and the application's own telemetry are independent of the ContextPlay report.

The [profile file](../scripts/observe.yaml) maps installed method locations and qualified names to event kinds. A mismatched package pin stops execution before the script starts. Validate a new package version in a disposable environment before changing its profile. For Python, the default entry records the script itself. Map your own functions in a separate file like [this example](python/standalone/observe.yaml).

```sh
python scripts/observe.py --config examples/python/standalone/observe.yaml python examples/python/standalone/team.py
```

## What the report proves

The launcher uses CPython 3.12 or newer and the SDK's Observer. It sees configured Python method entries in this process, including threads. It skips coroutine resumptions and does not watch child processes. A missing entry can mean a different model path, a native extension or a streaming method outside the profile. Check the versions and qualified names before relying on coverage. The observer keeps up to 128 entries and reports any drops.

The script status describes the program exit. Each recorded method has status `attempted`, with a new identifier and a fixed kind. This does not establish provider completion, ordering between threads, tool success, cost or replay eligibility. Changing a prompt in isolation requires an explicit request boundary and approved inputs. The workflow needs its own safe execution path for replay.

### Optional local readback

With a disposable ContextPlay service already running on port 8417, use the seeded research workflow as a metadata destination. Substitute your own registered workflow in an application. This command adds observations to that local project.

```sh
base=http://127.0.0.1:8417/v1/projects/studio/platform/workflows/research
python scripts/observe.py --collector "$base/observations" --out sample.json langgraph examples/langgraph/standalone/team.py
run=$(python -c 'import json; print(json.load(open("sample.json"))["run_id"])')
curl -fsS "$base/graphs/$run"
```

Only unauthenticated HTTP endpoints on numeric loopback addresses are accepted by this launcher. A failed upload logs a warning. Use the local JSON for inspection. The graph should show five metadata nodes, no inferred edges and replay disabled.

## Edit the second step

Choose a `chain.py` and follow [the replay guide](replay.md). The separate YAML registration lets you edit the final writer, try both scopes and compare the actual writer inputs. Use the observer for tool and team examples.

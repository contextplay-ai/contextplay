# Edit a running example without changing its source

A tide board says **North Pier low tide at 06:40**. The survey team used to open the gate at low tide. Now they want to close it. Does the edited writer get the right time when it runs inside the graph?

Use [the standalone setup](standalone.md#start-with-langgraph) to install the SDK and LangGraph into `.venv-demo`. These commands use CPython 3.13 and a Rust toolchain supporting the 2024 edition. Run them from the project root. In the examples kit, use `cargo build --locked --target-dir target --manifest-path crates/contextplay-plan/Cargo.toml` in place of the first command.

```sh
cargo build --locked -p contextplay-plan
.venv-demo/bin/python examples/langgraph/standalone/chain.py
.venv-demo/bin/python scripts/replay.py langgraph prompt --compare
.venv-demo/bin/python scripts/replay.py langgraph workflow --compare
```

The plain script prints **Open the survey gate at 06:40.** The edited answer is **Close the survey gate at 06:40.** You can run either scope first. Remove `--compare` to run only the candidate.

| Scope | Input | Trace per arm | Inferences |
| --- | --- | --- | ---: |
| Prompt | `06:40` | writer | 1 |
| Workflow | `North Pier low tide: 06:40.` | root → extract → writer | 2 |

The [app](langgraph/standalone/chain.py) owns the graph, extraction and writing. Its separate [profile](langgraph/standalone/replay.yaml) pins the file and packages, selects the writer and supplies the edit. The planner checks the scope and budget. Each arm starts in a fresh process. The prompt path calls the selected local provider directly. The workflow path builds and runs the real graph. The model responses are deterministic and offline.

## Check a different time

```sh
.venv-demo/bin/python scripts/replay.py langgraph prompt --input '17:25' --edit 'Inspect the gate'
.venv-demo/bin/python scripts/replay.py langgraph workflow --input 'North Pier low tide: 17:25.' --edit 'Inspect the gate'
```

Both candidates should return **Inspect the gate at 17:25.** Compare `arms.candidate.writer_request_sha256` in the two reports. Equal digests mean that the writer received the same binding, text and instruction. The `release` field identifies the unchanged base recipe. The local launcher has no release write operation. A skipped target has no writer digest.

## Use a saved handoff

For synthetic values only, let the workflow save the input it passed to the writer. Use a fresh path. The JSON contains readable data. Keep the receipt separately.

```sh
.venv-demo/bin/python scripts/replay.py langgraph workflow --save handoff.json > run.json
receipt=$(.venv-demo/bin/python -c 'import json; print(json.load(open("run.json"))["saved_sha256"])')
.venv-demo/bin/python scripts/replay.py langgraph prompt --saved handoff.json --sha256 "$receipt" --compare
.venv-demo/bin/python scripts/replay.py langgraph workflow --saved handoff.json --sha256 "$receipt"
```

The file contains the workflow entry and a **reconstructed base request**. Only the candidate ran during the save above. Its actual request digest is `candidate_sha256`. The base combines the observed writer input with the original instruction to support another edit. The digest receipt detects file changes when stored independently. Anyone who controls both the receipt and file can replace both. The one-hour validity window, build identity, input checks and source pin still apply. Delete both local files when finished.

## Choose another app

Use the [package table](standalone.md#pick-one-independent-file) and substitute `python`, `langchain`, `deepagents`, `adk` or `crewai` for `langgraph`. Leave off `--input` to use that app's fixture. Plain Python labels a parcel. ADK and CrewAI prepare an inventory dispatch. Each chain has its own adjacent YAML file and runs alone. The tool and team examples support [observation](standalone.md), which never grants replay access.

For a trusted existing app with this same shape, use `--profile /absolute/path/replay.yaml`. Point it to a reviewed sibling script with three synchronous top-level functions. The root takes the raw input, the first function transforms it and the writer takes the result plus a defaulted `instruction`. Each returns text. Configure their names, inputs, patterns, budget and original instruction in the profile. Check the file with `shasum -a 256 chain.py` before setting the pin. If your app uses different boundaries, start with observation. Arbitrary agent graphs need explicit replay integration.

**Run only reviewed, import-safe, offline scripts.** The launcher restricts common network and process calls and removes inherited credentials. Python code still has the operating system permissions of your account, including filesystem access. The worker provides process separation, not an OS sandbox. Never accept profiles or scripts from an untrusted client.

If an experiment is refused, check CPython 3.12+, the package versions and file digest, the planner path, the input format and the receipt lifetime. A workflow comparison needs a budget of four. A refused or interrupted arm produces no successful report and is never automatically retried.

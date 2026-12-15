# Standalone example parity

The parity suite runs all 24 Python scripts, including the standard-library examples and the LangChain, LangGraph, Deep Agents, Google ADK and CrewAI tracks. Each script is tested once directly and once through the external observer. Each execution starts from a separate fresh copy in a new directory under Python isolated mode. The suite checks that the copies have the same bytes before and after execution.

Install the versions listed in the track guides and install the ContextPlay Python package into the observer environments. Use the separate CrewAI environment when its dependencies require it.

```sh
python3 tests/standalone.py \
  --python /path/to/frameworks/bin/python \
  --crew-python /path/to/crewai/bin/python > standalone-evidence.json
```

With no interpreter flags, the suite uses the interpreter running the test. With just `--python`, both tracks use that interpreter. The direct script needs only its track dependency. The observer also needs ContextPlay and Python 3.12 or newer.

The direct and observed runs must each produce the exact expected result line once. Framework diagnostics may differ. Both processes start without ambient credentials and with native telemetry disabled. The observer runs locally without a collector. The suite checks each report's framework, attempted entry counts, event identity and metadata fields. It rejects unexpected fields and unrestricted values that could contain prompts, tool data or results. Observed entries establish which boundaries were entered. They do not establish provider completion.

On success, stdout contains JSON with lesson names, source digests, output parity and aggregate entry counts. On failure, the command exits nonzero and names the failed lesson and check on stderr without echoing child output.

## Verify collector behavior

After building the root project with `cargo build --locked`, run the following command from the checkout. The first interpreter needs the five non-CrewAI tracks and the second needs CrewAI. Both require the SDK. Running only `node tests/observe.mjs` uses the default project interpreter and checks Python and LangGraph.

```sh
node tests/observe.mjs /path/to/frameworks/bin/python /path/to/crewai/bin/python
```

[The collector test](../tests/observe.mjs) creates a temporary SQLite service on loopback, records each team and restarts the service. It compares persisted events and checks for an unchanged release and audit log, no inferred edges and disabled replay. It also exercises a malformed HTTP reply, a nonzero script exit, duplicate output paths, invalid endpoints, private input and the 128-event cap. See [the observation guide](../examples/standalone.md).

## Verify standalone replay

Build the planner with `cargo build --locked -p contextplay-plan`. Use CPython 3.12 or newer for the [replay test](../tests/replay.py). The default pair is plain Python and LangGraph. Add optional interpreters to cover all six chains.

```sh
.venv/bin/python tests/replay.py --python /path/to/frameworks/bin/python --crew-python /path/to/crewai/bin/python
```

Each chain runs eight experiments, with both scope orders and both explicit and saved inputs. The test compares the final request digest, original recipe, budgets, answers and source bytes. It checks the synthetic reconstructed base separately from the executed candidate. Negative tests include a pre-bound writer, hidden failure, input substitution, duplicate invocation, deadline, cancellation, stale registration and concurrent drafts. See [the user walkthrough](../examples/replay.md).

<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/contextplay-ai/contextplay/main/website/brand/lockup-reverse.svg">
  <img src="https://raw.githubusercontent.com/contextplay-ai/contextplay/main/website/brand/lockup.svg" width="308" alt="ContextPlay">
</picture>

# Change the context. Keep the code.

Edit user prompts, system prompts and instructions at one node or across your AI workflow. Compare outputs, refine the context and release the version you approve without rewriting the workflow.

[Try the demo](https://contextplay-ai.github.io/contextplay/#demo) · [Install](#install-contextplay-010) · [Interactive guide](https://contextplay-ai.github.io/contextplay/docs/) · [Handbook](https://contextplay-ai.github.io/contextplay/docs/handbook/) · [Examples](https://github.com/contextplay-ai/contextplay-examples/blob/main/standalone.md) · [Brand kit](https://contextplay-ai.github.io/contextplay/brand.html)

[![CI](https://github.com/contextplay-ai/contextplay/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/contextplay-ai/contextplay/actions/workflows/ci.yml)
[![License Apache 2.0](https://img.shields.io/badge/license-Apache_2.0-5137a4)](LICENSE)
[![crates.io](https://img.shields.io/crates/v/contextplay?color=5137a4)](https://crates.io/crates/contextplay)
[![PyPI](https://img.shields.io/pypi/v/contextplay?color=5137a4)](https://pypi.org/project/contextplay/)
[![npm](https://img.shields.io/npm/v/contextplay?color=5137a4)](https://www.npmjs.com/package/contextplay)

<img src="https://raw.githubusercontent.com/contextplay-ai/contextplay/main/website/assets/replay.svg" width="720" alt="A writer names the platform and cites the source after an instruction change. Replaying with a newly retrieved note adds mobile support to the answer.">

</div>

## What changed the answer?

A release summary says a feature works offline. Does it work on mobile? Change the writer’s instruction to **name the platform and cite the release note**. With the saved note, the writer can only confirm desktop support. When the full workflow retrieves an updated note, the answer includes mobile too.

| Your question | Where to start |
| --- | --- |
| Did the instruction help? | [Replay a single call](https://contextplay-ai.github.io/contextplay/docs/handbook/replay-one-call.html) with the same inputs for the original and edited prompts. |
| What else changed? | [Test the full workflow](#investigate-an-analysis-step) and inspect which agents ran, what tools returned and how later answers changed. |
| Can we ship it? | [Review the evidence](https://contextplay-ai.github.io/contextplay/docs/handbook/governance.html), evaluate the candidate on held-out cases and promote the approved version. |

Once a workflow exposes its context to ContextPlay, edits are versioned separately from the application. Observation alone records metadata. Replay also needs approved inputs and a way to reconstruct the call.

## Install ContextPlay 0.1.0

Choose the package for your application. The SDKs can compare local functions without a running server or a model key.

| Package | Install | Getting started |
| --- | --- | --- |
| [Python SDK](https://pypi.org/project/contextplay/0.1.0/) | `python -m pip install contextplay==0.1.0` | [Run a prompt comparison](https://github.com/contextplay-ai/contextplay/blob/main/sdk/python/README.md) |
| [Node.js SDK](https://www.npmjs.com/package/contextplay) | `npm install contextplay@0.1.0` | [Try both scopes](https://github.com/contextplay-ai/contextplay/blob/main/sdk/typescript/README.md) |
| [Rust planner](https://crates.io/crates/contextplay-plan) | `cargo add contextplay-plan@=0.1.0` | [Planner and renderer](https://github.com/contextplay-ai/contextplay/tree/main/crates/contextplay-plan) |
| [Studio and CLI](https://crates.io/crates/contextplay) | `cargo install --locked contextplay --version 0.1.0` | Create a local workspace below. |

The Rust CLI installs the `contextplay` command and includes the Studio. Use the planner crate to embed planning in a Rust application.

### Start the installed studio

Use Linux or macOS with a C toolchain, Rust 1.89+ and Python 3.11+. After installing the CLI, create a fresh directory. Run `init` before creating the virtual environment. It only writes into an empty directory.

```sh
unset CONTEXTPLAY_URL CONTEXTPLAY_CONFIG CONTEXTPLAY_TOKEN
mkdir contextplay-demo && cd contextplay-demo
contextplay init
python3 -m venv .venv
.venv/bin/python -m pip install 'contextplay[worker]==0.1.0'
contextplay replay
contextplay replay --mode workflow --compare
contextplay serve
```

The isolated trace contains `title`. The workflow trace contains `outline`, `title` and `layout`. Open [localhost:8417](http://127.0.0.1:8417) to inspect the runs. Keep this version on trusted synthetic workloads. Customer data, untrusted code and paid team releases need separate qualification.

The Cargo release includes the 0.1.0 Studio. Use the [source checkout](#run-locally) to follow the current workbench walkthroughs. The Python and Node.js SDKs remain available at 0.1.0.

## Get the source

```sh
git clone --recurse-submodules https://github.com/contextplay-ai/contextplay.git
cd contextplay
```

Already cloned? After pulling, run `git submodule update --init --recursive` for the pinned handbook, examples and benchmark tools. GitHub's automatic source ZIP omits submodule contents.

## Your first experiment

Try a second example with a standalone LangGraph workflow. The first step extracts a tide time. The second writes instructions for the field team. Change **Open** to **Close** and run either experiment first.

| Run | Model steps executed | Candidate |
| --- | --- | --- |
| This prompt | Writer | Close the survey gate at 06:40. |
| Full workflow | Extract → Writer | Close the survey gate at 06:40. |

The same answer can hide very different work. Inspect each trace to see exactly what ran. Add `--compare` to include the original answer. No recorded history, model key or server is required for this example.

```sh
uv sync --locked --python 3.13
cargo build --locked -p contextplay-plan
.venv/bin/python scripts/replay.py langgraph prompt --edit 'Close the survey gate' --compare
.venv/bin/python scripts/replay.py langgraph workflow --edit 'Close the survey gate' --compare
```

Read the [standalone LangGraph application](https://github.com/contextplay-ai/contextplay-examples/blob/main/langgraph/standalone/chain.py) beside its [replay profile](https://github.com/contextplay-ai/contextplay-examples/blob/main/langgraph/standalone/replay.yaml). The app has no ContextPlay imports. Follow the [walkthrough](https://github.com/contextplay-ai/contextplay-examples/blob/main/replay.md) to change the input, save a synthetic handoff or try a different framework.

## Run locally

Use Rust 1.89 or newer, Python 3.11 or newer, and uv. The standalone replay launcher needs CPython 3.12+. Start from this directory. The first install needs network access for dependencies.

```sh
uv sync --locked
cargo run --locked -- serve
```

Open [ContextPlay on localhost](http://127.0.0.1:8417). No web build, account, model key or database server is required. The server creates a SQLite file in `.contextplay/`. The default settings are in [config.yaml](config.yaml). Paths resolve from the YAML directory.

## Learn with runnable examples

Pick your framework and the kind of app you are building. Each page builds one small app step by step on a real model, then compares an old and a new instruction with ContextPlay. You need your own Anthropic API key, or an OpenAI key for the five frameworks.

| Framework | 1. One prompt | 2. Your documents | 3. One tool | 4. Several tools | 5. A team |
| --- | --- | --- | --- | --- | --- |
| [LangGraph](https://contextplay-ai.github.io/contextplay/docs/handbook/example-langgraph.html) | [Level 1](https://contextplay-ai.github.io/contextplay/docs/handbook/example-langgraph-simple-prompt.html) | [Level 2](https://contextplay-ai.github.io/contextplay/docs/handbook/example-langgraph-rag.html) | [Level 3](https://contextplay-ai.github.io/contextplay/docs/handbook/example-langgraph-one-tool.html) | [Level 4](https://contextplay-ai.github.io/contextplay/docs/handbook/example-langgraph-many-tools.html) | [Level 5](https://contextplay-ai.github.io/contextplay/docs/handbook/example-langgraph-multi-agent.html) |
| [LangChain](https://contextplay-ai.github.io/contextplay/docs/handbook/example-langchain.html) | [Level 1](https://contextplay-ai.github.io/contextplay/docs/handbook/example-langchain-simple-prompt.html) | [Level 2](https://contextplay-ai.github.io/contextplay/docs/handbook/example-langchain-rag.html) | [Level 3](https://contextplay-ai.github.io/contextplay/docs/handbook/example-langchain-one-tool.html) | [Level 4](https://contextplay-ai.github.io/contextplay/docs/handbook/example-langchain-many-tools.html) | [Level 5](https://contextplay-ai.github.io/contextplay/docs/handbook/example-langchain-multi-agent.html) |
| [Deep Agents](https://contextplay-ai.github.io/contextplay/docs/handbook/example-deepagents.html) | [Level 1](https://contextplay-ai.github.io/contextplay/docs/handbook/example-deepagents-simple-prompt.html) | [Level 2](https://contextplay-ai.github.io/contextplay/docs/handbook/example-deepagents-rag.html) | [Level 3](https://contextplay-ai.github.io/contextplay/docs/handbook/example-deepagents-one-tool.html) | [Level 4](https://contextplay-ai.github.io/contextplay/docs/handbook/example-deepagents-many-tools.html) | [Level 5](https://contextplay-ai.github.io/contextplay/docs/handbook/example-deepagents-multi-agent.html) |
| [Google ADK](https://contextplay-ai.github.io/contextplay/docs/handbook/example-adk.html) | [Level 1](https://contextplay-ai.github.io/contextplay/docs/handbook/example-adk-simple-prompt.html) | [Level 2](https://contextplay-ai.github.io/contextplay/docs/handbook/example-adk-rag.html) | [Level 3](https://contextplay-ai.github.io/contextplay/docs/handbook/example-adk-one-tool.html) | [Level 4](https://contextplay-ai.github.io/contextplay/docs/handbook/example-adk-many-tools.html) | [Level 5](https://contextplay-ai.github.io/contextplay/docs/handbook/example-adk-multi-agent.html) |
| [CrewAI](https://contextplay-ai.github.io/contextplay/docs/handbook/example-crewai.html) | [Level 1](https://contextplay-ai.github.io/contextplay/docs/handbook/example-crewai-simple-prompt.html) | [Level 2](https://contextplay-ai.github.io/contextplay/docs/handbook/example-crewai-rag.html) | [Level 3](https://contextplay-ai.github.io/contextplay/docs/handbook/example-crewai-one-tool.html) | [Level 4](https://contextplay-ai.github.io/contextplay/docs/handbook/example-crewai-many-tools.html) | [Level 5](https://contextplay-ai.github.io/contextplay/docs/handbook/example-crewai-multi-agent.html) |
| [Plain Python](https://contextplay-ai.github.io/contextplay/docs/handbook/example-python.html) | [Level 1](https://contextplay-ai.github.io/contextplay/docs/handbook/example-python-simple-prompt.html) | [Level 2](https://contextplay-ai.github.io/contextplay/docs/handbook/example-python-rag.html) | [Level 3](https://contextplay-ai.github.io/contextplay/docs/handbook/example-python-one-tool.html) | [Level 4](https://contextplay-ai.github.io/contextplay/docs/handbook/example-python-many-tools.html) | [Level 5](https://contextplay-ai.github.io/contextplay/docs/handbook/example-python-multi-agent.html) |
| [Node.js](https://contextplay-ai.github.io/contextplay/docs/handbook/example-node.html) | [Level 1](https://contextplay-ai.github.io/contextplay/docs/handbook/example-node-simple-prompt.html) | [Level 2](https://contextplay-ai.github.io/contextplay/docs/handbook/example-node-rag.html) | [Level 3](https://contextplay-ai.github.io/contextplay/docs/handbook/example-node-one-tool.html) | [Level 4](https://contextplay-ai.github.io/contextplay/docs/handbook/example-node-many-tools.html) | [Level 5](https://contextplay-ai.github.io/contextplay/docs/handbook/example-node-multi-agent.html) |

For an existing application, [install only the SDK and adapters you use](https://github.com/contextplay-ai/contextplay-docs/blob/main/python-install.md). The base Python wheel works without a graph framework. See the [experiment isolation contract](https://github.com/contextplay-ai/contextplay-docs/blob/main/experiment-isolation.md) for callback and comparison behavior.

### Without a key

These [24 independent scripts](https://github.com/contextplay-ai/contextplay-examples/blob/main/standalone.md) use scripted models and synthetic data. Each runs as an ordinary Python or framework application. After installing the SDK, add observation by changing the command only. With the default project environment on CPython 3.12 or newer, try both runs.

```sh
.venv/bin/python examples/langgraph/standalone/team.py
.venv/bin/python scripts/observe.py langgraph examples/langgraph/standalone/team.py
```

The answer is identical. The observer records the graph, three model entries and one tool entry. See the [separate folder for each framework](https://github.com/contextplay-ai/contextplay-examples/blob/main/README.md) and [isolated-file checks](https://github.com/contextplay-ai/contextplay-docs/blob/main/standalone-tests.md).

### Optional museum replay lab

Explore [24 instrumented examples](https://github.com/contextplay-ai/contextplay-examples/blob/main/README.md#optional-lab-for-prompt-editing-and-replay). Start with the [Python SDK](https://github.com/contextplay-ai/contextplay-examples/blob/main/python/quickstart.py), then choose [LangGraph](https://github.com/contextplay-ai/contextplay-examples/blob/main/langgraph/README.md), [LangChain](https://github.com/contextplay-ai/contextplay-examples/blob/main/langchain/README.md), [Deep Agents](https://github.com/contextplay-ai/contextplay-examples/blob/main/deepagents/README.md), [Google ADK](https://github.com/contextplay-ai/contextplay-examples/blob/main/adk/README.md) or [CrewAI](https://github.com/contextplay-ai/contextplay-examples/blob/main/crewai/README.md). The lessons use real framework execution with synthetic responses. They run independently of the studio server.

```sh
uv sync --locked
.venv/bin/python -m examples.python.quickstart
.venv/bin/python -m examples.runner langgraph team --scope prompt --compare
.venv/bin/python -m examples.runner langgraph team --scope workflow --compare
```

The same edit reaches the writer in both runs. Only the full team reads the exhibit catalog and stages a message.

Run `.venv/bin/python -m examples.matrix langgraph --exercise` to check each lesson against your installed framework. The [compatibility table](https://github.com/contextplay-ai/contextplay-examples/blob/main/STARTUP.md) shows which versions passed, which workflows were blocked and how to use the [Python startup checks](https://github.com/contextplay-ai/contextplay-docs/blob/main/adapter-startup.md) in your application.

For applications written in [Go](https://github.com/contextplay-ai/contextplay-examples/blob/main/go/README.md) or [Java](https://github.com/contextplay-ai/contextplay-examples/blob/main/jvm/README.md), follow the four additional museum lessons in each language. They show how to observe your own callbacks and provider attempts without sending data. See the [package and team guide](https://github.com/contextplay-ai/contextplay-docs/blob/main/remote-clients.md) for explicit export.

## Investigate an analysis step

In the source workbench, open **Playground** and use **Try an example edit** on the Research assistant’s **Analysis** prompt. Choose **Compare prompts**, review the plan and run it. Read **Before** and **After**, then choose **Test full workflow** to see how the edit propagates. The [workbench guide](https://github.com/contextplay-ai/contextplay-docs/blob/main/platform-workbench.md) covers saved and direct inputs for isolated runs.

| Scope | What executes for this example | Calls per arm |
| --- | --- | ---: |
| Prompt | Analyze once | 1 |
| Agent | Analyze, then verify | 2 |
| Downstream | Analysis, Writing and Editing | 4 |
| Workflow | Both branches feeding Analysis and all descendants | 8 |

Explore the [workflow manifest](workflows/research.yaml), [runtime guide](https://github.com/contextplay-ai/contextplay-docs/blob/main/runtime.md) and [CLI walkthrough](https://github.com/contextplay-ai/contextplay-docs/blob/main/platform-cli.md). Run a matrix over a development dataset, optionally rerank with a selection split and evaluate the frozen winner once on the holdout. Promotion requires separate review. The service never sends a slide or research report to an external recipient.

## Try the slide experiment

In [Slides Studio](http://127.0.0.1:8417/slides.html), choose **Try a shorter title**, then **Compare titles**. Review and execute the plan to compare the original with “Keyboard shortcuts for beginners.” Choose **Test full workflow** to generate an outline and title from the brief and measure layout. The [Slides Studio guide](https://github.com/contextplay-ai/contextplay-docs/blob/main/workbench.md) covers direct inputs, saving a draft and evaluating on holdout cases.

The offline profile recognizes three instructions. Layout uses a character-count heuristic. For free-form instructions with an installed local model, see the [Ollama profile](https://github.com/contextplay-ai/contextplay-docs/blob/main/adapters.md#opt-in-local-model-experiment).

## Use the same engine from a terminal

```sh
target/debug/contextplay platform show
target/debug/contextplay platform show research branches
target/debug/contextplay platform --help
# Slides Studio compatibility commands
target/debug/contextplay replay --dry-run
target/debug/contextplay replay
target/debug/contextplay replay --mode workflow --compare
echo '{"topic":"Colors","audience":"artists"}' | target/debug/contextplay replay --inputs -
target/debug/contextplay search
target/debug/contextplay evaluate --compare --check
```

## Verify

Use Node 24 or newer for the kit’s TypeScript examples. Install npm and PostgreSQL 15 or newer with `initdb`, `pg_ctl`, `psql`, `pg_dump` and `pg_restore` on PATH. Use an unprivileged account. The tests create temporary clusters with private sockets. They do not use a running database.

```sh
uv sync --locked
npm ci --prefix sdk/typescript
scripts/verify.sh
```

[The verification script](scripts/verify.sh) builds the Rust workspace and runs the Rust, Python, TypeScript, CLI, worker signature, documentation, repository policy and PostgreSQL suites. It exercises both orderings with an empty history, a provider timeout, durable dispatch accounting, a withdrawn source grant, simultaneous tenants, signing key changes, weighted queue admission, forced worker exits on either side of commit and deletion checks during restore. Optional framework dependencies are covered in the [integration test guide](https://github.com/contextplay-ai/contextplay-docs/blob/main/integrations.md).

Run `.venv/bin/python tests/kit-api.py --two-scope` after the locked Rust build to exercise two synthetic tenants on one service. They reuse request keys and run prompt and workflow scopes in opposite orders. The test compares canonical inference requests, checks that only the workflow executes the deterministic layout read, and verifies that timeout and grant withdrawal leave run history and release state intact.

For a larger local check, add the following switches together or individually.

```sh
scripts/verify.sh --native --packages --compose --browsers --remote
```

* `--handoff` adds the independent appendix checks for maintainers with the [original design materials](https://github.com/contextplay-ai/contextplay-docs/blob/main/sources.md). The regular build uses [public contracts](https://github.com/contextplay-ai/contextplay-docs/blob/main/kit-public.md).
* `--remote` verifies the [Go and Java clients](https://github.com/contextplay-ai/contextplay-docs/blob/main/remote-clients.md). Install Go 1.22 or later with race detection and a C compiler, plus JDK 25 or later. The tests use loopback and disposable PostgreSQL data.
* `--native` builds and exercises the Python and Node native planner and renderer bindings and installs their [optional packages](https://github.com/contextplay-ai/contextplay-docs/blob/main/native-packages.md) in disposable environments on compatible glibc Linux x86-64 and macOS arm64 hosts.
* `--packages` builds the Python wheel and npm archive, verifies a disposable signed distribution, tests authenticated socket clients, installs the SDKs in a temporary directory and checks the slide fixture and shared planner and renderer cases.
* `--compose` validates the private pilot configuration and checks the recovery logic without starting containers. On a local Linux Docker engine, run `.venv/bin/python deploy/drill.py` for [two disposable recovery trials](https://github.com/contextplay-ai/contextplay-docs/blob/main/deployment.md#automated-local-drill) with real queues, signed workers, backup and restore.
* `--browsers` exercises the UI with Chromium and WebKit and checks the team UI against PostgreSQL. Install Python Playwright, cryptography 40 or newer and both browsers first. The [organization sign-in test](https://github.com/contextplay-ai/contextplay-docs/blob/main/identity-browser-tests.md) uses an ephemeral issuer on loopback. Set `PLAYWRIGHT_PYTHON` if its interpreter differs from `python3`.

For Rust changes, run `cargo fmt --all -- --check` and `cargo clippy --locked --workspace --all-targets -- -D warnings`.

## Repository map

| Path | Start here when you want to… |
| --- | --- |
| [website](website/) | Build the website and interactive docs for local preview |
| [docs](https://contextplay-ai.github.io/contextplay/docs/handbook/) | Follow a learning path or look up a contract |
| [examples](https://github.com/contextplay-ai/contextplay-examples/blob/main/README.md) | Run a single file, then try a tool or a multi-agent team |
| [src](src/) and [crates](crates/) | Inspect the Rust application and deterministic planner |
| [sdk](sdk/) and [bindings](bindings/) | Integrate Python, TypeScript, Go or JVM apps |
| [web](web/) and [workflows](workflows/) | Explore the studio and research workflow |
| [contracts](contracts/) and [tests](tests/) | Check schemas, parity and end-to-end behavior |
| [ops](ops/RUNBOOK.md) and [deploy](deploy/) | Review branch rules, package a build or rehearse recovery |

See [what changed](CHANGELOG.md), the [platform design](https://github.com/contextplay-ai/contextplay-docs/blob/main/platform-architecture.md), [local verification](https://github.com/contextplay-ai/contextplay-docs/blob/main/verification.md) and [independent review](https://github.com/contextplay-ai/contextplay-docs/blob/main/acceptance-review.md) for coverage and open issues. The default workspace runs synthetic examples locally. The authenticated team service is a pilot. Production capacity and model quality need separate testing.

## License

[Apache License 2.0](LICENSE) · [Notices](NOTICE)

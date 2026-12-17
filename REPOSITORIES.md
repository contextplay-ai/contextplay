# ContextPlay repositories

Start in [contextplay](https://github.com/contextplay-ai/contextplay) to build the platform or change an SDK. Use `git clone --recurse-submodules https://github.com/contextplay-ai/contextplay.git` for the full source tree. See the [website](https://contextplay-ai.github.io/contextplay/), [interactive docs](https://contextplay-ai.github.io/contextplay/docs/) and [handbook](https://contextplay-ai.github.io/contextplay/docs/handbook/).

| I want to… | Start here |
| --- | --- |
| Edit one model call, compare runs or try the local studio | [Core quick start](README.md) |
| Read the handbook or explore the interactive guide | [contextplay-docs](https://github.com/contextplay-ai/contextplay-docs) |
| Copy an independent prompt, chain, tool or team workflow | [contextplay-examples](https://github.com/contextplay-ai/contextplay-examples) |
| Follow a guided experiment from input to comparison | [contextplay-tutorials](https://github.com/contextplay-ai/contextplay-tutorials) |
| Measure local capacity on disposable data | [contextplay-bench](https://github.com/contextplay-ai/contextplay-bench) |
| Find community guidance and issue templates | [.github](https://github.com/contextplay-ai/.github) |

## Keep changes in sync

Core owns the engine, SDKs, fixtures, API contracts, website, release notes and measurement drivers. Git pins four public repositories at `docs/`, `examples/`, `tools/` (bench) and `tutorials/`. The website build publishes the pinned tutorials as the Learn section at `learn/`. After pulling core, run `git submodule update --init --recursive`. Verify each checkout with `git submodule status`.

Change a companion in its own repository first. After its PR merges, fetch and check out that reviewed commit inside the submodule, then stage just the updated path in core. For example, run `git -C docs fetch origin main`, `git -C docs switch --detach FETCH_HEAD` and `git add docs`. Verify the diff with `git diff --cached --submodule=log`. [Website builds](website/README.md) use the exact reviewed docs pin.

When updating a companion, select a reviewed core commit, refresh its pinned files and links together, and run the companion checks. Keep the single-file examples independent of shared application code. A new tutorial or benchmark methodology can start in its own repository. Promote a behavior into the engine only with a regression test and a handbook update.

## Operational boundaries

Managed hosting and organization-specific extensions have separate private workspaces. The public build has no dependency on them. Keep customer configurations, access credentials, captured payloads, infrastructure state and approval material out of source control.

See [repository operations](ops/RUNBOOK.md) for release artifacts, review requirements and recovery procedures.

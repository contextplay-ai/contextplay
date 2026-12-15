# ContextPlay repositories

Start in [contextplay](https://github.com/contextplay-ai/contextplay) to build the platform or change an SDK. A regular clone contains the source, documentation, fixtures and examples required for verification. You can run the full suite without cloning any companion repository.

| I want to… | Start here |
| --- | --- |
| Edit one model call, compare runs or try the local studio | [Core quick start](README.md) |
| Read the handbook or explore the interactive guide | [contextplay-docs](https://github.com/contextplay-ai/contextplay-docs) |
| Copy an independent prompt, chain, tool or team workflow | [contextplay-examples](https://github.com/contextplay-ai/contextplay-examples) |
| Follow a guided experiment from input to comparison | [contextplay-tutorials](https://github.com/contextplay-ai/contextplay-tutorials) |
| Measure local capacity on disposable data | [contextplay-bench](https://github.com/contextplay-ai/contextplay-bench) |
| Find community guidance and issue templates | [.github](https://github.com/contextplay-ai/.github) |

## Keep changes in sync

Core owns the engine, SDKs, fixtures, API contracts, handbook, example applications and measurement drivers. Change those files here first. The companion repositories package focused entry points for readers and learners. Their revision pins identify which core commit they describe.

When updating a companion, select a reviewed core commit, refresh its pinned files and links together, and run the companion checks. Keep the single-file examples independent of shared application code. A new tutorial or benchmark methodology can start in its own repository. Promote a behavior into the engine only with a regression test and a handbook update.

## Operational boundaries

Managed hosting and organization-specific extensions have separate private workspaces. The public build has no dependency on them. Keep customer configurations, access credentials, captured payloads, infrastructure state and approval material out of source control.

See [repository operations](ops/RUNBOOK.md) for release artifacts, review requirements and recovery procedures.

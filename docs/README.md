# ContextPlay handbook

[Interactive walkthrough](../site/README.md) · [Start the studio](../README.md#run-locally) · [Example library](../examples/standalone.md) · [Operations](../ops/RUNBOOK.md)

## Learn by doing

| Chapter | What you will do | How to check your work |
| --- | --- | --- |
| 1. [Watch a workflow](../examples/standalone.md) | Add an external observer to one unchanged Python file | Match the answer and count model and tool entries |
| 2. [Edit the writer](../examples/replay.md) | Try the same change from two starting points | Compare the writer request hashes and the executed steps |
| 3. [Inspect a real graph](platform-workbench.md) | Open the research workflow and inspect Analysis | Find the first changed call and any downstream effects |
| 4. [Compare candidates](campaign.md) | Search development cases and evaluate a frozen winner | Inspect failures and the held-out results |
| 5. [Review a change](governance.md) | Trace an approval through a release | Verify scope, generation and rollback history |
| 6. [Operate a pilot](deployment.md) | Exercise the team service with disposable state | Rehearse restore before handling sensitive data |

## Understand the system

A request contains the context for one call. A workflow decides which calls run and how outputs connect them. [Rendering](render-core.md) prepares a request, [planning](planner.md) chooses the allowed operation and [tracing](traces.md) records what happened. A trace can be useful even when its contents are insufficient for replay.

```mermaid
flowchart LR
    D[One draft] --> P[Planner]
    P --> I[Approved writer input]
    P --> R[Workflow entry]
    R --> E[Extract]
    E --> W[Writer]
    I --> W
    W --> C[Compare evidence]
```

Read the [platform architecture](platform-architecture.md) for the design, the [acceptance review](acceptance-review.md) for open limits and the [test guide](verification.md) for reproduction steps.

## Install and upgrade

Start with [Python extras](python-install.md) or the [native packages](native-packages.md). Check the [SDK callback contract](experiment-isolation.md) before connecting your workflow. Read the [changelog](changelog.md) for worker migration and previously issued plan previews.

## Maintain the project

Use [repository operations](../ops/RUNBOOK.md) for branch policy and release checks, [CI](ci.md) for the individual test suites, [public contracts](kit-public.md) for the clients and [source provenance](sources.md) for historical material.

## Guides

| Guide | Contents |
| --- | --- |
| [Worker autoscaling](autoscaling.md) | Run bounded local pools, inspect scoped leases and drain safely before changing project limits. |
| [Team service objectives](objectives.md) | Inspect registry latency and error budgets, capture intake, queue delays and signed release acknowledgements in Operations. |
| [Team capture limits](collector.md) | Split the collector from the API, enforce shared quotas, inspect storage and rehearse recovery. |
| [Release governance](governance.md) | Assign review duties, approve bounded edits, monitor promotion, handle incidents and verify signed checkpoints |
| [Organization sign-in](federation.md) | Configure an optional team issuer, provision people and workloads, rotate trust and require fresh authentication |
| [Registered request rendering](render-core.md) | Render approved inputs, verify tool turns and inspect retained and dropped content |
| [Restricted hosts](restricted-host.md) | Verify signed packages and serve pure planning and rendering over a private Unix socket. |
| [Rust planning and bindings](planner.md) | Scope, expected slot hashes, rejection codes and host conformance |
| [Platform API](platform-api.md) and [CLI](platform-cli.md) | Registration, immutable versions, Git import, comparisons, optimization and releases |
| [General playground](platform-workbench.md) | Edit a call, inspect assembly, branch, evaluate and release from the browser |
| [Framework integrations](integrations.md) | Native observation hooks, discovery, correlation and compatibility |
| [Review a shared prompt](components.md) | Use Versions → Shared components to inspect consumers, review the diff and save one branch. An offline example is available. |
| [Run a customer worker](customer.md) | Signed outbound jobs, private inputs and three-profile offline verification |
| [Queue a reviewed preview](kit-api.md) | Same-edit prompt and workflow jobs, resumable status, signed index and conditional transitions |
| [Go and JVM clients](remote-clients.md) | Local observation, packaged SDKs, scoped credentials, job cancellation and shared conformance checks |
| [Python and TypeScript delivery](platform-sdk.md) | Signature verification, local rendering, cohort scope and revocable run leases |
| [Stream traces](traces.md) | Collect metadata, find missing fragments and inspect earlier revisions across Python and Node |
| [Capture pipeline](capture.md) | Metadata policy, overload behavior, mandatory delivery and reproducible SDK benchmarks |
| [Slides design](architecture.md) and [independent slides review](review.md) | Scope, trade-offs, verification and open limits of the original example |
| [Slides workbench](workbench.md) | Inputs, source links, previews, results and release controls |
| [Slides execution](engine.md) | Local engine, workflow boundaries and release gate |
| [CLI and API](api.md) | Reproducible experiments, cases and version operations |
| [Runtime adapters](adapters.md) | SDKs, signed run pins, capture policy and local inference |
| [PostgreSQL accounting](dispatch-postgres.md) | Independent campaign storage, policy pins and recovery after a stale restore |
| [Shared dispatch quotas](dispatch-quotas.md) | Scope limits for requests, tokens, bytes and unresolved provider calls across campaigns |
| [Metered local experiments](dispatch.md) | Per-call limits, stable retries, uncertain outcomes and signed reconciliation |
| [Offline worker admission](worker-supply.md) | Sign and review a staged Python installation, bind queued work and revoke a build |
| [Operations](operations.md) | Retention, backup and recovery checks |
| [Native forks](native-forks.md) and [replay capture](replay-capture.md) | Trusted application runs and recoverable inputs |
| [Campaigns](campaign.md) | Evaluation and optimization evidence |
| [Queued study recovery](study-storage.md) | Encrypted evaluation pages, progress counters, crash recovery and cancellation |
| [Private installation](deployment.md) | Compose profile, build verification and operating limits |
| [Team data keys](team-keys.md) | Provision a scoped envelope, rotate wrapping keys and recover encrypted state |
| [Signing keys](signing.md) | Named signers, trust changes and emergency retirement |
| [Team pilot](team.md) | PostgreSQL, encrypted snapshots, approvals, jobs and rollback |

Use synthetic data during development. The default setup runs locally with deterministic fixtures. The authenticated team service is a small-project pilot. Its operational limits are documented in the team guide. A passing fixture test cannot establish production model quality or production capacity.

### Team registry reads under capture load

The [storage guide](registry-storage.md) describes the encrypted workflow copies, their independent budget and the limits of a successful read during an outage. Reproduce the [two-replica checks](registry-tests.md) and [single-host load measurements](collector-load.md) with disposable data.

### Regional placement pilot

Use the [operator guide](placement.md) for signed workspace routes, the CLI and single-writer transfer within one region. The [test guide](placement-tests.md) covers lease expiry, frozen recovery and cross-tenant checks. Keep the [cell loss drill](placement-load.md) separate from the main suite.

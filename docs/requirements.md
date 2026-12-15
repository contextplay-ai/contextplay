# ContextPlay requirements and acceptance

This audit records the **starting point before the general platform work** and defines the tests for closing each gap. “Baseline” means the slide implementation reviewed in [the earlier review](review.md) and its SDK and team pilot. The final column in each table is a requirement, never a claim that a test passed. Use [the design](platform-architecture.md) for responsibilities, [the API guide](api.md) for supported operations and [the root verification instructions](../README.md#verify) for the current test targets.

The sources are the expanded platform goal (sections 1–4), the [replacement proposal](sources.md) and the [companion archive](sources.md). [Source checksums](sources.md) identify the active copies. Keep them unchanged. The companion is an independent oracle. Its test results alone cannot certify the service.

## Goal §1 · Editable context

For each test, save the original request, use the same initial inputs in both arms, inspect the rendered diff and reload the saved version. Check the source and order of **consumed** values, the actual inference input, the output and the usage delta. Assert that unrelated slots and the active channel remain unchanged. Reject an invalid edit before model work.

| ID | Field | Baseline | Acceptance case |
| --- | --- | --- | --- |
| C01 | System prompt | Three registered slide instructions | Rewrite Analysis alone. Check that a neighbor sharing the original text stays unchanged. |
| C02 | User prompt | Fixed title renderer | Change a typed template and supply a variable containing template syntax. Preserve the variable literally. Reject missing required values. |
| C03 | Few-shot examples | Absent | Add, reorder and remove example pairs. Verify role order and independent source IDs after each change. |
| C04 | Retrieval | No document pool | Substitute document and chunk versions. Vary selection count and ranking. Show candidates, chosen chunks, ranks and truncation. Reject reranking from winners alone. |
| C05 | Memory | No configurable memory reads | Include, exclude and substitute a versioned key. Prove a second session sees no substituted data. |
| C06 | Tool definitions | No live slide tools | Change a description and argument schema. Verify tool choice and call IDs. Return proposals only in call mode. Block unverified hosted actions. |
| C07 | Conversation history | Absent | Change previous messages, preserve roles and order, validate tool references and show precisely what the budget drops. |
| C08 | Model and parameters | Scripted service and separate optional loopback profile | Compare two permitted profiles and sampling settings. Record requested and observed identity. Reject unsupported conversions, disallowed destinations and over-budget calls. |
| C09 | Upstream outputs | Explicit title topic and outline read | Substitute Research output for isolated Analysis. Demonstrate propagation to Writing and Editing. A fresh unmodified workflow must recompute Research. |
| C10 | Output schema | Fixed text | Change the structured contract, validate actual output, surface malformed output and exclude failures from positive evidence. Protect locked contracts during optimization. |
| C11 | Context window | Character bounds on slide inputs | Vary allocation and truncation order. Account for reserved output. Report estimated versus measured token counts, dropped sources and infeasible limits. |

## Goal §§2–4 · Product journeys

Use a synthetic research query with four named agents in order, Research, Analysis, Writing and Editing. Select Analysis and change one instruction. Reuse the same draft for all six actions below. Use a multi-turn Analysis case to distinguish its complete behavior from a prompt. A second, unrelated workflow with different node names must require no changes to the engine or browser.

| ID | Concept and action | Baseline | Required observable result |
| --- | --- | --- | --- |
| X01 | Execution · Run prompt | Title only | Exactly one Analysis call from supplied or saved inputs. Zero graph starts, tool executions and downstream effects. |
| X02 | Execution · Run agent | Registered title node | Complete Analysis within its declared boundary, including permitted turns and local parsing. No Research, Writing or Editing. |
| X03 | Execution · Run downstream | Title plus layout | Fork pre-Analysis state, run Analysis and reachable descendants. Show frozen upstream provenance. Reject reuse at a join when read versions diverge. |
| X04 | Execution · Run workflow | Registered slides graph | Start with query in a fresh session, compute all visited agents and report final output. Reapply the edit on repeats. A skipped target cannot earn credit. |
| E01 | Evaluation · Run experiment | Fixed slide grid | Cross multiple prompts, models and context options with dataset cases and repeats. Prove unique trial counts, paired comparison, failure retention, budget enforcement and persistence. |
| O01 | Optimization · Optimize | Four slide candidates | Vary quality, latency, token and cost objectives. Demonstrate a different ranking, hard-constraint rejection and a reviewable proposal with no release side effect. |
| C12 | Context · Discover | Registered slide graph | Discover agents, dependencies and model calls from a supported runtime. Distinguish declared graph, observed path and missing child coverage. |
| C13 | Context · Inspect and edit | Title source labels | Navigate from an invocation to ordered request parts and their sources. Try a temporary input and a reusable rule independently. Show blockers and a fresh preview. |
| V01 | Versioning · Branch | Slide drafts and revisions | Fork two independent heads. Persist updates across restart. Reject a stale writer and surface conflicting edits to one slot. |
| V02 | Versioning · Diff | Request diff and first changed slide step | Compare instructions, variables, documents, reads, usage, intermediate and final output. Separate recorded output from a fresh baseline. |
| D01 | Deployment · Govern | Staging and production pilot for slides | Approve the exact tested manifest, promote across environments, resolve a run pin, race two writers and roll back. An in-flight pin remains stable. |

## Proposal coverage by page

The page numbers refer to the printed page in the December PDF. Each row identifies the closest existing implementation and what a broader release must still demonstrate.

| Page | Baseline evidence | Additional acceptance or gap |
| --- | --- | --- |
| 01 · Decision | [Slide engine](../src/replay.rs) supports direct inputs and saved calls | Demonstrate independent choices of edit, scope, input and save action with no prior trace, hosted account or application restructuring. |
| 02 · Example | [CLI regression](../tests/cli.mjs) and [slide design](architecture.md) | Retain the exact companion outcomes below and distinguish one-off values from reusable selection rules. |
| 03 · Adoption | [SDK wrappers](adapters.md) and managed pins | Observe before binding. Import and export trace IDs, cases, prompt text and version links. Reject dual publishing authorities. Measure three teams' time to trustworthy diff, app edits, recovery and regression-test conversion. |
| 04 · Boundaries | [Local store](../src/store.rs) and [team pilot](team.md) | Demonstrate background refresh and outbox invalidation after commit, collector outage behavior, authorized fixtures on a customer-hosted worker and no dependency on a management RPC per inference. |
| 05 · Adapters | Python and TypeScript wrappers, registered slide graph | Complete the capability tests below. Correlate framework and transport observations exactly once, preserving ambiguous events and separate retries. |
| 06 · Capture | [Python capture](../sdk/python/contextplay/capture.py) and [TypeScript SDK](../sdk/typescript/src/index.ts) | Preserve provider-native and normalized detail under policy. Test exact, transformed, incomplete and opaque inputs, expired references, substitutions and separate permission for approximations. Never export authorization headers. |
| 07 · Semantics | [Engine tests](../tests/engine.rs) cover slide scopes and reconstruction | Verify C01–C11 and X01–X04. Change one canonical tool argument and expect a fixture miss. Check occurrence, identity, schema and scope. No live fallback. Exercise loops, parallel siblings, budgets and staged writes. |
| 08 · Scope | [Registered worker](../sdk/python/contextplay/worker.py) supports repeated and skipped target | Prove independent candidate-only runs, optional matched comparison, scoped overrides through handoffs, ambiguous target rejection, human pause and first divergence including actions and usage. |
| 09 · Versions | [Core](../src/core.rs) hashes a slide bundle | Lock nested references, compatible builds and renderer. Reject cycles, duplicate slots, missing inputs and ambiguous promotion. Test Git import, reverse dependencies and three-way merge by slot. |
| 10 · Developer experience | [CLI](../src/main.rs) shares [HTTP routes](../src/api.rs) | Complete discovery through case capture, draft, preview, paired run and CI verdict. Show changed fields, fidelity, provider, effects and maximum cost. Return stable errors and actionable fixture guidance. |
| 11 · Portability | [Shared fixture](../sdk/fixtures/slides.json) and local SDK rendering | Verify canonical identity, null versus absent, Unicode, ordering, arrays, tool IDs, extensions, cancellation and signed cross-process scope. Measure cold start, copying and serialization before deciding on PyO3, Node-API or sidecar packaging. |
| 12 · Evaluation | Development grid, fixed holdout and deterministic checks | Meet E01 and O01. Separate development, selection and holdout. Check negative cases, grouped splits, paired uncertainty and rare slices. Validate human calibration before judge use. A proposer plugin must respect edit and budget limits. |
| 13 · Release | [Team tests](../tests/team.mjs) cover approvals, stale staging and races | Bind signed evidence to every material input and reviewer. Reject changed policy, build, generation, dataset or expiry. Test stable cohorts, minimum samples, concurrent control, stop conditions, emergency revocation and rollback. |
| 14 · Persistence | [PostgreSQL schema](../src/team/schema.sql) coordinates project snapshots and jobs | Test scoped references, immutable dependency edges, event deduplication, stream sequencing, fenced trials, receipts, ETag/If-Match, trace IDs, cursor history, progress streaming and deletion lineage. |
| 15 · Capacity | [Leased jobs](../src/team/jobs.rs) for synthetic work | Complete the load tests below, including slow consumers, fair quotas, bounded retries and reconciliation of ambiguous provider attempts. |
| 16 · Isolation | [Encrypted storage](../src/team/storage.rs) and authenticated pilot | Separate metadata, payload, replay, labeling, approval and publication rights. Recheck source grants, region and egress. Test stale grants, deleted fixtures, derived evidence invalidation, cache isolation, signed sandboxes and recovery. |
| 17 · Delivery | [Browser regression](../web/tests/browser.py), CLI, runtime and team tests | Verify all six milestone exits below. Measure eligible failures reproduced, first useful diff time and fraction requiring custom capture before claiming adoption. |
| 18 · Sources | [Active archive and proposal](sources.md) | Record adapter versions and exact capabilities with test evidence. Vendor documentation and the scripted companion establish design intent only. |

## Adapter acceptance

Publish the language, package version, provider, call type, actual boundary and tested operations for each adapter. Run the same discovery and replay eligibility checks on concurrent runs. An offline imported event tests translation. Native hook installation and provider fidelity need their own evidence.

| Target | Required positive and negative tests |
| --- | --- |
| Plain Python and TypeScript | Preserve native streaming, errors and cancellation. Verify local pinning and bounded capture. A bare HTTP payload cannot establish template ownership or hidden reads. |
| LangGraph | Correlate path, task and checkpoint. Run a registered node directly and fork disposable state. Verify no writes to the original namespace. |
| LangChain | Associate model and tool middleware with the same agent turn. Detect a later mutation at the observed provider boundary. |
| Google ADK | Preserve invocation, agent, event and session. Distinguish a short-circuit callback from actual inference. |
| CrewAI | Track crew, task, agent, iteration and retries. Check hook ordering, mutable messages and global registration isolation. |
| Deep Agents | Exercise nested tasks and isolated child middleware. Report missing instrumentation and capture only approved file and memory reads. |
| OpenTelemetry | Import spans with partial fields. Keep ambiguous correlations separate and block unsupported edits. |

## Acceptance checkpoints

1. **Independent runs.** Use the supplied slide brief and audience. A prompt emits only “Keyboard shortcuts for beginners”. A paired workflow independently runs outline, title and layout in each arm. The 60-character original wraps. The 32-character draft fits at 36. Omitting the audience preserves the original instruction when that is the only edit. Run the companion's 17 Python tests and TypeScript parity check from a disposable extraction.
2. **Portability.** Compare the recorded request and digest across Rust, Python and TypeScript. Repeat with direct input, an unrelated application, altered source hash, concurrent edits and incomplete capture. Verify that no candidate mutates the original pin.
3. **Regression suite.** Reject a shorter title that loses its audience. Score topic, audience and layout separately on development and held-out cases. A character threshold gives no evidence of actual typography. Real placement requires target fonts and layouts.
4. **Team releases.** Restart between writes. Race two promotions, retry one idempotently, change policy, expire a review, lose the registry and attempt cross-tenant reads. Verify audit, outbox and restoration of a compatible approved release.
5. **Adapters.** Run the adapter matrix, strict tool divergence, interrupted stream and concurrent child tests. Confirm zero credentials and production writes in replay workers.
6. **Workbench and search.** At 320, 768 and 1440 CSS pixels, navigate the graph, edit a field, preview, change the selection during a request, compare, propose, review and roll back in a disposable workspace. Check stale responses, keyboard access, overflow and denial of forbidden actions through both CLI and browser.

### Capacity test design

The proposal gives **targets**, with no measured production throughput. At 200 starts/s and eight calls each, feed 1,600 events/s. At 1 KB metadata per call and 5% sampling of 20 KB bodies, each stream contributes 138.24 GB/day. Together that is 8.2944 TB over 30 days before indexes, backups, compression and replication. Repeat at 3,200 events/s. Measure warm 20 KB added SDK latency against the proposed p95 below 2 ms. Report drops, memory, queue age, late-error sampling coverage and outage recovery. Test abandoned uploads and missing or corrupt bodies.

A separate replay campaign spans 10,000 cases × four variants × two repeats, or 80,000 inferences. At 40 calls/s and a two-second mean service time, the ideal lower bound is 33 minutes 20 seconds with about 80 in flight. Include token limits, bursts, fair tenant allocation, backoff and ambiguous timeouts in measured results. Use synthetic providers for fault injection. Paid attempts require separate authorization.


The local [capture delivery benchmark](capture.md) reports measured SDK overhead, drop counts, queue bytes and late-error retention under healthy, slow and failed in-process sinks. The [synthetic capacity campaign](campaign.md) exercises all 80,000 trial identities, including per-tenant quotas, shared token and call budgets, slow attempts, retry backoff, and request-ID reconciliation. These local tests leave durable distributed scheduling, abandoned-upload reconciliation, HTTP collector throughput and paid-provider latency as separate verification work.

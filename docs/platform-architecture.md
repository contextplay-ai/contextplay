# ContextPlay platform architecture

This is the target design for the universal workbench. [Requirements and verification](requirements.md) separates the starting implementation from the acceptance criteria. Use the [API guide](api.md) for shipped commands. The [Slides design](architecture.md) specifies one application and its regression oracle. The [revision 1.0 engineering specification](sources.md) defines the system boundaries. The [acceptance review](acceptance-review.md) identifies which features have direct test evidence and which remain design targets.

A developer investigating a poor report should be able to change the analysis instructions, see exactly what the model received, and find out whether the editor produced a better final report. The same draft should work on one query, a captured failure or a versioned set of cases. Saving a finding, creating a revision and publishing to other users are independent decisions.

## Ownership and trust

```text
Existing application
  ├─ run scope → verified local pin → local renderer → existing client → provider
  └─ approved observations → bounded SDK queue → collector ──────────────┐
                                                                       ↓
Browser / CLI / CI → /v1/projects/{project} → Rust service → project registry
                                              ├─ plans and policy      ├─ versions and channels
                                              ├─ trials and scoring    ├─ cases and read sets
                                              └─ jobs and leases       └─ audit and outbox
                                                    ↓
                               isolated request executor OR registered application
                                                    ↓
                                output + read log + proposed effects + usage
```

The application owns its graph and normal inference. It resolves a release at run entry, then passes the pin to children, retries and worker handoffs. Capture and registry outages must have explicit independent behavior. The SDK can use a still-valid compatible cached pin. Without one it uses an approved bundled default or fails configuration. Optional capture sheds payloads first and reports gaps. Mandatory capture follows the deployment's explicit failure rule. Never make production inference wait on an experiment.

The service owns authorizations and durable decisions. The browser and CLI submit identical project-scoped JSON. Keep new general-purpose routes under `platform/` in that namespace. Preserve the existing slide contracts and their signed manifest format. Version the experiment envelope independently from each adapter. An existing slide approval cannot authorize a research release. A team route must enforce the same project and actor checks as its local equivalent plus team policy. Deny routes without a defined authorization rule.

## Six concepts shared by all integrations

| Concept | Records and relationships | Decision |
| --- | --- | --- |
| Context | Workflow definition, binding, recipe, input snapshot, ordered reads, assembled request and source map | What did the model see, and what can change? |
| Execution | Plan, run, invocation, attempt, output, proposed effect | Which work ran and what stayed frozen? |
| Evaluation | Dataset version, case, grader version, trial and paired scores | Which requirements passed and where did the result regress? |
| Optimization | Editable dimensions, search budget, objective, ranked proposals | Which permitted change merits a new evaluation? |
| Versioning | Draft, branch, revision, dependencies and workflow manifest | Which exact reusable rules changed? |
| Deployment | Environment, approval, evidence, channel generation, allocation and audit | Who may resolve that manifest on the next run? |

A branch of a recipe records authoring history. A downstream execution forks runtime state. A rollout selects a manifest for a cohort. None of these operations implies either of the others.

## Connect once

1. **Observe.** A provider wrapper or supported framework hook creates a run and invocation tree. Preserve paths, tasks, turns, attempts, parent links, graph checkpoints and model calls where available. A trace establishes visited paths only. Draw declared edges separately from observed edges. Do not infer unvisited routes from a partial trace.
2. **Correlate.** One logical invocation may have framework, middleware and client observations. Attach observations by explicit identifiers. Keep retries and concurrent siblings distinct. Ambiguity leaves separate inspectable events and disables automatic replacement. A callback returning a synthetic result supplies no proof of a provider call.
3. **Bind.** Give a managed slot a stable workflow path, node identity, slot ID and registry authority. Identify the permitted renderer and application build. A source-owned prompt can be observed without giving the registry authority to publish it. Git import or a trace link preserves origin and has no side effect on a channel.
4. **Register.** Validate annotated YAML at admission. Check unique keys, input types, references, entry and reachable endpoints, renderer and provider compatibility, budgets and fixtures. Reject dependency cycles in includes. A native workflow may legitimately loop under a visit limit. A runner supporting only acyclic graphs must reject loops explicitly.
5. **Negotiate.** Record language, framework and package version, adapter and provider versions, call type, fidelity and permitted operations. Expose discovery, capture, patch, reconstruction, node execution, downstream execution and workflow execution separately. A trace importer cannot grant execution by asserting a capability. Only allowlisted installed code can register an executable entry.

Never accept a command line, module path, arbitrary serialized object or credentials from a trace. A host process running trusted examples has the host's privileges. Untrusted applications require a separate signed image, disposable filesystem, restricted egress, no production credentials and enforced resource limits.

## Assemble context without losing provenance

Retain three independent objects. A **recipe** owns reusable policy and ordered slots. An **input snapshot** owns case data, source versions, candidates and state deltas allowed by capture policy. A **request** owns the final ordered roles and content parts, tool definitions and choice, call IDs, output schema, sampling parameters and provider extensions. Record the capture boundary and requested and observed model IDs. Keep the permitted provider-native view alongside the normalized view. Reject a provider conversion when it cannot preserve required semantics.

Render typed variables as data. Track every consumed value by source, version, slot, output pointer and digest. Record selection, rank and truncation, including dropped parts. Keep available but unused inputs distinct from consumed reads. Never promote a temporary memory item, substituted upstream result or customer history into a reusable recipe. A reusable change to the selection rule can be reviewed independently.

| Available evidence | Safe operation |
| --- | --- |
| Exact request and verified editable pointer | Check the original slot hash and issue one patched call if provider and references are eligible. |
| Exact request plus complete source inputs and pinned renderer | Reproduce the original request first. Rebuild after changing the context rule. Reranking requires the full eligible candidate pool. |
| Transformed request | Label substitutions and require separate permission for an approximation. Exclude it from exact evidence. |
| Missing, expired, opaque or ambiguous inputs | Inspect permitted metadata and name the missing input. Block dependent operations. |
| Complete input with interrupted output | Permit an explicitly labeled new attempt where authorized. Exclude the partial result from successful evidence. |

A complete request can lack the reads needed to rebuild it. A successful rebuild can still lack a complete workflow, a reached target or enough cases to support a release.

## Execute one draft at different boundaries

```text
Query → Research → Analysis → Writing → Editing → Report
                     ↑
             selected binding
```

Preview resolves a baseline once and binds its generation, candidate, workflow and worker versions, input and fixture digests, scope, comparison choice, policy, destination, allowed effects and budget. Display changed fields, fidelity, expected work and maximum spend. Recheck access and the digest before execution, including when a queued job starts. Stale previews require a new decision. A preview never calls a paid model.

| Action | Start and stop | Work that stays outside |
| --- | --- | --- |
| Inspect | Read a historical record | All inference |
| Run prompt | Render supplied Analysis inputs or validate a saved request. Stop after one response. | Graph initialization, agent loop, tools, parsing, routing and descendants |
| Run agent | Restore approved pre-Analysis state. Execute the declared agent boundary including its permitted turns, parsing and routing decision. | Research, Writing and Editing |
| Run downstream | Fork state before Analysis. Recompute Analysis and reachable descendants with fresh outputs. | Research unless a changed dependency requires widening the plan |
| Run workflow | Start at Query in a fresh session. Execute the actual route. | Forced visits and cached historical model outputs |
| Run experiment | Expand selected variants over matched cases and repetitions using the chosen scope. | Publishing |
| Optimize | Search allowed values on development data, enforce constraints and rank proposals. | Holdout access by the proposer, approval and channel changes |

Use fresh independent state per arm. Candidate-only is the default. A requested baseline is a new run on the same case. Apply the edit on every visit to the selected binding alone. A skipped binding yields “target not reached” and no positive evidence. Record the first divergence in path, request, reads or output and show final results, usage and proposed effects. Represent a human approval pause explicitly.

A downstream join can reuse a sibling only with matching input and read-version digests. Otherwise widen the preview or stop and explain the uncertainty. Match a permitted tool read by identity, schema, canonical arguments, scope and occurrence. A mismatch yields `FIXTURE_MISS`. Stage writes and return tool proposals as data. Block hosted actions unless verified inert. Removing a tool changes the request and belongs in the diff.

## Evaluate, propose and release

Compute the call reservation over every case, arm, repeat and bounded turn, including retries and judges. For 100 cases with one baseline, three variants and three repeats, reserve 1,200 single-call attempts before extras. Also enforce aggregate time, token and money ceilings. Keep completed arms when a peer fails. An uncertain paid attempt retains its reservation until reconciled by provider request ID.

A case records authorized evidence, expected values or a rubric, downstream expectations, slice and split. A changed label or fixture creates a new dataset version. Split by conversation or customer and time. Interleave matched runs, report per-case deltas, sample counts and uncertainty by slice. Blind and calibrate judges against human labels. Insufficient evidence requires review. Rank surviving candidates by configured quality, latency, tokens and cost after hard constraints. Synthetic metrics exercise the process only.

Lock the whole dependency closure by canonical content digest. Keep author, time, review and parents outside the content hash. Fork from an explicit base. A three-way merge compares slots by stable ID and returns conflicts for divergent edits or delete-versus-edit. Recompute dependent revisions after a reviewed shared-fragment change. Block promotion when a transformed rendered slot cannot be mapped uniquely to source.

Bind signed evidence to tenant, project, environment, baseline generation and digest, candidate manifest, compatible build, dataset, model, grader, policy, execution mode, completion counts and expiry. Require fresh independent review where configured. In one transaction lock the channel, verify generation and all bindings, record the next manifest or rollout allocation, increment generation and append audit, receipt and outbox records. A stale generation fails even after rollback to the same content.

Stage the exact approved digest. A progressive deployment may assign stable cohorts at 1%, 10% and full allocation after minimum samples and concurrent control checks. Stop on policy, error, cost, latency or task regressions. Rollback publishes a new generation of a compatible approved manifest for future runs. It cannot undo external effects. An emergency cutoff needs independent revocation enforcement beyond ordinary cache expiry.

## Storage and operations

Use local SQLite for synthetic single-user work. The [team pilot](team.md) coordinates encrypted project snapshots in PostgreSQL. The production target separates searchable metadata from encrypted versioned bodies. Scope every key, foreign key, cache entry, job and grant by authenticated tenant and project. Keep source permissions current when viewing, replaying or exporting. Expiry and deletion follow reverse dependencies to cases, datasets and evidence.

Separate capture from replay capacity. Batch events by tenant, sequence stream parts per attempt, validate object integrity before readiness and reap abandoned uploads. Lease jobs with fencing and fair tenant quotas. Persist trials uniquely by experiment, case, variant and repeat. Preserve attempts separately. Only the current lease can publish a result. A transactional outbox supports retried invalidation delivery.

Monitor coverage, capture drops, reconstruction mismatches, unavailable fixtures, denied effects, queue age, retries, stale pins, promotion errors and rollback propagation. Metric labels must exclude payloads. The [acceptance matrix](requirements.md) lists the load model, isolation tests and outstanding evidence before deployment.

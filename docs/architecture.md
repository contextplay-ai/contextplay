# ContextPlay architecture

A slide author asks whether a shorter title can still name the audience. A developer should be able to change one instruction, see the title alone, and check its effect on the finished slide. Either experiment can come first. Both leave the running application’s release untouched.

This is the design and acceptance plan for ContextPlay, based on the [December proposal](sources.md) and [offline example](sources.md). The example defines the behavior of the synthetic slides application. The proposal also describes future deployment targets. The [review](review.md) tracks verification separately.

## First experiment

```text
Brief ──► Outline (model) ──► topic ──► Title (model) ──► Layout (function)
Audience ──────────────────────────────────▲
                                  edit instruction here
```

Use the brief “Keyboard shortcuts: Use the keys to navigate faster.” and audience “beginners”. The outline extracts the text before the first colon. The title request sends the system instruction, an optional user message “Audience: beginners”, then the topic as a user message. The local model recognizes three title instructions. Show an error for unsupported instructions. A script cannot predict how an arbitrary instruction would perform.

| Instruction | Audience included | Title | Characters | Workflow layout |
| --- | --- | --- | ---: | --- |
| Write a descriptive title. | Yes | A practical introduction to keyboard shortcuts for beginners | 60 | Wrap |
| Write a short title. | Yes | Keyboard shortcuts for beginners | 32 | Single line |
| Write a question. | Yes | How do you use keyboard shortcuts for beginners? | 48 | Wrap |
| Write a short title. | No | Keyboard shortcuts | 18 | Single line |

The fourth row illustrates the cost of optimizing length alone. Layout counts Unicode code points, with 36 inclusive as the synthetic limit. A real slide application needs a separate test with its actual font, script, width and line breaking.

## Product and execution contract

Keep four decisions independent. Choose a field to change, a scope to execute, an input to test and whether to save or publish. A temporary topic or audience belongs to the case. Changing whether the title consumes an audience belongs to the reusable recipe.

| Action | Starting data and permitted work | Result per arm |
| --- | --- | --- |
| Inspect | Read the historical request, source links and response | Zero calls |
| Run this prompt from saved call | Validate the original release and render. For an instruction edit, replace only the mapped system content. For context selection, rebuild from the recorded inputs and show the message diff | One title call, text only |
| Run this prompt from direct input | Render supplied topic and audience with the chosen release and override | One title call, no trace required |
| Run full workflow | Start a fresh session from brief and audience. Execute the registered application from entry, applying the override on each matching visit | Two calls in slides, followed by layout and final output |

Comparison is opt-in. Resolve the base once and give each arm an independent copy of the same initial data. The historical response remains labeled as recorded. A fresh baseline doubles the call count. Compare ordered requests and responses to locate the first difference, even if both paths visit the same steps. Then show the final outputs, calls, latency and any staged effects. Preserve failures and exclude incomplete arms from positive evidence. If routing skips the selected step, report “target not reached”. An unknown or ambiguous target fails before execution.

Preview the exact field, input fidelity, destination, maximum calls, cost and allowed effects. Revalidate before execution. A changed pin, input or draft invalidates the preview. Slides requires no credentials or external writes. Return proposed tool calls as data. Block provider-hosted actions unless verified inert. For future workflows, key reads by tool identity, schema, canonical arguments, scope and occurrence. Stop on a missing fixture. Stage writes in disposable storage.

## Service boundaries

```text
Application ──► Python or TypeScript SDK + local pin ──► existing model client
                             │
                     permitted events
                             ▼
Browser / CLI ──► Rust service ──► registry, experiments, evidence and audit
                       │
                       ├──► isolated request rendering and inference
                       └──► registered Python LangGraph workflow
```

* Rust owns validation, deterministic planning, structural diffs, scoring and release decisions. The browser, CLI and SDKs use the same versioned contracts. Keep rendering and policy independent of storage. The local deployment uses SQLite.
* Application code owns orchestration. Inject a renderer, inference function and workflow entry point. A generic experiment runner knows nothing about slides. The prompt path must work without loading the workflow. Full execution uses a fixed build and typed input. Never load trace-supplied code, commands or serialized runtime objects.
* Resolve a release once at application run entry. Propagate run identity and pin through retries, loops and concurrent handoffs. Scope overrides by workflow path and slot, even if another step shares the template. Render locally. Keep registry refresh and bounded capture export outside the inference stream.
* The team pilot targets encrypted project snapshots, PostgreSQL coordination, role checks, signed pins, separate workers and an approval queue. Snapshot storage simplifies initial deployment but serializes competing updates within a project. Split high-volume events and large artifacts into scoped records and encrypted objects as contention grows.

## Identity, provenance and fidelity

The companion digest is SHA-256 of compact UTF-8 JSON with sorted keys over the outline and title configurations. Preserve strings and array order. The seed digest is `93fda5c69e0d3907dcebbe69ef8d4ed471bd6ddd462367e7781cc72787030bb5`. Keep input facts, timestamps and reviewer identity outside it. A future manifest needs a versioned canonical encoding, resolved dependencies, renderer and provider profiles, application compatibility and cycle checks. A recipe digest alone cannot attest to these.

Identify an invocation by run, binding path, task, visit and attempt. Correlate framework and transport observations before deduplicating. Preserve retries separately. Keep the recipe, observed request, optional ordered source reads and response distinct. Record the observation boundary, model, ordered parts, schemas, sampling settings, tools and provider extensions when present. A complete request may omit an audience. Displaying a source does not establish that it was sent.

For saved slides calls, reproduce the original request under its recorded pin before editing. Verify the selected slot and its original value. Reject mismatch, wrong step, incompatible field type or missing required input with zero calls. Never downgrade a malformed saved call to direct input. A transformed capture requires explicit approval and an approximation label. Block reconstruction from missing sources. Opaque records permit only operations supported by the available evidence.

## Workbench

Open on the title step with the synthetic environment and release visible. Put the workflow map, ordered messages and their origins near the draft. Identify omitted audience context explicitly. Keep both run actions beside the same draft with their call counts and optional comparison. Let developers edit direct inputs before a trace exists. Separate the recorded result, new baseline and candidate. Only a workflow result can claim a layout outcome.

Use adjacent comparison regions on desktop, wrap controls on tablets and stack input, draft, actions and output on phones. Keep long strings readable without page overflow. Support keyboard navigation, visible focus, text status and announced errors. Match responses to the initiating selection and draft. Discard late responses after a switch and mark older results stale after edits. Disable duplicate mutations. On release conflict, refresh the pin and preserve the draft. Keep release actions separate from experiments.

## Evaluation and release

Run descriptive and short instructions with audience both included and omitted on Keyboard shortcuts, Page layout and Color themes. Each case uses the full workflow. Score nonempty output, fit, topic retention and audience retention independently. Require all checks on each case. The four variants in that order score 0, 0, 3 and 0 out of three. Reserve 24 model calls for the grid. Verify the selected short instruction with audience on Text styles, Chart labels and Font size for six more calls. These small scripted sets establish plumbing and policy only.

Bind evidence to the exact candidate and baseline, dataset, runtime, grader, scope, policy and completion counts. Compute trusted verdicts on the service. Reject missing, expired or mismatched approvals. In one transaction check the expected revision and generation, move the channel, increment generation and append the audit event. A stale writer must fail even after A → B → A. Local rollback restores the immediately preceding audited revision as a new generation. Existing runs keep their pins. Rollback cannot reverse effects. The synthetic seed is acceptable for a demonstration rollback only.

## Acceptance and follow-up review

1. Reproduce the table, including one-call isolation, fresh workflow without a saved call, identical paired outline requests and unchanged seed. Test a repeated binding, skipped target, unrelated application and concurrent opposing drafts.
2. Check Rust, Python and TypeScript against the shared fixture, Unicode, reordered keys, missing versus null, malformed slots and changed saved requests. Exercise browser actions and stale responses at phone, tablet and desktop widths.
3. Block the shorter audience-free variant, a changed candidate and stale approvals. Race two transitions from one generation. Reopen storage after rollback and verify no audit entry for rejected writes.
4. Before sensitive deployments, test project isolation, current source access, deletion of derived evidence, expired grants, worker fencing, cache outages and recovery. Default to metadata capture. Exclude credentials and hidden reasoning. Require explicit payload policy, bounded retention and audited export. A subprocess alone provides no sandbox.
5. Measure time to a trustworthy diff, application edits and recoverable failures with three teams. Add adapter support by tested language, package version, provider and operation. Require explicit isolated state and dependency checks before node or branch replay. Keep optimizer proposals away from holdout and approval authority.
6. Load-test capture separately from replay. The proposal’s 1,600 calls/s and under 2 ms warm p95 SDK overhead are targets. Test slow consumers, drop counters, interrupted streams and ambiguous paid retries before making throughput claims.

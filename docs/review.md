# Independent implementation review

**Decision — use the local studio for synthetic slide experiments.** The reviewed CLI reproduced the companion’s results. Keep the team pilot restricted to synthetic projects. The scripted success rate cannot establish whether a model will preserve intent or a slide will fit in a real presentation.

## Checks run independently

I checked both replacement files against the [recorded SHA-256 values](sources.md). I ran the extracted companion’s 17 tests, the Python SDK’s 9 tests and the built TypeScript SDK’s 2 tests. All passed. The Python local model tests use a loopback stub.

I ran [the CLI acceptance script](../tests/cli.mjs) against `target/debug/contextplay` with a disposable configuration and SQLite database. I added two checks in memory for source attribution and preview invalidation. It passed the following checks.

| Question | Observed result |
| --- | --- |
| Did the saved call match the reference? | Seed revision and ordered request matched the shared fixture. |
| Did prompt scope isolate the title? | One reported model call, zero tools, fixture reads or writes, no baseline. Direct input returned “Colors for artists”. The question and audience removal edits also matched. |
| Did the workflow recompute both arms? | Distinct run IDs, identical outline requests, first difference at title. The 60-character original wrapped. The 32-character candidate fit. The channel stayed at generation 1. |
| Did evaluation reject a shorter title without the audience? | The four development variants passed 0, 0, 3 and 0 cases. The short audience-free candidate failed holdout and its evidence could not promote the selected revision. |
| Was rollback durable? | The winning version passed three holdout cases. Promotion advanced to generation 2, rollback restored the seed at 3, and a stale retry left three audit records across process restarts. |

I also reviewed the implementation team’s verification logs and test sources. The logs show passing SDK and Chromium checks, followed by a run passing all five Rust integration tests, CLI acceptance and the PostgreSQL pilot. The [browser suite](../web/tests/browser.py) checked navigation and page width at 320, 768 and 1440 pixels. It ran replay, stale response and release interactions at desktop width. I did not independently rebuild Rust, run PostgreSQL or Chromium, or contact a live model.

## Follow-up findings

1. **Saving a draft from a capture — resolved.** The [workbench](../web/dist/workbench.js) now sends only the instruction and inclusion flag to the strict draft endpoint. The browser suite saves from captured mode, creates a version, runs evaluation, publishes and rolls back. The CLI also verifies that the locked revision matches the search winner.
2. **Preview and execution consistency — resolved for confirmed previews.** The browser echoes the plan digest. The [service](../src/store.rs) checks it before execution against the baseline generation, input snapshot, policy, revisions and execution details. The [engine tests](../tests/engine.rs) cover changed inputs. I independently confirmed that a paired workflow preview from generation 1 returned `STALE_PLAN` after promotion and rollback to the same revision at generation 3. API clients that omit `expected_plan_digest` request a fresh execution without this comparison.
3. **Source attribution — resolved for the registered slides workflow.** The [seed](../src/store.rs) and [replay records](../src/replay.rs) distinguish available inputs from values consumed by the title. The new engine test keeps “beginners” available while recording only the topic when the audience is omitted. I independently confirmed that the topic “Audience: test” produced only an `input.topic` read with the audience disabled. The workbench uses recorded reads to label origins and ordered messages to determine what was sent. The [browser cases](../web/tests/browser.py) cover direct and recorded input labels, an audience-like topic, omitted context and metadata-only captures showing “Unavailable”.
4. **Staging lifetime — resolved for new lookups.** The [team service](../src/team/storage.rs) requires current production generation, matching policy and holdout digests, an independent approval and unexpired evidence. The expanded [PostgreSQL test](../tests/team.mjs) verified that staging returned HTTP 404 for changed policy or dataset digests, expired evidence, promotion and rollback. Expired evidence also blocked promotion. Restoring eligibility before promotion made the staged revision available again. Already signed pins can remain usable until their own expiry. This pilot does not provide immediate revocation of cached manifests.

## Boundaries for further work

* The [native worker](../sdk/python/contextplay/worker.py) rebuilds the registered title node and its layout descendant with fresh in-memory state. It does not restore arbitrary checkpoints or validate joins across unknown graphs. The SDK’s injected application functions execute with their host’s privileges.
* The [collector](../src/store.rs) checks exact records against the scripted provider. An arbitrary client response is unsuitable as a studio fixture. The separate local model runner provides no release evidence. Keep real provider capture opt-in and verify fidelity at each supported boundary.
* Team storage serializes project access while loading and replacing an encrypted SQLite snapshot. Measure lock time during grid evaluation, recover orphaned objects after interrupted commits and test storage restoration. Separate viewing metadata from viewing payloads before admitting sensitive cases. Worker and API roles are loaded at startup. Verify revocation across both processes.
* Before paid inference, preserve completed arms after a peer fails, reserve aggregate budgets, reconcile uncertain provider attempts and measure capture loss under backpressure. The proposal’s latency and capacity figures remain unmeasured targets.

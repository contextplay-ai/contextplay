# ContextPlay local verification

The local application passed the chapter 48 slide scenario on macOS arm64. The same draft produced “Keyboard shortcuts for beginners” both ways. The isolated action called Title once. A fresh workflow called Outline and Title, then selected a single-line layout for the 32-character title. Neither action advanced the release. See [Astra’s acceptance review](acceptance-review.md) for independent findings and the [engineering goal](sources.md) for the full scope.

## Reproduce the checks

The local run used Rust 1.100.1, CPython 3.14.3, Node 26.15.0 and PostgreSQL 16.11. Use a clean directory, the [verification prerequisites](../README.md#verify) and an unprivileged account. The PostgreSQL tests create their own temporary clusters.

```sh
uv sync --locked
npm ci --prefix sdk/typescript
cargo fmt --all -- --check
cargo clippy --locked --workspace --all-targets -- -D warnings
scripts/verify.sh --native --packages --compose --browsers --remote
```

The engineering kit row also requires the original files and the optional `--handoff` switch. See [design provenance](sources.md). Test counts here describe the recorded runs. See the [standalone tests](standalone-tests.md) and [automation guide](ci.md) for additional checks.

| Surface | Observed evidence |
| --- | --- |
| [Team objectives](objectives.md) | The [PostgreSQL suite](objectives-tests.md) exercises failures, tenant separation, missed observations and disabled collection. The [dashboard](objectives-ui.md) uses live operator traffic and injected warning states. A governed release produced one on-time [acknowledgement](distribution.md) across two deliveries. |
| [Collector admission](collector-tests.md) | Split and integrated routing, two-replica races, resource limits, stalled authority, disconnected retry and authenticated recovery on disposable PostgreSQL. The [load guide](collector-load.md) records the separate synthetic probes. |
| [Governed recovery](governance-recovery-tests.md) | A stale release or cancelled job blocks restore. A matching snapshot restores history and receipt replay. The interrupted memory-only scrub was exercised with Python 3.11 through 3.14. |
| [Governed releases](governance-tests.md) | Disposable PostgreSQL with independent signers, policy replacement, dispatch fencing, exception withdrawal, monitored promotion and emergency fallback. The [checkpoint verifier](governance-checkpoints.md) checks scope, signature, continuity and truncation. |
| [Registry reads](registry-tests.md) | Two control replicas and a split collector exercise lock waits, authority changes, object loss, oversized ciphertext, isolation, restore and erasure. |
| [Cell ownership](placement-tests.md) | Signed client routing, stale owner fencing, queued jobs across transfers, expiry during work, frozen backup and independent restore checks. |
| [Worker autoscaling](autoscaling.md) | Local expansion and shrink, shutdown during admission and execution, disjoint project and batch caps, rejected policy changes, lease renewals across expiry and key-session loss. |
| [Local sidecar](restricted-host.md) | Eight server fault tests, release verification and staging, installed Python and Node clients with both shared vector suites, failed authentication and cancellation. |
| [Outbound customer jobs](customer.md) | Seven ledger tests, five worker checks and a three-profile integration cover expiry, lease recovery, concurrent cancellation, local withdrawal, offline call counts and ordered hashes for single and paired scopes. |
| [Browser authoring](components.md#edit-in-the-workbench) | [Two engines](../web/tests/component_browser.py) cover import, escaped text, preview, saving, cancellation of delayed reads, two competing tabs, reload and both run scopes. The [team browser](../web/tests/component_team.py) saves the reviewed version with a scoped credential and checks downgrade to metadata access. |
| [Shared components](components.md) | Fresh CLI processes exercised nested impact, preview, conflict, undo and concurrent saves. Disposable PostgreSQL tested visibility, withdrawal, receipt expiry, erasure and review of the exact affected version. |
| Rust | 153 tests passed, including five team kit cases for private previews, approval freshness, worker changes, call limits and rollback. Other tests cover both initial scope orders with no demo capture, restart, skipped targets, worker timeout, stale approvals, a repeated visit and unreachable edits. Formatting and strict Clippy passed. |
| Python | 117 passed in the default environment with the planner executable and 11 optional checks skipped. With the optional adapters and native planner, 122 passed and the six CrewAI-dependent cases skipped. A separate [CrewAI 1.15.52 environment](integrations.md#reproduce-the-optional-native-tests) on Python 3.13.12 passed all seven focused checks, including the six skipped cases. Together these environments exercised all 128 Python tests. |
| Node | 26 passed without the native add-on. With Node-API enabled all 28 passed on Node 20.20.2, 22.24.0, 24.24.0 and 26.15.0 on macOS arm64. |
| Go and JVM | [Packaged application callbacks](remote-clients.md#observe-a-local-application) exercise nested calls, retries, privacy, loss, parallel execution and separate tenants. [Remote contract checks](remote-clients.md) use Go with the race detector and JDK 25 or newer. The two clients exercise both action orders with and without saved inputs against a disposable team API and the five reference operations against both a test peer and the [live team API](kit-api.md). The API regression also tests actor isolation, evidence and expiry during publication. When upgrading, keep the previous configuration with the earlier server. It rejects `platform.kit_max_plans`. Upgrade workers before sending kit jobs. The previous worker returned `STALE_PLAN` for both jobs in the API example. |
| Planner and packages | All 14 decision vectors passed through the two subprocess clients and the two native bindings. Separate temporary installs of the Python wheel and npm archive reproduced the slide request, rejected an invalid restart digest and passed the subprocess vectors. See [planner delivery](planner.md). |
| Registered rendering | [All 28 cases](../sdk/fixtures/renderer.json) passed across both SDKs through the CLI and native bindings. The [service test](../tests/render-host.py) rejected altered discovery, missing previews, duplicate fields and forged request, retrieval, part and matrix evidence. The clean control preserved the ordered PNG and PDF fixture revisions. See the [renderer guide](render-core.md). |
| CLI | The CLI suites passed. The trace pagination regression checks that cursors starting with one or two hyphens reach the API unchanged. They exercise the same-draft orderings, slot conflicts, saved boundaries, Git imports, releases and rollback. |
| Visit edits | [CLI and browser tests](visit-scope.md) exercised both actions with a single selected visit. A Research run survived queue restart and a fresh worker reproduced exactly the selected transport from saved inputs. The Rust tests rejected forged history despite updated message and request digests. The [independent review](acceptance-review.md#independent-review-of-visit-selection-and-retries) tested all eight title selectors, retries before dispatch and mismatched prior inputs. |
| Native LangGraph | 33 [native root and suffix tests](native-forks.md) covered signed builds, nested pauses, approval and grant changes, independent claims, retries, release changes and staged proposals. The [recovery drill](native-recovery.md) restored two pauses in fresh processes. Five workers loading copies of one database produced one winner. An older database could not revive a spent transfer after process loss while the independent claim directory remained current. |
| Parallel scope isolation | [Python](../tests/parallel_pins.py) and [Node](../tests/parallel-pins.mjs) ran 50 overlapping tasks each. Two signed drafts changed only the second call. Reverse completion preserved the original first call, both nested render digests for every assigned edit and the unmodified default pin. Run `.venv/bin/python tests/parallel_pins.py` after the Node build. This verifies request preparation, with no provider dispatch. |
| Trace ingestion | All 24 arrival orders converged in the [independent review](acceptance-review.md#chapter-35--stream-ingestion-and-late-corrections). A rollback before projection commit, competing resubmissions, terminal-first gaps, expiry, corrections and filtered history passed. [The team probe](../tests/traces.mjs) joined a Node child to a Python parent and tested redaction, collector permissions, counters, CLI and cursor isolation across tenants. |
| Tool authorization | [Causal matching](runtime.md#fixture-and-effect-boundaries) separated visits and repeated calls. Expired sources blocked saved boundary reuse. The Rust host rejected missing, altered and reordered evidence. A disposable destination received zero connections from the staged and denied tool tests. |
| CrewAI | [Native tests](../sdk/python/tests/test_crewai_native.py) used sequential kickoff with a synthetic OpenAI transport, provider-only replay, parallel same-role drafts, a blocked model hook, a simulated timeout and an isolated native task with a staged effect. The collector showed changes between the pre-call and client message digests. |
| Evaluation | The [paired quality retest](acceptance-review.md#paired-quality-and-execution-order) reproduced the order of 135 pairs and all 4,096 bootstrap draws. A lower bound of 0.40 passed a 0.39 floor and failed at equality. Raising the minimum group count from five to six withheld evidence. |
| Reviewed workers | [Operator tests](../tests/worker-supply.py) use disposable keys. [Runtime and queue checks](../tests/worker-admission.py) exercise dependency and lock drift, entry and expiry checks, live revocation, mismatched workers, both dispatch paths and unchanged release state. Scanner output is a synthetic fixture. |
| Queue | [The PostgreSQL queue test](../tests/queue.mjs) checked seven simultaneous submissions, six competing workers, weighted service, reserved interactive capacity, encrypted request size, cancellation and expired lease recovery. A study reserving 48 calls used 16 and released 32 from its rolling charge. |
| Study recovery | [The PostgreSQL crash drill](study-tests.md) reused one of eight pages after worker loss. The resumed result matched the control on 128 logical calls and all three split scores. Corrupt, swapped and missing pages, policy changes, a withdrawn grant and blocked checkpoint writes all failed safely. [The holdout test](../tests/study_journal.rs) interrupted the final commit and rejected a damaged preview before recording a single holdout use. |
| Recovery | A backup taken before Research erasure restored without the erased workflow, old job or cached release. Unrelated Slides and second-tenant data survived. [The drill](operations.md#backup-and-recovery-drill) requires a separately protected latest checkpoint digest. |
| Organization identity | [Two-tenant tests](identity-tests.md) checked signed access, offboarding, live key withdrawal, independent reviews and job fences. [Chromium and WebKit](identity-browser-tests.md) checked both workbenches at 320, 768 and 1440 pixels with a synthetic loopback issuer. No external identity system was used. |
| PostgreSQL team pilot | Two tenants used the same request keys with different drafts and opposite run orders. Withdrawing one tenant’s slide grant blocked new work, cached responses, reads and queued execution. The other tenant retained access. Backup restoration, corrupted data rejection and lease fencing passed. |
| Encryption keys | [Envelope tests](../tests/envelope.mjs) checked a legacy import against existing ciphertext, rotation while stopped, exclusion of a live writer, a lost guard session, replay after a worker restart, cross-project key reuse and retired key roles. [Recovery tests](../tests/team-keys.py) exercise the Python operator and [the PostgreSQL drill](../tests/team.mjs) restores an earlier backup under a current envelope and checks review data before API startup. |
| Signing | [Rotation](signing.md) passed across two Rust issuers on a private database. Both SDKs rejected a forged key ID, old epochs and retired pins. A shorter lease from a new signer replaced the old lease at the same generation. |
| Registered previews | Previews bind the approved inputs, policy, worker and expiry. Tests reject corrupted plans and inconsistent worker evidence. The CLI accepts the reviewed digest and the browser sends it with each reviewed run. Development, selection and holdout batches reject contradictory worker evidence before scoring. The offline checks reconcile reported token usage with canonical request and response bytes. Negative metrics, understated totals and mismatched trace fields cannot qualify that arm. |
| Restart checkpoints | [Both SDKs](signing.md#optional-restart-checkpoints) exchanged encrypted leases, rechecked signatures and rejected stale digests, changed trust, mismatched tenants and channel scope. A prior signed platform lease failed recovery after a revocation reached the feed. |
| Cancellation | Both job types rejected late publication and left no new encrypted objects in the tested lease-renewal race. The worker may finish a bounded calculation. Cancellation prevents its result from becoming visible. Forced worker loss before commit removed abandoned ciphertext and plaintext scratch on recovery. A kill after commit preserved the live snapshot and receipt. A grant withdrawn during publication prevented the write. |
| Provider accounting | Eight [ledger tests](../tests/dispatch-ledger.rs) covered concurrency, loss, signed reconciliation and stale files. [Two SDKs](../tests/dispatch.mjs) shared the cap. [Registered CLI execution](../tests/dispatch-platform.mjs) verified canonical request bytes, saved boundaries, repeated keys, worker shutdown after parent loss and a later variant failing before selection. The [independent review](acceptance-review.md#chapters-36-and-48--durable-provider-accounting) includes the remaining risk of a joint rollback. |
| Separate dispatch database | [PostgreSQL tests](dispatch-postgres-tests.md) covered scope separation, policy substitution, concurrent caps, settlement past expiry and provider replies during a database outage. The [registered drill](dispatch-postgres.md#restore-a-witnessed-campaign) restored a pre-run project, an earlier PostgreSQL directory and a lagging witness separately. Killing the executable between commits left one held intent, no permit and no duplicate. A conflicting nonce failed. |
| Shared quotas | [Disposable PostgreSQL tests](dispatch-postgres-tests.md) applied the v1 upgrade, tested catalog freezing and let eight concurrent contenders compete for two remaining requests. Python and Node reached the shared UTF-8 byte ceiling. A registered one-byte ceiling prevented sends and withheld study evidence. The [two-campaign recovery check](../tests/dispatch-inventory.mjs) refused an older snapshot that lost one admission. |
| Provider failure | A local HTTP stub stalled the title response. Isolated execution attempted one call and workflow execution attempted two. Both reported an uncertain outcome without automatic retry. This is independent of the worker-process deadline test. |
| Browser | Chromium and WebKit exercise 320, 768 and 1440 pixel widths and both empty-history orders. The Slides workbench and Scenarios page must fit the usable viewport. At 320 pixels, the test also widens the header text to check that the environment badge and production link wrap without causing page overflow. An overflow failure reports the engine, section, viewport and document widths, and the outermost boxes. The workbench also pages through retained and dropped part metadata, handles older reports and displays the group counts and paired confidence decision at each size. The authenticated browser test covers the queue, cancellation, permissions and review workflow. |
| Engineering kit | Verified all 67 checksums and compared all 19 appendix examples. Passed 17 Python reference tests, seven contract and sizing checks, the TypeScript fixture and five reference Rust tests. Applied the draft SQL only to an isolated database and tested revision scoping with a non-owner role. |
| Private installation | Fifteen offline deployment and verifier checks passed. The [local Docker drill](deployment.md#automated-local-drill) passed both profiles on Linux arm64 with Engine 29.1.3 and Compose 5.0.1. Each restored three jobs and a capture into fresh storage and ran three new jobs. The split gateway kept reads available and rejected writes during a collector outage. This single-host run leaves independent network and regional recovery testing open. |

### Repeat the native compatibility checks

After running `bindings/test-local.sh` on macOS arm64, set the paths below. On Linux use the corresponding Python shared library suffix. Select each Node executable in turn, then use each locked Python environment described below for the focused seven tests. I ran these tests with the same native artifacts across the four versions of each language on one machine. The TypeScript package build used Node 26.

```sh
export CONTEXTPLAY_PLANNER_EXECUTABLE="$PWD/target/debug/contextplay-plan"
export CONTEXTPLAY_PLANNER_NODE_NATIVE="$PWD/target/planner-bindings/node/debug/contextplay_plan.node"
export CONTEXTPLAY_PLANNER_PYTHON_NATIVE="$PWD/target/planner-bindings/python/debug/libcontextplay_plan_native.dylib"
(cd sdk/typescript && node --test test/*.test.mjs)
.venv/bin/python -m pytest -q sdk/python/tests/test_planner.py sdk/python/tests/test_render_interop.py
unset CONTEXTPLAY_PLANNER_NODE_NATIVE CONTEXTPLAY_PLANNER_PYTHON_NATIVE
```

### Check the supported Python versions

I ran the base suite in separate locked environments on CPython 3.11.15, 3.12.13, 3.13.12 and 3.14.3. Each passed 117 tests with 11 optional skips. Eleven root schema checks initially failed on Python 3.11. The synthetic application now uses `typing_extensions.TypedDict` so Pydantic can validate its inputs there. The restart tests use the same version on both sides of each transfer.

```sh
cargo build --locked --workspace
export CONTEXTPLAY_DISPATCH_EXECUTABLE="$PWD/target/debug/contextplay-dispatch"
export CONTEXTPLAY_PLANNER_EXECUTABLE="$PWD/target/debug/contextplay-plan"
for version in 3.11 3.12 3.13 3.14; do
  UV_PROJECT_ENVIRONMENT="$PWD/tmp/python-$version" uv run --locked --python "$version" python -m pytest -q -rs
done
```

To include both planner transports in the optional Python suite after building bindings, set `CONTEXTPLAY_PLANNER_EXECUTABLE` to `$PWD/target/debug/contextplay-plan` and `CONTEXTPLAY_PLANNER_PYTHON_NATIVE` to `$PWD/target/planner-bindings/python/debug/libcontextplay_plan_native.dylib` on macOS. Use the [integration environment](integrations.md#reproduce-the-optional-native-tests) and run the full suite.

## Installed model checks

These optional commands run synthetic inputs through an already installed local `qwen2.5:0.5b` tag. They do not download models. Run after the workspace and TypeScript builds. The default suite uses disposable HTTP stubs. The local probes each create new campaigns and make real model calls, so rerunning them is a new experiment.

```sh
.venv/bin/python scripts/smoke-dispatch.py --run
node tests/dispatch-platform.mjs --installed-ollama
node tests/dispatch-platform.mjs --postgres --installed-ollama
```

The [slide probe](../scripts/smoke-dispatch.py) ran both orders from fresh ledgers. Each order settled three calls, 159 tokens and 255 synthetic units. The same draft and release produced different title requests because the model supplied different upstream text from the explicit input. Both workflow titles wrapped. The isolated output omitted the audience in both orders. These are measured quality misses. The deterministic acceptance example above uses a scripted provider.

The registered probe initially returned `DISPATCH_UNCERTAIN` on a terse prompt. The adapter withheld that result. A separate run used a new topic and explicit short-output instructions. It settled one isolated call, two workflow calls and one replay from the saved outline. The last two title requests had identical SHA-256 digests. Both the SQLite and witnessed PostgreSQL runs reported 137 tokens and 212 synthetic units across four calls per campaign. No effects or release changes were recorded. These counts establish local usage settlement only. The [operator guide](dispatch.md) describes independent billing verification and the joint restore limitation.

## What the workload tests measure

```sh
.venv/bin/python scripts/benchmark-campaign.py --config sdk/campaign.example.yaml
.venv/bin/python scripts/benchmark-capture.py --seconds 1 --rates 1600 3200
```

The [campaign simulation](evidence/campaign.json) scheduled 80,000 synthetic trials with a virtual clock. It recorded 79,280 ordinary completions, 400 reconciled completions, 160 terminal failures and 160 ambiguous outcomes. The failures and ambiguity are injected test cases.

The [capture measurements](evidence/capture.json) cover one second per scenario with synthetic 20,526-byte requests on one developer machine. At 3,200 calls per second, the healthy sink received all 3,360 events. The slow sink hit the 128-event queue limit and dropped 2,494 metadata events. The failed sink recorded 3,360 export failures. Rate, event count and delivered count measure different things. The SDK generated sampled events in addition to ordinary metadata.

These checks qualify the local development loop. The [remaining delivery gates](acceptance-review.md#chapters-0348-and-delivery-gates) include generic workflow parity, broader framework and provider combinations, signed package distribution, regional load and failure drills, independent security review and release authorization. No production environment was changed.

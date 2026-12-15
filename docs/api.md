# CLI and HTTP guide

For general workflows use the [platform HTTP reference](platform-api.md) and [CLI walkthrough](platform-cli.md). The routes below describe the original Slides Studio application. They coexist in the same project under separate resource paths.

The CLI calls the same Rust router as the workbench. With no remote URL it opens the SQLite file specified in the YAML settings. Set `CONTEXTPLAY_CONFIG` or pass `--config FILE` to change the settings path. Pass `--remote URL` or set `CONTEXTPLAY_URL` to call an existing server. The CLI accepts HTTPS and local loopback HTTP. A team connection reads `CONTEXTPLAY_TOKEN` from the environment.

Registered plan previews expire after `platform.plan_ttl_seconds` seconds, from 1 to 86400 with a default of 900. Send the reviewed `plan_digest` as `expected_plan_digest` on the matching run. Queued work must still meet the deadline when dispatched. See [registered workflow plans](platform-api.md).

For team responses, `signing_key_id` and `signing_epoch` together select [v2 signed claims](signing.md). Both channel manifests and platform attestations bind the signer, epoch, scope and lease. Revocations use the platform domain. Trust comes from the independent operator configuration.

## Framework tutorials and detached revisions

The [framework examples](../examples/README.md) expose a separate optional loopback FastAPI service. Its `POST /execute` accepts a lesson (`prompt`, `chain`, `tools` or `team`), optional scope (`workflow` by default or `prompt`) and optional boolean `compare` (default false). Each run reads the chosen track's local YAML. Unknown fields return 422.

Under `/v1/projects/{project}/platform/workflows/{workflow}`, opt-in [revision retention](revision-collection.md) adds `POST revision-scan` with `version` and `POST revision-collect` with `version`, `plan` and `expected_digest`. Use distinct idempotency keys. Configure `platform.revision_retention` with catalog `workflows`, version `holds` and positive `minimum_age_seconds`, `grace_seconds` and `max_scan_bytes` up to 2147483647 each. The block is absent by default. Read the [team enrollment and recovery requirements](team-retention.md) before enabling it.

## Application observation

The version 1 [observation envelope](integrations.md#envelope-and-correlation) accepts `go` and `jvm` as explicit framework values. POST a metadata batch to `/v1/projects/{project}/platform/workflows/{workflow}/observations` and read `graphs/{run_id}` under the same workflow. Team writes need collector or editor access and a current source grant when configured. The caller must opt into upload. See [the generated operations](remote-clients.md). No record in this path authorizes inference.

For a [native provider stream](provider-streams.md), the provider event may include `stream` with `chunks`, `sequence_ok`, `final_seen` and `exhausted`. Only this shape supports `status: incomplete`. The graph returns the summary and outcome on unambiguous attempts. A malformed record rejects the batch with HTTP 422. Existing ordinary observations keep their shape.

## Registered prompt names

Under `/v1/projects/{project}/platform/workflows/{workflow}`, read `GET bindings` for names and generation. Governed team directories include the caller's `permissions` with `actor`, `propose`, `review` and canonical calls in `owns`. The server checks each write independently. Use `GET binding-renames` and `GET binding-decisions` for proposal and vote history. Append an ID to read a single record. Use POST on those collections to [propose and decide a schedule](bindings.md). Approval requires two separate people independent of the editor. The decision endpoint requires recent step-up in federated mode. The signed governance history excludes free-text reasons.

When a team enables [permanent binding archives](binding-archive.md), eligible editors see `permissions.archive`. Use `POST binding-archives` with `name`, `reason` and `expected_generation`. Read the collection or one proposal by ID and use `binding-decisions` for the two independent approvals. Once approved, direct and named prompt requests return HTTP 410 with `BINDING_ARCHIVED`. To revoke an existing default lease in an implicit custom environment after archive, include its live `pin_id` in the emergency `revoke` request.

Use `binding` instead of `target` and `call` for one prompt on `plans`, `experiments` or `optimize`. Omit `binding_resolution` from client requests. The server returns the pinned identity and rejects a reserved name with HTTP 409 or a retired name with HTTP 410. Preview again after a generation change. The [execution contract](binding-execution.md) covers visits, study checkpoints and queued dispatch.

```sh
contextplay platform show research bindings
printf '%s' '{"query":"battery storage"}' | contextplay platform plan research "$draft" \
  --scope prompt --binding source_review/review --visit 2 --boundary-run "$run" --input -
```

Here `draft` is a candidate version and `run` is a matching saved full-workflow boundary. On a governed team, use `contextplay platform submit research binding-renames proposal.json` and submit each `binding-decisions` body with the corresponding person's credential. Configure the existing team source grants, governance, ownership and catalog in the operator YAML. Local installations keep the canonical directory read-only.

## Shared prompt components

Under `/v1/projects/{project}/platform`, use `GET components/{component}/impact` for visible registrations and `GET workflows/{workflow}/component-states/{version}` for branch-specific pins and overrides. With `component_ids` in the manifest, `POST workflows/{workflow}/component-revisions` previews or saves a replacement. Send the reviewed digest as `expected_preview` and a new idempotency key for the save. Preview rejects an oversized detailed diff. Ordinary comparisons can return a root replacement with an empty path. See the [CLI walkthrough](components.md), [request fields](component-locks.md) and [team access rules](team-components.md).

Use `GET workflows/{workflow}/component-sources/{version}/{component}` to read a single unexpanded fragment for the selected version. The response includes `version`, `component`, `fragment`, `basis`, `revision` and `source_json` as serialized JSON text. A missing mapping never falls back to another version. This read requires viewer and payload access in team mode. The workbench reads the branch head, impact and state before fetching the selected source. Local platform responses and team source reads use private, no-store caching.

Send either a JSON value under `replacement` or serialized JSON under `replacement_json`. Both forms identify the same request after normalization. Previews include the complete diff as `changes_json` alongside the structured `changes`. The service rejects repeated keys and unsafe integers on workflow registration and component revision requests. See the [browser steps](components.md#edit-in-the-workbench) for conflict handling and the [team tests](team-components.md) for authorization.

## Short-lived team previews

The separate [customer control service](customer.md#wire-contract-and-limits) accepts signed `POST /v1/customer/{op}` operations for enrollment, queuing, leases, cancellation and aggregate results. Use its dedicated operator and worker identities. These routes are disabled on the default and team servers.

Select [the engineering kit profile](kit-api.md) with `X-ContextPlay-Contract: kit-v1` to preview under `plans`, submit a plan for durable execution, follow progress, cancel a job or read a signed channel index. The cap `platform.kit_max_plans` defaults to 128 active plans per project, from 1 through 4096. Plans use `platform.plan_ttl_seconds`. The default API below keeps its synchronous experiment behavior.

## Go and Java

Use the [remote client contracts](remote-clients.md) for the two generated SDKs. The live team manifest ETag identifies a signed lease. Use its numeric `payload.generation` for a transition, together with the matching `expected_generation`. Only the separate engineering kit profile uses the channel ETag for writes.

## Select a visit

Use [single-visit drafts](visit-scope.md) to edit one occurrence. Registered plans accept `edit_scope` with `base`, `agent`, `call` and `visit`. The CLI reads the same object from `platform plan --edit-scope FILE`. Prompt `visit` still selects which occurrence to run. Omitting the baseline executes one arm.

For Slides workflow previews and experiments, pass `target_visit` from 1 through 8, or omit it to edit every title. The response records matching `target_attempts` and an unvisited target remains explicit. `worker.slides_max_attempts` defaults to 1 and permits at most 3 total tries per native call. Only a proven pre-dispatch failure can retry. The [engine guide](engine.md) covers attempt records and exclusions.

## Start with no captured calls

Set `seed_demo_invocation: false` in the project YAML before initializing a new database. Existing history is preserved. The tutorial defaults to true for compatibility. When no demo exists, `GET workspace` returns `invocation: null` and the actual `invocations` list. Supply `inputs` or an explicit saved `invocation_id` for a prompt. Omitting both returns `FIXTURE_MISS` without calling the model. Workflow runs accept an independent `entry` and default to the configured brief.

## Inspect a draft before running

```sh
export PATH="$PWD/target/debug:$PATH"
contextplay calls --run demo-slides --path slides/title --attempt 1
contextplay replay demo-title --mode inspect
contextplay replay demo-title --dry-run
contextplay replay demo-title --include-audience false
contextplay replay --mode workflow --compare
echo '{"topic":"Colors","audience":"artists"}' | contextplay replay --inputs -
echo '{"brief":"Colors: contrast","audience":"artists"}' | contextplay replay --mode workflow --entry -
```

A preview includes changed pointers, the candidate revision, an input digest, the baseline generation, model calls and effects. Carry the returned `plan_digest` as `expected_plan_digest` on execution to enforce the preview. Server-side validation runs again. If the digest changes, request another preview. Inline fields accept the registered instructions and the audience inclusion flag. A context-only edit keeps the baseline instruction.

On the CLI, pass `--expected-plan-digest DIGEST` to the same replay command in place of `--dry-run`. An altered comparison setting, input, policy or production generation produces `STALE_PLAN` before inference. Use `--mode call` to require an instruction-only edit to a captured request. An audience inclusion change returns `REBUILD_REQUIRED`. The default `prompt` mode handles that reconstruction automatically.

## HTTP contract

Use `/v1/projects/studio` as the base path with the default project. Send JSON bodies. An independent production transition needs the generation you inspected. Team mode requires an idempotency key on project mutations and a matching `If-Match` on transitions.

| Method and relative path | Use |
| --- | --- |
| GET `workspace` | Current channel, example entry, captures, experiments, drafts, versions, datasets and audit |
| GET `runs/{run}/calls`, `invocations/{id}` | Filter calls with `?path=slides%2Ftitle&turn=1&visit=1&attempt=1&fidelity=exact` or retrieve a complete capture |
| POST `events:batch` | Submit an array named `events`. Each event carries an ID and an invocation. Reusing a changed event ID fails the batch |
| POST `replays:plan`, `experiments` | Preview or run one of the [supported scopes](engine.md). Supply `invocation_id`, `inputs` or a workflow `entry`. Omit `compare` for a single arm. Use `expected_slot_hash` to reject stale edits with HTTP 409. See the [Rust planner guide](planner.md). |
| GET `experiments/{id}` | Read a stored result, its plan and any comparison |
| POST `drafts` | Save `instruction` and/or `include_audience` as a reusable edit |
| POST `versions` or `revisions` | Lock the recipe from a `draft_id`, preserving its base revision |
| POST `cases` | Append `invocation_id` and optional `label` to a development `dataset_id` |
| GET `datasets/{id}` | Retrieve a dataset. Append `@1` to select version 1 |
| POST `search` | Run the four configured development variants. A winner is a proposal |
| POST `evaluations` | Score `revision`, `draft_id` or inline edit against `dataset_id`. Defaults to holdout. Set `compare` for paired scores |
| GET `channels/production/manifest` | Read the current generation and bundle. Team mode returns signed claims |
| POST `channels/production/transitions` | Submit `action`, `expected_generation` and, for promotion, `revision` and `evidence_id` |
| GET `audit` | Read the channel history |

```sh
curl -sS -X POST http://127.0.0.1:8417/v1/projects/studio/experiments \
  -H 'Content-Type: application/json' -H 'Idempotency-Key: studio-example-1' \
  -d '{"scope":"prompt","inputs":{"topic":"Colors","audience":"artists"}}'
# The candidate result is "Colors for artists". The trace is ["title"].
```

For a scripted CLI release test, use [the executable acceptance test](../tests/cli.mjs). It operates in a temporary directory. In your own project the following commands create permanent records. Replace the uppercase placeholders with the preceding JSON output.

```sh
contextplay draft --instruction 'Write a short title.'
contextplay version DRAFT_ID
contextplay evaluate --revision REVISION --check
contextplay promote REVISION --evidence EVALUATION_ID --generation 1
contextplay rollback --generation 2
```

`evaluate --check` returns a failing exit code if any case fails, while preserving the JSON report on stdout. Other errors are written to stderr. Use `contextplay api ENDPOINT` for GET and `contextplay api ENDPOINT FILE` for POST. A file may be JSON, YAML or `-` for standard input. Local event IDs and channel generations protect capture and release operations. General request receipts are a [team feature](team.md).

For the registered workflow service, see [plan, study, release and erasure contracts](platform-api.md). Authenticated workers can consume [committed invalidations and signed revocation proofs](team.md#follow-committed-release-changes). Operators can inspect [queue and capture counters](team.md#interpret-operational-metrics).

## Operator controls

A team policy with `source_grants` and `region` requires an explicit `"@slides"` source for the slide routes. The service rechecks grants before returning stored receipts, running queued work or releasing results. Channel manifest ETags cover the signed representation, including its expiry. A renewed signature can change the tag without moving the release. The event ID `demo-title` is reserved for the tutorial.

Saved request previews validate the shape and allowed instruction without synthesizing an answer. The [operations guide](operations.md) covers signed worker admission, source grants and backup recovery. The general platform's `platform.evaluation` policy is independent of the slide rubric.

A `worker.timeout_ms` expiry stops the local Slides workflow with `BUDGET_EXCEEDED` and leaves no partial experiment or invocation. A subsequent prompt run can still use the same draft without starting the worker. The loopback HTTP adapter separately reports [uncertain provider outcomes](adapters.md#opt-in-local-model-experiment).

## Admission and release controls

The optional [governance contract](governance.md) covers registered workflows under `/v1/projects/{project}/platform/workflows/{workflow}`. It adds signoffs, exception requests and decisions, incidents, follow-ups and [signed checkpoints](governance-checkpoints.md). The trusted team YAML sets the epoch, replacement digests, approval duties and time limits. The catalog, rollout and study policies come from the project YAML. The Slides endpoints retain their own approval flow.

For authenticated experiments see [queue limits and scheduling](team.md#queue-admission-and-scheduling). Send a slide experiment body to `POST jobs` or a registered operation and its request to `POST platform/workflows/{id}/jobs`. Submit an unexpired plan with its reviewed digest for a registered run. `queue.require_for_runs` makes these routes mandatory for supported operations. A full queue returns `429 QUEUE_FULL` with `Retry-After`. Reuse the same request key after the delay. Operators can read outstanding work and reserved and reconciled calls under `GET operations` → `queue`.

When [local autoscaling](autoscaling.md) is enabled on the API, operator-only `GET operations` adds `queue.autoscaling` with `enabled`, effective `max_slots`, `scale_up_step` and `idle_ms`. The accompanying `queue.leases` object reports `active`, `active_batch` (a subset of active) and `expired` for the caller's tenant and project. These values describe configured capacity and committed leases. Check worker lifecycle events separately for process availability. Both objects are omitted by default.

For queued registered `experiments` and `optimize`, authorized `GET jobs/{id}` responses include `study_pages` and `reused_pages`. A restart can recover verified synthetic pages. Poll the same job ID. Cancelling the job or reaching a terminal result erases its encrypted page bodies. See [recovery limits and failure codes](study-storage.md).

Registered studies report [group-weighted paired quality](platform-api.md#paired-quality-confidence). For a predeclared release criterion set `platform.evaluation.min_paired_quality_lower_bound` and `min_paired_quality_groups`. A missing bound cannot meet a configured floor. Unlabeled cases cannot silently improve a quality ranking.

Use the [backup and recovery drill](operations.md#backup-and-recovery-drill) for team data. Restores require a current authenticated deletion checkpoint and its independently trusted digest. Slides jobs and receipts have the reserved source `@slides` to preserve unrelated history through workflow erasure.

## Team encryption and review data

The [key envelope configuration](team-keys.md) is operator-only. Neither the HTTP API nor a workflow manifest accepts a key version, secret or envelope location. Stop services for a wrapping-key change and restart them with the same current pin. A process that loses its key session must restart before it can serve more project data.

Authorized team workspace responses retain `pending_reviews[].bundle`. The server reads this value from the encrypted evaluation. A candidate must match the current generation, baseline, policy, holdout digest, complete passing case count and revision digest. Inconsistent reviews are omitted. Approval fails with `INVALID_REVIEW`, staging with `NOT_STAGED` and promotion with `APPROVAL_REQUIRED` when that evidence is unavailable.

## Sign in to a team workspace

| Route | Behavior |
| --- | --- |
| `GET /v1/auth/config` | Public. Local mode returns `{"browser":null}`. Team mode includes the project. An issuer with no browser registration means API-only federation. See [issuer settings](federation.md). |
| `GET /auth/callback` | Team browser redirect for the authorization code flow. The callback clears its URL and passes the response to the initiating tab for validation and PKCE exchange. |
| `GET /v1/auth/session` | Team mode requires a current bearer for a human mapped to the configured browser client. Returns only `actor`, `tenant`, `project` and Unix `expires_at` with private, no-store caching. |

Invalid credentials return HTTP 401 with `UNAUTHORIZED`. In federation, Slides approvals and production transitions, and workflow reviews, transitions, revocation and erasure require recent human authentication. A 401 `STEP_UP_REQUIRED` includes a Bearer challenge with `acr_values` and `max_age`. Authenticate again before explicitly retrying. Permission checks still apply. The Slides workspace field `pending_reviews[].can_approve` describes reviewer eligibility. The write rechecks the stored revision, contributors, evidence, generation and current access.

Queued runs seal delegation metadata inside the encrypted job. Workers recheck authorization before work and publication. Event streams end on withdrawal. If access changes during a request, the API can return 401 `ACCESS_REVOKED`. Verify state after reauthentication before retrying a write. Previously issued leases retain their own expiration.

## Cancel work in team mode

Send `POST jobs/{id}/cancel` with an empty JSON object as the authenticated submitter. This endpoint uses the job ID for idempotency. Replay and payload permissions and any configured source grant are required. Successful cancellation returns `state: cancelled` with the attempt number. A repeated request returns the same state. A completed or failed job returns `409 JOB_TERMINAL`. Cancellation prevents later publication even if a running calculation takes time to stop. See the [queue guide](team.md) for polling and events.

## Workflow traces and fixture failures

Send protocol 1.0 stream metadata to `POST platform/workflows/{id}/events:batch`. Use `GET platform/workflows/{id}/traces` to search by time, version, binding and outcome, `traces?run=ID` for the causal graph and `fragments?run=ID` for arrival pages. See [the stream contract](traces.md) for role checks, cursor scope and `platform.trace_grace_seconds`. Existing observations retain their format. For pre-call comparisons, a framework start takes precedence over a completion snapshot. Conflicting starts leave the comparison unresolved.

Registered [tool bindings](runtime.md#fixture-and-effect-boundaries) can pin call permissions, source, connector, namespace, expiry and an explicit simulation contract. An unavailable matching read reports `FIXTURE_MISS`, duplicate identities report `FIXTURE_AMBIGUOUS` and expired fixtures report `FIXTURE_EXPIRED`. A withdrawn or expired binding reports `POLICY_DENIED`. Saved boundaries are subject to the same expiry checks. Prompt scope returns proposals only.

## Native application recovery

The Python SDK exposes [suspend and restore](native-forks.md) to trusted application registrations. The [operator guide](native-recovery.md) covers the optional encrypted vault, signed build settings, independent cancellation and restart checks. The host keeps configuration, deployment code, claims and tickets private. There is no HTTP endpoint for loading code or redeeming a native ticket.

## Metered local workflow calls

The optional [operator dispatch profile](dispatch.md) adds `dispatch_digest` to guarded registered plans. Use the same `expected_plan_digest` and stable request key when retrying an interrupted operation. A different profile returns `STALE_PLAN` before inference. An arm may report `DISPATCH_BLOCKED` or `DISPATCH_UNCERTAIN` and a study can report `call_count_complete: false`. An incomplete metered ranking returns no winner and includes `INCOMPLETE_DISPATCH` in the decision reasons. Reconciliation is a separate [local operator command](dispatch-ledger.md). The HTTP service never accepts the signing key or a provider destination.

## Registered request evidence

Registered previews and completed calls include [rendering provenance](render-core.md). Inspect `provenance.parts` for the source revision, role, content digest and message position of retained and discarded parts. An omitted message index on an older report supplies no position evidence. In current reports a dropped part has a null message index. A report that disagrees with the registered request fails admission with `WORKER_ERROR`. After a renderer change, obtain a new preview for any stale plan. The local renderer accepts authorized inputs from a trusted host and exposes no additional HTTP route.

## Dispatch storage policy

The [PostgreSQL authority](dispatch-postgres.md) uses the existing registered run, study and status contracts. The operator pins `platform.dispatch.config_sha256` for this backend. A missing or conflicting required pin rejects the plan with `POLICY_DENIED`. A changed approved profile can invalidate a saved plan. Reopen the preview only after verifying which authority owns the reservation. An unavailable ledger never enables unmetered inference. An ambiguous settlement withholds the result and can leave usage pending. A client cannot select a database, authority or witness.

Shared [PostgreSQL quotas](dispatch-quotas.md) apply when a worker requests a permit. A successful preview reserves no capacity. The dispatch CLI returns `RATE_LIMITED` on a quota refusal. Registered runs report `BUDGET_EXCEEDED` for that arm and stop further metered work. An incomplete study withholds release evidence. The operator can pin `postgres.quota_sha256` before initializing a campaign. The [recovery inventory](dispatch-postgres.md#check-all-campaigns-after-restoring-shared-quotas) is a local CLI operation with no HTTP route.

## Optional reviewed workers

[Offline admission](worker-supply.md) is configured on the host. Clients cannot select executable paths, admitted builds, public keys or review documents. With this policy active, worker-backed Slides plans and evaluations, registered workflow plans and studies add `worker_admission`. Its fields are `build_sha256`, `review_sha256`, `digest`, `tier` and Unix `expires_at`. Registered plans keep their configured `plan_ttl_seconds` and can expire sooner when the review ends. A new plan is required after an identity change. Registered leases and release evidence are also bounded by the review.

Missing, expired, changed or revoked trust can produce `WORKER_UNTRUSTED`. A queued request with an incompatible encrypted allowance fails with `INVALID_JOB`. Refresh affected previews and submit a new job after the operator restores matching trust. Direct Slides inference requires no Python process. No new endpoint is needed.

## Opt-in team measurements

Under `/v1/projects/{project}`, `GET operations` includes [objectives](objectives.md) when enabled for team operators. A runtime's fresh `POST platform/workflows/{workflow}/resolve` returns a compact signed `acknowledgement` alongside the lease. Send only `{"acknowledgement": proof}` with the same authenticated runtime identity and an Idempotency-Key to `POST runtime/{workflow}/acknowledgements`. The service deduplicates by signed pin and process. Read [the response and retry rules](distribution.md) and [client examples](distribution-sdk.md). The optional signal cannot renew, publish or change the installed pin.

## Optional team capture listener

With `collector.enabled` and `collector.split`, send only POST requests to `events:batch`, `platform/workflows/{id}/events:batch` and `platform/workflows/{id}/observations` under the existing project prefix to `contextplay collect --team team.yaml` (loopback port 8418 by default). All reads and other writes remain on the API. The [collector guide](collector.md) specifies roles, request limits, 408, 413, 415 and 429 responses and safe retries. The operator's `GET /v1/projects/{project}/operations` adds `collector` with epoch, policy SHA-256, limits, rolling usage and encrypted storage measurements when enabled.

## Immutable workflow detail reads

With team collector admission enabled, `GET /v1/projects/{project}/platform/workflows/{id}` can use a [derived encrypted copy](registry-storage.md). The response format, viewer and payload requirements, source grant and mandatory access audit stay the same. Lists, branches, release decisions and runtime resolution continue to use the project snapshot.

For operators, the project `GET /operations` response adds `collector.registry_rows` and `collector.registry_bytes` when metering is enabled. These count stored rows and ciphertext bytes in this scope. The separate limit equals `collector.snapshot_bytes`. A warm response can succeed during an object volume outage. Check `collector.storage_unavailable` for project storage health.

## Signed placement

Team project requests may include `X-ContextPlay-Placement-Epoch` with a canonical positive integer and `X-ContextPlay-Placement-SHA256` with the lowercase hex SHA-256 of the exact signed payload bytes. A hash requires the epoch. Direct callers can omit both. The server independently checks the pinned actor scope and destination against the current signed database record. A stale, expired, frozen or mismatched placement returns HTTP 503 with `PLACEMENT_UNAVAILABLE`. Successful enrolled responses include the epoch. If a digest was supplied and verified it is returned too. Job event streams end when ownership expires or moves.

For an enrolled scope the operator response adds `placement.cell`, `placement.region` and `placement.epoch`. Use [signed client routing](placement.md) to select a configured cell. Administrative installation is local CLI only. Reconcile an interrupted write with the original idempotency key.

## Local sidecar

The optional [restricted host](restricted-host.md) speaks [CP01 over a private Unix socket](sidecar-server.md#cp01-framing). It accepts the same bounded planner and renderer documents as the existing Rust process interface. [Python and Node](sidecar-sdk.md) authenticate the server challenge before sending resolved input and verify the single signed response frame. Protocol failures, timeouts and failed authentication produce `PlannerUnavailable` without automatic retry. Task cancellation and AbortSignal cancellation propagate to the caller. Workflow execution and the HTTP API are unchanged.

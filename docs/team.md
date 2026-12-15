# ContextPlay team pilot

This optional service shares registered workflows, experiments and Slides Studio between authenticated clients. Start with local mode for single-user work. The team profile needs a dedicated PostgreSQL database, a private local filesystem volume shared by the service and worker, and an independent key per tenant.

```text
Browser, SDK or CLI ── bearer token ──► Rust API
                                       ├── PostgreSQL project lock, receipts, jobs, approvals, audit
                                       ├── encrypted project snapshot on a private shared volume
                                       └── bounded experiment worker ──► isolated synthetic executions
```

## Start a disposable pilot

First run `cargo build --locked` and `uv sync --locked`. The commands below assume a private PostgreSQL server accepting the current user over its local socket and a new, empty project database. Set the socket directory for your PostgreSQL installation. For a fully disposable test with no preexisting database, run `npm ci --prefix sdk/typescript`, `npm test --prefix sdk/typescript` and `node tests/team.mjs` instead.

```sh
createdb contextplay_pilot
export CONTEXTPLAY_DB_URL="host=/tmp dbname=contextplay_pilot"
export CONTEXTPLAY_SIGNING_KEY="$(openssl rand -base64 32)"
export CONTEXTPLAY_SANDBOX_KEY="$(openssl rand -base64 32)"
export CONTEXTPLAY_AUTHOR_TOKEN="$(openssl rand -hex 32)"
export CONTEXTPLAY_REVIEWER_TOKEN="$(openssl rand -hex 32)"
target/debug/contextplay serve --team team.example.yaml
```

The random values above are for a disposable database. Preserve the same keys on all subsequent starts. Losing the tenant key makes its existing encrypted state unreadable. Store durable secrets outside the repository. Distribute the public verification key from the service's startup output to each SDK through trusted configuration.

For queued runs, start `target/debug/contextplay worker --team team.example.yaml` from a process with the same environment, YAML files, workspace and object volume. Use `--once` for one poll. The server also supports synchronous requests without this extra process. Use a private socket or protected network tunnel for PostgreSQL. The database client uses no TLS. Keep the HTTP server on loopback or behind a TLS reverse proxy. The binary does not terminate TLS.

## Protecting stored data

The quick start uses a direct data key. The optional [key envelope](team-keys.md) lets an operator rotate the key protecting that data key while leaving existing encrypted objects, job requests, results and receipts intact. Use a dedicated database per project. The [binding checks](key-binding.md) reject incompatible keys and stale configurations. Stop the API and workers before rotating. If a key session is lost, restart the affected process with the current trusted configuration.

PostgreSQL keeps only the policy and holdout digests, dataset ID and case counts in the Slides review score. The workspace and staging service reconstruct the approved bundle from the authenticated project evaluation. An inconsistent summary, missing evaluation, incomplete holdout or different revision cannot supply a staging manifest. The startup migration and the backup restore transaction remove the old duplicate recipe field. Existing dumps, database pages, logs and historical replicas may still contain earlier copies. Keep them access-controlled throughout their retention period.

## Switching a pilot to federation

Start with a fresh synthetic tenant where possible. For an existing pilot, drain jobs and stop **all** API and worker processes before changing the settings. Check that every existing actor maps to the same person or service. Preserve the project, tenant keys and object directory. Configure both processes from the same files. PostgreSQL pins the issuer and organization to the project scope and stores identity digests for local actors. Switching back to static credentials or reassigning the scope or a bound actor fails at startup.

Recreate candidate drafts and save and evaluate a fresh revision before requesting a new independent review. A legacy static approval cannot authorize a federated release. Registered workflows also need evidence that matches the current release policy. A disabled reviewer or lost workflow grant blocks new staging and promotion. New canary resolutions fall back to stable. Already issued leases remain usable until their expiry unless independently invalidated. Existing stable releases stay in place.

## Identity and permissions

Each token resolves to an actor in one tenant and the project configured by `config.yaml`. The [example](../team.example.yaml) uses two actors. In the static pilot, additional tenants need separate keys and unique bearer tokens. The [federated pilot](federation.md) maps a signed identity to a local member and requires a different organization per tenant. Restart both processes to apply changes to memberships.

| Role | Ability |
| --- | --- |
| viewer | Read catalog metadata, branches, channel states, audit and observed graph metadata |
| payload | Combine with viewer for contexts and results, or with a mutation role to process fixtures |
| editor | Import, branch, version and merge with payload access. Submit observations |
| replay | Create plans, run experiments or jobs and cancel owned jobs with payload access |
| labeler | Author datasets or create cases with payload access |
| collector | Submit allowed observation and capture batches |
| runtime | Resolve signed manifests and publish trusted canary telemetry |
| reviewer | Approve or reject workflow evidence by another author with payload access |
| publisher | Stage, run canaries, promote, revoke and roll back |
| operator | Read aggregate queue, capture coverage and release activity from `GET operations` |

Combine roles where appropriate. In particular, editors using the browser need viewer access. Use the connection dialog for a static team token. For federation, use organization sign-in. An API-only issuer configuration disables both browser login methods. For remote CLI commands set `CONTEXTPLAY_URL=http://127.0.0.1:8417` and `CONTEXTPLAY_TOKEN`. Never put credentials in a prompt or a request body. A viewer without payload access can use **Workflow metadata**. An operator can open **Operations** to see the project aggregates and distinguish recorded zeros from unmeasured metrics. See the [browser workbench guide](platform-workbench.md#monitor-project-operations).

## Platform approvals, leases and invalidation

For [governed releases](governance.md), configure [duty assignments and binding replacement](governance-team.md) before admitting work. The team API enforces independent approval of shared bindings and data changes, mandatory canary promotion, bounded study exceptions, emergency follow-up and signed decision checkpoints.

Use [the platform routes](platform-api.md) under `platform/workflows/{id}`. A complete offline evaluation on a separate holdout can issue evidence. The author cannot approve their own experiment or candidate. Submit independent approvals for staging and production. Include `If-Match` equal to `expected_generation` for transitions and revocations, including generation zero. The release event and encrypted state pointer commit in the same PostgreSQL transaction. An in-flight run keeps the pin it received at entry.

The team server attaches an Ed25519 signature to platform resolution, review, revocation and qualifying evaluation responses. The signature covers the RFC 8785 serialization of `attestation.payload`, including tenant, project, workflow, kind, actor, issuance, expiry and the record. Verify the signed record itself. Acquire the public key separately from the team administrator. Never infer trust from a response's outer fields. Reusing the original resolution key triggers a lease and revocation check before the server can return that pin again.

The operator controls `platform.rollout` in the project YAML. With monitoring enabled, collect measurements for both the stable and candidate cohorts, then apply the configured error, latency, cost and quality limits. Policy violations in the candidate can stop a rollout immediately. Record actual runtime outcomes only. Use a separate runtime token for telemetry. A local client that never rechecks a lease can only learn of a revocation at refresh or expiry.

## Slides Studio approval and staging

An editor saves a version and runs a holdout evaluation for that revision. A passing result creates a time-limited pending review. For federated approvals the version must be persisted. The first save records the saving actor and all drafters of the same content in this scope up to that point, including copies and saves by revision. Later copies cannot rewrite this record. The reviewer must be independent of those contributors and the evaluator. A different reviewer posts `{evidence_id, revision, expected_generation}` to `approvals`. This advances staging and makes the signed candidate available at `channels/staging/manifest`. The production channel remains unchanged. The publisher sends the same fields and `action: promote` to `channels/production/transitions`. The underlying service repeats its evidence checks. Rollback is a publisher action with `action: rollback` and the current generation.

Send a unique `Idempotency-Key` on each POST that changes the project. Reuse it only for the same operation. Receipts are scoped to the actor and project. Job cancellation uses its job ID directly. Provide a matching `If-Match` generation for a production change. The API serializes project changes with a PostgreSQL row lock. The project pointer, generation, successful response receipt and outbox event commit together. A changed generation, grading policy or holdout invalidates the staging lookup. Already issued pins remain valid until expiry. Resolving production inside an existing run never changes its original pin.

The staging regression checks in `tests/team.mjs` exercise promotion, rollback, expired review grants, altered grading policy and altered holdout digests in a disposable cluster. A new staging lookup returns HTTP 404 in each stale state.

## Jobs and recovery

For general workflows, send `POST platform/workflows/{id}/jobs` with `{"operation":"runs","request":{"plan":"PLAN_ID"}}`. For a study, use `experiments` or `optimize` as the operation and provide its normal request body. The plan or baseline must exist. Get state, attempt and result from `GET jobs/{id}`. For a live stream use `GET jobs/{id}/events` with the bearer header and read `text/event-stream` until a terminal state arrives. Reconnect to get the latest state after an interruption. The stream contains identifiers and state only. View aggregate queue age and lease recoveries through the operator route. Job reads and events do not take the project's mutation lock.

Cancel a queued or running job with `POST /v1/projects/studio/jobs/{id}/cancel` and JSON body `{}`. The submitting actor needs replay and payload permissions and a current grant when source grants are configured. Cancellation returns the opaque job ID, `state: cancelled` and its attempt number. Repeating it returns the same terminal state. Completed or failed jobs return `409 JOB_TERMINAL`. Job polling returns a null result, and its event stream ends after emitting cancellation. Aggregate queue metrics count cancelled jobs alongside other outcomes.

Cancellation changes the job row without taking the project's mutation lock. A worker waiting for the project lock rechecks its lease at admission. An admitted synthetic attempt can finish within its local execution deadline so it can clean up. Its result, project snapshot pointer and response receipt cannot commit after cancellation wins the job row.

Use **Cancel job** in the platform workbench's queue progress dialog to send the same cancellation request. **Close progress** closes the dialog and leaves the job running.

The worker schedules tenants by their reserved model calls and configured weights. It renews its lease every third of the configured interval. Claims check the actor's current worker permissions. The generation fence prevents an old or expired worker from committing. The encrypted job carries a fixed route and request. No externally billed experiment is eligible.

For Slides Studio, POST a regular experiment request to `jobs`. The worker leases a row with `SKIP LOCKED`, checks the submitting actor, compares the persisted plan with the current plan and rejects a stale pin. An expired synthetic job can be claimed again, with at most three execution attempts.

Each admitted operation registers an opaque ID in PostgreSQL before creating its private SQLite scratch directory. Mutations reuse that ID for a fresh AES-256-GCM encrypted snapshot. The worker flushes the snapshot and its directory before the project pointer, receipt, and job state commit. A source grant is checked before restoration and again at commit.

The worker sweeps up to 32 registered objects per pass. Successful requests also attempt cleanup for their own project. The sweep takes the project row without waiting for a live transaction, then checks a per-project filesystem lock and the committed pointers. This lets recovery remove abandoned plaintext scratch and unpublished or superseded ciphertext after a worker is killed, even if a commit's acknowledgement was lost. The collector preserves current snapshot files and leaves paths outside the intent inventory alone. The shared private volume must support cross-process advisory file locks and durable directory sync. Keep both the active encrypted blobs and the PostgreSQL metadata and keys in quiescent backups. Exclude private scratch from backup copies.

Use synthetic data. The project lock spans evaluation, the temporary database is plaintext during execution, and the deployment trusts its host processes. Key rotation, source-system permissions, remote sandboxing and production load targets need independent validation before a sensitive deployment.

## Queue admission and scheduling

Use the same [team YAML](../team.example.yaml) on all API and worker processes serving a project. The project operator sets `queue` limits and an optional `queue_weight` for each tenant. The default weight is 1 and the allowed range is 1 through 100. The service serializes schema changes with a PostgreSQL transaction lock and records the applied schema digest. Simultaneous worker starts reuse an initialized schema.

```text
HTTP request → authorization → project lock → receipt lookup → capacity check → sealed job
Worker poll → scheduler lock → available tenant heads → reserve calls and lease → commit
Worker execution → project transaction → lease and grant checks → result and charge → commit
```

| Setting | Default | Enforcement |
| --- | ---: | --- |
| `outstanding_jobs` | 128 | Per tenant and project. Queued and running work, including expired leases, occupies capacity until terminal or removed. |
| `outstanding_bytes` | 33554432 | Total encrypted request bytes across that outstanding work. |
| `outstanding_calls` | 8192 | Calls reserved by outstanding jobs. A run uses its immutable plan. A study uses its declared `max_calls` or the worker ceiling at submission. A zero-call inspection reserves one scheduling unit. |
| `calls_per_minute` | 2048 | Rolling 60-second reservation window per tenant and project. Each lease attempt reserves its full allowance before dispatch. |
| `running_per_tenant` | 1 | Maximum active leases for that tenant in the project. A project snapshot still has one writer per tenant. |
| `running` and `running_batch` | 8 and 4 | Active leases across the configured project pool. The second limit bounds matrix experiments and optimization so they cannot fill every slot. |
| `quantum_calls` | 1 | Each scheduling round adds this many call units times the tenant weight to a ready tenant’s balance. |
| `retry_seconds` | 5 | Suggested delay in the HTTP `Retry-After` header when outstanding work has filled a queue. |
| `require_for_runs` | false | Set to true to require queued submission for new slide experiments, registered runs, matrix experiments and optimization. Clients must submit to the corresponding jobs route. |

All capacities are positive. Both the batch and per-tenant limits must fit within the total running limit. Keep the queue policy and each tenant's weight consistent across workers. Different workers can serve different subsets of the project. New jobs record the reserved call count and class inside their authenticated ciphertext. Pre-migration jobs without a ceiling use the worker maximum and conservatively count as batch work.

The scheduler locks at most one ready head per eligible tenant using `SKIP LOCKED`. It uses weighted deficit round robin, retaining the cursor and unused credits in PostgreSQL across worker restarts. A heavy request can accumulate credit across rounds. A tenant at its rolling limit waits for capacity while other tenants remain eligible. The lock ends before worker execution. The default worker processes one job at a time. [Optional autoscaling](autoscaling.md) admits concurrent jobs within each process and drains on shutdown. Project caps also apply to workers with disjoint tenant sets.

A successful completion with verified counts releases the unused portion of its rolling reservation. Failed, interrupted or uncertain attempts retain the full charge through the window. An expired lease needs another reservation before retry. The rolling limit measures calls admitted at lease time. The scheduler uses the declared ceiling for fairness. These figures do not measure provider-generated tokens, wall time or invoices. Team inference stays offline. Synchronous routes have separate worker limits. The queue controls do not cover search, slide grading, provider quotas or paid external dispatch.

Retry `429 QUEUE_FULL` with the same body and key after capacity frees. A refused admission creates no job or success receipt. Exact retries of accepted requests keep the original job at capacity. A request that cannot fit an empty queue gets `422 BUDGET_EXCEEDED`. A changed or expired registered plan gets `409 STALE_PLAN` before enqueueing and is checked again on dispatch. A direct request blocked by queue policy gets `409 QUEUE_REQUIRED`.

Operators see scoped outstanding job, encrypted byte and call totals under `GET operations` → `queue`, plus `reserved_calls_60s`, `charged_calls_60s` and configured limits. Accounting records carry an opaque charge ID, scope, timestamp and counts. They never include prompts or results. Run `node tests/queue.mjs` after building Rust to exercise the disposable PostgreSQL scheduler.

## Follow committed release changes

Use an authenticated runtime or payload viewer to call `GET /v1/projects/studio/invalidations/research?cursor=0&limit=50`. The service returns `items`, a string `next_cursor` and a boolean `more`. Process each page in order. Resume with its cursor even after an empty page. Each change carries its workflow, kind, environment, generation and cursor. Review, rollout, automatic stop and deletion hints initiate a fresh lookup or invalidate a cache. A hint alone never authorizes a new version. A revocation includes a newly signed minimal record the SDK can verify without seeing the operator's reason. Erasure applies to all environments. The stream is scoped to the authenticated project and tenant, and omits prompts, cohort values and user inputs.

A dedicated `eraser` can retire a workflow as described in the [erasure protocol](platform-api.md#preview-and-erase-a-workflow). The supplied author and reviewer lack this capability by default. Use a disposable database for the destructive test. Historical backups and clients that missed the notification have separate lifetimes.

## Interpret operational metrics

`GET /v1/projects/studio/operations` needs the operator role. The queue counters are current state. Outbox totals cover committed capture batches and channel transitions. Accepted observations contribute once per event ID to a framework count. Incomplete counts include errors, cancelled calls, synthetic events and other statuses outside complete. They describe observed events and cannot count calls that never reached the collector. Capture bodies remain separate from these counters.

Blocked effects count staged writes on completed run responses. Stale pins, missing inputs, reconstruction mismatches and promotion failures count rejected HTTP attempts, including retries, on a best-effort basis after rollback. Invalid authentication and failures before dispatch are excluded. Rollbacks include automatic stops. Null propagation latency and paid retry fields mean the deployment has no such measurement. The private queue status API remains accessible during a long workflow. The counters do not measure general provider traffic or sustained throughput.

## Service measurements

Enable the optional [objectives configuration](objectives.md) on the API and worker. The [Operations panel](objectives-ui.md) uses operator access. Runtime members can acknowledge a verified generation using [the SDK helpers](distribution-sdk.md). Each runtime needs a distinct member identity for separate counting. Default deployments omit these reports and proofs.

## Bounded capture

See [team intake](collector.md) to share rolling limits, separate capture traffic and rotate admission policy. Migrate with the current team API before creating recovery evidence. Stop workers, API and collectors before backup and restore. Recheck [collector continuity](collector-tests.md) before reopening.

## Registry availability

Team control listeners with collector admission can share [encrypted immutable workflow copies](registry-storage.md). Upgrade all listeners together. The schema adds a disposable table and a default-false source flag on access records. Test authorization and recovery with the [replica drill](registry-tests.md).

## Signed workspace placement

The [operator procedure](placement.md) covers offline authorization, preflight and handoff for each tenant and project. The installer, API, collector and worker participate in the same PostgreSQL fence. A stale owner cannot warm a cache, claim a job or keep a stream open after the move. Configure separate listener groups for independently restarting scopes. On worker polls, a stale tenant is excluded and valid siblings remain eligible. Follow [frozen recovery](governance-recovery.md#placement-continuity) before using backups from an enrolled database.

A job event subscription rechecks identity, source permission and placement on each poll. If a grant is withdrawn, the old stream closes. Restoring permission lets the user open a fresh stream. The cancellation test reads the queued event, holds the withdrawal until closure and verifies the subsequent cancellation on a new authorized connection.

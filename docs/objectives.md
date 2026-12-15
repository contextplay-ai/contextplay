# Measure team service objectives

Chapter 42 proposes starting targets for benchmarking. Use the team pilot with synthetic traffic to evaluate them. The local Slides project continues to run offline. Collection is off by default. Turning it on adds server observations, optional proof delivery and an [Operations panel](objectives-ui.md). It does not authorize deployments, affect promotion thresholds or send alerts externally.

## Configure and inspect

Use the annotated block in [team.example.yaml](../team.example.yaml). A minimal configuration adds the following top-level fields to an existing team file.

```yaml
region: test-east
objectives:
  enabled: true
  cell: lab
  deployment: pilot-1
```

Keep region, cell, deployment, time limits and collection settings consistent across the API and workers serving that installation. After restarting, open Operations with an operator credential or run the following against the disposable server.

```sh
curl -fsS -H "Authorization: Bearer $OPERATOR_TOKEN" \
  "$TEAM_URL/v1/projects/studio/operations" | jq '.objectives'
```

The response is scoped to the operator's tenant and project. A missing field indicates collection is off. The report distinguishes `observed`, `partial` and `unavailable`. Observed samples can cover a small part of the reporting window. A null rate or percentile means no denominator or no finite percentile bound. Inspect counts, overflow and the oldest and newest minute alongside any percentage.

```mermaid
flowchart LR
    A[Authenticated project handler] --> B[Request outcome]
    A --> C[Committed capture counts]
    B --> D[Bounded local channel]
    C --> D
    D --> E[PostgreSQL minute histograms]
    F[Queue admissions and claims] --> G[Operator report]
    H[Signed process acknowledgements] --> G
    E --> G
```

## Read each measurement

| Field | Count and clock | Initial benchmark |
| --- | --- | --- |
| `registry` | Registry reads and writes, including a lease resolve as a read and conditional HTTP 304 as success | 99.95% eligible requests succeed |
| `registry_read`, `registry_write` | Handler latency by operation, separate successful p95 and p99 upper bounds | Regional reads under 150 ms p95 |
| `plan` | Slides replay plans and registered workflow plans, including server waits and artifact loading, excluding model generation | 95% successfully handled within 500 ms |
| `capture_requests` | Batch and observation HTTP attempts, including retries and rejected inputs | Separate intake from committed records |
| `summary`, `trace`, `observation` | Fresh Slides summaries, registered trace events and observation records, weighted by count from storage entry through synchronous indexing and commit | 99.9% of accepted summaries available within 60 s |
| `queue_admission`, [queue](queue-sli.md) | Submission HTTP outcomes, then separately the cohort from admission to first durable interactive claim including pending and overdue jobs | 95% start within 10 s |
| [distribution](distribution.md) | Ordinary stage, canary and promote updates by generation and region, using runtime signals before and after the transactional outbox write | 99% of observed healthy processes acknowledge within 60 s |

The server handler clock starts before authentication and body buffering. It includes both for identified projects. It ends when the service builds the response. Unknown credentials, transport, proxy time, client dispatch, stream completion and independent read probes are outside this measurement. The plan measurement mixes cold and warm requests. An accepted capture becomes readable on commit. The timer measures that server path and does not establish end-to-end query availability. Cached receipt retries contribute an HTTP attempt only. Duplicate records are reported separately. Inspect client delivery drops independently. Run the [verification exercises](verification.md) before interpreting results.

Registry traffic includes manifests, invalidations, registered workflow discovery, environments, branches, versions, reviews, audit, resolve, approvals and related release mutations. Unrelated job inspections, operations polling, provider inference and acknowledgement calls do not contribute. Eligibility includes internal errors, overload, timeouts and interrupted handlers. Authenticated denials, policy rate limits, conflicts and invalid calls appear separately. A successful request meeting its configured bound contributes to `on_time`. Its fraction uses all eligible attempts. The percentiles use successful samples only. An overflow sample exceeds the largest bucket. The configured bounds are exact histogram edges. Request histograms group by project, service, region, cell and deployment profile. Changes to these labels or request time bounds start a separate series. Queue and distribution use their own project cohorts.

## Respond to gaps and burn

Each request window spans the current partial UTC minute and the preceding minutes up to the configured length. The longest report covers 43,200 minutes. The registry burn multiple is the observed failure fraction divided by the permitted failure fraction. With the defaults, a 1% error rate consumes 20 times the budget. An alert requires both the five-minute and one-hour windows to reach 14.4 times the budget with at least 20 eligible requests each. Inspect failures and queue depth, check recent changes and pause risky updates under the operator's incident procedure. Escalate suspected exposure and uncontrolled actions immediately regardless of these measurements.

- `insufficient_data` indicates small samples. `incomplete` indicates known loss. A measured alert stays visible through partial coverage. Neither state supports a pass decision.
- The bounded in-process exporter batches increments outside the project transaction. It never retries an uncertain increment. Inspect `local_export` for pending measurements and process-lifetime dropped and unconfirmed counts. A persisted `last_export_gap` is a Unix timestamp. A gap marks the profile partial for 30 days. The exporter checks even idle projects and retries failed gap writes. Process death or total database loss can hide missing records.
- Objective read failures leave ordinary operation counters available. Inspect database latency and permissions before increasing the buffer. Avoid publishing application payloads, user identifiers or raw SQL values in metrics.
- Bounded maintenance runs at startup and approximately once a minute for configured projects even when collection is off. It expires old histogram rows, loss markers and process signals. Backlogs may require multiple passes. The default process retention is one hour. Normal erasure and tombstone replay delete matching signals. Apply separate retention to backups and decommissioned scopes.
- Publication time approximates commit using the outbox insert before final authority checks. Slow authorization can consume part of the acknowledgement budget. Release distribution uses a separate [compact signed proof](distribution-sdk.md). Revocation remains governed by the lease and invalidation policies. Acknowledgement never extends a lease.

## Verification boundary

[Service tests](objectives-tests.md) use disposable PostgreSQL. The [governance test](../tests/governance.mjs) measures a real canary promotion. The [distribution test](../tests/distribution.mjs) also injects deterministic publication times to exercise late and missing signals. The [trace test](../tests/traces.mjs) checks Python and Node intake. The [team test](../tests/team.mjs) exercises Slides intake, live erasure and restored deletion. Run the full command in [verification](verification.md).

Production qualification requires sustained representative traffic, independent client and query probes, warm and cold comparisons, regional measurements, external alert delivery and incident exercises. The dashboard does not implement an on-call paging service.

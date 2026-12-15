# Measure registered release distribution

Enable team objectives to measure acknowledgements for ordinary registered
releases. Give each runtime process its own authorized `runtime` member.
Several processes sharing a credential count as one process. Use the operator
region from team YAML, which defaults to `local`. A runtime request cannot
choose its region, process identity or timestamp.

```yaml
objectives:
  enabled: true
  distribution:
    health_seconds: 120
    ack_seconds: 60
    heartbeat_seconds: 10
    retention_seconds: 3600
    max_processes: 128
    max_signals: 10000
    report_limit: 30
```

The health and acknowledgement windows accept 1 through 3600 seconds.
The heartbeat spacing must be positive and at most the health window.
Retention accepts 60 through 604800 seconds and must exceed the sum of the
health and acknowledgement windows. The remaining limits bound distinct
processes per workflow environment, stored signals per tenant project, and
candidate updates in an operator response.

## Acknowledge a verified release

Resolve a fresh pin and verify it with your SDK's existing registry trust.
After accepting it, send the compact `acknowledgement` field from the resolve
response to the team service with the same runtime credential. Use a fresh
resolve for each heartbeat. Reusing a proof will never add another signal or
renew its health. Rapid refreshes of a generation are coalesced using the
heartbeat spacing. A fresh proof for the current generation can be accepted
immediately after a transition.

```http
POST /v1/projects/studio/runtime/research/acknowledgements
Authorization: Bearer <runtime credential>
Idempotency-Key: <request identifier>
Content-Type: application/json

{"acknowledgement": {"payload": { ... }, "signature": "..."}}
```

A successful response contains `{"recorded":true}` for a new signal or
`{"recorded":false}` for a duplicate or coalesced signal. Stale proofs get a
conflict response and require a fresh resolve. A busy release returns a
temporary service-unavailable response. Retry once the release is available.
Capacity rejection is reported separately.

The compact proof is Ed25519 over the RFC 8785 canonical payload prefixed by
`ContextPlay\0distribution-ack\0v1\0`. It identifies the authenticated actor,
tenant, project, workflow, environment, generation, pin and server issuance
and expiry. Key ID and epoch identify the signing policy when configured.
It carries no model inputs, prompts, outputs or cohort assignment. An
acknowledgement records a measurement and cannot renew a lease or affect a
release decision.

## Read the operator report

`GET /v1/projects/studio/operations` exposes `objectives.distribution` to
the operator. Each row is keyed by an opaque release reference, generation
and region. The release reference groups a workflow environment across its
generations and can change when the signing key rotates. No workflow name,
environment name or process identity appears in this response.

Stage, canary and promote transitions start an observation window. The
eligible cohort is the distinct set of authenticated runtime members with
accepted signals in the health window before that update. A new process
joining after publication does not change that denominator. Publication and
observation time are assigned by the server. The report counts the first
recorded acknowledgement for that exact generation in the member's region.
The four result counts partition the eligible cohort.

| Field | Meaning |
|---|---|
| `acknowledged` | First signal arrived by the configured deadline. |
| `pending` | No signal has arrived and the current update still has time remaining. |
| `late` | First signal arrived after the deadline while that generation was current. |
| `unconfirmed` | No signal arrived before reporting or the update was superseded without a signal. |

A later release, revocation or automatic rollback ends measurement for the
previous generation. Critical revocation uses the existing signed
invalidation and lease controls. A report with no eligible processes supplies
no evidence about distribution performance. `cohort_may_be_partial` indicates
recent measurement capacity saturation. The 99% objective applies to on-time
acknowledgements in an adequately observed cohort. The report measures observed
receipt of the release proof and derives no claim about application behavior
after receipt.

Run the disposable local PostgreSQL regression with `node tests/distribution.mjs`
after building the service with `cargo build --locked`.

## Clock and cleanup

The service uses the transactional outbox insert time just before final release authorization. A slow authorization consumes part of the observed budget. Reports omit future observations and future outbox records following a clock correction. The [retention sweep](objectives.md) remains active when new measurements are disabled. Workflow retirement and deletion replay clear its process signals.

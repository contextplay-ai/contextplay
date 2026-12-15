# Governed releases for registered workflows

A reviewer can approve an unshared literal prompt change after the paired study passes. A change to memory also needs the binding owner, data owner, security reviewer and service owner. ContextPlay reconstructs this difference from the two saved versions and checks each reviewer against the current team authority.

This is an optional team policy for registered workflows. The default local project, Slides Studio and its release API retain their existing behavior. Use the team API or CLI for the new actions. The browser has no dedicated signoff or incident form.

## Set up a disposable pilot

Use the [team setup](team.md) and [authority assignments](governance-team.md). Enable `platform.rollout.enabled` in [config.yaml](../config.yaml) and configure the trusted team file as follows.

```yaml
governance:
  enabled: true
  epoch: 1
  followup_seconds: 86400
  exception_seconds: 0
```

Assign independent human credentials before first use. A binding owner lists exact names such as `research/analysis/analyze` in `owns_bindings`. With federation, require active human identities and current step-up for sensitive actions. Stop old binaries before enrollment. Use a fresh project for testing. Enrollment persists in PostgreSQL, and reverting the YAML cannot disable it. A policy change requires [explicit replacement](governance-team.md#change-the-authority-policy). Drain or resubmit older queued studies under the new policy.

Only a workflow from the trusted operator catalog with its registered default can serve governed releases. The service checks the bytes it parses against the startup policy, including first registration. Keep the mounts immutable. API imports remain available for experiments. Migrate by registering a new workflow ID for changed manifests. An incumbent release from before enrollment requires an operator migration or recovery to the catalog default.

## Take a change through review

Use the [study API](platform-api.md) to obtain a winning experiment with independent holdout evidence. The examples below are relative to `/v1/projects/studio/platform/workflows/research`. Authenticate as the relevant actor, use a fresh idempotency key per action and send the current generation for the destination. Reuse the same key only for retries of that action.

| Effective change | Required signoffs before the independent project review |
| --- | --- |
| Unshared literal system or user prompt at one binding with unchanged template reads | None. Omit the plan. |
| A dimension owned by a declared component, multiple prompt bindings, ordinary example turns or context window | Each changed binding needs its owner. Provide a compatibility plan. |
| Changed template reads, examples with source references, model, memory, retrieval or other data-sensitive context | Each binding owner plus separate data, security and service owners. Provide all seven plan fields. |

A change to a [component dimension](components.md) requires at least the shared review even when a manual edit affects one literal. Data-sensitive changes still require all specialists. For affected declarations, `impact.registered_components` maps IDs to registration revision digests. Inspect the candidate's version state for its new pins. Evidence and signoffs apply to the exact evaluated version in each workflow. Review other consumers separately.

The impact lists changed bindings and downstream agents within this workflow. An owner can cover several assigned bindings. An author cannot approve their change, and the final reviewer and specialist duties must be independent. Mandatory contract, tool, isolation, evidence and budget checks still apply. A signed description of a test is an attestation by the signer. It cannot establish that an external system actually ran that test.

For a shared change, the owner sends a request like this to `POST /signoffs`.

```json
{
  "experiment": "winning-study-id",
  "environment": "staging",
  "expected_generation": 0,
  "duty": "binding_owner",
  "decision": "approve",
  "plan": {
    "compatibility_plan": "Compare both downstream summaries against the saved contract and restore the previous binding on regression."
  }
}
```

For a data change, include `purpose`, `data_flow`, `destination`, `permissions`, `isolation_test` and `rollback_test` alongside `compatibility_plan`. Each field takes a nonempty string of at most 1024 bytes. Use exactly the same plan for every signer. The other duty values are `data_owner`, `security_reviewer` and `service_owner`. A later `reject` supersedes approval for that duty. The latest decision governs even when an older signoff would otherwise qualify.

1. The project reviewer sends the same body without `duty` to `POST /reviews`. The approval names the derived class, impact, signoff IDs and plan digest.
2. The publisher stages that approval through `POST /transitions`. Repeat the review process for the exact destination, candidate and evidence.
3. Open a monitored canary with the destination review. Collect pinned control and candidate [telemetry](platform-api.md#monitor-a-canary-and-revoke-a-version). Promotion requires a passing canary with the same review and evidence. This applies to every destination other than staging.
4. A superseded approval, expired evidence, changed worker or withdrawn authority blocks fresh provisional allocations or activation. Existing stable versions survive ordinary review expiry. Use emergency revocation to invalidate a known bad version and its leases.

## Limit an exception

The maximum lifetime is 86400 seconds. Zero disables exceptions. With a nonempty study allowlist, a replay operator may request one excluded literal system or user prompt dimension, preserving the same template references. Send exactly these fields to `POST /exceptions`.

```yaml
owner: analyst
environment: production
baseline: current-stable-version-id
expires_at: 0  # Replace with an absolute Unix second inside the configured window.
reason: Evaluate shorter wording for the synthetic fixture.
exposure: One registered workflow on the isolated test worker.
controls: Retain normal holdout and canary checks.
dimension:
  path: /analysis/analyze/system_prompt
  values: ["Separate observations from assumptions."]
```

A separate security reviewer sends the request ID and a decision to `POST /exception-decisions`, for example `{"exception":"request-id","decision":"approve"}`. The owner supplies the returned **decision ID** as `exception` in `POST /experiments` or `POST /optimize`, with `scope: workflow`, the identical baseline and exactly that dimension in `dimensions`. The exception cannot change tenants, destinations, model or tool permissions. The study and release evidence inherit the deadline. A later rejection blocks use of the prior approval, including queued dispatch. Only staging and the named destination are eligible.

## Respond to an incident

An on-call publisher supplies the usual rollback transition or revocation fields plus an incident identifier and recent health observations. Use Unix seconds no more than five minutes old, an error fraction from zero to one and latency in milliseconds. These are operator-provided observations.

```yaml
incident: incident-043
health:
  observed_at: 0  # Replace with the observation time.
  error_rate: 0.13
  latency_ms: 425
```

Rollback can clear a canary without changing the incumbent. Restoring another version requires the compatible, unrevoked catalog default or a previous ordinary governed publication in that environment. Releases relying on temporary exceptions are ineligible for emergency restoration. Revocation skips such fallbacks and blocks resolution if no safe version remains.

Read `GET /incidents`. A different reviewer must submit `POST /followups` with the stored `incident_id` and `notes` of at most 2048 bytes. Every outstanding incident blocks new forward releases across the workflow. Late follow-ups are marked. Further emergency action and automatic canary stops remain available.

## Retain evidence and repeat checks

Follow the [governed recovery drill](governance-recovery.md) before opening a restored service. The independently authenticated database checkpoint and the signed workflow decision history serve different purposes. Keep the latest of both under separate custody.

A payload viewer can inspect `signoffs`, `exceptions`, `exception-decisions`, `incidents`, `followups` and `decisions`. Fetch the entire decision history without pagination and [verify its signed checkpoint](governance-checkpoints.md) against a separately retained anchor. The chained records cover committed decisions, including explicit rejections, with scope, actor, authority, request-key digest, time, policy, evidence and before/after state digests. Private text stays in restricted records. Access denials are recorded separately. The checkpoint does not cover arbitrary denied requests or replace independent retention.

Run the [PostgreSQL regressions](governance-tests.md) and the verifier tests in the locked environment. These use disposable actors, synthetic inputs and local storage. The operator still owns external archival, real identity assurance, cross-workflow impact review and escalation. Review cost and reliability weekly, permissions and recurring exceptions monthly, and recovery and sensitive integrations quarterly or after a material change.

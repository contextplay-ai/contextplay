# Customer worker control ledger

The optional customer-worker profile keeps one control ledger for a tenant,
project and region. The SQLite database contains queue metadata, configured
inventory, lease fences and digest-only outcomes. The execution host keeps the
fixture, provider requests and responses locally. The HTTP authority authenticates
roles and nonces separately from the ledger and signs its successful responses.

## Admission and leasing

The database pins the complete operator policy on first use. Reopening it with
different scope, authority, inventory, allowed tasks or limits fails. Keep the
ledger with its original policy. Provision a separate ledger for a new policy
after draining the old one.

An authenticated worker enrolls with the exact configured inventory and gets a
new session. Re-enrollment revokes running attempts for the previous session.
Heartbeats refresh availability and return the currently assigned attempt IDs.
The attempt expiry is fixed at issue. An expired heartbeat cannot revive the
session. The worker can enroll again using a fresh authenticated request.

Submitters supply an idempotency UUID and an exact operator-approved task.
The same actor and key return the original receipt. A changed task with the same
key conflicts. The total history cap includes terminal jobs and reserves those
idempotency keys. Admission returns a capacity error when full. Retrying an
existing key still returns its receipt, including after policy expiry. There
is no automatic eviction.

The scheduler selects the oldest queued compatible job. It checks the configured
worker inventory and its slot count, the scope-wide running limit, and the
attempt ceiling inside the same SQLite transaction. New submissions need a
current signed policy. A grant ends no later than its policy expiry. Queued
and running jobs whose policy expires become terminal failures with code
`DEADLINE`. It revokes expired or
heartbeat-abandoned attempts before issuing a replacement. Each new attempt has
its own UUID, incrementing ordinal, bound worker and session, and expiry.
Retry after lease loss is limited to the allowlisted offline synthetic tasks.

## Completion and recovery

Completion requires worker, current enrollment, job and attempt IDs and an
unexpired attempt. The outcome includes SHA-256 digests, the pinned policy
digest, the expected call count and zero tool executions and writes.
Immediately before writing the result, the ledger checks the earlier of the
attempt and heartbeat deadlines again. If the deadline passed during
validation, the result write is rolled back.
Identical completion retries succeed while the same session and attempt are
current. Explicit execution failures are terminal, with one of three fixed
codes. A missed heartbeat or expired lease can return work to the queue while
its attempt budget remains. The job becomes failed when that budget is exhausted.

The submitter may read or cancel its own jobs. Cancellation immediately fences a
queued or running job. A terminal status remains available to its owner.
The ledger's persisted time high-water mark rejects requests after the service
clock moves backwards, until the clock catches up. Keep the SQLite file on
trusted local storage. Restoring an older file can also roll back fences and
idempotency records, so do not restore it into an active control scope.

Run `cargo test --locked --bin contextplay-customer control::tests` for ledger
regressions. The suite covers compatibility, private cancellation, lease
replacement, durable policy and time checks, and idempotent completion.

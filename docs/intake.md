# Shared capture admission

The optional team collector policy applies to project-level Slides
`events:batch` and registered workflow `events:batch` and `observations`
writes. Admission is shared by replicas connected to the same team database
and is isolated by tenant and project. Listener and authentication settings
remain operator-owned. Collection uses the existing event, trace and grant
contracts.

```yaml
collector:
  enabled: true
  epoch: 1
  batches_per_minute: 120
  events_per_minute: 1200
  bytes_per_minute: 8388608
  snapshot_bytes: 67108864
```

The shared quota counts committed batches, submitted event count, and exact
accepted request-body bytes. A successful retry using the original idempotency
key stays within the original receipt and does not add a debit. A separately
submitted batch uses capacity even when the underlying event IDs were already
seen. Invalid requests, rolled-back attempts, and failed publication leave
the ledger unchanged. Byte counts use the original uncompressed request
body received by the listener.

The database records counts in occupied whole-second buckets using its
clock. A bucket stays charged through the end of its rounded 60-second
window and one additional second for the final bounded authorization checks.
A backward clock adjustment cannot make still-active debits fall out early.
For committed new batches, the debit is moved forward near publication. The
encrypted snapshot and scoped receipt storage ceiling is checked separately.

A shared quota response is HTTP 429 with `COLLECTOR_QUOTA` and a
`Retry-After` header. Retry time accounts for the occupied buckets and all
three limits. A batch larger than any fixed quota receives HTTP 413 with
`COLLECTOR_BATCH_LIMIT`. Operators can read `batches_60s`,
`events_60s`, `bytes_60s`, the active policy digest and epoch, and numeric
limits through the team operations API. Admission rows contain counts and
policy information and contain no event content.

## Change a pinned policy

The first enabled startup pins the effective policy for each configured
scope. Each capture write compares the local policy with the database pin
during its transaction. To change a policy, increase `epoch` by exactly
one and set `replaces` to a mapping from each previously pinned tenant to
its independently verified current `policy_sha256`. The digest also binds
the scope, operator region, source-grants and federation trust mounts,
signing policy and scoped member assignments. Live grants and federation
trust file contents can still change. Keep the effective settings and
current pins with the team recovery records. Existing rolling quota charges
stay in effect during a rotation.

Stop binaries built before shared admission support before enabling the
feature. After a scope is pinned, leaving out the collector block or
disabling it cannot reopen that scope to unmetered collection.

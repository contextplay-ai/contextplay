# Encrypted workflow read projections

When collector admission is enabled, a team deployment can retain a derived
copy of an immutable registered workflow response in PostgreSQL. The cache
can serve the authenticated read without hydrating the project's encrypted
SQLite snapshot on every request. Authorization, live source grants,
current policy and erasure checks still apply.

Each tenant-project scope can retain one copy per workflow. The cache seals
the canonical response with the scope's data key and binds the workflow ID
and current intake policy digest as associated data. The encrypted record
also carries its tenant, scope and registered workflow identity. A malformed
or stale copy returns a cache miss and the service reads from its canonical
snapshot.

The aggregate encrypted projection size per scope is bounded separately
by the configured `collector.snapshot_bytes` value. Each encrypted row also
has a 2 MiB ceiling, matching the team request size cap. The service checks
both limits in SQL before fetching a row. Larger valid registrations and
over-budget fills still use the canonical registry. A scope's policy
rotation invalidates its old projections. Workflow erasure removes the
corresponding derived row.

The projection table is unlogged and does not hold history. A restart after
crash recovery or a restore can leave it empty. The canonical encrypted
snapshot remains the source of registry state and fills derive from a
successful authorized read. Run the envelope unit tests with
`cargo test --locked --bin contextplay team::registry`.

## Read and publication boundaries

An authorized registration or detail read can fill a copy only when backed by a persisted workflow. A discovery made solely in a temporary read snapshot cannot seed the table. The control listener takes a PostgreSQL key-share lock on the project and checks policy, identity, viewer and payload roles, live grants and tombstones. A hit writes the required resource audit with `cp_access.via_projection=true`, checks authority again after the insert and commits before responding. Other access entries default to false.

Capture publication uses a no-key-update lock compatible with those readers. Control changes, including erasure, still require exclusive access. On a miss the reader releases its lock and starts a fresh canonical transaction. This avoids upgrading competing shared locks. Only the immutable single-workflow GET uses this path.

## Outages and capacity

An existing authenticated copy can serve while the underlying object file is offline. Use the operator storage warning to detect this condition. A cold lookup or a request for mutable data still needs the project object. Database outages also prevent required checks and auditing. The [operations counters](api.md#immutable-workflow-detail-reads) measure stored ciphertext separately from the project and receipts. The quota excludes physical database overhead.

Upgrade all API and collector processes together so every writer participates in invalidation. Backup and restore [discard copies](governance-recovery.md#derived-registry-records). See the [two-replica tests](registry-tests.md).

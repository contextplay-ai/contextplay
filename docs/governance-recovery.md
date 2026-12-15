# Governed team restore continuity

Keep the latest authenticated recovery checkpoint and its trusted digest
independent of the protected database and its backups. Use that checkpoint
when reconciling a restore. Apply the usual deletion checkpoint and envelope
validation for the same backup.

Without enrolled intake, when at least one scope has governance enabled, the existing backup and
checkpoint commands produce a version 3 backup and a version 2 independent
checkpoint. Each version uses its own HMAC domain. Deployments without
governed or intake-enrolled scopes continue to use version 2 backups and version 1 independent
checkpoints.

Migrate all source databases with the current binary before taking new evidence.
If any project has [collector admission](collector.md) pinned, the commands
produce a v4 backup and v3 checkpoint with distinct authentication domains.
This adds a digest of the admission pins, policy history, limits and buckets
and preserves governance evidence wherever applicable. Stop all listeners
and workers and keep the independent checkpoint current after new admissions.

Each governed tenant and project scope has a continuity digest. It covers
the referenced immutable snapshot object, generation and revision, current
authority pin and policy history, request receipts, queued and completed job
records, study checkpoints, review rows and staging pointers. It also covers
the full scoped outbox including revocation notices, workflow tombstones,
draft and revision authorship, federated identity bindings, and scoped key
bindings, history and enrolled fingerprints. It binds job lease deadlines and
fences. The checkpoint exposes scope names and digests. Ciphertext is hashed
inside PostgreSQL.

Manage service-wide signing-key trust independently. Scheduler accounting,
operational counters, access and denial logs, transient snapshot object
bookkeeping, and rows belonging to ungoverned scopes are outside the
governance digest. The existing backup inventory and deletion checks still
apply.

A governed scope's restored continuity must agree with the independently
retained checkpoint. An older or incomplete restore can fail this comparison
even when its files are internally consistent. Keep the affected project
closed until its authoritative state is recovered. Preserve the authenticated
decision chain with an independent signed checkpoint to audit decision history.
[Verify governance decision checkpoints offline](governance-checkpoints.md).

To restore a different governed state, use a fresh matching backup and retain
the latest matching checkpoint independently. Run the disposable PostgreSQL
continuity checks with `.venv/bin/python tests/team-continuity.py`.

## Derived registry records

The backup omits table data for `public.cp_workflow_reads` while retaining its schema. Recovery truncates the table when present, including for older dumps containing copies. Older schemas without the table remain restorable. The checkpoint format is unchanged. The next authorized canonical detail lookup can rebuild the copy. The [replica drill](registry-tests.md) inspects the dump catalog and verifies grant enforcement and erasure after restore.

## Placement continuity

Databases containing signed placement records use backup format 5 and independent checkpoint format 4. These bind the current anchor, trust key, complete signed history and state of each enrolled scope. Restore checks the restored SQL rows inside the transaction. Unenrolled databases retain their previous formats.

A recoverable placement backup requires **all enrolled scopes frozen**. Stop the writers, verify the frozen epochs, take the backup and store its checkpoint independently. An active inventory may be inspected but cannot be restored. A newer authority checkpoint or changed history blocks recovery. A restored database stays frozen. Verify the old primary is fenced outside the recovery environment before installing a higher active epoch on the target. Never issue competing authorizations against separately restored copies. See the [transfer procedure](placement.md) and [recovery drill](placement-tests.md#recover-a-frozen-placement).

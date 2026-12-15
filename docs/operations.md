# Run a controlled ContextPlay pilot

The local runtime accepts data declarations. The team profile runs the same checked-in workers and confines workflow inference to offline models. Use synthetic data on a trusted host. The workers run as operating-system processes with cleared environments, separate temporary working directories and a wall-clock deadline. The project does not provision kernel isolation, manage customer identity or enforce an external network firewall. Never run a third-party Python package supplied in a trace.

## Grant access to workflow sources

The [team configuration](../team.example.yaml) defines project roles. To add source checks, set `region` and `source_grants` at the root of the team configuration. For example, a local pilot can use the following settings.

```yaml
region: us-east
source_grants: grants.yaml
```

The grants file is relative to that configuration. Give the server and each worker the same file on a trusted volume. Replace the following intentionally expired example with an approved Unix expiration in seconds.

```yaml
grants:
  - tenant: sandbox
    project: studio
    workflow: research
    region: us-east
    actors: [author, reviewer]
    expires_at: 1
```

An actor needs both the route role and a current grant. A configured policy denies access when missing or malformed. The process rereads the grants for new operations, including cached receipt requests, payload reads from completed jobs and worker execution. A grant covers one workflow and its descendants. Use separate registrations for datasets with distinct access requirements. The catalog hides excluded workflows. PostgreSQL `cp_access` records successful payload reads by workflow, actor, category and timestamp. Operations and progress endpoints return aggregate or job-state metadata. Invalidation, emergency revocation and erasure remain available to the corresponding authorized roles. For Slides Studio, grant the reserved source `"@slides"` separately. Use that quoted value in the workflow field. Without it a configured grant file denies slide requests, including access to existing captures, cached responses, job payloads and channel manifests. Registered workflow grants remain independent.

Replace the policy file atomically. Region is a declared deployment label and must match the operator's actual storage and compute location. Role changes still require restarting both processes. With no grants file configured the service uses project membership alone. Offline caches can keep a lease until expiry. To retire a source, revoke related releases and follow the [erasure protocol](platform-api.md#preview-and-erase-a-workflow). Coordinate deletion of exported files and backups separately.

## Authenticate an installed worker

For a staged installation, follow [offline worker admission](worker-supply.md). This profile adds a reviewed dependency inventory, a separate scan decision and an external revocation list. It requires the full v2 configuration. The following single-signature procedure remains available for the Compose pilot.

### Single-signature worker

Sign a trusted build on a controlled build host using [attest-worker.py](../scripts/attest-worker.py). The command reads the Base64 encoding of a 32-byte Ed25519 private seed from standard input. Keep the signing key outside the deployment and separate from the registry and backup keys. Provide an expiration as Unix seconds. An operator publishing a build can run the following with a private input file and a separate protected public key distribution channel.

```sh
.venv/bin/python scripts/attest-worker.py --config config.yaml \
  --expires-at "$APPROVED_BUILD_EXPIRY" < "$PRIVATE_BUILD_KEY_FILE" > worker-attestation.json
```

Set `worker.attestation: worker-attestation.json` and `worker.verify_key_env: CONTEXTPLAY_WORKER_PUBLIC_KEY` in the project YAML, retaining the other worker fields. Supply the Base64 raw public key in the named environment variable. Both worker entry points check the signature, expiry, Python executable bytes and installed ContextPlay package file names and bytes at launch. Changed files, new files, missing files, symlinks, forged signatures and expired builds fail closed. The signed mode uses a fresh bytecode cache path and disables user site packages.

A valid signature covers the listed bytes. Pin the OS, Python libraries and external dependencies in a read-only image and apply process resource and egress restrictions outside the service. A writable installation still allows a race between verification and interpreter startup. Run `.venv/bin/python tests/worker-build.py` for the isolated signing and tamper checks.

## Backup and recovery drill

For all installations, first migrate the source database using the current team server, including the intake tables. Before enabling new controls, stop every earlier binary. For [governed teams](governance-recovery.md) follow the continuity procedure. Stop writers and drain active leases. Capture a fresh paired snapshot and independent checkpoint after material changes. Use the same commands below. Without enrolled intake, when at least one scope is governed, version 3 inventory and version 2 checkpoint authentication also bind the current governed project state. Transfer the latest checkpoint digest independently. Keep the [signed decision history](governance-checkpoints.md) and its verified head in separate custody.

A governed mismatch blocks the entire restore, including after a job cancellation or a change to an encrypted project pointer. Recover the authoritative state or obtain a matching fresh snapshot. Never substitute an older checkpoint just to reopen an old database. A valid but superseded checkpoint cannot establish freshness by itself. Recovery does not reconstruct later transactions. For installations without governed or intake-enrolled scopes, the existing version 2 inventory and version 1 deletion checkpoint retain their tombstone reconciliation behavior.

If any scope has an enrolled [collector](collector.md), use the authenticated version 4 inventory and version 3 checkpoint. These also bind policy pins, numeric limits, rotation history and all admission buckets. Keep the latest checkpoint digest outside the backup trust domain. A stale archive must remain fenced.

Stop all writers including workers, dedicated collectors and the HTTP service. Use one dedicated PostgreSQL database per installation and assign it a stable recovery authority UUID. [team-backup.py](../scripts/team-backup.py) uses the PostgreSQL client tools on PATH and ordinary libpq connection variables. Supply a random 32-byte Base64 `CONTEXTPLAY_BACKUP_KEY` for backup and restore, and a separate `CONTEXTPLAY_DELETION_KEY` for the current deletion checkpoint. The backup and restored object directories must be new. Protect the archive and independent checkpoint stores with restricted access.

After erasure, export the checkpoint from the current trusted registry and retain it outside the backup repository. Publish its printed SHA-256 through an independently protected channel. For restoration, use the latest digest from that channel. A checkpoint issued before the backup, older than 24 hours, missing known tombstones, or from another recovery authority is rejected. If the current deletion state cannot be established, leave the affected installation offline.

```sh
PGDATABASE=contextplay .venv/bin/python scripts/team-backup.py snapshot \
  --authority "$RECOVERY_AUTHORITY" \
  --backup /private/backups/run-01 --objects /private/contextplay/objects
PGDATABASE=contextplay .venv/bin/python scripts/team-backup.py checkpoint \
  --authority "$RECOVERY_AUTHORITY" --checkpoint /private/deletion-authority/current.json
PGDATABASE=contextplay_recovery .venv/bin/python scripts/team-backup.py restore \
  --authority "$RECOVERY_AUTHORITY" --team team.example.yaml \
  --backup /private/backups/run-01 --objects /private/recovery/objects \
  --checkpoint /private/deletion-authority/current.json \
  --expected-checkpoint-digest "$CURRENT_DELETION_DIGEST"
```

Use a fresh empty database for recovery and keep the old writer fenced. All supported inventory versions include authenticated project pointers and deletion markers. Take a new backup from a trusted source before using this restore procedure.

For [enveloped tenants](team-keys.md) supply the current team YAML, pinned envelopes and KEKs from an independent source. The original wrapping key can be retired after verifying that the new envelope unlocks the unchanged data key. Keep the deployment offline while upgrading and restoring. Inspect the accepted key version after a restart and verify authorized reads and queued work before reopening access. Key history restored from an older database cannot reveal rotations after that backup without an independent current pin.

The recovery transaction removes the legacy plaintext bundle from the Slides review index. Scrubbing that copy does not remove data from old archives, PostgreSQL write-ahead logs or historical replicas. Follow the retention policy for each copy.

The tool verifies the inventory and checkpoint before staging files in the recovery volume. It uses the original affected tenant keys identified by the team YAML to decrypt their SQLite snapshots, remove erased workflow records and compact the files. It publishes fresh ciphertext and installs both PostgreSQL and SQLite tombstones. Registry restoration and job and receipt removal commit together. Legacy jobs and receipts with no known workflow lineage are discarded in affected projects. Other tenants and explicitly indexed unrelated records are preserved. [PostgreSQL transaction behavior](https://www.postgresql.org/docs/current/app-psql.html) · [SQLite database compaction](https://sqlite.org/lang_vacuum.html)

Keep a failed restore isolated. SQLite compaction runs in memory using Python's SQLite serialization support. Affected snapshots must fit in memory alongside the decrypted input, compacted output and working copies. Self-contained WAL snapshots switch to rollback mode in memory before loading, as described in the [SQLite deserialization reference](https://www.sqlite.org/c3ref/deserialize.html). Use a protected host with encrypted storage and restrict swap, dumps and PostgreSQL scratch. The [interruption test](../tests/recovery-memory.py) checks for plaintext files in the recovery directory after a forced exit during SQLite cleanup. An interrupted commit can leave a sanitized volume whose ownership is uncertain. Check the target pointers before reusing or removing that volume. Reconcile subsequent revocations, runtime leases and membership changes separately before enabling traffic. Keep older archives subject to retention and deletion policy even when their restored copies have been scrubbed.

`node tests/team.mjs` exercises an authenticated backup taken before erasure, current checkpoint restoration, workflow reads after restart, removal of stale jobs and receipts, and continued operation of independent data. It checks missing, stale, corrupted and foreign checkpoints and failed tenant decryption on a disposable PostgreSQL cluster.

## Investigate service degradation

For persistent workers follow the [pool sizing and drain procedure](autoscaling.md). Check worker lifecycle events alongside the scoped lease and queue counts. Drain all project workers before changing pinned limits.

Read [the measurement and response guide](objectives.md) for server timing, burn windows and loss markers. Check [first claims and quota observations](queue-sli.md) before attributing delays to a worker. Inspect [acknowledgement coverage](distribution.md) by generation and region separately from the release lease. During retirement, remove scoped process signals on live erasure and backup replay. Keep control of restored backups and retired project storage.

## Collector backlog

Reduce optional exports first and protect control traffic. Use the [backlog runbook](collector.md#backlog-response-and-restoration) for operator evidence, retry limits, encrypted storage pressure and reopening criteria. Keep dropped events and incomplete traces visible throughout recovery.

## Registry storage

The Registry copies meter reports encrypted PostgreSQL bytes for the current project. Reserve an additional `collector.snapshot_bytes` per scope plus SQL overhead, indexes, audit growth and space for the canonical object and receipts. A full meter means further registrations may require slower canonical reads. Check the storage warning even when warm requests succeed. See [read isolation](registry-storage.md) and [load measurements](collector-load.md).

## Cell unavailable

For an enrolled scope verify `placement.region`, `placement.cell` and `placement.epoch` in operations before the transfer. Refuse an untrusted or stale directory update. Stop new work for the affected scope, preserve the last known signed digest and original request keys and follow [the transfer procedure](placement.md#transfer-or-renew). Reconcile interrupted captures with identical bodies, verify counts and receipt identity, and check that unmoved tenants kept their release generations. A stopped API and collector do not prove a failed database has been fenced.

# PostgreSQL dispatch accounting

The standalone `contextplay-dispatch` executable can use a PostgreSQL authority shared by cooperating processes. It accepts the same [metadata commands and responses](dispatch-ledger.md#dispatch-and-settlement) as the SQLite authority. Each policy selects one backend.

## Provision the authority and campaign

Use PostgreSQL 15 or later. The current executable requires schema v2. Follow the [owner upgrade procedure](dispatch-quotas.md#provision-or-upgrade) for an existing v1 authority. Keep the three dispatch SQL files together when provisioning. Build with `cargo build --locked --bin contextplay-dispatch`. Create a dedicated PostgreSQL database and a runtime login with no administrator, ownership, replication or role-management privileges. Restrict the login to the dispatch database and authenticate it over an operator-controlled Unix socket directory with mode `0700`. Use a server-managed peer mapping to authorize the OS user running the executable. Give the login the privileges in the provisioning script. Keep the schema and tables under a distinct provisioning role.

Generate a fresh lowercase version 4 UUID to identify the authority. This example assumes the roles and database already exist.

```sh
psql -X -v ON_ERROR_STOP=1 -h /private/dispatch-socket -p 5432 \
  -d dispatch_db -U dispatch_owner \
  -v authority_id="$AUTHORITY_ID" -v runtime_role=dispatch_worker \
  -f scripts/dispatch-postgres.sql
```

The script records the UUID and the current database OID in the `contextplay_dispatch` schema. A repeat provisioning command refuses to create the existing schema. The runtime login can read the identity and insert accounting metadata. Its updates are limited to mutable accounting columns.

In a private copy of the [dispatch policy](../sdk/dispatch.example.yaml), replace the SQLite `database` field with the PostgreSQL settings. Use the UUID supplied to provisioning.

```yaml
postgres:
  socket_dir: /private/dispatch-socket
  port: 5432
  dbname: dispatch_db
  user: dispatch_worker
  authority_id: 79b152df-5a70-4cbb-b7f5-71e92ae5fa38
  # Optional, on storage kept independent of database restores.
  # witness_dir: /private/dispatch-witness
```

Keep the policy and its containing directory private and configure the public reconciliation key. Run `init` to claim the tenant, project, workflow and campaign identity. A changed policy for an initialized campaign returns `POLICY_MISMATCH` during normal commands. A repeated initialization returns `LEDGER_EXISTS`. An uninitialized campaign in the provisioned database returns `LEDGER_MISSING`.

```sh
printf '%s\n' '{"op":"init"}' |
  target/debug/contextplay-dispatch --config /path/to/private/campaign.yaml
```

## Pin shared quota rules

Install the [shared rules](dispatch-quotas.md#install-quota-rules) before initializing pinned campaigns. Inspect the selectors and ceilings as the owner and record the digest independently.

```sql
SELECT * FROM contextplay_dispatch.quotas ORDER BY id;
SELECT quota_sha256 FROM contextplay_dispatch.quota_pin;
```

Set `postgres.quota_sha256` in each private campaign YAML to that approved lowercase digest. The [view](../scripts/dispatch-quota-pin.sql) includes the authority UUID, region, ordered rule IDs, selectors and ceilings. The executable verifies it during every PostgreSQL transaction. A different digest produces `POLICY_MISMATCH`. The first pinned initialization freezes the catalog even when it has zero rules. Plan any later change as a separate authority cutover. Stop all writers, retain the original accounting history, settle outstanding exposure and preserve the remaining budget and duplicate protections before enabling a replacement. A new authority starts with no record of prior use.

The optional quota digest binds the operator rules. The separate `platform.dispatch.config_sha256` covers the resulting campaign file. An unpinned campaign still observes all matching rules. Pinning does not establish that a particular selector matches the intended workload. Exercise it before opening traffic.

## Transactions and recovery

Dispatch operations serialize on the campaign row. PostgreSQL's clock governs lease expiry. The authority samples it after locking the campaign and checks it again after acquiring a live attempt lock. When the recorded campaign time is ahead of the database clock, the authority fences pending attempts and fails the operation. The campaign sequence supplies the numeric status cursor. [PostgreSQL row locks](https://www.postgresql.org/docs/16/explicit-locking.html#LOCKING-ROWS)

The authority requires an active primary with `fsync` on. A transaction commits with `synchronous_commit=on` before returning a permit. Connection setup has a two-second limit. Lock waits and statements have two-second and five-second limits respectively. The client allows up to eight seconds for the operation after connecting. A changed authority UUID or database OID returns `POLICY_MISMATCH`. Unavailable storage, missing grants, invalid schema or a timeout returns `STORAGE_ERROR`. Treat a missing commit acknowledgement as a potential reservation and inspect the campaign before taking further action. [PostgreSQL WAL durability settings](https://www.postgresql.org/docs/16/runtime-config-wal.html)

An optional witness in a private directory records an independently synced checkpoint after each PostgreSQL transaction. Configure it before initializing a campaign. All processes that use the witness must share its directory. Keep that directory on storage that remains current when PostgreSQL is restored. The authority checks the witnessed generation and nonce against PostgreSQL before proceeding. Missing or divergent history prevents further operations. A database restore preserving the OID and authority UUID can revert committed intents. Suspend dispatch during recovery, fence the former writer and establish continuity from independently trusted recovery evidence before accepting new reservations. Reconcile unresolved sends through independently signed decisions. Replica failover depends on the deployment's replication and recovery guarantees.

Run `node tests/dispatch-postgres.mjs` after the locked build. The test provisions a disposable database and uses synthetic metadata.

## Pin the policy at the host

For the registered service, set `platform.dispatch.config_sha256` in [the operator configuration](../config.yaml) to the lowercase SHA-256 of the approved policy file, including any final newline. Verify the policy contents before computing the digest, for example with `shasum -a 256 /path/to/private/campaign.yaml`. Keep that pin under independent change control. The service requires it for PostgreSQL. A policy replacement, including a return to SQLite, then fails at preview. Existing approvals also bind the executable and policy contents. Changing the operator settings and policy together changes the trust decision.

A standalone SDK host may supply `config_sha256` in Python or `configSha256` in Node. The CLI accepts `--expected-config-sha256` followed by the digest. With no independent pin, the operator file itself selects the authority. The Python client also preserves its startup digest across commands. Upgrade the dispatch executable with the Python client. The command compares the digest against the exact bytes it parses, before choosing the backend. Keep operator paths, authority IDs and digest selection out of workflow submissions.

## Restore a witnessed campaign

Use a dedicated private `witness_dir` shared by the dispatch processes on this host. To protect against a stale database restore, keep it outside the database backup and application restore paths. Store the original authority UUID, policy digest and campaign identity with the recovery instructions. The witness records only a policy fingerprint, generation and random nonce. It does not contain billing details, payloads or permits.

```text
Acquire local witness lock
        |
Lock campaign and verify prior checkpoint
        |
Commit PostgreSQL accounting and next checkpoint
        |
Commit local witness, release lock
        |
Return command result
```

* During initialization the executable claims the local filename before connecting. Treat an interrupted initialization, even an empty marker, as requiring review. An existing file causes a repeated initialization to return `LEDGER_EXISTS`. Missing or unreadable witness state can return `STORAGE_ERROR` before the campaign lookup. Never delete the marker to force a retry. Inspect the authority independently, reconcile any possible sends, and provision a fresh campaign identity if continuity cannot be established.
* For recovery, stop dispatch, fence the prior writer, verify the intended authority and restore one consistent database state. Preserve the latest witness separately. Use a pinned `status` request before re-enabling work. A lagging witness catches up only when its exact generation and nonce are in the retained history. A current witness rejects an older database and a conflicting nonce. Recover the correct database state if this happens.
* If the process stops between commits, PostgreSQL can contain a reservation for which the caller never received a permit. The next command can advance the lagging checkpoint. A repeated reservation stays blocked. Wait for expiration and independently reconcile the held intent. The ledger cannot infer provider absence from a missing acknowledgement.
* Checkpoints are append-only. This version creates a row on each committed witnessed operation, including status and semantic refusals. Plan capacity accordingly and retain history. A missing ancestor stops the campaign. Do not truncate the history to reclaim space.

This arrangement assumes trusted cooperating processes, one writer database and one shared local witness. The database runtime role is a service identity with access across the authority's campaigns. Keep it out of user sessions. The scope checks in the CLI do not provide separate SQL credentials per tenant. A simultaneous rollback of both stores, a partial table restore, direct manipulation by a privileged writer or two independent primaries can invalidate the evidence. A database OID check detects a template copy with a different OID. It cannot establish physical freshness. No migration of existing SQLite balances is implicit.

Run `node tests/dispatch-platform.mjs --postgres` after the workspace and SDK builds for the [registered restore drill](../tests/dispatch-recovery.mjs) and [between-commit interruption test](../tests/dispatch-witness.py). Run [the separate PostgreSQL suite](dispatch-postgres-tests.md) for parity, contention and outage checks without the witness.

## Check all campaigns after restoring shared quotas

A current checkpoint for one campaign cannot establish that another campaign's reservation survived. On a new dedicated authority, give **every** campaign the same PostgreSQL settings, shared independent witness directory and approved quota digest. Keep a separately protected inventory of all initialized campaign policies and the SHA-256 of each exact file. Use one public reconciliation key per environment variable. Campaigns using different keys need distinct variable names. The registered service uses the fixed `CONTEXTPLAY_RECONCILE_PUBLIC_KEY` name, so those campaigns must share a verification key for this check.

Store the inventory as a private YAML file in a private directory. Policy paths resolve relative to that directory. Keep the inventory and its expected SHA-256 independent of the database restore. Update both when admitting a new campaign.

```yaml
campaigns:
  - config: interactive.yaml
    sha256: "<approved SHA-256 of the interactive policy>"
  - config: study.yaml
    sha256: "<approved SHA-256 of the study policy>"
```

Stop all senders, fence the former primary and restore the entire database consistently. Keep the independent witnesses current. Set the required public key variables, then run the following on the recovery host.

```sh
target/debug/contextplay-dispatch --verify-recovery \
  --config /private/dispatch/inventory.yaml \
  --expected-config-sha256 "$APPROVED_INVENTORY_SHA256"
```

The [recovery check](../src/bin/dispatch/recovery.rs) reads one repeatable, read-only PostgreSQL snapshot. It checks the authority, catalog pin, complete set of campaign fingerprints and identities, and each independent witness against the database checkpoint history. A two-campaign success reports `{"ok":true,"state":"checkpoints_verified","campaigns":2}`. The command issues no permits and advances no checkpoints. A missing or extra campaign, repeated policy, stale nonce, changed file or unavailable verification key fails the check. Keep dispatch stopped on any failure.

The command supports a private inventory up to 1 MiB with 1–1,024 unique campaigns. Migrated or unpinned campaigns need a separate continuity review. This is a manual recovery check. It cannot prevent dispatch by an operator who skips it, prove correctness after selective table restoration or detect a joint rollback of all independent records. After checking, inspect uncertain and pending attempts, resolve them only with provider evidence, and wait out the full rate window before reopening traffic. Run `node tests/dispatch-inventory.mjs` to exercise a stale primary with two campaigns.

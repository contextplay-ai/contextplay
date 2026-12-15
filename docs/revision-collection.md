# Detached revision collection

Collection is off by default. The operator enables it only for explicitly named workflows through `platform.revision_retention`. The operator sets a minimum age, a second-observation grace period, a byte limit, and any held version IDs. Set the grace period at least as long as the operational receipt retention window.

A revision can become eligible when it was created by an unbranched version request while collection was enabled and it still has its complete set of matching creation receipts. The registered default, held revisions, and revisions referenced anywhere in the workflow's durable history are retained. This includes branches, descendants, merges, component state, studies, plans, pins, and old release states that could be used for rollback. The scan checks version IDs against their content and parent IDs, validates recorded merge edges and branch heads, and rejects cyclic or disconnected version history. Missing provenance, malformed or unknown records, and non-retired unscoped receipts prevent collection.

Both operations are workflow POSTs and use independent idempotency keys.

1. Send `{"version":"<digest>"}` to `revision-scan`. Save the returned `id`, `fingerprint`, and `eligible_at`. The timestamp is in Unix seconds.
2. At or after `eligible_at`, send `{"version":"<digest>","plan":"<scan id>","expected_digest":"<fingerprint>"}` to `revision-collect` with the same actor. The service checks live eligibility and the sealed receipt set again. A held or newly referenced revision remains intact. A changed plan digest requires a fresh scan.

The service rounds age and grace deadlines up to the next second so the full configured intervals elapse. The scan fingerprint seals the observation time and eligibility deadline. A catalog change under the same workflow ID invalidates current authorization until the registered catalog matches the operator's file again.

The write transaction retires exactly the matching cached creation responses, removes the one revision and its provenance, and records a private tombstone. The tombstone prevents the same immutable ID from being recreated. Collection replies contain IDs, timestamps and the number of retired receipts.

For local CLI use, pass `revision-scan` or `revision-collect` to `contextplay platform submit WORKFLOW` with the request file as the last argument. Use `--key` before `platform` to retry a specific mutation. Once the revision is collected, an exact retry of its creation request returns `RECEIPT_RETIRED`, a changed request under the same key returns `CONFLICT`, and a fresh request for the same immutable version returns `REVISION_RETIRED`.

After building the workspace, run `node tests/retention.mjs` to exercise the local CLI using a disposable registry.

Before enabling collection, stop local writers that use binaries without collection and tombstone enforcement. Once a local sweep commits, use only backups that include its tombstone and retired receipts. Never restore a local SQLite backup taken before a collection into a writable service.

# Team revision retention

A governed team can configure revision retention for specific registered
workflows. An eraser with payload access and a current source grant can POST
to the workflow's `revision-scan` and `revision-collect` endpoints. The team
serializes these operations with other project writes and rechecks the
catalog, authorization, grant, governance and placement before publication.

The scanner refuses unclassified job or receipt rows in the tenant project.
Within the selected workflow, it checks for active jobs, incomplete study
journals and references to the candidate. Terminal, authenticated jobs that
do not reference the candidate can remain. The team charges scoped job and
receipt reads, including ciphertext and row metadata, to the configured
scan-byte limit. Records in other tenants are never opened or modified.

A detached creation receipt remains replayable until collection succeeds.
The scanner authenticates its ciphertext with the original actor and
idempotency key. It pairs the exact response with the corresponding
authenticated snapshot receipt. Unknown or incompatible lineage blocks
collection. On a successful collect the team replaces the exact outer
creation receipts by sealed HTTP 410 `RECEIPT_RETIRED` responses. Their actor,
key and request digest stay unchanged. Retrying the same creation no longer
returns the removed version, and a changed request under that key still
conflicts.

Receipt retirement and snapshot publication commit together. Refused or
interrupted collections leave the previous receipts and project snapshot
current. A current governance recovery checkpoint is required before
restoring a retained project after collection.

The original successful collection receipt replays with HTTP 200 under its
original key. A new collection key for the retired revision receives
`409 REVISION_IN_USE`. A version detail read returns `404 NOT_FOUND` after
collection. Retrying the original creation returns `410 RECEIPT_RETIRED`,
and trying to recreate the same revision under a new key returns
`410 REVISION_RETIRED`. Approving a stale scan or collecting before its grace
period ends returns HTTP 409. A lineage scan that exceeds the byte limit
returns `422 BUDGET_EXCEEDED`.

## Verify on a disposable team

Build the workspace, then run the authenticated retention scenario with local
PostgreSQL tools on `PATH`.

```sh
cargo build --locked --bin contextplay
node tests/bindings.mjs target/debug/contextplay --retention
```

The test creates two tenants with the same detached version digest and
checks that collecting the first tenant's revision does not change the
second. It probes stale eligibility, live grant withdrawal, permission
checks, active and unclassified jobs, incomplete study pages, transplanted
receipt ciphertext and the byte limit. It also races two collectors,
expires the source grant while collection waits at its final publication
write, restarts the service, and verifies that recovery rejects a backup from
before collection while a backup matching the current checkpoint preserves
the retired receipts and unrelated completed job. The scenario also refuses
removal of the enrolled policy during startup, including with an explicit
policy replacement, and verifies that a governed pause with an empty workflow
list refuses cached scan and collection requests.

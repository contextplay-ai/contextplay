# Collector intake integration checks

Build the workspace, then run the collector integration suite with PostgreSQL tools on your PATH.

```sh
cargo build --locked --workspace
node tests/collector.mjs
```

The test starts isolated PostgreSQL and object storage, a control server, and multiple collector listeners with synthetic credentials. It verifies that split routing sends the three capture endpoints to the collector and leaves reads and control operations on the control server.

The script measures the exact request bytes, including JSON whitespace. It checks batch bytes, event counts, the rolling batch quota, request encoding, stalled body handling, and retry hints. A receipt replay across replicas and process restart returns the original result without another charge. A separate idempotency key consumes allowance even when causal trace assembly deduplicates an event. Two replicas racing for the last quota slot produce one accepted batch. Enabled integrated mode accepts captures and reads on the same listener.

A blocked project row and concurrent capture traffic exercise backpressure. The unaffected tenant submits and reads a captured record while the noisy tenant is throttled. After rotation, old processes cannot write or replay intake receipts. A restart with collector admission disabled and a database edit that changes a pinned numeric limit are both rejected. The storage checks validate the encrypted snapshot, receipt, and available byte totals. They reject work both before reading an already oversized snapshot and after materializing a snapshot that exceeds its remaining allowance. A rejected capture preserves the object pointer and quota counters and leaves no scratch intent.

## Disconnect and restore

Run `node tests/collector-lifecycle.mjs` on a POSIX host with named pipes and PostgreSQL tools. The fixture blocks the last grant check, observes denial, reacquires the database row without waiting while the file is still blocked, and checks for leaked receipts, counters and scratch state. It disconnects during a delayed commit and retries against one permit. A pre-enrollment archive and a stale signed archive fail against current independent evidence. A current restore retains both the original receipt and the exhausted quota. See the [recovery runbook](collector.md#backlog-response-and-restoration).

Both scripts run under `scripts/verify.sh`. Use the [separate load driver](collector-load.md) on an otherwise idle host.

## Registry interactions

The admission suite checks concurrent cold reads, current policy pins, rejection of stale listeners, rotation cleanup, separate byte and row counts and fallback when a scope cannot afford a copy. Run the [registry suite](registry-tests.md) for lock waits, grants, tampering, erasure and recovery.

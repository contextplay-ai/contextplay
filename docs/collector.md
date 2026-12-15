# Protecting team capture intake

New installations default to a single unmetered team listener. For a pilot, configure the optional collector in [team.example.yaml](../team.example.yaml). The standalone Slides application is unaffected. Captures still use the existing authenticated project transaction and encrypted state. Splitting the listener separates HTTP pools and process limits. PostgreSQL, project serialization and the object volume remain shared dependencies.

## Enroll a disposable installation

Use the [team setup](team.md) to prepare the team database, credentials, signing material and private objects directory. Stop **all** previous writers, including workers. Apply identical team settings on API, worker and collector. Enable `collector.enabled` and `collector.split` in the operator's copy of the YAML and leave the initial epoch at 1. Start the API first to migrate the schema and pin the policy. In separate terminals with the same protected environment run

```sh
target/debug/contextplay serve --team team.yaml --listen 127.0.0.1:8417
target/debug/contextplay collect --team team.yaml --listen 127.0.0.1:8418
```

Keep both listeners private. Use a trusted gateway that streams requests, enforces transport limits and routes the three POST paths below to the collector. The optional [Compose overlay](deployment.md) supplies a local example. Keep reads, UI, telemetry, acknowledgement, review and job routes on the API. Incorrectly routed project requests return 404. For metering on one listener, enable the policy with `split: false` and start only the API and required workers. Switching modes after enrollment requires [policy rotation](intake.md#change-a-pinned-policy).

| POST path relative to `/v1/projects/{project}/` | Required role |
| --- | --- |
| `events:batch` | collector or editor |
| `platform/workflows/{id}/events:batch` | collector |
| `platform/workflows/{id}/observations` | collector or editor |

Authentication, live grants, placement, deletion checks and idempotency still apply. Give an exporter the collector role only. Its host selects the endpoint and credentials. Never route a workflow to another region to work around overload.

## Admission and retries

```mermaid
flowchart LR
    A[Authorized request] --> B[Local permits]
    B --> C[Bounded JSON upload]
    C --> D[Project lock and pin check]
    D --> E{Existing receipt?}
    E -->|Yes| F[Replay after checks]
    E -->|No| G[Reserve shared quota]
    G --> H[Validate encrypted storage and live authority]
    H --> I[Commit pointer, receipt and debit]
```

The collector reserves one per-scope slot and one process slot before buffering the body. Each replica has its own slots. The rolling ledger is shared. Send uncompressed JSON with one stable `Idempotency-Key`. The byte limit includes whitespace, excluding HTTP framing. Slides accepts up to 100 events, registered routes up to 128, and the operator may lower the limit. Read the [accounting guide](intake.md) for duplicate and replay behavior.

| Result | Action |
| --- | --- |
| 408 `COLLECTOR_BODY_TIMEOUT` | Check the upload path and retry the same request within a bounded client budget. |
| 415 `COLLECTOR_ENCODING` | Send identity encoding. |
| 413 `COLLECTOR_BATCH_LIMIT` | Reduce events or bytes. For rejected batches split into new requests with distinct keys and preserve original event IDs. |
| 429 `COLLECTOR_BUSY` or `COLLECTOR_QUOTA` | Honor `Retry-After`, add jitter and retry with the same actor, body and key. Stop at the exporter deadline and account for loss. |
| 413 `COLLECTOR_STORAGE_LIMIT` | Pause the affected exporter. Inspect current storage and retention policy before increasing its limit. |
| Denial or policy mismatch | Check grants, federation trust and the pinned policy across writers. Keep stale writers stopped. |
| Connection lost after upload | The transaction may finish. Retry unchanged to recover the receipt. |

A fully uploaded transaction holds the permits through commit or rollback even on a disconnect. A timeout bounds each asynchronous grant or federation trust wait when enabled. Timeouts deny access. They cannot cancel an OS file operation already in progress. Mount health, edge connection limits and database timeouts still need independent monitoring. The project lock deadline covers capture acquisition only. This collector has no durable ingress queue or replicated event log. A successful new receipt represents the team's project transaction.

## Backlog response and restoration

1. Contain traffic in the affected cell. Reduce optional body sampling and cap outstanding exports. Preserve the control API, critical terminal events and explicit loss counts. Record owner, time interval, scope, incident ID and policy epoch outside payload logs.
2. Check **Operations → Collector capacity** with an operator token. Compare rolling batches, events and bytes with encrypted storage. The ceiling includes the active encrypted snapshot and all scoped encrypted receipt responses. It gates captures only. Monitor total volume, retained objects and database usage separately. Treat unavailable capacity as unknown.
3. Check [capture and registry measurements](objectives.md), exporter oldest pending age and drops. Preserve gaps in the trace. Restore gradually when backlog age meets the installation objective, fresh canaries commit, retries deduplicate and unaffected reads stay healthy. Record losses and follow-up work.
4. For recovery, migrate with the current binary before taking a backup. Stop every writer, including dedicated collectors. Follow the [recovery procedure](operations.md). Any enrolled scope selects an authenticated v4 inventory and v3 independent checkpoint for the installation. They bind quota pins, limits, policy history and every bucket, alongside applicable governance evidence. A mismatched or older archive cannot replace current evidence. Preserve the latest trusted checkpoint digest independently.
5. Restore into an empty fenced database, provision matching policy, trust and keys, and compare epoch, digest and counters before reopening. Use a trustworthy database clock. If the rolling interval is uncertain, keep ingestion stopped for at least 62 seconds after the last verified write with stable clocks. Waiting cannot reconcile a missing ledger or stale checkpoint.

Run the [integration and recovery tests](collector-tests.md) and review the [synthetic load results](collector-load.md) before changing budgets. A regional failover, independent access audit, sustained soak and production cost study remain separate qualifications.

## Upgrading existing snapshots

[Snapshot encryption](snapshot-buffer.md) now reuses an owned buffer. Capacity rounds up in 64 KiB steps below 1 MiB and 1 MiB steps thereafter. Only actual bytes are encrypted and charged. Existing envelopes and receipt keys remain valid. The first observation batch that changes a graph builds an [ordered run index](observation-index.md) inside its transaction. Allow time and storage headroom for this one-time write on an older project. A rejected over-budget capture rolls the index back with that batch. Graph reads and all-duplicate observations leave the old schema in place.

## Concurrent reads

Captures allow [authorized reads of immutable registrations](registry-storage.md) to share the project row during publication. Workflow lists, mutable resources and cache misses still contend with writes. The [load driver](collector-load.md) compares two tenants and counts actual projected reads from committed access records.

# Local cell-loss drill

Run on an otherwise idle host with PostgreSQL tools on PATH. The drill is separate from the normal verification suite.

```sh
cargo build --locked --release --bin contextplay
node tests/placement-load.mjs --release > tmp/placement-load.json
```

The driver starts one disposable PostgreSQL cluster and one encrypted object directory. Two loopback cells share them. Each cell initially serves one synthetic tenant through a control API and a separate collector. Per tenant, the default open-loop workload offers 8 single-event metadata batches and 20 workflow-detail reads per second. The driver records slots it cannot issue because of timer delay or the six-request in-flight limit. It records actual attempt rates, response errors, and successful-read p95 by tenant and phase.

After warm-up, the driver sends one additional capture through a loopback relay. The relay witnesses the committed response but withholds it from the client. The driver kills both source processes with SIGKILL and closes the relay connection, so one committed receipt is guaranteed to have an ambiguous client outcome. Ordinary traffic continues while the operator freezes the moving tenant, waits for the configured hold, and activates it at the receiving cell. The original receiving listeners continue serving their existing tenant while expanded listeners start. The recovery timing includes the deliberate hold and ends at the first verified resolution on the receiving cell.

After recovery, the driver reconciles every attempted capture key. It checks pre-retry receipt existence, exact successful and witnessed receipt replay, one durable receipt per key, stable production version and generation, and per-tenant observation graph isolation. Rolling charge counts and exact bytes are verified when the whole reconciliation remains inside the charge window. The JSON includes the executable and driver SHA-256 digests, runtime and host details, error counts, skipped fractions and failover timings. The forced ambiguous request is included in the receipt reconciliation and reported separately from scheduled workload rates.

A short debug smoke can use `node tests/placement-load.mjs --warm-ms 500 --freeze-ms 400 --post-ms 500`. Other options are `--capture-rps`, `--read-rps`, and `--max-in-flight`. Use a separate host run for measured results to avoid interference from concurrent tests.

This is a local fencing and retry drill with a shared authority and volume. The timings describe this synthetic workload and the stated hold. They do not establish recovery guarantees for a regional outage or a replicated deployment.

## Measured service process loss

Two runs used identical schedules on an Apple M5 with local PostgreSQL 16.11 and Node 26.15.0. The release used the [ARMv8 flags](collector-load.md#after-isolating-immutable-registry-reads). After building the release with those flags, reproduce each run using the following command with a different output file.

```sh
node tests/placement-load.mjs --release --warm-ms 3500 --freeze-ms 1000 --post-ms 3500 > tmp/placement-load.json
```

| Measured interval | Run 1 | Run 2 |
| --- | ---: | ---: |
| Source loss to frozen record | 12.4 ms | 13.0 ms |
| Source loss to verified release resolution, including 1 s hold | 1,085.1 ms | 1,081.6 ms |
| Unmoved tenant read p95 during recovery | 11.8 ms | 11.4 ms |

Neither run skipped a scheduled request. In each recovery interval the unmoved tenant completed all 22 reads and nine uploads. The moving tenant lost 22 reads and eight of nine scheduled uploads needed a retry. The relay also dropped one response after the database had committed. That retry recovered the existing receipt. After reconciliation each run had 67 unique moving-tenant receipts and 66 unmoved-tenant receipts. The driver verified exact rolling charges, release identity and cross-tenant isolation. This is a controlled process loss and manual handoff. The database and object store stayed online.

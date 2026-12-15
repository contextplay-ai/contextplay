# Verify team service objectives

Run the suite from the repository root after installing the locked Python
dependencies and building the Rust service. PostgreSQL utilities must be on
`PATH`.

```sh
cargo build --locked --bin contextplay
node tests/objectives.mjs
```

The test creates a temporary PostgreSQL cluster on a private Unix socket,
provisions two synthetic tenants, and launches the compiled service on
loopback. It checks empty reports and access controls, normal and conditional
manifest reads, a manifest failure while an encrypted snapshot is temporarily
unavailable, and successful reads after restoring the snapshot. It also verifies
successful and invalid plans, capture acceptance, a duplicate observation, and
an idempotent receipt retry. Observe the distinction between HTTP request
counts and committed fresh observations in the suite's assertions.

The burn test inserts fixed counts with ages relative to the database
minute. It tests exclusion at the short, long and 30-day boundaries and
exclusion of future samples. An alert requires both burn windows to exceed
their threshold with enough eligible requests. The privacy checks inspect
the operator report for request, capture and principal markers and verify
that one tenant's traffic stays out of the other tenant's report.

The exporter outage fixture rejects writes to the objectives table while
PostgreSQL remains available. The suite verifies that the base API still
responds, the persistent loss marker survives an API restart, and a table
rename makes objective reporting temporarily unavailable while base
operational counters remain readable.

After a restart with objectives disabled, the suite checks that the operations
response omits objectives and that retention removes expired distribution signals,
minute buckets and exporter gaps while preserving recent rows.

These tests use local synthetic inputs. Production traffic, multi-region
placement and recovery from database loss need separate evidence.

## Saturation and release checks

A second fixture blocks an exporter transaction while one project fills a one-slot channel. The quiet project's only observation is dropped. The test verifies the durable warning before and after restart without another sample for that project. The governed promotion test exercises the transactional publication path. The distribution suite excludes future-dated acknowledgement and publication records.

# Worker autoscaling integration checks

Build the workspace and run the autoscaling suite with PostgreSQL tools on PATH.

```sh
cargo build --locked --workspace
node tests/autoscaling.mjs
```

The suite runs an authenticated control API and a persistent worker against a disposable PostgreSQL cluster. A synthetic fixture holds three tenant project rows so it can observe simultaneous committed claims before execution. It checks the worker pool ceiling and expansion step, cancellation of a leased sibling, per-tenant rolling quota, and scale-down to one warm slot after idle time. The locks stay held past the original lease deadlines to verify renewal without another charge. A job whose visible allowance conflicts with its sealed request is rejected before execution.

The worker receives SIGTERM while an admitted attempt waits for a project row. A new job submitted after the draining event remains unclaimed. Releasing the row lets the admitted attempt finish, and the worker exits. A separate check sends SIGTERM while the worker is waiting to claim under a locked scheduler row and verifies that no lease commits. The suite verifies that `--once` still processes at most one job even when autoscaling is configured.

A separate SIGKILL drill leaves a committed lease in the database. After setting its deadline into the past in the disposable database, the next attempt succeeds under the next fence and commits one result receipt. The abandoned reservation remains visible as a conservative charge. Both cancellation and lease recovery checks reconcile queue receipts and charges.

## Local burst measurement

```sh
cargo build --locked --release --bin contextplay
node tests/autoscaling-load.mjs --release > tmp/autoscaling-load.json
```

The standalone driver uses two persistent workers and six synthetic tenants by default. It submits a warm-up round, a concurrent burst, and six regularly offered steady waves. The burst briefly holds project rows after admission to observe concurrent leases. The shrink phase measures the return to each pool's one-slot floor. Optional flags are `--tenants` (4–8), `--burst-per-tenant`, `--steady-waves`, and `--steady-ms`. Without `--release`, the driver uses the debug binary.

The JSON reports binary and driver hashes, runtime, per-phase completed throughput, and first-claim wait percentiles computed from durable queue timestamps. It includes sampled active lease counts and per-worker CPU and RSS readings. The driver reconciles every job, original admission and exact receipt replay, execution receipt and call charge after the measured phases. These measurements cover a local synthetic offline queue, including the deliberate burst barrier.

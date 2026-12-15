# Synthetic split collector load measurement

Build the debug service and run the open-loop driver from the repository root.
The driver starts a disposable PostgreSQL cluster on a private Unix socket,
one API process, and one split collector process on loopback. It uses only
synthetic metadata and the offline Slides fixture.

```sh
cargo build --locked --bin contextplay
node tests/collector-load.mjs > tmp/gov-collector-load.json
```

For an optimized run, build the release binary and pass `--release`. The
optional build log check requires a successful Cargo build line naming the
selected profile. An independently recorded SHA-256 can also be supplied to
check the executable selected for the run.

```sh
cargo build --locked --release --bin contextplay > tmp/collector-build.log 2>&1
node tests/collector-load.mjs --release --checked-build-log tmp/collector-build.log \
  --expected-binary-sha256 "$(shasum -a 256 target/release/contextplay | awk '{print $1}')" \
  > tmp/gov-collector-load-release.json
```

The default phases offer 25%, 50%, 80%, 100% and 150% of an 18 batches/s
generator budget for four seconds each. Half the scheduled batches go to the
hot tenant, and the rest alternate between two peers. This allocates the hot
tenant 9 batches/s at the nominal point, equivalent to its configured
540-batch minute quota. The payload mix includes batches with two and eight
events and a 48-event batch with longer metadata. Client-side pacing schedules
new attempts independently of responses, up to its in-flight ceiling. The
report separates planned attempts, actual attempts, client skips, concurrent
peak, achieved offer rate, successful throughput and total drain time.

Each phase includes registry reads for both the peer receiving 25% of
capture load and a fourth, quiet tenant with no capture traffic. The driver
checks every read's workflow and the tenants' final registered and Slides
state, including the quiet tenant's zero capture count. During the 150% phase, the driver
also issues an approved Slides promotion and verifies the new production
generation afterward. It measures startup and the first collection for each
tenant before the ramp. No external provider or regional routing is involved.

The JSON includes latency percentiles by outcome, tenant and payload shape,
exact request-size and event-count histograms for transmitted attempts,
committed event and byte throughput, HTTP outcome counts, host and runtime
versions, settings and driver digests, and startup times. It records the selected
binary's digest, Cargo profile, current Rust compiler, declared build flags
and Rust flag environment, plus the digest of the ordered source file and
content-hash inventory. The optional checks verify the profile in the supplied
build log and the digest of the chosen executable. Cargo flags are recorded
from the declaration and environment.

CPU and RSS samples refer to the local API and collector processes. Driver CPU
is tracked separately. Peak RSS is the largest `ps` RSS sample in KiB from
the phase endpoints and 500 ms polling. Brief intervening peaks can be missed.
PostgreSQL backend CPU and storage service overhead are outside these process
samples.

For a longer measurement, choose a workload duration greater than the
admission window. Quota state carries between phases.

```sh
node tests/collector-load.mjs --budget-rps 18 --phase-seconds 75 --max-in-flight 96 \
  > tmp/gov-collector-load-long.json
```

Use these results to compare local configurations and identify bottlenecks.
Longer sustained tests, independent load generators, external collectors and
representative regional topologies are needed before estimating capacity for
a deployment.

## Earlier recorded local run

Apple M5, arm64, Node v26.15.0. This debug run used three capturing tenants.
API startup was 380.1 ms and collector startup was 27.9 ms.

| Load | Offered batches/s | Accepted batches/s | Busy | Accepted p95 / p99 (ms) | Peer read p95 (ms) |
|---:|---:|---:|---:|---:|---:|
| 25% | 4.5 | 4.5 | 0 | 122.9 / 122.9 | 55.3 |
| 50% | 9.0 | 8.7 | 0 | 257.0 / 269.5 | 53.9 |
| 80% | 14.5 | 9.8 | 16 | 559.7 / 606.3 | 189.1 |
| 100% | 18.0 | 7.6 | 39 | 623.8 / 637.7 | 505.5 |
| 150% | 27.0 | 6.1 | 79 | 838.1 / 871.4 | 631.3 |

The approved production promotion during the 150% phase returned HTTP 200 in 569.2 ms and published generation 2. The raw JSON includes per-tenant counts, RSS and CPU measurements.

## Optimized runs with a fourth tenant

These two local runs used one optimized macOS arm64 build, Node 26.15.0 and PostgreSQL 16.11. Each started with its own disposable data and accumulated history across the five phases. The first lasted 20 seconds and the second 80 seconds, plus setup and draining. Both used the same 18 batches/s nominal generator budget. Every scheduled request was sent. Busy counts are HTTP 429 with `COLLECTOR_BUSY`.

| Seconds per phase | Load | Accepted / offered | Busy | Accepted/s | Accepted p95 / p99 (ms) | Peer read p95 (ms) | Quiet read p95 (ms) |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 4 | 25% | 18 / 18 | 0 | 4.5 | 48.7 / 48.7 | 33.2 | 30.4 |
| 4 | 50% | 36 / 36 | 0 | 9.0 | 50.9 / 54.1 | 35.8 | 23.3 |
| 4 | 80% | 58 / 58 | 0 | 14.5 | 46.9 / 54.8 | 27.8 | 18.5 |
| 4 | 100% | 72 / 72 | 0 | 18.0 | 56.8 / 58.6 | 21.0 | 16.9 |
| 4 | 150% | 108 / 108 | 0 | 26.8 | 98.2 / 104.4 | 40.2 | 29.8 |
| 16 | 25% | 72 / 72 | 0 | 4.5 | 58.7 / 61.1 | 38.7 | 29.1 |
| 16 | 50% | 144 / 144 | 0 | 9.0 | 72.3 / 75.4 | 30.0 | 17.5 |
| 16 | 80% | 230 / 230 | 0 | 14.4 | 114.5 / 118.9 | 39.6 | 23.4 |
| 16 | 100% | 261 / 288 | 27 | 16.2 | 271.4 / 308.2 | 102.4 | 18.0 |
| 16 | 150% | 302 / 432 | 130 | 18.7 | 353.8 / 384.3 | 208.3 | 28.2 |

Both approved synthetic promotions reached generation 2 during the last phase, in 91.2 ms and 395.0 ms respectively. The 80-second run accepted 1,009 of 1,166 attempts. At 150% the uploading peer exceeded the proposed 150 ms registry read target. The quiet tenant's p95 stayed below 30 ms across the longer run. The two measurements include client and loopback time. They have small samples and different amounts of accumulated project state. Do not infer a universal saturation rate from them.

The project lock and full encrypted snapshot still couple capture writes to same-project reads. Size the pilot with headroom, monitor each tenant separately and repeat at realistic retention volumes. Replicated log ingestion, regional failure reserve, cost per retained record, sustained stream load and a 24–72 hour soak remain unverified.

To repeat on an otherwise idle machine with cached dependencies, run the following from the repository root.

```sh
mkdir -p tmp
unset RUSTFLAGS CARGO_ENCODED_RUSTFLAGS
cargo build --offline --locked --release --workspace > tmp/collector-build.log 2>&1
for duration in 4 16; do
  node tests/collector-load.mjs --release --phase-seconds "$duration" \
    --build-flags='--offline --locked --release --workspace' \
    --checked-build-log tmp/collector-build.log \
    --expected-binary-sha256 "$(shasum -a 256 target/release/contextplay | awk '{print $1}')" \
    > "tmp/collector-${duration}.json"
done
```

## After snapshot and observation changes

The results above are the pre-change measurements. The following runs use [buffer reuse](snapshot-buffer.md), the [observation index](observation-index.md) and explicit ARMv8 build settings on macOS arm64. The default build does not change. To reproduce this profile use the same commands as above, inserting the following line **after** the unset command and before building. Use the same environment for the driver so the report records the flags.

```sh
export RUSTFLAGS="--cfg aes_armv8 --cfg polyval_armv8"
```

These flags select the optional ARMv8 implementations in the locked AES and POLYVAL crates. Validate the host and run `cargo test --offline --locked --release --bin contextplay snapshot_buffer` using the same environment before relying on the result. The native profile was tested on this Mac only. The Compose overlay has independent CPU and memory limits.

Two intermediate 80-second probes used default compiler flags. In-place crypto and the index alone accepted 1,003 requests, with 989,792 KiB peak collector RSS and 263.3 ms peer p95. Rounding buffer capacity reduced the peak to 166,032 KiB with 990 accepted requests and 441.4 ms peer p95. Neither run met the uploading peer latency target at 150%. The latter preceded a read-length check and unit test additions. Treat these as separate samples, without attributing the differences to a single factor.

| Seconds | Accepted | Busy | Peer p95 | Quiet p95 | Collector peak RSS | Promotion |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 20 | 292 | 0 | 25.0 ms | 17.9 ms | 45,136 KiB | 37.5 ms |
| 80 | 1060 | 106 | 565.9 ms | 290.8 ms | 243,840 KiB | 127.0 ms |
| 80 (repeat) | 1107 | 59 | 298.0 ms | 112.0 ms | 219,520 KiB | 127.1 ms |

The read percentiles are from the 150% phase. Peak RSS is the largest sample across all phases. All three synthetic promotions reached generation 2. On the first 80-second run, peak collector RSS changed by -77.5% and uploading peer p95 changed by +171.7%. The same generator schedule can result in different retained volumes as admission changes. Each row represents one run on a single host. The first 80-second run admitted all 288 batches at the nominal 18 batches/s, with 28.8 ms peer and 17.7 ms quiet read p95. At 150% both missed the 150 ms target. These results leave overload isolation open. The first accelerated 80-second run stayed within 512 MiB of sampled collector RSS. The container stack requires its own qualification. The portable build retains the memory changes without enabling ARMv8 flags.

## After isolating immutable registry reads

The preceding measurements predate the [encrypted workflow copies](registry-storage.md). These three samples use the same generator profile on one Mac with one control listener, one collector and one PostgreSQL instance. Each sample starts with a new database. Read p95 refers to single workflow detail requests in the last phase. Peak RSS is the highest collector sample across all five phases.

| Duration | Accepted / offered | Busy | Uploading peer p95 | Quiet p95 | Peak RSS | Promotion |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| 20 seconds | 292 / 292 | 0 | 5.3 ms | 5.2 ms | 45,216 KiB | 30.1 ms |
| 80 seconds | 1,096 / 1,166 | 70 | 6.3 ms | 6.2 ms | 266,112 KiB | 137.0 ms |
| 80 seconds repeated | 1,125 / 1,166 | 41 | 4.8 ms | 5.1 ms | 235,152 KiB | 148.0 ms |

Both longer runs admitted all 288 batches at the nominal rate. Each returned HTTP 429 for some excess traffic at 150%. Both tenants completed 31 read samples each in that phase on each long run. The uploading peer had 160 projected responses among 161 audited reads over each run. The quiet tenant had 161 among 162, including its initial cold probe. The driver checks the source against committed PostgreSQL access records. The promoted synthetic project reached generation 2 and both monitored tenants stayed at generation 1.

These local samples cleared the 150 ms read target for this request mix. They cover warm immutable detail reads. Lists, cold misses, changing resources, failover and independent storage saturation need separate measurements. The duration and sample count cannot establish a 30-day availability objective or replace the 24–72 hour soak.

Reproduce on a compatible ARMv8 host with the optional acceleration profile. Use new filenames to retain prior records.

```sh
set -e
mkdir -p tmp
unset CARGO_ENCODED_RUSTFLAGS
export RUSTFLAGS='--cfg aes_armv8 --cfg polyval_armv8'
cargo build --offline --locked --release --workspace >tmp/registry-release.log 2>&1
for name in load long repeat; do
  duration=16
  if [ "$name" = load ]; then duration=4; fi
  node tests/collector-load.mjs --release --phase-seconds "$duration" \
    --build-flags='--offline --locked --release --workspace' \
    --checked-build-log tmp/registry-release.log \
    --expected-binary-sha256 "$(shasum -a 256 target/release/contextplay | awk '{print $1}')" \
    >"tmp/registry-$name.json"
done
```

## Regression after placement support

The same isolated ARMv8 schedule was repeated with placement available in the binary and disabled in this collector fixture. The 20-second check admitted all 292 requests. The 80-second run admitted all 288 nominal requests and 393 of 432 during overload. The other 39 received busy responses. Peer and quiet p95 during overload measured 5.8 and 5.6 ms. The release transition took 187.8 ms and peak collector RSS measured 266,976 KiB. See the separate [signed cell-loss drill](placement-load.md) for the placement-enabled workload.

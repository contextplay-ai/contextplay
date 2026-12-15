# Capture delivery and capacity

Application model calls run on the existing client. By default ContextPlay exports metadata through a bounded background queue and keeps recoverable data out of the collector. Native framework and OTLP observations always use the metadata contract. The managed synthetic slide integration can explicitly capture exact request and response fixtures when the local renderer verifies the pinned binding. [Native integrations](integrations.md), [slide capture](adapters.md)

## Configure capture

Use the [operator YAML profile](../sdk/capture.example.yaml) to set queue, byte, batch, acknowledgement and late-error limits. Pass the endpoint and optional collector token from application configuration or environment.

```python
import os

from contextplay import Delivery, DeliveryPolicy, http_sink
from contextplay.integrations import InstrumentedClient, Observer

policy = DeliveryPolicy.from_yaml("sdk/capture.example.yaml")
sink = http_sink(os.environ["CONTEXTPLAY_OBSERVATIONS_URL"],
                 token=os.environ.get("CONTEXTPLAY_COLLECTOR_TOKEN"))
delivery = Delivery(sink, policy=policy)
observer = Observer(delivery)
client = InstrumentedClient(observer, existing_client, provider="local")
```

The HTTP sink uses HTTPS or a loopback HTTP endpoint, ignores proxy environment variables, rejects redirects, and applies a network timeout. Request and response content, credential fields, and reasoning fragments are excluded from metadata. The SDK suppresses fingerprinting when it detects private keys, known credential patterns, or unsupported values.

The pending queue is limited by event count and encoded bytes. Primary events and metadata fallbacks both count toward the byte limit. The exporter also bounds an in-flight batch. Exported objects are detached from producer memory. An optional recoverable event is downgraded to metadata before byte pressure discards metadata. A full event-count queue drops additional events. Optional inference proceeds even when the exporter fails or is blocked. There are no automatic export retries in the SDK.

Read `delivery.metrics()` for admission, payload shedding, rejected or oversized events, queue depth and age, encoded bytes, high-water marks, acknowledgement timeouts and delivery failures. These counters are process-local. Export them or report them at application shutdown if required. `delivery.close(timeout=...)` ends new admissions and returns whether the worker finished flushing before the timeout. A blocked exporter can outlive that deadline.

Enable `late_error_capacity` to retain a bounded FIFO of error or cancellation metadata that could not enter or leave the queue. The buffer expires entries by age, sheds oldest entries on capacity pressure and stores no recoverable request content. Read it with `drain_late_errors()`. Draining hands data back to the application without replaying or retrying it automatically.

## Mandatory acknowledgement

Set `required: true` only when an application must make successful inference conditional on metadata acknowledgement. The slide `Lab` and native Python `InstrumentedClient` wrappers wait for an acknowledged metadata record before calling the model. A full queue, timeout, rejected export or unavailable collector raises `CaptureUnavailable` before the provider starts. If acknowledgement fails after a successful provider operation, the SDK raises instead of exposing a successful result. This policy adds a collector dependency to inference by explicit choice.

Outstanding model failures and cancellation keep their native exceptions. The wrapper records the failure or cancellation through bounded optional delivery. Stream chunks already yielded before a terminal acknowledgement failure cannot be recalled. Python async calls move mandatory waits off the event loop. A timed-out acknowledgement can still correspond to an observation eventually delivered by the background sink. Provider execution is never retried by the SDK.

## Reproduce the synthetic workload

Run `uv run python scripts/benchmark-capture.py` from the repository root. Adjust `--seconds`, `--rates`, and `--sample-every` to repeat the test. The default schedules 1,600 and 3,200 calls per second for one second each against three in-process consumers. The native provider request is 20,526 bytes. The provider is inert, uses no network, and responds immediately. One in 20 synthetic events adds a heavy approved fixture to exercise body shedding separately from the metadata capture path. The slow sink spends 40 ms per batch. The failed sink raises for each batch.

A December 14, 2026 workspace run using CPython 3.14.3 measured the following. Added p95 measures the warmed wrapped fake call minus a paired bare fake call. The last four columns are per-scenario counts.

| Target calls/s | Consumer | Actual calls/s | Added p95 ms | Metadata admissions dropped | Payloads shed | Export failures | Late errors retained |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1,600 | Healthy | 1,600.5 | 0.394 | 0 | 0 | 0 | 0 |
| 1,600 | Slow | 1,600.4 | 0.396 | 814 | 41 | 0 | 0 |
| 1,600 | Failed | 1,600.4 | 0.409 | 0 | 0 | 1,680 | 32 |
| 3,200 | Healthy | 3,200.2 | 0.283 | 0 | 0 | 0 | 0 |
| 3,200 | Slow | 3,199.6 | 0.232 | 2,525 | 124 | 0 | 0 |
| 3,200 | Failed | 3,200.3 | 0.243 | 0 | 0 | 3,360 | 32 |

The largest observed pending encoded queue was 211,443 bytes under a 262,144-byte budget. These short synthetic results measure local overhead and queue behavior. They do not establish HTTP collector throughput, application-provider tail latency, RSS, or sustained production rates.

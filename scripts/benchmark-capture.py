#!/usr/bin/env python3
"""Run a short synthetic warmed-provider capture workload at controlled arrival rates."""

from __future__ import annotations

import argparse
import json
import math
import statistics
from time import perf_counter, sleep
from collections.abc import Callable
from typing import Any, Literal

from contextplay import Delivery, DeliveryPolicy
from contextplay.integrations import InstrumentedClient, Observer

SinkMode = Literal["healthy", "slow", "failed"]
BODY = "Synthetic content with no sensitive data. "
NATIVE_REQUEST = {
    "model": "synthetic",
    "messages": [
        {"role": "user", "content": (BODY * 200)[:6800]},
        {"role": "assistant", "content": (BODY * 200)[:6800]},
        {"role": "user", "content": (BODY * 200)[:6800]},
    ],
}


class SyntheticProvider:
    """Offer an immediate deterministic response for overhead measurements."""

    def generate(self, **request: Any) -> dict[str, str]:
        """Return synthetic model metadata and a short result."""
        return {"model": request["model"], "content": "Synthetic result."}


def percentile(values: list[float], n: float) -> float:
    """Return a nearest-rank statistic from a nonempty measurement set."""
    return sorted(values)[max(0, math.ceil(n * len(values)) - 1)]


def benchmark(rate: int, seconds: float, mode: SinkMode, sample_every: int) -> dict[str, Any]:
    """Schedule one stream of synthetic provider invocations with a bounded relay."""
    provider = SyntheticProvider()
    warmup = Delivery(bounded_sink("healthy"))
    warm_observer = Observer(warmup)
    warmed = InstrumentedClient(warm_observer, provider, provider="synthetic")
    with warm_observer.run("warmup"):
        for _ in range(50):
            warmed.generate(**NATIVE_REQUEST)
    warmup.close()
    delivery = Delivery(
        bounded_sink(mode),
        policy=DeliveryPolicy(
            capacity=128, batch=32, max_queue_bytes=262144, max_batch_bytes=131072,
            max_event_bytes=32768, late_error_capacity=32,
        ),
    )
    observer = Observer(delivery)
    capture = InstrumentedClient(observer, provider, provider="synthetic")
    raw_samples = []
    observed_samples = []
    end_delays = []
    active = perf_counter()
    n = max(1, int(rate * seconds))
    with observer.run(f"synthetic-{mode}-{rate}"):
        for index in range(n):
            target = active + index / rate
            remaining = target - perf_counter()
            if remaining > 0:
                sleep(remaining)
            before_raw = perf_counter()
            provider.generate(**NATIVE_REQUEST)
            before_capture = perf_counter()
            capture.generate(**NATIVE_REQUEST)
            after_capture = perf_counter()
            raw_samples.append(1000 * (before_capture - before_raw))
            observed_samples.append(1000 * (after_capture - before_capture))
            if index % sample_every == 0:
                state = "error" if mode == "failed" else "complete"
                # Inject an explicitly synthetic recoverable payload through the same
                # bounded exporter to measure shedding separately from metadata capture.
                delivery.offer({
                    "id": f"sample-{index}",
                    "invocation": {
                        "path": "bench", "status": state, "fidelity": "exact",
                        "request": NATIVE_REQUEST,
                    },
                })
            end_delays.append(1000 * (perf_counter() - target))
    elapsed = perf_counter() - active
    drained = delivery.close(timeout=5)
    report = delivery.metrics()
    report["late_error_coverage"] = len(delivery.drain_late_errors())
    return {
        "consumer": mode, "configured_arrivals_per_second": rate, "generated": n,
        "elapsed_seconds": round(elapsed, 3), "actual_calls_per_second": round(n / elapsed, 1),
        "baseline_p50_ms": round(statistics.median(raw_samples), 5),
        "capture_p50_ms": round(statistics.median(observed_samples), 5),
        "added_p95_ms": round(percentile(
            [max(0, capture_cost - raw_cost)
             for raw_cost, capture_cost in zip(raw_samples, observed_samples, strict=True)], 0.95), 5),
        "schedule_lag_p95_ms": round(percentile(end_delays, 0.95), 5),
        "drained": drained, "delivery": report,
    }


def bounded_sink(mode: SinkMode) -> Callable[[list[dict[str, Any]]], None]:
    """Return an in-process sink that models fast, slower and failed consumers."""
    def send(events: list[dict[str, Any]]) -> None:
        if mode == "slow":
            sleep(0.040)
        elif mode == "failed":
            raise OSError("synthetic collector unavailable")

    return send


def main() -> int:
    """Print benchmark parameters and observations as reproducible JSON."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seconds", type=float, default=1.0, help="seconds per scenario")
    parser.add_argument("--rates", type=int, nargs="+", default=[1600, 3200])
    parser.add_argument("--sample-every", type=int, default=20, help="synthetic approved payload sample interval")
    args = parser.parse_args()
    if not math.isfinite(args.seconds) or not 0.1 <= args.seconds <= 60:
        parser.error("--seconds must be between 0.1 and 60")
    if any(rate < 1 or rate > 10000 for rate in args.rates) or args.sample_every < 1:
        parser.error("rates must be 1..10000 and sampling interval must be positive")
    results = [
        benchmark(rate, args.seconds, mode, args.sample_every)
        for rate in args.rates for mode in ("healthy", "slow", "failed")
    ]
    print(json.dumps({
        "request_bytes": len(json.dumps(NATIVE_REQUEST, separators=(",", ":")).encode()),
        "seconds_per_scenario": args.seconds, "sample_every": args.sample_every,
        "results": results,
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

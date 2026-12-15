"""Deterministic, bounded replay scheduling against synthetic call workers."""

from __future__ import annotations

import heapq
import math
from collections import Counter, deque
from dataclasses import dataclass, field
from pathlib import Path
from time import perf_counter
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

Outcome = Literal["complete", "retryable", "terminal", "uncertain"]
Decision = Literal["pending", "complete", "safe_retry", "unknown"]


class Tenant(BaseModel):
    """One fair scheduling lane and its independent limits."""

    model_config = ConfigDict(strict=True, extra="forbid")
    id: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")
    max_active: int = Field(default=20, ge=1, le=1024)
    max_attempts: int = Field(default=30_000, ge=1, le=1_000_000)


def default_tenants() -> list[Tenant]:
    """Return four equally weighted synthetic scheduling lanes."""
    return [Tenant(id=f"tenant-{number}") for number in range(1, 5)]


class CampaignConfig(BaseModel):
    """Bounded campaign policy with shared rate and retry budgets."""

    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)
    cases: int = Field(default=10_000, ge=1, le=100_000)
    variants: int = Field(default=4, ge=1, le=32)
    repeats: int = Field(default=2, ge=1, le=8)
    tenants: list[Tenant] = Field(default_factory=default_tenants, min_length=1, max_length=128)
    max_inflight: int = Field(default=80, ge=1, le=1024)
    max_trial_slots: int = Field(default=80, ge=1, le=2048)
    max_attempts: int = Field(default=90_000, ge=1, le=1_000_000)
    attempts_per_trial: int = Field(default=3, ge=1, le=8)
    calls_per_second: float = Field(default=40, ge=0.01, le=100_000)
    call_burst: int = Field(default=1, ge=1, le=1024)
    tokens_per_second: float = Field(default=10_240, ge=0.01, le=100_000_000)
    token_burst: int = Field(default=1024, ge=319, le=1_000_000)
    base_backoff_ms: int = Field(default=125, ge=1, le=60_000)
    reconcile_ms: int = Field(default=250, ge=1, le=60_000)
    reconcile_polls: int = Field(default=3, ge=1, le=16)
    unknown_hold_ms: int = Field(default=1000, ge=1, le=120_000)
    trace_limit: int = Field(default=0, ge=0, le=8192)
    fault_seed: int = Field(default=17, ge=0, le=2**31 - 1)

    @model_validator(mode="after")
    def validate_lanes(self) -> CampaignConfig:
        """Reject duplicate lanes and campaigns beyond the total planning limit."""
        if self.cases * self.variants * self.repeats > 1_000_000:
            raise ValueError("campaign exceeds one million trial identities")
        if len({tenant.id for tenant in self.tenants}) != len(self.tenants):
            raise ValueError("tenant identities must be unique")
        return self

    @classmethod
    def from_yaml(cls, path: str | Path) -> CampaignConfig:
        """Load a bounded YAML profile containing synthetic limits."""
        with Path(path).open("rb") as source:
            raw = source.read(65_537)
        if len(raw) > 65_536:
            raise ValueError("campaign YAML exceeds 64 KiB")
        return cls.model_validate(yaml.safe_load(raw))


@dataclass
class Bucket:
    """A virtual-clock token bucket that returns an exact next eligible tick."""

    rate: float
    capacity: int
    available: float = field(init=False)
    as_of: int = 0

    def __post_init__(self) -> None:
        self.available = float(self.capacity)

    def update(self, at: int) -> None:
        """Replenish credits while enforcing the maximum burst."""
        self.available = min(self.capacity, self.available + (at - self.as_of) * self.rate / 1000)
        self.as_of = at

    def eligible(self, at: int, amount: int) -> int:
        """Return the first integer millisecond with enough credits."""
        self.update(at)
        deficit = amount - self.available
        return at if deficit <= 1e-9 else at + max(1, math.ceil((deficit - 1e-9) * 1000 / self.rate))

    def consume(self, at: int, amount: int) -> None:
        """Debit the exact dispatched amount."""
        if self.eligible(at, amount) != at:
            raise RuntimeError("rate budget admission failed")
        self.available = max(0.0, self.available - amount)


@dataclass
class Trial:
    """One case/variant/repeat identity reused across bounded attempts."""

    case: int
    variant: int
    repeat: int
    lane: int
    attempts: int = 0
    started: int = 0
    request_id: str = ""
    polls: int = 0

    @property
    def identity(self) -> str:
        """Return an identity independent of retry count or completion order."""
        return f"{self.case}:{self.variant}:{self.repeat}"

    @property
    def tokens(self) -> int:
        """Reserve synthetic request and response tokens before dispatch."""
        return 192 + (self.case * 11 + self.variant * 19 + self.repeat * 23) % 128


@dataclass
class Lane:
    """Bounded metadata for one tenant, with lazily generated trial identities."""

    policy: Tenant
    index: int
    stride: int
    cursor: int = 0
    active: int = 0
    retries: deque[Trial] = field(default_factory=deque)
    counts: Counter[str] = field(default_factory=Counter)

    def peek(self, config: CampaignConfig) -> Trial | None:
        """Find the next eligible retry or an unscheduled dataset identity."""
        if self.retries:
            return self.retries[0]
        if self.active >= self.policy.max_active:
            return None
        case_offset, variant_repeat = divmod(self.cursor, config.variants * config.repeats)
        case = self.index + case_offset * self.stride
        if case >= config.cases:
            return None
        variant, repeat = divmod(variant_repeat, config.repeats)
        return Trial(case, variant, repeat, self.index)

    def begin(self, trial: Trial, now: int) -> None:
        """Reserve a trial slot or consume the head of the ready retry queue."""
        if trial.attempts:
            assert self.retries.popleft() is trial
        else:
            self.cursor += 1
            self.active += 1
            self.counts["trials_started"] += 1
            self.counts["peak_active"] = max(self.counts["peak_active"], self.active)
            trial.started = now


class SyntheticWorker:
    """Offline synthetic provider with a bounded request-ID reconciliation ledger."""

    def __init__(self, seed: int) -> None:
        self.seed = seed
        self._uncertain: dict[str, tuple[Decision, int]] = {}

    def start(self, trial: Trial) -> tuple[int, Outcome]:
        """Return deterministic service latency and a transport outcome."""
        value = (
            trial.case * 1_103_515_245 + trial.variant * 104_729 + trial.repeat * 43_157
            + trial.attempts * 7_919 + self.seed * 997
        ) % 10_000
        latency = 1250 + value % 501
        if value < 100:
            return latency, "retryable"
        if value < 220:
            decision: Decision = "complete" if value < 150 else "safe_retry" if value < 200 else "unknown"
            self._uncertain[trial.request_id] = (decision, 2)
            return latency, "uncertain"
        if value < 240:
            return latency, "terminal"
        if value < 500:
            return latency + 2_500, "complete"
        return latency, "complete"

    def reconcile(self, request_id: str) -> Decision:
        """Look up an exact receipt before allowing another attempt."""
        decision, remaining = self._uncertain.get(request_id, ("unknown", 0))
        if remaining > 1:
            self._uncertain[request_id] = (decision, remaining - 1)
            return "pending"
        if decision in {"complete", "safe_retry"}:
            self._uncertain.pop(request_id, None)
            return decision
        return "unknown"

    def release(self, request_id: str) -> None:
        """Forget a reconciled or quarantined synthetic request ID."""
        self._uncertain.pop(request_id, None)


class Scheduler:
    """Run discrete completion events with actual bounded in-memory scheduling."""

    def __init__(self, config: CampaignConfig, worker: SyntheticWorker | None = None) -> None:
        self.config = config
        self.worker = worker or SyntheticWorker(config.fault_seed)
        self.lanes = [Lane(tenant, index, len(config.tenants)) for index, tenant in enumerate(config.tenants)]
        self.turn = 0
        self.now = 0
        self.running = 0
        self.active_trials = 0
        self.attempts = 0
        self.sequence = 0
        self.events: list[tuple[int, int, str, Trial, str]] = []
        self.trace: list[dict[str, Any]] = []
        self.counts: Counter[str] = Counter()
        self.latencies: Counter[int] = Counter()
        self.calls = Bucket(config.calls_per_second, config.call_burst)
        self.tokens = Bucket(config.tokens_per_second, config.token_burst)

    def mark(self, action: str, trial: Trial, **fields: Any) -> None:
        """Collect counts and optionally retain a bounded prefix of the schedule."""
        self.counts[action] += 1
        if len(self.trace) < self.config.trace_limit:
            self.trace.append({
                "at_ms": self.now, "action": action, "trial": trial.identity,
                "tenant": self.lanes[trial.lane].policy.id, "request_id": trial.request_id, **fields,
            })

    def schedule(self, delay: int, kind: str, trial: Trial, outcome: str = "") -> None:
        """Add one timer and track the real event-heap high-water mark."""
        self.sequence += 1
        heapq.heappush(self.events, (self.now + delay, self.sequence, kind, trial, outcome))
        self.counts["peak_scheduled_events"] = max(self.counts["peak_scheduled_events"], len(self.events))

    def finish(self, trial: Trial, status: str) -> None:
        """Release one trial slot and record terminal latency in 10 ms buckets."""
        lane = self.lanes[trial.lane]
        lane.active -= 1
        self.active_trials -= 1
        lane.counts[status] += 1
        self.mark(status, trial)
        self.latencies[math.ceil((self.now - trial.started) / 10)] += 1

    def backoff(self, trial: Trial) -> None:
        """Back off only when the attempt is definitely absent or explicitly retryable."""
        if trial.attempts >= self.config.attempts_per_trial:
            self.finish(trial, "attempts_exhausted")
            return
        jitter = (trial.case * 17 + trial.variant * 13 + trial.repeat * 7) % self.config.base_backoff_ms
        delay = self.config.base_backoff_ms * (2 ** (trial.attempts - 1)) + jitter
        self.mark("retry_scheduled", trial, delay_ms=delay)
        self.schedule(delay, "retry", trial)

    def handle(self, kind: str, trial: Trial, outcome: str) -> None:
        """Process a completion, retry, reconciliation poll or quarantine expiry."""
        if kind == "retry":
            self.lanes[trial.lane].retries.append(trial)
            return
        if kind == "quarantine":
            self.worker.release(trial.request_id)
            self.running -= 1
            self.finish(trial, "ambiguous")
            return
        if kind == "reconcile":
            decision = self.worker.reconcile(trial.request_id)
            trial.polls += 1
            self.mark("reconciliation", trial, decision=decision)
            if decision == "complete":
                self.running -= 1
                self.finish(trial, "reconciled_complete")
            elif decision == "safe_retry":
                self.running -= 1
                self.backoff(trial)
            elif trial.polls < self.config.reconcile_polls:
                self.schedule(self.config.reconcile_ms, "reconcile", trial)
            else:
                self.schedule(self.config.unknown_hold_ms, "quarantine", trial)
            return
        if outcome == "uncertain":
            self.mark("uncertain", trial)
            trial.polls = 0
            self.schedule(self.config.reconcile_ms, "reconcile", trial)
            return
        self.running -= 1
        if outcome == "retryable":
            self.mark("retryable_attempt", trial)
            self.backoff(trial)
        else:
            self.finish(trial, "complete" if outcome == "complete" else "failed")

    def ready(self) -> tuple[Lane, Trial] | None:
        """Choose a ready lane in bounded round-robin order and apply its quota."""
        for offset in range(len(self.lanes)):
            lane = self.lanes[(self.turn + offset) % len(self.lanes)]
            while lane.retries and (lane.counts["attempts"] >= lane.policy.max_attempts
                                    or self.attempts >= self.config.max_attempts):
                self.finish(lane.retries.popleft(), "attempt_budget_exhausted")
            if lane.counts["attempts"] >= lane.policy.max_attempts or self.attempts >= self.config.max_attempts:
                continue
            if self.active_trials >= self.config.max_trial_slots and not lane.retries:
                continue
            trial = lane.peek(self.config)
            if trial is not None:
                return lane, trial
        return None

    def dispatch(self, lane: Lane, trial: Trial) -> None:
        """Debit shared tokens and call credits before beginning an attempt."""
        self.calls.consume(self.now, 1)
        self.tokens.consume(self.now, trial.tokens)
        self.turn = (lane.index + 1) % len(self.lanes)
        if not trial.attempts:
            self.active_trials += 1
        lane.begin(trial, self.now)
        lane.counts["attempts"] += 1
        trial.attempts += 1
        trial.request_id = f"{trial.identity}:{trial.attempts}"
        self.attempts += 1
        self.running += 1
        self.counts["peak_provider_inflight"] = max(self.counts["peak_provider_inflight"], self.running)
        self.counts["peak_trial_slots"] = max(self.counts["peak_trial_slots"], self.active_trials)
        self.counts["reserved_tokens"] += trial.tokens
        self.mark("attempt", trial, number=trial.attempts, tokens=trial.tokens)
        delay, outcome = self.worker.start(trial)
        if delay > 2500:
            self.mark("slow_attempt", trial, latency_ms=delay)
        self.schedule(delay, "finish", trial, outcome)

    def run(self) -> dict[str, Any]:
        """Accelerate through virtual events and produce measured scheduling metrics."""
        started = perf_counter()
        while True:
            while self.events and self.events[0][0] <= self.now:
                _, _, kind, trial, outcome = heapq.heappop(self.events)
                self.handle(kind, trial, outcome)
            candidate = self.ready() if self.running < self.config.max_inflight else None
            event_at = self.events[0][0] if self.events else None
            if candidate is None:
                if event_at is None:
                    break
                self.now = event_at
                continue
            lane, trial = candidate
            allowed = max(self.calls.eligible(self.now, 1), self.tokens.eligible(self.now, trial.tokens))
            if allowed == self.now:
                self.dispatch(lane, trial)
            else:
                self.now = min(event_at, allowed) if event_at is not None else allowed
        assert not self.running and not self.active_trials and not any(lane.active for lane in self.lanes)
        total = self.config.cases * self.config.variants * self.config.repeats
        scheduled = sum(lane.counts["trials_started"] for lane in self.lanes)
        return {
            "mode": "synthetic_discrete_event", "planned_trials": total, "started_trials": scheduled,
            "unstarted_trials": total - scheduled, "attempts": self.attempts,
            "logical_elapsed_seconds": self.now / 1000,
            "physical_elapsed_seconds": round(perf_counter() - started, 6),
            "logical_attempts_per_second": round(self.attempts * 1000 / self.now, 4) if self.now else 0,
            "latency_bucket_ms": 10, "logical_trial_p50_ms": self._quantile(0.50),
            "logical_trial_p95_ms": self._quantile(0.95),
            "counts": dict(self.counts), "tenants": {lane.policy.id: dict(lane.counts) for lane in self.lanes},
            "trace": self.trace,
        }

    def _quantile(self, percentile: float) -> int:
        rank = math.ceil(sum(self.latencies.values()) * percentile)
        for bucket, count in sorted(self.latencies.items()):
            rank -= count
            if rank <= 0:
                return bucket * 10
        return 0

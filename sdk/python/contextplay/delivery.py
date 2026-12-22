"""Bounded metadata-first background capture delivery."""

from __future__ import annotations

import json
import logging
import re
from collections import Counter, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from threading import Condition, Event as ThreadEvent, Thread
from time import monotonic
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

LOGGER = logging.getLogger(__name__)
Event = dict[str, Any]
CREDENTIAL_KEYS = {
    "authorization", "proxyauthorization", "apikey", "xapikey", "accesstoken", "refreshtoken",
    "password", "secret", "cookie", "setcookie", "headers", "credentials", "clientsecret",
    "sessiontoken", "token", "reasoning", "thinking", "chainofthought", "thought", "thoughtsignature",
}
INVOCATION_METADATA = {
    "run_id", "path", "step", "turn", "attempt", "release", "request_hash", "status",
    "boundary", "format", "task", "parents", "fidelity",
}
OBSERVATION_METADATA = {
    "format", "id", "run_id", "invocation_id", "attempt", "framework", "kind", "boundary",
    "fidelity", "path", "status", "duration_ms", "parent_id", "task_id", "checkpoint_id",
    "source", "request_digest", "messages_digest", "requested_model", "observed_model", "session_id",
    "native_event_id",
}
# A case-sensitive ASCII lookbehind: \b and re.I would both count some non-ASCII letters as word characters.
PRIVATE_TEXT = re.compile(r"(?<!(?-i:[A-Za-z0-9_]))(?:Bearer\s+\S+|sk-[A-Za-z0-9_-]{12,}|AIza[A-Za-z0-9_-]{20,})", re.I)
# Lowercase forms of every prefix PRIVATE_TEXT accepts: re.I also folds U+0130, U+0131 and U+017F, str.lower does not.
PRIVATE_MARKERS = ("bearer", "sk-", "\u017fk-", "aiza", "ai\u0307za", "a\u0131za")


class CaptureUnavailable(RuntimeError):
    """Mandatory capture was rejected, timed out or failed at the collector."""


class DeliveryPolicy(BaseModel):
    """YAML-compatible bounds for queueing and optional mandatory delivery."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, allow_inf_nan=False)
    capacity: int = Field(default=64, ge=1, le=16384)
    batch: int = Field(default=8, ge=1, le=100)
    max_event_bytes: int = Field(default=65536, ge=256, le=524288)
    max_queue_bytes: int = Field(default=1048576, ge=256, le=67108864)
    max_batch_bytes: int = Field(default=524288, ge=256, le=1048576)
    required: bool = False
    acknowledgement_seconds: float = Field(default=1.0, gt=0, le=10)
    late_error_capacity: int = Field(default=0, ge=0, le=4096)
    late_error_bytes: int = Field(default=65536, ge=256, le=4194304)
    late_error_seconds: float = Field(default=60.0, gt=0, le=3600)

    @model_validator(mode="after")
    def validate_bounds(self) -> DeliveryPolicy:
        """Check consistent event, batch, and queue capacity."""
        if self.batch > self.capacity or self.max_event_bytes > min(self.max_batch_bytes, self.max_queue_bytes):
            raise ValueError("event and batch limits must fit the delivery queue")
        return self

    @classmethod
    def from_yaml(cls, path: str | Path) -> DeliveryPolicy:
        """Read a bounded operator YAML file with one delivery profile."""
        with Path(path).open("rb") as source:
            raw = source.read(65537)
        if len(raw) > 65536:
            raise ValueError("capture delivery profile exceeds 64 KiB")
        return cls.model_validate(yaml.safe_load(raw))


def private_text(value: str) -> bool:
    """Quickly reject known credential text without scanning every token as a pattern."""
    lower = value.lower()
    return any(marker in lower for marker in PRIVATE_MARKERS) and PRIVATE_TEXT.search(value) is not None


def private_field(key: str, value: Any) -> bool:
    """Recognize unsafe keys and reasoning content blocks."""
    normalized = "".join(char for char in key.lower() if char.isascii() and char.isalnum())
    if normalized in CREDENTIAL_KEYS:
        return True
    return key == "type" and isinstance(value, str) and any(
        pattern in value.casefold() for pattern in ("reasoning", "thinking", "thought", "redacted")
    )


def encode(event: Event, limit: int) -> bytes | None:
    """Validate and detach an event with bounded traversal before enqueueing."""
    invocation = event.get("invocation")
    if isinstance(invocation, dict) and invocation.get("fidelity") == "metadata":
        if event.keys() - {"id", "invocation"} or invocation.keys() - INVOCATION_METADATA:
            return None
    if event.get("fidelity") == "metadata" and event.keys() - OBSERVATION_METADATA:
        return None
    pending: list[tuple[Any, int]] = [(event, 0)]
    remaining = 4096
    minimum_size = 0
    try:
        while pending:
            item, depth = pending.pop()
            remaining -= 1
            if remaining < 0 or depth > 12:
                return None
            if type(item) is dict:
                if len(item) > 256:
                    return None
                for key, value in item.items():
                    if not isinstance(key, str) or len(key) > 128 or private_field(key, value):
                        return None
                    minimum_size += len(key)
                    pending.append((value, depth + 1))
            elif type(item) is list:
                if len(item) > 256:
                    return None
                pending.extend((value, depth + 1) for value in item)
            elif isinstance(item, str):
                minimum_size += len(item)
                if minimum_size > limit or private_text(item):
                    return None
            elif item is not None and type(item) not in (bool, int, float):
                return None
        raw = json.dumps(event, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
        return raw if len(raw) <= limit else None
    except (ValueError, UnicodeError, RecursionError, OverflowError):
        return None


def metadata_fallback(event: Event) -> Event | None:
    """Remove every recoverable field from an exact legacy invocation."""
    invocation = event.get("invocation")
    if not isinstance(invocation, dict) or invocation.get("fidelity") != "exact":
        return None
    return {"id": event.get("id"), "invocation": {
        **{key: value for key, value in invocation.items() if key in INVOCATION_METADATA}, "fidelity": "metadata",
    }}


@dataclass
class Receipt:
    """Per-record acknowledgement communicated by the background collector."""

    ready: ThreadEvent = field(default_factory=ThreadEvent)
    successful: bool = False


@dataclass
class Record:
    """Detached bytes, optional smaller fallback, and optional durable acknowledgement."""

    body: bytes
    metadata: bytes | None
    admitted: float
    receipt: Receipt | None = None

    @property
    def weight(self) -> int:
        """Count primary and fallback storage against the queue budget."""
        return len(self.body) + (len(self.metadata) if self.metadata else 0)


class Delivery:
    """Bounded producer admission with metadata-first shedding and background export."""

    def __init__(
        self, sink: Callable[[list[Event]], None], *, capacity: int = 64, batch: int = 8,
        policy: DeliveryPolicy | None = None,
    ) -> None:
        self.policy = policy or DeliveryPolicy(capacity=capacity, batch=batch)
        self._sink = sink
        self._pending: deque[Record] = deque()
        self._late: deque[tuple[float, bytes]] = deque()
        self._bytes = 0
        self._in_flight_bytes = 0
        self._late_bytes = 0
        self._closed = False
        self._condition = Condition()
        self._counts: Counter[str] = Counter()
        self._thread = Thread(target=self._run, daemon=True, name="contextplay-capture")
        self._thread.start()

    @property
    def required(self) -> bool:
        """Return whether provider wrappers must acknowledge admission and completion."""
        return self.policy.required

    def _admit(self, event: Event, receipt: Receipt | None) -> bool:
        fallback = metadata_fallback(event)
        metadata = encode(fallback, self.policy.max_event_bytes) if fallback is not None else None
        body = encode(event, self.policy.max_event_bytes)
        with self._condition:
            if body is None and metadata is not None:
                self._counts["payload_shed"] += 1
                body, metadata = metadata, None
            if body is None:
                self._counts["rejected_unsafe_or_oversize"] += 1
                return False
            if self._closed or len(self._pending) >= self.policy.capacity:
                self._counts["metadata_dropped"] += 1
                if metadata is not None:
                    self._counts["payload_shed"] += 1
                if not self._closed:
                    self._preserve_error(Record(body, metadata, monotonic()), json.loads(metadata or body))
                return False
            if metadata is not None and self._bytes + len(body) + len(metadata) > self.policy.max_queue_bytes:
                self._counts["payload_shed"] += 1
                body, metadata = metadata, None
            if self._bytes + len(body) > self.policy.max_queue_bytes:
                for pending in self._pending:
                    if pending.metadata is None or pending.receipt is not None:
                        continue
                    self._bytes -= len(pending.body)
                    pending.body, pending.metadata = pending.metadata, None
                    self._counts["payload_shed"] += 1
                    if self._bytes + len(body) <= self.policy.max_queue_bytes:
                        break
            if self._bytes + len(body) > self.policy.max_queue_bytes:
                self._counts["metadata_dropped"] += 1
                self._preserve_error(Record(body, metadata, monotonic()), json.loads(metadata or body))
                return False
            record = Record(body, metadata, monotonic(), receipt)
            self._pending.append(record)
            self._bytes += record.weight
            self._counts["admitted"] += 1
            self._counts["peak_queue_bytes"] = max(self._bytes, self._counts["peak_queue_bytes"])
            self._counts["peak_queue_events"] = max(len(self._pending), self._counts["peak_queue_events"])
            self._condition.notify()
            return True

    def offer(self, event: Event) -> bool:
        """Enqueue a detached optional observation without waiting for the network."""
        return self._admit(event, None)

    def require(self, event: Event) -> None:
        """Wait for acknowledgement and reject results on admission/export failure."""
        receipt = Receipt()
        if not self._admit(event, receipt):
            raise CaptureUnavailable("mandatory capture admission rejected")
        if not receipt.ready.wait(self.policy.acknowledgement_seconds):
            with self._condition:
                self._counts["acknowledgement_timeouts"] += 1
            raise CaptureUnavailable("mandatory capture acknowledgement timed out")
        if not receipt.successful:
            raise CaptureUnavailable("mandatory capture collector rejected the event")

    def _prune(self, now: float) -> None:
        while self._late and now - self._late[0][0] > self.policy.late_error_seconds:
            _, body = self._late.popleft()
            self._late_bytes -= len(body)
            self._counts["late_expired"] += 1

    def _preserve_error(self, record: Record, event: Event) -> None:
        if not self.policy.late_error_capacity:
            return
        invocation = event.get("invocation", event)
        if not isinstance(invocation, dict) or invocation.get("status") not in {"error", "cancelled"}:
            return
        if invocation.get("fidelity") != "metadata" and record.metadata is None:
            return
        body = record.metadata or record.body
        if len(body) > self.policy.late_error_bytes:
            return
        now = monotonic()
        self._prune(now)
        while self._late and (len(self._late) >= self.policy.late_error_capacity
                              or self._late_bytes + len(body) > self.policy.late_error_bytes):
            _, removed = self._late.popleft()
            self._late_bytes -= len(removed)
            self._counts["late_evicted"] += 1
        self._late.append((now, body))
        self._late_bytes += len(body)
        self._counts["late_preserved"] += 1

    def drain_late_errors(self) -> list[Event]:
        """Return and clear unexpired failed outcomes without automatic export."""
        with self._condition:
            self._prune(monotonic())
            events = [json.loads(body) for _, body in self._late]
            self._late.clear()
            self._late_bytes = 0
            return events

    def metrics(self) -> dict[str, int | float]:
        """Read process-local admission, loss, bytes and queue age counters."""
        with self._condition:
            now = monotonic()
            self._prune(now)
            return {
                **self._counts, "queue_events": len(self._pending), "queue_bytes": self._bytes,
                "oldest_age_ms": round(1000 * (now - self._pending[0].admitted), 3) if self._pending else 0,
                "in_flight_bytes": self._in_flight_bytes,
                "late_errors": len(self._late), "late_error_bytes": self._late_bytes,
            }

    def close(self, timeout: float = 3) -> bool:
        """Stop admission and report whether queued events flushed within the deadline."""
        with self._condition:
            self._closed = True
            self._condition.notify_all()
        self._thread.join(timeout)
        return not self._thread.is_alive()

    def _run(self) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._closed or self._pending)
                if not self._pending:
                    return
                records = []
                size = 0
                while self._pending and len(records) < self.policy.batch:
                    next_size = len(self._pending[0].body)
                    if size + next_size > self.policy.max_batch_bytes:
                        break
                    records.append(self._pending.popleft())
                    size += next_size
                storage = sum(record.weight for record in records)
                self._bytes -= storage
                self._in_flight_bytes = storage
            events = [json.loads(record.body) for record in records]
            success = False
            try:
                self._sink(events)
                success = True
            except Exception as error:
                # Restrict logs to exception type and avoid logging an event or collector URL.
                LOGGER.debug("capture delivery failed (%s)", type(error).__name__)
            finally:
                with self._condition:
                    self._in_flight_bytes = 0
                    self._counts["delivered" if success else "export_failed"] += len(events)
                    if not success:
                        for record in records:
                            self._preserve_error(record, json.loads(record.body))
                    for record in records:
                        if record.receipt is not None:
                            record.receipt.successful = success
                            record.receipt.ready.set()

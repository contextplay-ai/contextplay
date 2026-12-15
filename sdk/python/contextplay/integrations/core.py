"""Bounded observation metadata and explicit framework/transport correlation."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from importlib.metadata import PackageNotFoundError, version
from threading import Lock
from time import monotonic
from typing import Any, Literal, Protocol
from uuid import uuid4

from ..capture import Event, _safe
from ..delivery import private_text
from ..render import digest

Kind = Literal["graph", "agent", "task", "model", "tool", "provider", "read"]
Status = Literal["complete", "error", "cancelled", "attempted", "synthetic", "unknown"]
FRAMEWORKS = {
    "python": ("contextplay", ("capture", "correlate")),
    "langchain": ("langchain", ("discover", "capture", "correlate")),
    "langgraph": ("langgraph", ("discover", "capture", "correlate", "fork_application_state")),
    "deepagents": ("deepagents", ("discover", "capture", "correlate")),
    "google-adk": ("google-adk", ("discover", "capture")),
    "crewai": ("crewai", ("discover", "capture")),
    "opentelemetry": ("opentelemetry-api", ("import_metadata",)),
}
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}\Z")


class Sink(Protocol):
    """A nonblocking event sink such as the existing SDK's Delivery."""

    def offer(self, event: Event) -> bool:
        """Accept or shed one detached event."""


def capabilities(framework: str, *, provider: str | None = None, call_type: str = "model") -> Event:
    """Describe available observer hooks and report the installed package version."""
    package, operations = FRAMEWORKS[framework]
    try:
        installed = version(package)
    except PackageNotFoundError:
        installed = None
    return {
        "format": 1, "language": "python", "adapter": framework, "package": package,
        "package_version": installed, "provider": label(provider), "call_type": label(call_type),
        "operations": list(operations) if installed or framework in {"python", "opentelemetry"} else [],
        "execution": [], "replay": [], "capture": "metadata",
    }


def label(value: Any) -> str | None:
    """Restrict observation identities to bounded free-text-free labels."""
    if not isinstance(value, str) or not value:
        return None
    if LABEL.fullmatch(value) and not private_text(value):
        return value
    return None


def metadata_digest(value: Any) -> str | None:
    """Fingerprint safe exact structures and discard private or opaque values."""
    try:
        return digest(_safe(value))
    except (ValueError, TypeError, UnicodeError, RecursionError):
        return None


def request_digests(request: Event) -> tuple[str | None, str | None]:
    """Reuse the safe traversal for full native and ordered-message fingerprints."""
    try:
        safe = _safe(request)
        if not isinstance(safe, dict):
            return None, None
        messages = safe.get("messages")
        return digest(safe), digest(messages) if isinstance(messages, list) else None
    except (ValueError, TypeError, UnicodeError, RecursionError):
        return None, None


@dataclass
class Span:
    """Explicitly propagated logical invocation identity and per-provider attempts."""

    run_id: str
    invocation_id: str
    path: tuple[str, ...]
    kind: Kind
    parent_id: str | None = None
    task_id: str | None = None
    checkpoint_id: str | None = None
    started: float = field(default_factory=monotonic)
    attempts: int = 0
    lock: Lock = field(default_factory=Lock)

    def next_attempt(self) -> int:
        """Allocate an attempt without conflating retries or parallel transports."""
        with self.lock:
            self.attempts += 1
            return self.attempts


class Observer:
    """Create detached metadata without changing an application's inference path."""

    def __init__(self, sink: Sink) -> None:
        self.sink = sink
        self._active: ContextVar[Span | None] = ContextVar("contextplay_native_span", default=None)
        self._run_id: ContextVar[str | None] = ContextVar("contextplay_native_run", default=None)

    @contextmanager
    def run(self, run_id: str | None = None) -> Iterator[str]:
        """Bind run identity across async tasks and explicitly copied thread contexts."""
        run = label(run_id) or str(uuid4())
        token = self._run_id.set(run)
        try:
            yield run
        finally:
            self._run_id.reset(token)

    def current(self) -> Span | None:
        """Return the explicitly active span, if present."""
        return self._active.get()

    def current_run(self) -> str | None:
        """Return the active run identity without allocating a span."""
        span = self.current()
        return span.run_id if span else self._run_id.get()

    def new(
        self, kind: Kind, name: str, *, run_id: str | None = None, invocation_id: str | None = None,
        parent_id: str | None = None, task_id: str | None = None, checkpoint_id: str | None = None,
    ) -> Span:
        """Allocate a logical observation and inherit its explicit execution path."""
        parent = self.current()
        return Span(
            label(run_id) or (parent.run_id if parent else self._run_id.get()) or str(uuid4()),
            label(invocation_id) or str(uuid4()),
            (*(parent.path if parent else ()), label(name) or kind),
            kind, label(parent_id) or (parent.invocation_id if parent else None),
            label(task_id) or (parent.task_id if parent else None),
            label(checkpoint_id) or (parent.checkpoint_id if parent else None),
        )

    @contextmanager
    def attach(self, span: Span) -> Iterator[Span]:
        """Scope a span around an actual call without changing its result."""
        token = self._active.set(span)
        try:
            yield span
        finally:
            self._active.reset(token)

    @contextmanager
    def observed(self, framework: str, kind: Kind, name: str, **fields: Any) -> Iterator[Span]:
        """Create and report one synchronous or asynchronous framework span."""
        span = self.new(kind, name, **fields)
        status: Status = "error"
        with self.attach(span):
            try:
                yield span
                status = "complete"
            except (asyncio.CancelledError, GeneratorExit):
                status = "cancelled"
                raise
            finally:
                self.emit(span, framework, "framework_hook", status)

    def emit(
        self, span: Span, framework: str, boundary: str, status: Status, *,
        kind: Kind | None = None, attempt: int = 0, source: str | None = None,
        request_digest: str | None = None, event_id: str | None = None, acknowledge: bool = False, **fields: Any,
    ) -> None:
        """Submit one metadata event and isolate unexpected sink behavior."""
        started = fields.get("started", span.started)
        event: Event = {
            "format": 1, "id": label(event_id) or str(uuid4()), "run_id": span.run_id,
            "invocation_id": span.invocation_id, "attempt": attempt, "framework": framework,
            "kind": kind or span.kind, "boundary": boundary, "fidelity": "metadata",
            "path": list(span.path), "status": status,
            "duration_ms": min(86_400_000, round((monotonic() - started) * 1000)),
        }
        extra = {"messages_digest": fields.get("messages_digest"), "parent_id": span.parent_id, "task_id": span.task_id,
                 "checkpoint_id": span.checkpoint_id, "source": label(source), "request_digest": request_digest}
        for name in ("requested_model", "observed_model", "session_id", "native_event_id"):
            extra[name] = label(fields.get(name))
        event.update({key: value for key, value in extra.items() if value is not None})
        if acknowledge:
            self.sink.require(event)
            return
        try:
            self.sink.offer(event)
        except Exception:
            # Observation failures cannot change the result of the application.
            return

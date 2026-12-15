"""Scoped CrewAI event-listener integration with metadata-only delivery."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock
from typing import Any
from uuid import UUID, uuid4

from ..render import digest
from .core import Kind, Observer, Span, Status, capabilities, label, metadata_digest

_active_listener: ContextVar[Listener | None] = ContextVar("contextplay_crewai_listener", default=None)
_registry_lock = Lock()
_registrations: dict[int, tuple[set[Listener], list[tuple[type[Any], Callable[[Any, Any], None]]]]] = {}


def _native_id(value: Any) -> str | None:
    return label(str(value) if isinstance(value, UUID) else value)


def discover(crew: Any) -> dict[str, Any]:
    """Read declared tasks and explicit context links from a CrewAI crew."""
    tasks = list(getattr(crew, "tasks", ()))
    nodes = []
    ids = {id(task): _native_id(getattr(task, "id", None)) or f"task-{index}"
           for index, task in enumerate(tasks, 1)}
    edges = []
    for task in tasks:
        key = ids[id(task)]
        agent = label(getattr(getattr(task, "agent", None), "role", None))
        nodes.append({"id": key, "path": [key], "agent": agent})
        context = getattr(task, "context", None)
        if isinstance(context, (list, tuple)):
            for dependency in context:
                if id(dependency) in ids:
                    edges.append({"from": ids[id(dependency)], "to": key, "conditional": False})
    return {"adapter": "crewai", "nodes": nodes, "edges": edges,
            "declared_graph": True, "capabilities": capabilities("crewai")}


class Listener:
    """Identify observed CrewAI events without matching them by timing or content."""

    def __init__(self, observer: Observer, run_id: str, sources: list[Any]) -> None:
        """Bind fresh native execution objects to a single observation run."""
        if not label(run_id):
            raise ValueError("CrewAI observer requires a stable run identity")
        self.observer = observer
        self.run_id = run_id
        self.sources = {id(source): source for source in sources}
        self.source_labels = {value for source in sources if (value := _native_id(getattr(source, "id", None)))}
        self._events: dict[str, Span] = {}
        self._models: dict[str, Span] = {}
        self._open_tasks: dict[str, dict[str, Span]] = {}
        self._lock = Lock()

    def model_span(self, call_id: str) -> Span | None:
        """Look up an accepted model start for explicit application transport correlation."""
        with self._lock:
            return self._models.get(call_id)

    def handle(
        self, source: Any, event: Any, kind: Kind, status: Status, *, crew_id: str | None = None,
    ) -> None:
        """Handle events only from objects explicitly attached to this observer."""
        task = getattr(event, "task", None)
        agent = getattr(event, "agent", None)
        task_id = _native_id(getattr(event, "task_id", None)) or _native_id(getattr(task, "id", None))
        agent_id = _native_id(getattr(event, "agent_id", None)) or _native_id(getattr(agent, "id", None))
        role = label(getattr(agent, "role", None)) if kind == "agent" else None
        event_id = _native_id(getattr(event, "event_id", None))
        parent_event_id = _native_id(getattr(event, "parent_event_id", None))
        started_event_id = _native_id(getattr(event, "started_event_id", None))
        source_id = _native_id(getattr(source, "id", None))
        call_id = _native_id(getattr(event, "call_id", None))
        tool_name = label(getattr(event, "tool_name", None))
        point = getattr(event, "interception_point", None)
        with self._lock:
            parent = self._events.get(parent_event_id) if parent_event_id else None
            if point is not None:
                if point not in {"pre_model_call", "pre_tool_call"} or getattr(event, "outcome", None) != "aborted":
                    return
                if parent is None and (_active_listener.get() is not self or crew_id not in self.source_labels):
                    return
                kind = "model" if point == "pre_model_call" else "tool"
            elif task_id and task_id not in self.source_labels:
                # A shared model or agent must not admit a different crew's task.
                return
            elif id(source) not in self.sources and not ({task_id, agent_id} & self.source_labels):
                return
            started = self._models.get(call_id) if kind == "model" and call_id else None
            if started is None and started_event_id:
                started = self._events.get(started_event_id)
            open_tasks = self._open_tasks.get(task_id) if task_id else None
            if parent is None and kind != "task" and open_tasks and len(open_tasks) == 1:
                parent = next(iter(open_tasks.values()))
            if started is not None and started.kind == kind:
                span = started
            else:
                name = label(point) or tool_name or role or (task_id if kind == "task" else None) or kind
                # Native event links stand independently of an ambient Python span.
                span = Span(
                    self.run_id, call_id or started_event_id or event_id or str(uuid4()),
                    (*(parent.path if parent else ()), name), kind,
                    parent_id=parent.invocation_id if parent else None,
                    task_id=task_id or (parent.task_id if parent else None),
                )
            if event_id:
                self._events[event_id] = span
            if kind == "model" and call_id and status == "attempted":
                self._models[call_id] = span
            if kind == "task" and task_id:
                if status == "attempted":
                    self._open_tasks.setdefault(task_id, {})[span.invocation_id] = span
                elif open_tasks is not None:
                    open_tasks.pop(span.invocation_id, None)
                    if not open_tasks:
                        self._open_tasks.pop(task_id, None)
        messages = getattr(event, "messages", None)
        self.observer.emit(
            span, "crewai", "framework_hook", status, source=source_id or agent_id,
            native_event_id=event_id, requested_model=getattr(event, "model", None),
            event_id=digest(["crewai", self.run_id, event_id]) if event_id else None,
            messages_digest=metadata_digest(messages) if isinstance(messages, (list, str)) else None,
        )


@contextmanager
def listen(observer: Listener, bus: Any | None = None) -> Iterator[None]:
    """Install event-bus hooks in an isolated scope and restore prior listeners."""
    from crewai import events

    bus = events.crewai_event_bus if bus is None else bus
    event_names: list[tuple[str, Kind, Status]] = [
        ("CrewKickoffStartedEvent", "graph", "attempted"), ("CrewKickoffCompletedEvent", "graph", "complete"),
        ("CrewKickoffFailedEvent", "graph", "error"), ("TaskStartedEvent", "task", "attempted"),
        ("TaskCompletedEvent", "task", "complete"), ("TaskFailedEvent", "task", "error"),
        ("AgentExecutionStartedEvent", "agent", "attempted"), ("AgentExecutionCompletedEvent", "agent", "complete"),
        ("AgentExecutionErrorEvent", "agent", "error"),
        ("LLMCallStartedEvent", "model", "attempted"), ("LLMCallCompletedEvent", "model", "unknown"),
        ("LLMCallFailedEvent", "model", "error"),
        ("ToolUsageStartedEvent", "tool", "attempted"), ("ToolUsageFinishedEvent", "tool", "complete"),
        ("ToolUsageErrorEvent", "tool", "error"),
    ]
    bindings = []
    for name, kind, status in event_names:
        try:
            event_class = getattr(events, name, None)
        except ImportError:
            continue
        if isinstance(event_class, type):
            bindings.append((event_class, kind, status))
    try:
        from crewai.events.types.hook_events import HookDispatchedEvent
    except ImportError:
        pass
    else:
        bindings.append((HookDispatchedEvent, "model", "error"))

    # CrewAI emits the kickoff terminal event after its own flush. Inline
    # delivery preserves event order and the model-start/transport boundary.
    register_inline = (getattr(bus, "_register_inline_handler", None)
                       if capabilities("crewai")["package_version"] == "1.15.52" else None)
    flush = getattr(bus, "flush", None)
    bus_id = id(bus)

    def handler(kind: Kind, status: Status) -> Callable[[Any, Any], None]:
        def receive(source: Any, event: Any) -> None:
            with _registry_lock:
                listeners = tuple(active)
            result = "error" if kind == "tool" and getattr(event, "failure", None) else status
            crew_id = None
            if getattr(event, "interception_point", None) is not None:
                from opentelemetry.baggage import get_baggage

                crew_id = _native_id(getattr(get_baggage("crew_context"), "id", None))
            for listener in listeners:
                listener.handle(source, event, kind, result, crew_id=crew_id)

        return receive

    with _registry_lock:
        active, installed = _registrations.setdefault(bus_id, (set(), []))
        if observer in active:
            raise ValueError("CrewAI listener already tracks an active run")
        if not active:
            try:
                for event_class, kind, status in bindings:
                    callback = handler(kind, status)
                    if callable(register_inline):
                        register_inline(event_class, callback)
                    else:
                        bus.on(event_class)(callback)
                    installed.append((event_class, callback))
            except Exception:
                del _registrations[bus_id]
                for event_class, callback in installed:
                    bus.off(event_class, callback)
                raise
        active.add(observer)

    token = _active_listener.set(observer)
    try:
        yield
    finally:
        try:
            if not callable(register_inline) and callable(flush):
                flush(timeout=3)
        finally:
            _active_listener.reset(token)
            with _registry_lock:
                active.remove(observer)
                if not active:
                    del _registrations[bus_id]
                    for event_class, callback in installed:
                        bus.off(event_class, callback)


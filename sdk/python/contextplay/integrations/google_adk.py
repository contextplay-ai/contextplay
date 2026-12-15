"""Google ADK callback adapters that distinguish synthetic and observed activity."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any
from uuid import uuid4

from ..render import digest

from .core import Observer, Status, capabilities, label


def discover(agent: Any) -> dict[str, Any]:
    """Walk explicit ADK subagent declarations without loading model credentials."""
    pending = [(agent, ())]
    nodes = []
    visited = set()
    while pending:
        item, parent = pending.pop()
        if id(item) in visited:
            continue
        visited.add(id(item))
        name = label(getattr(item, "name", None))
        if not name:
            continue
        path = (*parent, name)
        nodes.append({"id": "/".join(path), "path": list(path)})
        pending.extend((child, path) for child in reversed(getattr(item, "sub_agents", ())))
    return {
        "adapter": "google-adk", "declared_graph": True, "nodes": nodes,
        "edges": [{"from": "/".join(node["path"][:-1]), "to": node["id"], "conditional": True}
                  for node in nodes if len(node["path"]) > 1],
        "capabilities": capabilities("google-adk"),
    }


class Callbacks:
    """Passive callbacks with optional explicit wrapping of an existing guard."""

    def __init__(self, observer: Observer) -> None:
        self.observer = observer

    def _fields(self, context: Any) -> tuple[str, dict[str, Any]]:
        run = label(getattr(context, "invocation_id", None)) or self.observer.current_run()
        session = getattr(context, "session", None)
        return label(getattr(context, "agent_name", None)) or "agent", {
            "run_id": run,
            "session_id": label(getattr(session, "id", None)) or label(getattr(context, "session_id", None)),
        }

    def _model(self, context: Any, outcome: Status, body: Any, *, link_id: str | None = None) -> None:
        name, fields = self._fields(context)
        session_id = fields.pop("session_id")
        span = self.observer.new("model", name, **fields)
        requested_model = getattr(body, "model", None)
        self.observer.emit(span, "google-adk", "framework_hook", outcome,
                           requested_model=requested_model,
                           session_id=session_id, native_event_id=link_id)

    def before_model_callback(self, callback_context: Any, llm_request: Any) -> None:
        """Record an attempted model call, which another callback may short-circuit."""
        self._model(callback_context, "attempted", llm_request)

    def after_model_callback(self, callback_context: Any, llm_response: Any) -> None:
        """Record a response observation without asserting a provider request."""
        self._model(callback_context, "unknown", llm_response)

    def on_model_error_callback(self, callback_context: Any, llm_request: Any, error: Exception) -> None:
        """Record framework model failure without leaking exception details."""
        self._model(callback_context, "error", llm_request)

    def wrap_guard(self, guard: Callable[..., Any]) -> Callable[..., Any]:
        """Keep a synchronous guard's decisions and report a confirmed short circuit."""
        def before(callback_context: Any, llm_request: Any) -> Any:
            result = guard(callback_context=callback_context, llm_request=llm_request)
            if result is not None:
                self._model(callback_context, "synthetic", llm_request, link_id=str(uuid4()))
            return result

        return before

    def before_tool_callback(self, tool: Any, args: Any, tool_context: Any) -> None:
        """Record the tool identity without retaining argument values."""
        name, fields = self._fields(tool_context)
        session_id = fields.pop("session_id")
        span = self.observer.new("tool", label(getattr(tool, "name", None)) or name, **fields)
        self.observer.emit(span, "google-adk", "framework_hook", "attempted", session_id=session_id,
                           native_event_id=getattr(tool_context, "function_call_id", None))

    def after_tool_callback(self, tool: Any, args: Any, tool_context: Any, tool_response: Any) -> None:
        """Report the framework result boundary without capturing tool output."""
        name, fields = self._fields(tool_context)
        session_id = fields.pop("session_id")
        span = self.observer.new("tool", label(getattr(tool, "name", None)) or name, **fields)
        self.observer.emit(span, "google-adk", "framework_hook", "complete", session_id=session_id,
                           native_event_id=getattr(tool_context, "function_call_id", None))


    def wrap_async_guard(self, guard: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        """Record a confirmed short circuit from a native asynchronous guard."""
        async def before(callback_context: Any, llm_request: Any) -> Any:
            result = await guard(callback_context=callback_context, llm_request=llm_request)
            if result is not None:
                self._model(callback_context, "synthetic", llm_request, link_id=str(uuid4()))
            return result

        return before

    async def observe_events(self, stream: AsyncIterator[Any], *, session_id: str) -> AsyncIterator[Any]:
        """Forward native runner events and preserve their explicit identifiers."""
        try:
            async for event in stream:
                name = label(getattr(event, "author", None))
                run_id = label(getattr(event, "invocation_id", None))
                event_id = label(getattr(event, "id", None))
                if name and run_id and event_id:
                    span = self.observer.new("agent", name, run_id=run_id, invocation_id=event_id)
                    self.observer.emit(span, "google-adk", "framework_hook", "unknown",
                                       native_event_id=event_id, session_id=session_id,
                                       event_id=digest(["google-adk", run_id, event_id]))
                yield event
        finally:
            if hasattr(stream, "aclose"):
                await stream.aclose()

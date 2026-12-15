"""Native LangChain middleware for framework-level model and tool observations."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from threading import Lock
from typing import Any

from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse, ToolCallRequest
from langchain_core.messages import convert_to_openai_messages

from .core import Observer, Span, Status, label, metadata_digest


class CaptureMiddleware(AgentMiddleware):
    """Observe LangChain hooks and link transports nested beneath the model handler."""

    def __init__(self, observer: Observer, *, name: str = "agent", framework: str = "langchain") -> None:
        self.observer = observer
        self.agent = name
        self.framework = framework
        self._tools: OrderedDict[tuple[str, str], str | None] = OrderedDict()
        self._lock = Lock()

    @property
    def name(self) -> str:
        """Provide a deterministic name compatible with LangChain agent builders."""
        return f"ContextPlay_{self.agent}"

    def _request_digest(self, request: ModelRequest) -> str | None:
        try:
            messages = ([request.system_message] if request.system_message is not None else []) + list(request.messages)
            return metadata_digest(convert_to_openai_messages(messages, pass_through_unknown_blocks=True))
        except (TypeError, ValueError, AttributeError):
            return None

    @contextmanager
    def _model(self, request: ModelRequest) -> Iterator[Span]:
        span = self.observer.new("model", self.agent)
        fingerprint = self._request_digest(request)
        status: Status = "error"
        with self.observer.attach(span):
            try:
                yield span
                status = "complete"
            except asyncio.CancelledError:
                status = "cancelled"
                raise
            finally:
                model = getattr(request.model, "model_name", None)
                self.observer.emit(span, self.framework, "framework_hook", status, messages_digest=fingerprint,
                                   requested_model=model)

    def _remember_tools(self, span: Span, response: ModelResponse) -> None:
        with self._lock:
            for message in getattr(response, "result", ()):
                for tool in getattr(message, "tool_calls", ()):
                    if label(tool.get("id")):
                        key = (span.run_id, tool["id"])
                        previous = self._tools.get(key, span.invocation_id)
                        self._tools[key] = span.invocation_id if previous == span.invocation_id else None
            while len(self._tools) > 512:
                self._tools.popitem(last=False)

    def wrap_model_call(self, request: ModelRequest, handler: Callable[[ModelRequest], ModelResponse]) -> ModelResponse:
        """Capture the synchronous hook before later middleware and provider handling."""
        with self._model(request) as span:
            result = handler(request)
            self._remember_tools(span, result)
            return result

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        """Capture the native asynchronous hook and preserve its model response."""
        with self._model(request) as span:
            result = await handler(request)
            self._remember_tools(span, result)
            return result

    @contextmanager
    def _tool(self, request: ToolCallRequest) -> Iterator[None]:
        run_id = self.observer.current_run()
        tool = request.tool_call
        parent_id = None
        if run_id:
            with self._lock:
                parent_id = self._tools.pop((run_id, tool.get("id", "")), None)
        with self.observer.observed(self.framework, "tool", tool["name"], parent_id=parent_id):
            yield

    def wrap_tool_call(self, request: ToolCallRequest, handler: Callable[[ToolCallRequest], Any]) -> Any:
        """Observe a native synchronous tool call and preserve its result."""
        with self._tool(request):
            return handler(request)

    async def awrap_tool_call(
        self, request: ToolCallRequest, handler: Callable[[ToolCallRequest], Awaitable[Any]],
    ) -> Any:
        """Observe a native asynchronous tool call and preserve its result."""
        with self._tool(request):
            return await handler(request)

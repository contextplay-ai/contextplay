"""Pass-through instrumentation for an application's existing Python client."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from time import monotonic
from typing import Any

from .core import Observer, Span, Status, request_digests


class InstrumentedClient:
    """Preserve native methods and correlate each actual provider attempt."""

    def __init__(self, observer: Observer, client: Any, *, provider: str) -> None:
        self.observer = observer
        self.client = client
        self.provider = provider

    def _start(self, request: dict[str, Any]) -> tuple[Span, dict[str, Any]]:
        active = self.observer.current()
        span = active if active and active.kind == "model" else self.observer.new("provider", self.provider)
        request_digest, messages_digest = request_digests(request)
        return span, {
            "attempt": span.next_attempt(), "request_digest": request_digest, "messages_digest": messages_digest,
            "requested_model": request.get("model"), "source": self.provider, "started": monotonic(),
        }

    @property
    def _mandatory(self) -> bool:
        return getattr(self.observer.sink, "required", False) is True

    def _preflight(self, span: Span) -> None:
        if self._mandatory:
            self.observer.emit(span, "python", "framework_hook", "attempted", kind="model",
                               source=self.provider, acknowledge=True)

    async def _apreflight(self, span: Span) -> None:
        if self._mandatory:
            await asyncio.to_thread(self._preflight, span)

    async def _afinish(self, span: Span, fields: dict[str, Any], status: Status, response: Any = None) -> None:
        if self._mandatory and status == "complete":
            await asyncio.to_thread(self._finish, span, fields, status, response)
        else:
            self._finish(span, fields, status, response)

    def _finish(self, span: Span, fields: dict[str, Any], status: Status, response: Any = None) -> None:
        if type(response) is dict:
            fields["observed_model"] = response.get("model")
        self.observer.emit(span, "python", "client_request", status, kind="provider",
                           acknowledge=self._mandatory and status == "complete", **fields)

    def generate(self, **request: Any) -> Any:
        """Forward a synchronous request and the original native result."""
        span, fields = self._start(request)
        self._preflight(span)
        status: Status = "error"
        response = None
        try:
            response = self.client.generate(**request)
            status = "complete"
            return response
        finally:
            self._finish(span, fields, status, response)

    async def agenerate(self, **request: Any) -> Any:
        """Forward an asynchronous request, preserving cancellation semantics."""
        span, fields = self._start(request)
        await self._apreflight(span)
        status: Status = "error"
        response = None
        try:
            response = await self.client.agenerate(**request)
            status = "complete"
            return response
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        finally:
            await self._afinish(span, fields, status, response)

    def stream(self, **request: Any) -> Iterator[Any]:
        """Yield untouched chunks and close the original generator."""
        span, fields = self._start(request)
        self._preflight(span)
        status: Status = "error"
        try:
            yield from self.client.stream(**request)
            status = "complete"
        except GeneratorExit:
            status = "cancelled"
            raise
        finally:
            self._finish(span, fields, status)

    async def astream(self, **request: Any) -> AsyncIterator[Any]:
        """Yield untouched async chunks and close a partially consumed stream."""
        span, fields = self._start(request)
        await self._apreflight(span)
        status: Status = "error"
        stream = None
        try:
            stream = self.client.astream(**request)
            async for chunk in stream:
                yield chunk
            status = "complete"
        except (GeneratorExit, asyncio.CancelledError):
            status = "cancelled"
            raise
        finally:
            try:
                if stream is not None and status != "complete" and hasattr(stream, "aclose"):
                    await stream.aclose()
            finally:
                await self._afinish(span, fields, status)

"""Capture deterministic request provenance with bounded background delivery."""

from __future__ import annotations

import asyncio
import contextvars
import json
import urllib.request
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Literal, Protocol, TypeVar
from urllib.parse import urlsplit
from uuid import uuid4

from .delivery import CaptureUnavailable as CaptureUnavailable, Delivery as Delivery, Event, private_field, private_text
from .manifest import ManifestCache, ManifestPayload
from .render import BINDING, Request, Sources, digest, render

MAX_TEXT = 8192
MAX_ITEMS = 64
T = TypeVar("T")


def _safe(value: object, level: int = 0, budget: list[int] | None = None) -> object:
    if budget is None:
        budget = [4096, 65536]
    budget[0] -= 1
    if level >= 12 or budget[0] < 0:
        raise ValueError("capture depth limit")
    if isinstance(value, str):
        size = len(value.encode())
        budget[1] -= size
        if size > MAX_TEXT or budget[1] < 0 or private_text(value):
            raise ValueError("capture string limit or credential")
        return value
    if value is None or type(value) in (bool, int, float):
        return value
    if type(value) is list and len(value) <= MAX_ITEMS:
        return [_safe(item, level + 1, budget) for item in value]
    if type(value) is dict and len(value) <= MAX_ITEMS:
        result: dict[str, object] = {}
        for key, item in value.items():
            if type(key) is not str or len(key) > 128:
                raise ValueError("capture object key")
            if private_field(key, item):
                raise ValueError("credential field")
            result[key] = _safe(item, level + 1, budget)
        return result
    raise ValueError("opaque or oversized capture value")


class _RejectRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


def http_sink(url: str, *, token: str | None = None, producer: str | None = None) -> Callable[[list[Event]], None]:
    """Create a timeout-bound sink for a complete events:batch endpoint URL."""
    if producer is not None:
        from .streams import _label
        if not _label(producer):
            raise ValueError("invalid producer identity")
    endpoint = urlsplit(url)
    loopback = endpoint.hostname in {"localhost", "127.0.0.1", "::1"}
    if (endpoint.scheme != "https" and not (endpoint.scheme == "http" and loopback)
        or not endpoint.hostname or endpoint.username is not None or endpoint.password is not None
        or endpoint.query or endpoint.fragment):
        raise ValueError("capture sink requires HTTPS or an HTTP loopback endpoint")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _RejectRedirects())

    def send(events: list[Event]) -> None:
        headers = {"Content-Type": "application/json", "Idempotency-Key": str(uuid4())}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        envelope: Event = {"events": events}
        if producer is not None:
            envelope["producer"] = producer
        payload = json.dumps(envelope, allow_nan=False).encode()
        request = urllib.request.Request(url, data=payload, headers=headers, method="POST")
        with opener.open(request, timeout=2) as response:
            response.read(4096)

    return send


@dataclass(frozen=True, slots=True)
class Invocation:
    """Caller-controlled logical path, turn and retry identity."""

    path: str = BINDING
    turn: int = 1
    attempt: int = 1
    task: str = ""
    parents: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Run:
    """Immutable run scope referencing the verified release at entry."""

    id: str
    _manifest: ManifestPayload | None
    _cache: ManifestCache | None = None

    @property
    def manifest(self) -> ManifestPayload | None:
        """Expose a detached copy of the verified claims."""
        if self._cache and self._manifest:
            self._cache.check_signer(self._manifest)
        return self._manifest.model_copy(deep=True) if self._manifest else None

    def render(self, binding: str, *, topic: str, audience: str) -> Request:
        """Render the managed binding locally using its pinned release."""
        if binding != BINDING or self._manifest is None:
            raise ValueError("managed binding is unavailable")
        if self._cache:
            self._cache.check_signer(self._manifest)
        return render("title", self._manifest.bundle["title"], {"topic": topic, "audience": audience})


_OBSERVATION: contextvars.ContextVar[Invocation | None] = contextvars.ContextVar(
    "contextplay_invocation", default=None
)


@contextmanager
def observation(invocation: Invocation) -> Iterator[None]:
    """Propagate a graph/task/turn identity through native calls."""
    token = _OBSERVATION.set(invocation)
    try:
        yield
    finally:
        _OBSERVATION.reset(token)


class Provider(Protocol[T]):
    """Synchronous existing provider returning the native response."""

    def __call__(self, **request: Any) -> T:
        """Submit the native request."""


class Lab:
    """Local observe or managed runtime for an application's existing provider."""

    def __init__(
        self, delivery: Delivery, *, cache: ManifestCache | None = None,
        capture: Literal["metadata", "approved-fixtures"] = "metadata",
    ) -> None:
        """Set up run pinning and opt-in approved-fixture capture policy."""
        self.delivery = delivery
        self.cache = cache
        self.capture = capture
        self._active: contextvars.ContextVar[Run | None] = contextvars.ContextVar("contextplay_run", default=None)

    @contextmanager
    def run(self, run_id: str | None = None) -> Iterator[Run]:
        """Pin once at run entry and share the pin through nested application scopes."""
        parent = self._active.get()
        manifest = parent.manifest if parent else self.cache.resolve() if self.cache else None
        run = Run(run_id or (parent.id if parent else str(uuid4())), manifest, parent._cache if parent else self.cache)
        token = self._active.set(run)
        try:
            yield run
        finally:
            self._active.reset(token)

    def wrap(self, client: Any) -> CaptureClient:
        """Wrap generate/stream and async variants on an existing native client."""
        return CaptureClient(self, client)

    def _start(
        self, request: Mapping[str, Any], invocation: Invocation | None, sources: Sources | None
    ) -> Event:
        run = self._active.get()
        identity = invocation or _OBSERVATION.get() or Invocation()
        manifest = run.manifest if run else None
        fields: Event = {
            "run_id": run.id if run else str(uuid4()), "path": identity.path,
            "step": identity.path.rsplit("/", 1)[-1], "turn": identity.turn,
            "attempt": identity.attempt, "release": manifest.revision if manifest else "",
            "fidelity": "metadata", "boundary": "client_request", "format": 1,
        }
        if identity.task:
            fields["task"] = identity.task
        if identity.parents:
            fields["parents"] = list(identity.parents)
        event = {"id": str(uuid4()), "invocation": fields}
        try:
            safe_request = _safe(dict(request))
            fields["request_hash"] = digest(safe_request)
            if self.capture == "approved-fixtures" and manifest and sources and identity.path == BINDING:
                inputs = _safe(sources.model_dump())
                rebuilt = render("title", manifest.bundle["title"], sources.model_dump())
                if digest(rebuilt) == fields["request_hash"]:
                    fields["inputs"] = inputs
                    fields["request"] = safe_request
        except (UnicodeError, ValueError, KeyError, TypeError):
            pass
        return event

    def _check_dispatch(self) -> None:
        run = self._active.get()
        if run and run._cache and run._manifest:
            run._cache.check_signer(run._manifest)

    def _preflight(self, event: Event) -> None:
        if self.delivery.required:
            metadata = {key: value for key, value in event["invocation"].items()
                        if key not in {"inputs", "request", "response", "slots"}}
            self.delivery.require({"id": str(uuid4()), "invocation": {**metadata, "status": "incomplete"}})

    async def _apreflight(self, event: Event) -> None:
        if self.delivery.required:
            await asyncio.to_thread(self._preflight, event)

    def _end(self, event: Event, status: str, response: object = None) -> None:
        fields = event["invocation"]
        fields["status"] = status
        if "request" in fields and status == "complete" and isinstance(response, str):
            try:
                fields["response"] = _safe(response)
                first = fields["request"]["messages"][0]
                fields["slots"] = [{
                    "id": "title.instruction", "pointer": "/messages/0/content",
                    "hash": digest(first["content"]),
                }]
                fields["fidelity"] = "exact"
            except (UnicodeError, ValueError, KeyError, IndexError, TypeError):
                pass
        if fields["fidelity"] == "metadata":
            for key in ("inputs", "request", "response", "slots"):
                fields.pop(key, None)
        if self.delivery.required and status == "complete":
            self.delivery.require(event)
        else:
            self.delivery.offer(event)

    async def _aend(self, event: Event, status: str, response: object = None) -> None:
        if self.delivery.required and status == "complete":
            await asyncio.to_thread(self._end, event, status, response)
        else:
            self._end(event, status, response)


class CaptureClient:
    """Pass provider inputs, responses and exceptions through unchanged."""

    def __init__(self, lab: Lab, client: Any) -> None:
        """Keep the existing native client's configuration and credentials."""
        self._lab = lab
        self._client = client

    def generate(
        self, *, invocation: Invocation | None = None, sources: Sources | None = None, **request: Any
    ) -> Any:
        """Call the original sync method and export a sanitized copy."""
        event = self._lab._start(request, invocation, sources)
        self._lab._preflight(event)
        status = "error"
        result = None
        try:
            self._lab._check_dispatch()
            result = self._client.generate(**request)
            status = "complete"
            return result
        finally:
            self._lab._end(event, status, result)

    async def agenerate(
        self, *, invocation: Invocation | None = None, sources: Sources | None = None, **request: Any
    ) -> Any:
        """Call the original async method and preserve cancellation."""
        event = self._lab._start(request, invocation, sources)
        await self._lab._apreflight(event)
        status = "error"
        result = None
        try:
            self._lab._check_dispatch()
            result = await self._client.agenerate(**request)
            status = "complete"
            return result
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        finally:
            await self._lab._aend(event, status, result)

    def stream(
        self, *, invocation: Invocation | None = None, sources: Sources | None = None, **request: Any
    ) -> Iterator[Any]:
        """Yield the original chunks without collecting their contents."""
        event = self._lab._start(request, invocation, sources)
        self._lab._preflight(event)
        status = "error"
        try:
            self._lab._check_dispatch()
            yield from self._client.stream(**request)
            status = "complete"
        except GeneratorExit:
            status = "cancelled"
            raise
        finally:
            self._lab._end(event, status)

    async def astream(
        self, *, invocation: Invocation | None = None, sources: Sources | None = None, **request: Any
    ) -> AsyncIterator[Any]:
        """Yield native async chunks with prompt disposal on cancellation."""
        event = self._lab._start(request, invocation, sources)
        await self._lab._apreflight(event)
        status = "error"
        stream = None
        try:
            self._lab._check_dispatch()
            stream = self._client.astream(**request)
            async for chunk in stream:
                yield chunk
            status = "complete"
        except (asyncio.CancelledError, GeneratorExit):
            status = "cancelled"
            raise
        finally:
            try:
                if stream is not None and status != "complete" and hasattr(stream, "aclose"):
                    await stream.aclose()
            finally:
                await self._lab._aend(event, status)

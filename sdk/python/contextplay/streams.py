"""Opt-in protocol 1.0 metadata for caller-owned provider streams."""
from __future__ import annotations

import asyncio
import hmac
import logging
import re
from collections.abc import AsyncIterator, Callable, Iterator
from contextvars import copy_context
from dataclasses import dataclass
from inspect import (
    isasyncgen, isasyncgenfunction, isawaitable, iscoroutine, iscoroutinefunction, isgenerator, isgeneratorfunction,
)
from typing import Generic, Literal, TypeVar
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from .delivery import Delivery
from .render import digest

T = TypeVar("T")
PushResult = Literal["complete", "incomplete", "cancelled"]
LOGGER = logging.getLogger(__name__)


class StreamPolicy(BaseModel):
    """Keyed whole-run sampling and bounded metadata coalescing, shared with Node."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    sample_per_million: int = Field(ge=0, le=1_000_000)
    chunks_per_part: int = Field(ge=1, le=4096)


def _label(value: str) -> bool:
    return (isinstance(value, str) and not value.startswith(("sk-", "AIza"))
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,127}", value) is not None)


@dataclass(frozen=True, slots=True)
class StreamIdentity:
    """An immutable provider attempt. Parents identify invocations in the same run."""

    run: str
    invocation: str
    attempt: int = 1
    parents: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """Reject unsafe labels before the caller creates the stream."""
        if (not _label(self.run) or not _label(self.invocation) or type(self.attempt) is not int
                or not 1 <= self.attempt <= 1_000_000_000 or not isinstance(self.parents, tuple)
                or len(self.parents) > 128 or not all(_label(p) for p in self.parents)
                or len(set(self.parents)) != len(self.parents) or self.invocation in self.parents):
            raise ValueError("invalid stream identity")


class PushHooks(Generic[T]):
    """Loop-thread callbacks for serial delivery, provider end and provider error.

    Call `next(value, seq, final)` once per chunk and stop producing when it returns
    False. Call `end()` for normal provider completion or `error(exception)` for failure.
    """

    __slots__ = ("_callbacks",)

    def __init__(
        self,
        on_next: Callable[[T, int, bool], bool],
        on_end: Callable[[], None],
        on_error: Callable[[BaseException], None],
    ) -> None:
        """Bind one subscription's delivery and lifecycle callbacks."""
        self._callbacks: tuple[
            Callable[[T, int, bool], bool], Callable[[], None], Callable[[BaseException], None]
        ] | None = (on_next, on_end, on_error)

    def next(self, value: T, seq: int, final: bool) -> bool:
        """Deliver one native value and return whether delivery can continue."""
        callbacks = self._callbacks
        return callbacks is not None and callbacks[0](value, seq, final)

    def end(self) -> None:
        """Report a normal provider end."""
        callbacks = self._callbacks
        if callbacks is not None:
            callbacks[1]()

    def error(self, error: BaseException) -> None:
        """Report the original provider exception."""
        callbacks = self._callbacks
        if callbacks is not None:
            callbacks[2](error)

    def _detach(self) -> None:
        self._callbacks = None


def _require_sync_callback(callback: object, name: str) -> None:
    if (not callable(callback) or iscoroutinefunction(callback)
            or isasyncgenfunction(callback) or isgeneratorfunction(callback)):
        raise TypeError(f"{name} must be a synchronous callable")


def _require_sync_result(result: object, name: str) -> None:
    if isawaitable(result) or isasyncgen(result) or isgenerator(result):
        if iscoroutine(result):
            result.close()
        raise TypeError(f"{name} must return synchronously")


class StreamObserver:
    """Keep stream contents and provider errors outside the optional delivery queue."""

    def __init__(self, delivery: Delivery, policy: StreamPolicy, key: bytes) -> None:
        """Use dedicated best-effort delivery and an operator-supplied sampling key."""
        if delivery.required or not isinstance(key, bytes) or len(key) < 32:
            raise ValueError("use optional delivery and at least 32 sampling key bytes")
        self._delivery = delivery
        self._policy = policy
        self._digest = digest(policy.model_dump())
        self._key = key

    def sampled(self, run: str) -> bool:
        """Use the first four big-endian HMAC bytes with integer threshold comparison."""
        if not _label(run):
            raise ValueError("invalid run identity")
        draw = int.from_bytes(hmac.digest(self._key, run.encode(), "sha256")[:4], "big")
        return draw * 1_000_000 < self._policy.sample_per_million * (1 << 32)

    def _emit(self, identity: StreamIdentity, seq: int, kind: str) -> None:
        self._delivery.offer({
            "protocol": "1.0", "id": str(uuid4()), "run": identity.run, "invocation": identity.invocation,
            "attempt": identity.attempt, "seq": seq, "parents": list(identity.parents), "kind": kind,
            "boundary": "client", "fidelity": "opaque", "policy": self._digest, "artifact": None,
        })

    async def push(
        self,
        identity: StreamIdentity,
        subscribe: Callable[[PushHooks[T]], Callable[[], None]],
        consume: Callable[[T], object],
    ) -> PushResult:
        """Subscribe once and deliver native values synchronously on the owning loop.

        The subscription returns a synchronous teardown callback. Only an explicit
        False from the consumer stops delivery early. Normal end requires contiguous
        provider positions beginning at one and a final marker on the last chunk.
        Provider and application errors propagate after teardown.
        """
        if not isinstance(identity, StreamIdentity):
            raise TypeError("expected a StreamIdentity")
        _require_sync_callback(subscribe, "subscribe")
        _require_sync_callback(consume, "consume")
        # Check for injection before invoking the provider, even after Task.uncancel().
        await asyncio.sleep(0)
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()
        initial_cancels = task.cancelling() if task is not None else 0
        provider_context = copy_context()
        consumer_context = provider_context.copy()
        done: asyncio.Future[PushResult | BaseException] = loop.create_future()
        consuming = ending = damaged = final_seen = False
        expected_seq = 1
        sampled = self.sampled(identity.run)
        event_seq, pending = 1, 0

        def task_stopping() -> bool:
            return task is not None and task.cancelling() > initial_cancels

        def active() -> bool:
            if done.done():
                return False
            try:
                current_loop = asyncio.get_running_loop()
            except RuntimeError:
                current_loop = None
            if current_loop is not loop:
                raise RuntimeError("push hooks require the owning event loop thread")
            return not task_stopping()

        def stop(result: PushResult | BaseException) -> None:
            if not done.done():
                done.set_result(result)

        def finish() -> None:
            stop("incomplete" if damaged or not final_seen else "complete")

        def on_next(value: T, seq: int, final: bool) -> bool:
            nonlocal consuming, damaged, expected_seq, final_seen, event_seq, pending
            if not active():
                return False
            if consuming:
                stop(RuntimeError("reentrant push delivery"))
                return False
            if (type(seq) is not int or seq != expected_seq or seq > 1_000_000_000
                    or type(final) is not bool or final_seen):
                damaged = True
            expected_seq += 1
            final_seen = final_seen or final is True
            if sampled:
                pending += 1
                if pending == self._policy.chunks_per_part:
                    event_seq += 1
                    self._emit(identity, event_seq, "part")
                    pending = 0
            consuming = True
            try:
                response = consumer_context.copy().run(consume, value)
                _require_sync_result(response, "consume")
            except BaseException as error:
                if not task_stopping():
                    stop(error)
            else:
                if response is False:
                    stop("cancelled")
                elif ending:
                    finish()
            finally:
                consuming = False
            return active()

        def on_end() -> None:
            nonlocal ending
            if active():
                if consuming:
                    ending = True
                else:
                    finish()

        def on_error(error: BaseException) -> None:
            if active() and not ending:
                stop(error if isinstance(error, BaseException) else TypeError("push error requires an exception"))

        if sampled:
            self._emit(identity, event_seq, "request")
        hooks = PushHooks(on_next, on_end, on_error)
        teardown: Callable[[], None] | None = None
        result: PushResult = "incomplete"
        primary_error: BaseException | None = None
        cancellation: asyncio.CancelledError | None = None
        teardown_error: BaseException | None = None
        try:
            candidate = provider_context.run(subscribe, hooks)
            _require_sync_result(candidate, "subscribe")
            _require_sync_callback(candidate, "teardown")
            teardown = candidate
        except BaseException as error:
            if not task_stopping():
                primary_error = error
        else:
            try:
                await done
            except asyncio.CancelledError as error:
                cancellation = error
        finally:
            # Keep the first reported failure when setup or task cancellation races it.
            if done.done() and not done.cancelled():
                reported = done.result()
                if isinstance(reported, BaseException):
                    primary_error = reported
                else:
                    result = reported
            done.cancel()
            hooks._detach()
            if teardown is not None:
                try:
                    _require_sync_result(provider_context.run(teardown), "teardown")
                except BaseException as error:
                    teardown_error = error

        # A callback can cancel its own awaiting task even when the future is ready.
        if cancellation is None:
            try:
                await asyncio.sleep(0)
            except asyncio.CancelledError as error:
                cancellation = error

        failure = primary_error
        if failure is None:
            failure = cancellation if cancellation is not None else teardown_error
        if sampled:
            if pending:
                event_seq += 1
                self._emit(identity, event_seq, "part")
            if failure is not None:
                terminal = "cancelled" if isinstance(failure, asyncio.CancelledError) else "failed"
                self._emit(identity, event_seq + 1, terminal)
            elif result != "incomplete":
                self._emit(identity, event_seq + 1, result)
        if failure is not None:
            raise failure
        return result

    def stream(self, identity: StreamIdentity, source: Iterator[T]) -> Iterator[T]:
        """Pass native chunks through. Closing early also closes the underlying iterator."""
        sampled = self.sampled(identity.run)
        seq, pending, terminal = 1, 0, "failed"
        if sampled:
            self._emit(identity, seq, "request")
        try:
            for item in source:
                pending += 1
                if sampled and pending == self._policy.chunks_per_part:
                    seq += 1
                    self._emit(identity, seq, "part")
                    pending = 0
                yield item
            terminal = "complete"
        except GeneratorExit:
            terminal = "cancelled"
            raise
        finally:
            try:
                if terminal != "complete" and hasattr(source, "close"):
                    source.close()
            except Exception as error:
                LOGGER.debug("stream disposal failed (%s)", type(error).__name__)
            finally:
                if sampled:
                    if pending:
                        seq += 1
                        self._emit(identity, seq, "part")
                    self._emit(identity, seq + 1, terminal)

    async def astream(self, identity: StreamIdentity, source: AsyncIterator[T]) -> AsyncIterator[T]:
        """Preserve asynchronous failure and cancellation, including explicit disposal."""
        sampled = self.sampled(identity.run)
        seq, pending, terminal = 1, 0, "failed"
        if sampled:
            self._emit(identity, seq, "request")
        try:
            async for item in source:
                if sampled:
                    pending += 1
                    if pending == self._policy.chunks_per_part:
                        seq += 1
                        self._emit(identity, seq, "part")
                        pending = 0
                yield item
            terminal = "complete"
        except (asyncio.CancelledError, GeneratorExit):
            terminal = "cancelled"
            raise
        finally:
            try:
                if terminal != "complete" and hasattr(source, "aclose"):
                    await source.aclose()
            except (Exception, asyncio.CancelledError) as error:
                LOGGER.debug("async stream disposal failed (%s)", type(error).__name__)
            finally:
                if sampled:
                    if pending:
                        seq += 1
                        self._emit(identity, seq, "part")
                    self._emit(identity, seq + 1, terminal)

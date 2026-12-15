"""Exercise provider push framing, outcomes, and metadata isolation."""

import asyncio
import gc
import json
import sys
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from dataclasses import FrozenInstanceError
from pathlib import Path
from threading import Event as ThreadEvent
from typing import cast
from weakref import ref

import pytest

from contextplay.delivery import Delivery, Event
from contextplay.streams import PushHooks, StreamIdentity, StreamObserver, StreamPolicy

VECTOR = json.loads((Path(__file__).parents[2] / "fixtures/stream.json").read_text())


@pytest.fixture
def recording() -> Iterator[tuple[StreamObserver, Delivery, list[Event]]]:
    """Build an optional queue with the shared sampling and coalescing fixture."""
    events: list[Event] = []
    delivery = Delivery(events.extend)
    observer = StreamObserver(delivery, StreamPolicy(**VECTOR["policy"]), bytes(range(32)))
    try:
        yield observer, delivery, events
    finally:
        delivery.close()


async def test_native_chunk_identity_and_sampling(
    recording: tuple[StreamObserver, Delivery, list[Event]],
) -> None:
    """Allow inline delivery and record only the sampled run with a coalesced tail."""
    observer, delivery, events = recording
    values = [object(), {"credential": "secret"}, "secret"]
    seen: list[object] = []
    teardowns: list[None] = []

    def subscribe(hooks: PushHooks[object]) -> Callable[[], None]:
        for seq, value in enumerate(values, 1):
            assert hooks.next(value, seq, seq == len(values))
            assert seen[-1] is value
        hooks.end()
        assert not hooks.next("ignored", 4, False)
        hooks.error(RuntimeError("ignored"))

        def teardown() -> None:
            teardowns.append(None)
            assert not hooks.next("ignored", 4, False)
            hooks.end()

        return teardown

    for run in ("run/0", "run/2"):
        identity = StreamIdentity(run, "child", 2, ("parent",))
        with pytest.raises(FrozenInstanceError):
            setattr(identity, "run", "another")
        assert await observer.push(identity, subscribe, seen.append) == "complete"
    assert seen == values * 2
    assert len(teardowns) == 2
    assert delivery.close()
    assert [e["kind"] for e in events] == VECTOR["kinds"]
    assert [e["seq"] for e in events] == [1, 2, 3, 4]
    assert len({e["id"] for e in events}) == 4
    assert all((e["run"], e["invocation"], e["attempt"], e["parents"])
               == ("run/0", "child", 2, ["parent"]) for e in events)
    assert all((e["protocol"], e["boundary"], e["fidelity"], e["policy"], e["artifact"])
               == ("1.0", "client", "opaque", VECTOR["digest"], None) for e in events)
    assert "secret" not in json.dumps(events) and "ignored" not in json.dumps(events)


@pytest.mark.parametrize("frames", [
    [],
    [(1, False)],
    [(2, True)],
    [(1, False), (1, True)],
    [(1, False), (3, True)],
    [(True, True)],
    [(1.0, True)],
    [(1, 1)],
    [(1, True), (2, True)],
    [(1, False), (1_000_000_001, True)],
])
async def test_bad_framing_passes_through_with_no_terminal(
    recording: tuple[StreamObserver, Delivery, list[Event]],
    frames: list[tuple[object, object]],
) -> None:
    """Keep framing damage sticky and flush a part for every accepted chunk group."""
    observer, delivery, events = recording
    seen: list[object] = []
    values = [object() for _ in frames]

    def subscribe(hooks: PushHooks[object]) -> Callable[[], None]:
        for value, (seq, final) in zip(values, frames, strict=True):
            assert hooks.next(value, cast(int, seq), cast(bool, final))
        hooks.end()
        return lambda: None

    assert await observer.push(StreamIdentity("run/0", "step"), subscribe, seen.append) == "incomplete"
    assert seen == values
    assert delivery.close()
    assert [e["kind"] for e in events] == ["request"] + ["part"] * ((len(frames) + 1) // 2)


@pytest.mark.parametrize("failure_site", ["provider", "consume", "subscribe", "teardown"])
async def test_error_precedence_and_no_premature_terminal(
    recording: tuple[StreamObserver, Delivery, list[Event]], failure_site: str,
) -> None:
    """Preserve the original error even after synchronous completion and cleanup faults."""
    observer, delivery, events = recording
    primary = ValueError(f"private {failure_site} failure")
    teardowns = []

    def consume(value: object) -> None:
        if failure_site == "consume":
            raise primary

    def subscribe(hooks: PushHooks[object]) -> Callable[[], None]:
        assert hooks.next(object(), 1, True) is (failure_site != "consume")
        if failure_site in ("consume", "provider"):
            hooks.error(primary if failure_site == "provider" else AssertionError("late error"))
        hooks.end()
        if failure_site == "subscribe":
            raise primary

        def teardown() -> None:
            teardowns.append(True)
            assert not hooks.next(object(), 2, False)
            raise primary if failure_site == "teardown" else RuntimeError("private cleanup error")

        return teardown

    with pytest.raises(ValueError) as caught:
        await observer.push(StreamIdentity("run/0", "step"), subscribe, consume)
    assert caught.value is primary
    assert teardowns == ([] if failure_site == "subscribe" else [True])
    assert delivery.close()
    assert [e["kind"] for e in events] == ["request", "part", "failed"]
    assert "private" not in json.dumps(events)


@pytest.mark.parametrize(("action", "result", "kind"), [
    ("reenter", None, "failed"),
    ("end", "complete", "complete"),
    ("stop", "cancelled", "cancelled"),
])
async def test_callbacks_inside_consumer(
    recording: tuple[StreamObserver, Delivery, list[Event]],
    action: str,
    result: str | None,
    kind: str,
) -> None:
    """Defer end and reject recursive next without buffering the recursive value."""
    observer, delivery, events = recording
    hooks: PushHooks[str]
    seen = []

    def consume(value: str) -> object:
        seen.append(value)
        hooks.end()
        if action == "reenter":
            assert not hooks.next("recursive", 2, True)
        if action == "stop":
            return False
        return 0

    def subscribe(found: PushHooks[str]) -> Callable[[], None]:
        nonlocal hooks
        hooks = found
        assert not hooks.next("native", 1, True)
        return lambda: None

    if action == "reenter":
        with pytest.raises(RuntimeError, match="reentrant"):
            await observer.push(StreamIdentity("run/0", "step"), subscribe, consume)
    else:
        assert await observer.push(StreamIdentity("run/0", "step"), subscribe, consume) == result
    assert seen == ["native"]
    assert delivery.close()
    assert [e["kind"] for e in events] == ["request", "part", kind]


async def test_cancel_fences_callbacks_before_task_resumes(
    recording: tuple[StreamObserver, Delivery, list[Event]],
) -> None:
    """Task cancellation wins over normal end, late callbacks and teardown faults."""
    observer, delivery, events = recording
    ready = asyncio.Event()
    seen: list[str] = []
    teardowns = []
    callbacks: PushHooks[str]

    def subscribe(hooks: PushHooks[str]) -> Callable[[], None]:
        nonlocal callbacks
        callbacks = hooks
        assert hooks.next("one", 1, False)
        ready.set()

        def teardown() -> None:
            teardowns.append(True)
            raise RuntimeError("private cleanup")

        return teardown

    task = asyncio.create_task(observer.push(StreamIdentity("run/0", "step"), subscribe, seen.append))
    await ready.wait()
    task.cancel("caller cancelled")
    assert not callbacks.next("late", 2, True)
    callbacks.end()
    callbacks.error(ValueError("late error"))
    with pytest.raises(asyncio.CancelledError, match="caller cancelled"):
        await task
    assert seen == ["one"] and teardowns == [True]
    assert delivery.close()
    assert [e["kind"] for e in events] == ["request", "part", "cancelled"]


async def test_cancel_requested_before_admission(
    recording: tuple[StreamObserver, Delivery, list[Event]],
) -> None:
    """Skip provider setup on pending cancellation and recover from a handled cancellation."""
    observer, delivery, events = recording
    subscriptions = []

    def subscribe(hooks: PushHooks[str]) -> Callable[[], None]:
        subscriptions.append(True)
        assert hooks.next("value", 1, True)
        hooks.end()
        return lambda: None

    async def cancel_then_push(recover: bool, uncancel: bool = False) -> str:
        task = asyncio.current_task()
        assert task is not None
        task.cancel("before admission")
        if uncancel:
            task.uncancel()
        if recover:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.sleep(0)
        return await observer.push(StreamIdentity("run/0", "step"), subscribe, lambda value: None)

    with pytest.raises(asyncio.CancelledError, match="before admission"):
        await asyncio.create_task(cancel_then_push(False))
    if sys.version_info < (3, 13):
        with pytest.raises(asyncio.CancelledError, match="before admission"):
            await asyncio.create_task(cancel_then_push(False, uncancel=True))
    assert await asyncio.create_task(cancel_then_push(True)) == "complete"
    assert subscriptions == [True]
    assert delivery.close()
    assert [e["kind"] for e in events] == ["request", "part", "complete"]


@pytest.mark.parametrize("site", ["subscribe", "consume", "teardown"])
async def test_sync_callback_cancels_own_task(
    recording: tuple[StreamObserver, Delivery, list[Event]], site: str,
) -> None:
    """Observe task cancellation even when all callbacks ran synchronously."""
    observer, delivery, events = recording
    teardowns = []

    def cancel() -> None:
        task = asyncio.current_task()
        assert task is not None
        task.cancel("self cancellation")

    def consume(value: object) -> None:
        if site == "consume":
            cancel()

    def subscribe(hooks: PushHooks[object]) -> Callable[[], None]:
        assert hooks.next(object(), 1, True) is (site != "consume")
        hooks.end()
        if site == "subscribe":
            cancel()

        def teardown() -> None:
            teardowns.append(True)
            if site == "teardown":
                cancel()

        return teardown

    task = asyncio.create_task(observer.push(StreamIdentity("run/0", "step"), subscribe, consume))
    with pytest.raises(asyncio.CancelledError, match="self cancellation"):
        await task
    assert teardowns == [True]
    assert delivery.close()
    assert [e["kind"] for e in events] == ["request", "part", "cancelled"]


@pytest.mark.parametrize("site", ["subscribe", "provider", "consume", "teardown"])
async def test_explicit_cancelled_error_uses_native_exception(
    recording: tuple[StreamObserver, Delivery, list[Event]], site: str,
) -> None:
    """Record native cancellation and propagate the same CancelledError object."""
    observer, delivery, events = recording
    primary = asyncio.CancelledError("native cancellation")
    teardowns = []

    def consume(value: object) -> None:
        if site == "consume":
            raise primary

    def subscribe(hooks: PushHooks[object]) -> Callable[[], None]:
        assert hooks.next(object(), 1, True) is (site != "consume")
        if site == "provider":
            hooks.error(primary)
        hooks.end()
        if site == "subscribe":
            raise primary

        def teardown() -> None:
            teardowns.append(True)
            if site == "teardown":
                raise primary
            raise RuntimeError("cleanup failure")

        return teardown

    with pytest.raises(asyncio.CancelledError) as caught:
        await observer.push(StreamIdentity("run/0", "step"), subscribe, consume)
    assert caught.value is primary
    assert teardowns == ([] if site == "subscribe" else [True])
    assert delivery.close()
    assert [e["kind"] for e in events] == ["request", "part", "cancelled"]


async def test_concurrent_subscriptions_use_application_context(
    recording: tuple[StreamObserver, Delivery, list[Event]],
) -> None:
    """Restore per-subscription context and reject active foreign-thread callbacks."""
    observer, delivery, events = recording
    context = ContextVar("push_scope", default="ambient")
    ready: asyncio.Queue[PushHooks[str]] = asyncio.Queue()
    received = []

    def consume(value: str) -> None:
        received.append((context.get(), value))
        context.set("private consumer change")

    def subscribe(hooks: PushHooks[str]) -> Callable[[], None]:
        provider_scope = context.get() + " provider"
        context.set(provider_scope)
        ready.put_nowait(hooks)

        def teardown() -> None:
            assert context.get() == provider_scope
            context.set("private cleanup change")

        return teardown

    async def watch(name: str) -> str:
        context.set(name)
        result = await observer.push(StreamIdentity("run/0", name), subscribe, consume)
        assert context.get() == name
        return result

    first = asyncio.create_task(watch("one"))
    first_hooks = await ready.get()
    second = asyncio.create_task(watch("two"))
    second_hooks = await ready.get()
    with pytest.raises(RuntimeError, match="owning event loop"):
        await asyncio.to_thread(first_hooks.next, "wrong thread", 1, False)
    assert first_hooks.next("a", 1, False)
    assert second_hooks.next("b", 1, True)
    second_hooks.end()
    assert first_hooks.next("c", 2, True)
    first_hooks.end()
    assert await asyncio.gather(first, second) == ["complete", "complete"]
    assert not await asyncio.to_thread(first_hooks.next, "late", 3, False)
    assert context.get() == "ambient"
    assert received == [("one", "a"), ("two", "b"), ("one", "c")]
    assert delivery.close()
    for invocation in ("one", "two"):
        assert [(e["seq"], e["kind"]) for e in events if e["invocation"] == invocation] == [
            (1, "request"), (2, "part"), (3, "complete"),
        ]


async def test_invalid_async_callbacks(
    recording: tuple[StreamObserver, Delivery, list[Event]],
) -> None:
    """Reject async consumers before subscription and close computed coroutine results."""
    observer, delivery, events = recording
    identity = StreamIdentity("run/0", "step")
    teardowns = []

    async def invalid_consume(value: object) -> None:
        pytest.fail("async consumer ran")

    def invalid_generator(value: object) -> Iterator[object]:
        yield value

    def subscribe(hooks: PushHooks[object]) -> Callable[[], None]:
        assert not hooks.next(object(), 1, True)

        def teardown() -> None:
            teardowns.append(True)

        return teardown

    with pytest.raises(TypeError, match="consume must be a synchronous callable"):
        await observer.push(identity, subscribe, invalid_consume)
    with pytest.raises(TypeError, match="consume must be a synchronous callable"):
        await observer.push(identity, subscribe, invalid_generator)
    with pytest.raises(TypeError, match="consume must return synchronously"):
        await observer.push(identity, subscribe, lambda value: invalid_consume(value))
    assert teardowns == [True]
    assert delivery.close()
    assert [e["kind"] for e in events] == ["request", "part", "failed"]


@pytest.mark.parametrize("cleanup_kind", ["absent", "async", "returns coroutine"])
async def test_invalid_teardown_prevents_success(
    recording: tuple[StreamObserver, Delivery, list[Event]], cleanup_kind: str,
) -> None:
    """Reject missing and async cleanup while observing at most one synchronous call."""
    observer, delivery, events = recording
    teardowns = []

    async def invalid_cleanup() -> None:
        pytest.fail("async teardown ran")

    def subscribe(hooks: PushHooks[str]) -> Callable[[], None]:
        assert hooks.next("value", 1, True)
        hooks.end()
        if cleanup_kind == "absent":
            return cast(Callable[[], None], None)
        if cleanup_kind == "async":
            return cast(Callable[[], None], invalid_cleanup)

        def teardown() -> None:
            teardowns.append(True)
            return cast(None, invalid_cleanup())

        return teardown

    with pytest.raises(TypeError, match="teardown must"):
        await observer.push(StreamIdentity("run/0", "step"), subscribe, lambda value: None)
    assert teardowns == ([True] if cleanup_kind == "returns coroutine" else [])
    assert delivery.close()
    assert [e["kind"] for e in events] == ["request", "part", "failed"]


async def test_retained_hooks_release_the_observer() -> None:
    """A provider may retain inactive hooks without retaining the key or delivery."""
    delivery = Delivery(lambda events: None)
    observer = StreamObserver(delivery, StreamPolicy(**VECTOR["policy"]), bytes(range(32)))
    observer_ref = ref(observer)
    retained: PushHooks[str]

    def subscribe(hooks: PushHooks[str]) -> Callable[[], None]:
        nonlocal retained
        retained = hooks
        assert hooks.next("value", 1, True)
        hooks.end()
        return lambda: None

    try:
        assert await observer.push(StreamIdentity("run/0", "step"), subscribe, lambda value: None) == "complete"
        del observer
        gc.collect()
        assert observer_ref() is None
        assert not retained.next("late", 2, True)
    finally:
        assert delivery.close()


async def test_exporter_pressure_does_not_block_native_delivery() -> None:
    """Saturate the optional queue while all values continue to the consumer."""
    exporting = ThreadEvent()
    release = ThreadEvent()

    def sink(events: list[Event]) -> None:
        exporting.set()
        assert release.wait(5)
        raise RuntimeError("private exporter failure")

    delivery = Delivery(sink, capacity=1, batch=1)
    observer = StreamObserver(delivery, StreamPolicy(sample_per_million=1_000_000, chunks_per_part=1), b"k" * 32)
    seen: list[int] = []
    ready: asyncio.Future[PushHooks[int]] = asyncio.get_running_loop().create_future()

    def subscribe(hooks: PushHooks[int]) -> Callable[[], None]:
        ready.set_result(hooks)
        return lambda: None

    try:
        task = asyncio.create_task(observer.push(StreamIdentity("run/0", "step"), subscribe, seen.append))
        hooks = await ready
        assert await asyncio.to_thread(exporting.wait, 5)
        for seq in range(1, 65):
            assert hooks.next(seq, seq, seq == 64)
        hooks.end()
        assert await asyncio.wait_for(task, 1) == "complete"
        assert seen == list(range(1, 65))
        assert delivery.metrics()["metadata_dropped"] > 0
    finally:
        release.set()
        assert delivery.close()
    assert delivery.metrics()["export_failed"] > 0

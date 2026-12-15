"""The Python and Node observers share the same keyed run and coalescing vectors."""
import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from contextplay.delivery import Delivery, Event
from contextplay.streams import StreamIdentity, StreamObserver, StreamPolicy

VECTOR = json.loads((Path(__file__).parents[2] / "fixtures/stream.json").read_text())


def observer(out: list[Event]) -> StreamObserver:
    """Build a best-effort sink with deterministic test-only sampling material."""
    return StreamObserver(Delivery(out.extend), StreamPolicy(**VECTOR["policy"]), bytes(range(32)))


def test_sampling_coalescing_and_stream_identity() -> None:
    """A chunk never enters an envelope, even if the provider object is opaque."""
    events: list[Event] = []
    capture = observer(events)
    assert [capture.sampled(f"run/{i}") for i in range(10)] == VECTOR["sampled"]
    chunks = [object(), {"credential": "secret"}, "secret"]
    for i in (0, 2):
        assert list(capture.stream(StreamIdentity(f"run/{i}", "step"), iter(chunks))) == chunks
    assert capture._delivery.close()
    assert [e["kind"] for e in events] == VECTOR["kinds"]
    assert [e["seq"] for e in events] == [1, 2, 3, 4]
    assert {e["policy"] for e in events} == {VECTOR["digest"]}
    assert "secret" not in json.dumps(events)
    with pytest.raises(ValueError):
        StreamIdentity("sk-unsafe", "foo")


async def test_disposal_failure_and_cancellation() -> None:
    """Observe each close, preserve native exceptions and close the producer once."""
    events: list[Event] = []
    capture = observer(events)
    closed = []
    ready = asyncio.Event()

    async def generate(wait: bool = False) -> AsyncIterator[str]:
        try:
            yield "hidden"
            if wait:
                ready.set()
                await asyncio.Event().wait()
            raise RuntimeError("sensitive")
        finally:
            closed.append(True)

    first = capture.astream(StreamIdentity("run/0", "step"), generate())
    assert await anext(first) == "hidden"
    await first.aclose()
    second = capture.astream(StreamIdentity("run/0", "step", 2), generate())
    await anext(second)
    with pytest.raises(RuntimeError, match="sensitive"):
        await anext(second)
    third = capture.astream(StreamIdentity("run/0", "step", 3), generate(True))
    await anext(third)
    task = asyncio.create_task(anext(third))
    await ready.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(closed) == 3
    assert capture._delivery.close()
    assert [e["kind"] for e in events[2::3]] == ["cancelled", "failed", "cancelled"]
    assert "hidden" not in json.dumps(events) and "sensitive" not in json.dumps(events)


async def test_provider_failure_survives_disposal_failure() -> None:
    """Provider exception identity survives failed cleanup on sampled and unsampled streams."""
    capture = observer([])
    primary = RuntimeError("provider")

    class Source:
        """Native iterator whose cleanup also fails."""

        closed = 0

        def __iter__(self) -> "Source":
            return self

        def __next__(self) -> str:
            raise primary

        def close(self) -> None:
            """Count explicit disposal."""
            self.closed += 1
            raise ValueError("cleanup")

        def __aiter__(self) -> "Source":
            return self

        async def __anext__(self) -> str:
            raise primary

        async def aclose(self) -> None:
            """Count explicit asynchronous disposal."""
            self.close()

    for run in ("run/0", "run/2"):
        source = Source()
        identity = StreamIdentity(run, "title")
        with pytest.raises(RuntimeError) as sync:
            next(capture.stream(identity, source))
        with pytest.raises(RuntimeError) as native:
            await anext(capture.astream(identity, source))
        assert sync.value is native.value is primary
        assert source.closed == 2
    assert capture._delivery.close()

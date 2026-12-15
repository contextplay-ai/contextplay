"""Exercise installed Python SDK callbacks on a delayed synthetic TCP provider."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging
from pathlib import Path
import secrets
from typing import Any

import contextplay
from contextplay import Delivery
from contextplay.streams import PushHooks, StreamIdentity, StreamObserver, StreamPolicy


class Receiver(asyncio.Protocol):
    """Adapt a byte-oriented provider. Each byte is one complete application frame."""

    hooks: PushHooks[bytes]
    transport: asyncio.Transport
    closed = 0
    current: bytes

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        """Do not admit data until subscription has installed the hooks."""
        assert isinstance(transport, asyncio.Transport)
        self.transport = transport
        self.transport.pause_reading()

    def subscribe(self, hooks: PushHooks[bytes]) -> Callable[[], None]:
        """Bind one native source to an attempt and detach on teardown."""
        self.hooks = hooks
        self.transport.resume_reading()

        def dispose() -> None:
            self.closed += 1
            self.transport.close()

        return dispose

    def data_received(self, data: bytes) -> None:
        """Frames 1, 2 and 3 represent a text part and two tool fragments."""
        for number in data:
            self.current = bytes([number])
            if not self.hooks.next(self.current, number, number == 3):
                return

    def connection_lost(self, exc: Exception | None) -> None:
        """A remote EOF is distinct from a final frame."""
        if exc is None:
            self.hooks.end()
        else:
            self.hooks.error(exc)


async def exercise(mode: str) -> None:
    """Require the application to see the first value before releasing any more."""
    loop = asyncio.get_running_loop()
    peer = loop.create_future()
    events: list[dict[str, Any]] = []
    delivery = Delivery(events.extend)
    observer = StreamObserver(delivery, StreamPolicy(sample_per_million=1_000_000, chunks_per_part=2),
                              secrets.token_bytes(32))
    seen: list[int] = []

    def connected(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if peer.done():
            writer.close()
            raise AssertionError("unexpected second connection")
        peer.set_result((reader, writer))

    def consume(chunk: bytes) -> bool:
        assert chunk is receiver.current
        seen.append(chunk[0])
        if len(seen) == 1:
            if mode == "early":
                return False
            if mode == "cancel":
                loop.call_soon(task.cancel)
            else:
                receiver.transport.write(b"!")
        return True

    async with await asyncio.start_server(connected, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        transport, receiver = await loop.create_connection(Receiver, "127.0.0.1", port)
        reader, writer = await peer
        task = asyncio.create_task(observer.push(StreamIdentity(mode, "answer"), receiver.subscribe, consume))
        try:
            writer.write(bytes([1]))
            if mode not in {"early", "cancel"}:
                assert await reader.readexactly(1) == b"!"
                writer.write(bytes([3]) if mode == "gap" else bytes([2, 3]))
                writer.write_eof()
            assert await reader.read() == b""
            try:
                status = await task
            except asyncio.CancelledError:
                if mode != "cancel" or not task.cancelled():
                    raise
                status = "cancelled"
        finally:
            transport.close()
            writer.close()
            await writer.wait_closed()
            assert await asyncio.to_thread(delivery.close)
    assert receiver.closed == 1
    assert seen == {"complete": [1, 2, 3], "gap": [1, 3]}.get(mode, [1])
    assert status == {"complete": "complete", "gap": "incomplete"}.get(mode, "cancelled")
    kinds = ["request", "part"]
    if mode == "complete":
        kinds.extend(["part", "complete"])
    elif mode != "gap":
        kinds.append("cancelled")
    assert [event["kind"] for event in events] == kinds


async def main() -> None:
    """Check an installed wheel without importing project sources."""
    assert Path(contextplay.__file__).resolve().is_relative_to(Path("env").resolve())
    for mode in ("complete", "early", "cancel", "gap"):
        await asyncio.wait_for(exercise(mode), 8)
    logging.info("Python push socket checks passed")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())

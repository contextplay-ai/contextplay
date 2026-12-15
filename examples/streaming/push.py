"""Observe one callback-based model subscription. Run with python -m examples.streaming.push."""

from __future__ import annotations

from collections.abc import Callable
import argparse
import asyncio
import json
import logging
from pathlib import Path
import secrets
from typing import Any

from contextplay import Delivery
from contextplay.streams import PushHooks, StreamIdentity, StreamObserver, StreamPolicy

MODES = ("complete", "gap", "missing", "late", "early", "cancel", "failure", "retry")


async def run(observer: StreamObserver, mode: str, run_id: str) -> dict[str, Any]:
    """Use one invocation and let the application explicitly choose whether to retry."""
    loop = asyncio.get_running_loop()
    owner = asyncio.current_task()
    assert owner is not None
    # The model emits one text chunk and two fragments of the same tool argument.
    chunks = [(0, "Orbit"), (1, '{"hall":'), (1, '"B"}')]
    statuses: list[str] = []
    delivered = closed = 0
    for attempt, scenario in enumerate(("failure", "complete") if mode == "retry" else (mode,), 1):
        failure = OSError("private provider detail")
        received: list[tuple[int, str]] = []
        stopped_by_demo = False

        def subscribe(hooks: PushHooks[tuple[int, str]]) -> Callable[[], None]:
            """Return the provider unsubscribe handle immediately, before the first callback."""
            def send(index: int) -> None:
                nonlocal handle, stopped_by_demo
                if index == 1 and scenario == "failure":
                    hooks.error(failure)
                    return
                if index == 1 and scenario == "cancel":
                    stopped_by_demo = True
                    subscription.cancel()
                    return
                if index == len(chunks):
                    hooks.end()
                    return
                seq = index + 1 + int(scenario == "gap" and index > 0)
                final = index == (1 if scenario == "late" else 2) and scenario != "missing"
                if hooks.next(chunks[index], seq, final):
                    handle = loop.call_soon(send, index + 1)

            def unsubscribe() -> None:
                nonlocal closed
                handle.cancel()
                closed += 1

            handle = loop.call_soon(send, 0)
            return unsubscribe

        def consume(value: tuple[int, str]) -> bool:
            """The application receives the native object and owns the stop decision."""
            assert value is chunks[len(received)]
            received.append(value)
            return scenario != "early"

        try:
            identity = StreamIdentity(run_id, "answer", attempt)
            subscription = asyncio.create_task(observer.push(identity, subscribe, consume))
            status = await subscription
        except asyncio.CancelledError:
            if owner.cancelling() or not stopped_by_demo:
                raise
            status = "cancelled"
        except OSError as error:
            if error is not failure:
                raise
            status = "failed"
        statuses.append(status)
        delivered += len(received)
    return {"statuses": statuses, "chunks": delivered, "closed": closed}


async def demo(mode: str) -> dict[str, Any]:
    """Keep capture in memory and handle cancellation at the application boundary."""
    events: list[dict[str, Any]] = []
    delivery = Delivery(events.extend)
    policy = StreamPolicy.model_validate_json(Path(__file__).with_name("config.yaml").read_text())
    observer = StreamObserver(delivery, policy, secrets.token_bytes(32))
    try:
        report = await run(observer, mode, "museum")
    finally:
        if not await asyncio.to_thread(delivery.close):
            raise TimeoutError("The local queue did not drain")
    return {**report, "events": events}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=MODES, nargs="?", default="complete")
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.info("%s", json.dumps(asyncio.run(demo(parser.parse_args().mode)), indent=2))

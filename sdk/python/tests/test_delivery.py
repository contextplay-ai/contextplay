"""Bounded delivery tests for byte pressure, required acknowledgement and failures."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from threading import Event
from typing import Any

import pytest

from contextplay import CaptureUnavailable, Delivery, DeliveryPolicy, Lab
from contextplay.delivery import encode
from contextplay.integrations import InstrumentedClient, Observer
from contextplay.replay_capture import ReplayDenied, safe_copy

PRIVATE_TEXT_CASES = json.loads((Path(__file__).parents[2] / "fixtures/private-text.json").read_text())


def packet(identifier: str, *, body: str | None = None, state: str = "complete") -> dict[str, Any]:
    """Create a synthetic legacy-compatible record with optional approved content."""
    event = {"id": identifier, "invocation": {
        "run_id": "synthetic-run", "path": "demo", "step": "demo",
        "status": state, "fidelity": "metadata",
    }}
    if body is not None:
        event["invocation"].update({"fidelity": "exact", "request": {"messages": [{"content": body}]}})
    return event


def test_delivery_sheds_payload_under_byte_pressure_and_bounds_queue() -> None:
    """A blocked sink forces content shedding while preserving metadata."""
    started, resume = Event(), Event()
    exported = []

    def slow(batch: list[dict[str, Any]]) -> None:
        started.set()
        assert resume.wait(2)
        exported.extend(batch)

    policy = DeliveryPolicy(capacity=4, batch=1, max_queue_bytes=1100, max_event_bytes=1024, late_error_capacity=1)
    delivery = Delivery(slow, policy=policy)
    try:
        assert delivery.offer(packet("first"))
        assert started.wait(1)
        optional = packet("payload", body="x" * 750)
        assert delivery.offer(optional)
        optional["invocation"]["request"]["messages"][0]["content"] = "mutation after admission"
        assert delivery.offer(packet("third"))
        assert delivery.offer(packet("fourth"))
        assert delivery.offer(packet("fifth"))
        assert not delivery.offer(packet("overflow", state="error"))
        metrics = delivery.metrics()
        assert metrics["queue_bytes"] <= 1100
        assert metrics["payload_shed"] == 1
        assert metrics["metadata_dropped"] == 1
    finally:
        resume.set()
        assert delivery.close()
    result = next(item for item in exported if item["id"] == "payload")
    assert result["invocation"]["fidelity"] == "metadata"
    assert "request" not in result["invocation"]
    assert "mutation after admission" not in repr(exported)
    assert delivery.metrics()["delivered"] == 5
    assert [event["id"] for event in delivery.drain_late_errors()] == ["overflow"]


def test_failed_sink_retains_only_bounded_late_error_metadata(tmp_path: Path) -> None:
    """A YAML policy retains recent error summaries and drops private data."""
    profile = tmp_path / "capture.yaml"
    profile.write_text("capacity: 16\nbatch: 1\nlate_error_capacity: 1\nlate_error_bytes: 1024\n")
    policy = DeliveryPolicy.from_yaml(profile)

    def fail(batch: Any) -> None:
        raise OSError("network unavailable")

    delivery = Delivery(fail, policy=policy)
    assert delivery.offer(packet("discarded", body="credential Bearer value"))
    assert not delivery.offer({"id": "bad", "fidelity": "metadata", "content": "arbitrary prompt"})
    assert delivery.offer(packet("one", state="error"))
    assert delivery.offer(packet("two", state="cancelled"))
    assert delivery.close()
    assert [event["id"] for event in delivery.drain_late_errors()] == ["two"]
    assert delivery.drain_late_errors() == []
    metrics = delivery.metrics()
    assert metrics["export_failed"] == 3
    assert metrics["late_evicted"] == 1
    assert metrics["payload_shed"] == 1


def test_mandatory_rejects_before_inference_or_before_returning_success() -> None:
    """A collector failure never authorizes a fresh provider call or successful outcome."""
    observed = []
    provider_calls = []

    class Provider:
        def generate(self, **request: Any) -> str:
            provider_calls.append(request)
            return "synthetic"

    reject_preflight = True

    def sink(batch: list[dict[str, Any]]) -> None:
        observed.extend(batch)
        if reject_preflight or batch[-1]["invocation"]["status"] == "complete":
            raise OSError("collector unavailable")

    policy = DeliveryPolicy(capacity=8, batch=1, required=True)
    relay = Delivery(sink, policy=policy)
    try:
        client = Lab(relay).wrap(Provider())
        with pytest.raises(CaptureUnavailable, match="collector rejected"):
            client.generate(model="fixture")
        assert not provider_calls
        reject_preflight = False
        with pytest.raises(CaptureUnavailable, match="collector rejected"):
            client.generate(model="fixture")
        assert len(provider_calls) == 1
        assert [event["invocation"]["status"] for event in observed] == ["incomplete", "incomplete", "complete"]
    finally:
        relay.close()


def test_mandatory_admission_timeout_blocks_provider() -> None:
    """A stalled sink has a bounded acknowledgement and shutdown wait."""
    resume = Event()

    def stall(batch: Any) -> None:
        resume.wait(2)

    class Provider:
        def generate(self) -> str:
            raise AssertionError("provider must not start")

    relay = Delivery(stall, policy=DeliveryPolicy(required=True, acknowledgement_seconds=0.02))
    try:
        with pytest.raises(CaptureUnavailable, match="timed out"):
            Lab(relay).wrap(Provider()).generate()
        assert not relay.close(timeout=0.001)
        assert relay.metrics()["acknowledgement_timeouts"] == 1
    finally:
        resume.set()
        assert relay.close()


@pytest.mark.asyncio
async def test_mandatory_async_stream_preserves_cancellation_and_original_chunks() -> None:
    """Required preflight runs asynchronously and cancelled streams close the native stream."""
    marker = object()
    closed = asyncio.Event()
    observed = []

    class Provider:
        async def astream(self, **request: Any) -> AsyncIterator[Any]:
            try:
                yield marker
                await asyncio.sleep(30)
            finally:
                closed.set()

    relay = Delivery(observed.extend, policy=DeliveryPolicy(required=True))
    try:
        stream = InstrumentedClient(Observer(relay), Provider(), provider="fixture").astream()
        assert await anext(stream) is marker
        pending = asyncio.create_task(anext(stream))
        await asyncio.sleep(0)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert closed.is_set()
    finally:
        relay.close()
    assert [event["status"] for event in observed] == ["attempted", "cancelled"]
    assert observed[0]["invocation_id"] == observed[1]["invocation_id"]
    assert "response" not in observed[1]


@pytest.mark.parametrize("value", [
    {"body": "日本sk-abcdefghijklmnop"}, {"body": "éBearer abc"}, {"body": "éAIza" + "a" * 20},
    *({"body": letter + "sk-abcdefghijklmnop"} for letter in "\u0130\u0131\u017f\u212a"),
    {"tokené": "synthetic"},
])
def test_non_ascii_neighbours_do_not_hide_credentials(value: dict[str, str]) -> None:
    """Shed credential text and fields next to non-ASCII letters, in both capture paths."""
    event = {"id": "one", "invocation": {"fidelity": "exact", **value}}
    assert encode(event, 65536) is None
    with pytest.raises(ReplayDenied):
        safe_copy(value)


def test_credential_markers_inside_ascii_words_remain_text() -> None:
    """Keep ordinary words that merely contain a credential prefix."""
    value = {"body": "task-management_overview and forbearer notes", "tokenizer": "日本"}
    assert encode({"id": "one", **value}, 65536) is not None
    assert safe_copy(value) == value


@pytest.mark.parametrize(("text", "private"), [
    (text, verdict == "private") for verdict, texts in PRIVATE_TEXT_CASES.items() for text in texts
], ids=ascii)
def test_private_text_matches_the_shared_cases(text: str, private: bool) -> None:
    """Give the verdicts of the Node.js SDK in both capture paths."""
    assert (encode({"id": "one", "body": text}, 65536) is None) is private
    if private:
        with pytest.raises(ReplayDenied):
            safe_copy({"body": text})
    else:
        assert safe_copy({"body": text}) == {"body": text}

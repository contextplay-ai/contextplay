"""General SDK capture/replay tests with only synthetic native ports."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest

from contextplay import digest
from contextplay.replay_capture import CaptureIntent, Provider, ReplayDenied, Source, Substitute, Vault


REQUEST = {
    "model": "synthetic-a",
    "messages": [
        {"role": "system", "content": "Write a synthetic reply."},
        {"role": "user", "content": [{"type": "text", "text": "Use this example."}], "name": "writer"},
    ],
    "temperature": 0.3,
    "provider_extension": {"explicit_null": None, "nested": [1, 2]},
}


class Native:
    """A deterministic local provider preserving exact captured request options."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def generate(self, **request: Any) -> dict[str, Any]:
        """Store the request body and report native observed model identity."""
        self.calls.append(request)
        return {"model": "synthetic-observed", "content": request["messages"][0]["content"]}


def test_exact_capture_and_separately_approved_transformation() -> None:
    """Round-trip the exact boundary and bind an edit to distinct reviewer proof."""
    vault = Vault()
    native = Native()
    grant = vault.authorize("author", "synthetic", "run", ["capture", "inspect", "replay"])
    reviewer = vault.authorize("reviewer", "synthetic", "run", ["approve"])
    intent = CaptureIntent(invocation_id="call", editable=["/messages/0/content"])
    assert vault.wrap(native, grant).generate(capture=intent, **REQUEST)["content"] == "Write a synthetic reply."
    capture_id = vault.capture_id(grant, "call")
    report = vault.inspect(capture_id, grant)
    assert report["fidelity"] == "complete" and not report["evidence_complete"]
    assert report["requested_model"] == "synthetic-a"
    assert report["observed_model"] == "synthetic-observed"
    assert "native" not in report
    opening = Substitute(pointer="/messages/0/content", expected_digest=digest("Write a synthetic reply."),
                         value="Use a concise reply.")
    exact = vault.prepare(capture_id, grant)
    assert exact.native == REQUEST
    assert exact.normalized["messages"][1]["parts"] == REQUEST["messages"][1]["content"]
    assert exact.normalized["extensions"] == {"temperature": 0.3, "provider_extension": {
        "explicit_null": None, "nested": [1, 2],
    }}
    provider = Provider(name="synthetic", invoke=native.generate)
    vault.install(provider)
    assert vault.execute(exact, grant, provider)["effects"] == []
    assert native.calls[-1] == REQUEST
    changed = vault.prepare(capture_id, grant, [opening])
    assert changed.fidelity == "transformed"
    with pytest.raises(ReplayDenied, match="separate matching approval"):
        vault.execute(changed, grant, provider)
    approval = vault.approve(changed, reviewer)
    assert vault.execute(changed, grant, provider, approval=approval)["response"]["content"] == "Use a concise reply."
    stale = opening.model_copy(update={"expected_digest": digest("different")})
    with pytest.raises(ReplayDenied, match="unapproved or stale"):
        vault.prepare(capture_id, grant, [stale])
    alternate = vault.prepare(capture_id, grant, [opening.model_copy(update={"value": "Alternate."})])
    with pytest.raises(ReplayDenied, match="separate matching approval"):
        vault.execute(alternate, grant, provider, approval=approval)
    with pytest.raises(ReplayDenied, match="duplicate logical invocation"):
        vault.wrap(native, grant).generate(capture=intent, **REQUEST)
    assert len(native.calls) == 3


def test_source_authority_expiry_and_opaque_inputs() -> None:
    """Inspect metadata while denying expired, inaccessible or unobserved state."""
    current = [100.0]
    vault = Vault(clock=lambda: current[0])
    native = Native()
    source = Source(id="manual", version="v1", value_digest=digest("approved"), expires_at=105)
    capture_grant = vault.authorize("owner", "provider", "run", ["capture", "inspect", "replay"],
                                    source_ids=["manual"], ttl_seconds=20)
    blocked_grant = vault.authorize("guest", "provider", "run", ["inspect", "replay"])
    wrapped = vault.wrap(native, capture_grant)
    wrapped.generate(capture=CaptureIntent(invocation_id="with-source", sources=[source], evidence_complete=True),
                     **REQUEST)
    identity = vault.capture_id(capture_grant, "with-source")
    assert vault.inspect(identity, capture_grant)["evidence_complete"]
    assert not vault.inspect(identity, blocked_grant)["sources"]
    with pytest.raises(ReplayDenied, match="unavailable, expired, or unauthorized"):
        vault.prepare(identity, blocked_grant)
    for name, request, expected in [
        ("opaque", {**REQUEST, "api_key": "SYNTHETIC"}, "opaque"),
        ("hidden", {**REQUEST, "previous_response_id": "server-side"}, "incomplete"),
        ("role", {**REQUEST, "messages": [{"role": "unknown", "content": "synthetic"}]}, "incomplete"),
    ]:
        wrapped.generate(capture=CaptureIntent(invocation_id=name), **request)
        artifact = vault.capture_id(capture_grant, name)
        assert vault.inspect(artifact, capture_grant)["fidelity"] == expected
        with pytest.raises(ReplayDenied, match="trusted, complete"):
            vault.prepare(artifact, capture_grant)
    assert vault.prepare(identity, capture_grant).native == REQUEST
    current[0] = 106
    assert not vault.inspect(identity, capture_grant)["request_available"]
    assert vault.purge_expired() == 1
    with pytest.raises(ReplayDenied, match="unavailable, expired, or unauthorized"):
        vault.prepare(identity, capture_grant)
    forged = capture_grant.model_copy(update={"claims": capture_grant.claims.model_copy(update={"run_id": "other"})})
    with pytest.raises(ReplayDenied, match="required permission"):
        vault.inspect(identity, forged)


def test_tools_are_only_proposals_and_hosted_definitions_are_blocked() -> None:
    """Exact replay delegates inference while staging validated tool arguments as data."""
    vault = Vault()
    native = Native()
    grant = vault.authorize("operator", "fixture", "run", ["capture", "inspect", "replay"])
    schema = {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}
    tools = [{"type": "function", "function": {"name": "collect", "parameters": schema}}]
    vault.wrap(native, grant).generate(capture=CaptureIntent(invocation_id="tools"), tools=tools, **REQUEST)
    plan = vault.prepare(vault.capture_id(grant, "tools"), grant)
    requests = []
    proposal = {"id": "tool-1", "type": "function",
                "function": {"name": "collect", "arguments": '{"query":"synthetic"}'}}

    def inert(**request: Any) -> dict[str, Any]:
        requests.append(request)
        return {"tool_calls": [proposal]}

    with pytest.raises(ReplayDenied, match="provider identity"):
        vault.execute(plan, grant, Provider(name="fixture", invoke=inert))
    assert not requests
    fixture = Provider(name="fixture", invoke=inert, inert_function_tools=True)
    vault.install(fixture)
    result = vault.execute(plan, grant, fixture)
    assert result["effects"] == [
        {"id": "tool-1", "name": "collect", "arguments": {"query": "synthetic"}, "status": "staged"},
    ]
    proposal["function"]["arguments"] = '{"query":"synthetic","query":"duplicate"}'
    with pytest.raises(ReplayDenied, match="invalid tool arguments"):
        vault.execute(plan, grant, fixture)
    vault.wrap(native, grant).generate(capture=CaptureIntent(invocation_id="hosted"),
                                       tools=[{"type": "web_search"}], **REQUEST)
    hosted = vault.prepare(vault.capture_id(grant, "hosted"), grant)
    with pytest.raises(ReplayDenied, match="does not attest inert"):
        vault.execute(hosted, grant, fixture)


@pytest.mark.asyncio
async def test_interrupted_stream_has_complete_input_after_first_chunk() -> None:
    """Native stream closure retains exact input when the model produced a chunk."""
    closed = asyncio.Event()
    marker = object()

    class Stream:
        async def astream(self, **request: Any) -> AsyncIterator[Any]:
            try:
                yield marker
                await asyncio.sleep(30)
            finally:
                closed.set()

    vault = Vault()
    permission = vault.authorize("operator", "fixture", "stream", ["capture", "inspect", "replay"])
    client = vault.wrap(Stream(), permission)
    output = client.astream(capture=CaptureIntent(invocation_id="stream-1"), stream=True, **REQUEST)
    assert await anext(output) is marker
    waiting = asyncio.create_task(anext(output))
    await asyncio.sleep(0)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert closed.is_set()
    identifier = vault.capture_id(permission, "stream-1")
    summary = vault.inspect(identifier, permission)
    assert summary["outcome_status"] == "interrupted" and summary["fidelity"] == "complete"
    plan = vault.prepare(identifier, permission)
    assert plan.native == {**REQUEST, "stream": True}

    def fixture(**request: Any) -> Iterator[Any]:
        assert request == plan.native
        yield marker

    port = Provider(name="fixture", invoke=fixture)
    vault.install(port)
    assert list(vault.execute_stream(plan, permission, port)) == [marker]


@pytest.mark.asyncio
async def test_empty_stream_confirms_the_boundary_only_when_it_finishes() -> None:
    """A native stream that ends cleanly was executed even if it yielded no chunk."""
    class Stream:
        def stream(self, *, fail: bool = False, **request: Any) -> Iterator[Any]:
            if fail:
                raise OSError("native failure")
            yield from ()

        async def astream(self, **request: Any) -> AsyncIterator[Any]:
            for chunk in self.stream(**request):
                yield chunk

    vault = Vault()
    grant = vault.authorize("owner", "fixture", "run", ["capture", "inspect", "replay"])
    client = vault.wrap(Stream(), grant)
    assert list(client.stream(capture=CaptureIntent(invocation_id="sync"), **REQUEST)) == []
    assert [chunk async for chunk in client.astream(capture=CaptureIntent(invocation_id="async"), **REQUEST)] == []
    for name in ("sync", "async"):
        summary = vault.inspect(vault.capture_id(grant, name), grant)
        assert summary["outcome_status"] == "complete"
        assert summary["fidelity"] == "complete" and not summary["blockers"]
    with pytest.raises(OSError, match="native failure"):
        list(client.stream(capture=CaptureIntent(invocation_id="failed"), fail=True, **REQUEST))
    assert vault.inspect(vault.capture_id(grant, "failed"), grant)["fidelity"] == "incomplete"


def test_failure_without_observed_boundary_is_inspect_only() -> None:
    """A rejected provider call cannot manufacture trusted replay input."""
    class Failure:
        def generate(self, **request: Any) -> Any:
            raise OSError("native failure")

    vault = Vault()
    grant = vault.authorize("owner", "fixture", "run", ["capture", "inspect", "replay"])
    with pytest.raises(OSError, match="native failure"):
        vault.wrap(Failure(), grant).generate(capture=CaptureIntent(invocation_id="failed"), **REQUEST)
    identifier = vault.capture_id(grant, "failed")
    assert vault.inspect(identifier, grant)["fidelity"] == "incomplete"
    with pytest.raises(ReplayDenied, match="trusted, complete"):
        vault.prepare(identifier, grant)


def test_structured_output_invalid_schema_and_revoked_source_fail_closed() -> None:
    """Deny external schemas before inference and re-evaluate source access on execution."""
    vault = Vault(clock=lambda: 100.0)
    native = Native()
    grant = vault.authorize("owner", "fixture", "run", ["capture", "inspect", "replay"], source_ids=["id"])
    connector_calls = []

    def fixture(**request: Any) -> Any:
        connector_calls.append(request)
        return {"content": '{"summary":"safe"}'}

    provider = Provider(name="fixture", invoke=fixture)
    vault.install(provider)
    client = vault.wrap(native, grant)
    form = {"type": "json_schema", "json_schema": {"name": "summary", "schema": {"required": ["summary"]}}}
    client.generate(capture=CaptureIntent(invocation_id="structured"), response_format=form, **REQUEST)
    valid = vault.prepare(vault.capture_id(grant, "structured"), grant)
    assert vault.execute(valid, grant, provider)["response"]["content"] == '{"summary":"safe"}'
    remote = {"type": "json_schema", "json_schema": {"name": "bad", "schema": {"$ref": "https://example.invalid"}}}
    client.generate(capture=CaptureIntent(invocation_id="remote"), response_format=remote, **REQUEST)
    with pytest.raises(ReplayDenied, match="invalid or external"):
        vault.execute(vault.prepare(vault.capture_id(grant, "remote"), grant), grant, provider)
    source = Source(id="id", version="v1", value_digest=digest("approved"), expires_at=150)
    client.generate(capture=CaptureIntent(invocation_id="revoked", sources=[source]), **REQUEST)
    planned = vault.prepare(vault.capture_id(grant, "revoked"), grant)
    vault.revoke_source(source.id, source.version)
    with pytest.raises(ReplayDenied, match="unavailable, expired, or unauthorized"):
        vault.execute(planned, grant, provider)
    assert len(connector_calls) == 1


def test_cross_language_request_fixture_preserves_tool_references_and_nulls() -> None:
    """A shared native fixture canonicalizes the same payload in both SDKs."""
    import json
    from pathlib import Path

    from contextplay.replay_capture import normalize

    path = Path(__file__).parents[2] / "fixtures" / "provider-capture.json"
    fixture = json.loads(path.read_text())
    native = fixture["request"]
    assert digest(native) == fixture["request_digest"]
    normalized = normalize(native)
    assert normalized == fixture["normalized"]
    assert digest(normalized) == fixture["normalized_digest"]
    native["messages"][2]["tool_call_id"] = "missing"
    with pytest.raises(ReplayDenied, match="unique preceding call"):
        normalize(native)

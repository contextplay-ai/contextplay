"""Registered tool authorization, causal fixture matching and staged effects."""

from __future__ import annotations

import asyncio
import json
import select
import socket
from copy import deepcopy

import pytest

from contextplay import digest
from contextplay.runtime import tools
from contextplay.runtime.spec import JsonObject
from contextplay.runtime.worker import dispatch


def manifest(query: JsonObject | None = None) -> JsonObject:
    """Build a tiny workflow with one approved read and a second model call."""
    arguments = {"resource": "sample", "fields": ["first", "second"], "page": None} if query is None else query
    schema = {"type": "object", "required": ["resource"], "properties": {"resource": {"type": "string"}}}
    scope = {"connector_version": "catalog-v2", "source_snapshot": "source-2026", "namespace": "test-data"}
    return {
        "id": "tool-specimen",
        "entry_schema": {"type": "object"},
        "output_agent": "reader",
        "models": {"offline": {"provider": "offline", "name": "tool-specimen"}},
        "tool_bindings": {"catalog": {"mode": "fixture", "allowed_calls": ["reader/fetch"], **scope}},
        "fixtures": [{
            **scope, "agent": "reader", "call": "fetch", "name": "catalog",
            "schema_digest": digest(schema), "arguments": arguments, "version": "record-1",
            "result": {"excerpt": "fixture output"},
        }],
        "agents": [{
            "id": "reader", "calls": [
                {
                    "id": "fetch", "context": {
                        "user_prompt": "Read the catalog", "model": {"id": "offline", "max_output_tokens": 1024},
                        "tools": [{"name": "catalog", "description": "Read a synthetic source", "parameters": schema}],
                    },
                    "offline_output": "Read proposal",
                    "offline_tools": [{"name": "catalog", "arguments": deepcopy(arguments)}],
                },
                {
                    "id": "summarize", "context": {
                        "user_prompt": "Summarize the approved record", "model": {"id": "offline", "max_output_tokens": 1024},
                    },
                    "offline_output": "{{ internal.fetch.tool_results }}",
                },
            ],
        }],
    }


async def run(workflow: JsonObject, **selection: object) -> JsonObject:
    """Run a registered worker operation with synthetic input."""
    return await dispatch({"op": "execute", "workflow": workflow, "input": {}, **selection})


def result(report: JsonObject) -> JsonObject:
    """Extract successful evidence or show the sanitized rejection."""
    assert report["ok"], report
    return report["result"]


@pytest.mark.asyncio
async def test_fixture_identity_and_prompt_proposal_are_separate() -> None:
    """Use exact canonical arguments, declarations and pinned fixture scope."""
    workflow = manifest()
    proposal = workflow["agents"][0]["calls"][0]["offline_tools"][0]
    approved = deepcopy(proposal["arguments"])
    proposal["arguments"] = dict(reversed(list(approved.items())))
    first = result(await run(workflow))
    assert first["output"] == [{
        "name": "catalog", "status": "fixture", "version": "record-1", "result": {"excerpt": "fixture output"},
    }]
    reads = [event for event in first["trace"] if event["kind"] == "fixture_read"]
    assert len(reads) == 1 and reads[0]["connector_version"] == "catalog-v2"
    assert reads[0]["causal_parent"] == "reader/fetch:1"
    assert reads[0]["namespace"] == "test-data"
    assert reads[0]["source_snapshot"] == "source-2026"
    assert reads[0]["argument_codec"] == "canonical-json-v1"
    assert reads[0]["result_digest"] == digest({"excerpt": "fixture output"})
    assert "arguments" not in reads[0] and "key" not in reads[0]
    for changed in (
        {**approved, "resource": "private-resource"},
        {**approved, "fields": ["second", "first"]},
        {key: value for key, value in approved.items() if key != "page"},
    ):
        proposal["arguments"] = changed
        blocked = await run(workflow)
        assert blocked["code"] == "FIXTURE_MISS"
        assert "private-resource" not in json.dumps(blocked)
        prompt = result(await run(workflow, scope="prompt", target="reader", call="fetch"))
        assert prompt["calls"][0]["response"]["proposed_tools"] == [{"name": "catalog", "arguments": changed}]
        assert prompt["counts"] == {"model": 1, "tool": 0, "fixture_read": 0, "write": 0}
        assert prompt["effects"] == []
    proposal["arguments"] = approved
    binding = workflow["tool_bindings"]["catalog"]
    for key in ["namespace", "source_snapshot", "connector_version"]:
        original = binding[key]
        binding[key] = "different"
        assert (await run(workflow))["code"] == "FIXTURE_MISS"
        binding[key] = original
    binding["allowed_calls"] = ["reader/summarize"]
    assert (await run(workflow))["code"] == "POLICY_DENIED"
    del workflow["tool_bindings"]["catalog"]
    workflow["fixtures"] = []
    assert (await run(workflow))["code"] == "FIXTURE_MISS"


@pytest.mark.asyncio
async def test_occurrences_are_local_to_each_causal_visit_and_arm() -> None:
    """Require independently registered fixtures even for identical adjacent visits."""
    workflow = manifest()
    fetch = workflow["agents"][0]["calls"][0]
    fetch["visits"] = 2
    fetch["offline_tools"] *= 2
    prototype = workflow["fixtures"][0]
    workflow["fixtures"] = [{**prototype, "occurrence": 1}, {**prototype, "occurrence": 2}]
    assert (await run(workflow))["code"] == "FIXTURE_MISS"
    workflow["fixtures"] += [{**fixture, "visit": 2} for fixture in workflow["fixtures"]]
    outputs = await asyncio.gather(*(run(workflow) for _ in range(4)))
    for response in outputs:
        arm = result(response)
        events = [event for event in arm["trace"] if event["kind"] == "fixture_read"]
        assert [(event["causal_parent"], event["occurrence"], event["proposal_index"]) for event in events] == [
            ("reader/fetch:1", 1, 1), ("reader/fetch:1", 2, 2),
            ("reader/fetch:2", 1, 1), ("reader/fetch:2", 2, 2),
        ]
        assert arm["counts"]["fixture_read"] == 4
    workflow["fixtures"].append({**workflow["fixtures"][0], "version": "duplicate"})
    assert (await run(workflow))["code"] == "FIXTURE_AMBIGUOUS"


@pytest.mark.asyncio
async def test_expiring_sources_are_rechecked_when_materializing_saved_inputs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Discard expired fixture data from both fresh and verified saved inputs."""
    workflow = manifest()
    workflow["fixtures"][0]["expires_at"] = 20
    workflow["tool_bindings"]["catalog"]["expires_at"] = 30
    monkeypatch.setattr(tools, "time", lambda: 10)
    arm = result(await run(workflow))
    boundary = {key: arm[key] for key in ("workflow_digest", "entry_digest", "context_digest", "outputs", "calls")}
    selection = {"scope": "prompt", "target": "reader", "call": "summarize", "boundary": boundary}
    assert (await run(workflow, **selection))["code"] == "BOUNDARY_REQUIRED"
    boundary["tool_evidence"] = [event for event in arm["trace"] if event["kind"] == "fixture_read"]
    assert result(await run(workflow, **selection))["output"] == arm["output"]
    ticks = iter([10, 20])
    monkeypatch.setattr(tools, "time", lambda: next(ticks))
    assert (await run(workflow, **selection))["code"] == "FIXTURE_EXPIRED"
    monkeypatch.setattr(tools, "time", lambda: 20)
    assert (await run(workflow))["code"] == "FIXTURE_EXPIRED"
    assert (await run(workflow, **selection))["code"] == "FIXTURE_EXPIRED"
    monkeypatch.setattr(tools, "time", lambda: 30)
    assert (await run(workflow))["code"] == "POLICY_DENIED"
    assert (await run(workflow, **selection))["code"] == "POLICY_DENIED"
    prompt = result(await run(workflow, scope="prompt", target="reader", call="fetch"))
    assert prompt["counts"]["tool"] == 0


@pytest.mark.asyncio
async def test_stage_contract_is_exact_and_destination_receives_no_connections() -> None:
    """Exercise a resumed worker, repeated arms and a descendant without connecting to a tool destination."""
    with socket.create_server(("127.0.0.1", 0)) as destination:
        address = f"http://127.0.0.1:{destination.getsockname()[1]}/record"
        arguments = {"resource": address}
        workflow = manifest(arguments)
        fixture = workflow["fixtures"].pop()
        workflow["tool_bindings"]["catalog"].update(mode="stage", simulation={
            "version": "simulated-1", "call": "reader/fetch", "schema_digest": fixture["schema_digest"],
            "arguments": arguments, "response_schema": {"type": "object", "required": ["preview"]},
            "response": {"preview": "staged write"},
        })
        workflow["agents"].append({
            "id": "editor", "depends_on": ["reader"],
            "calls": [{
                "id": "edit", "context": {"user_prompt": "Edit the proposal", "model": {"id": "offline"}},
                "offline_output": "Complete",
            }],
        })
        workflow["output_agent"] = "editor"
        arm = result(await run(workflow))
        effect = arm["effects"][0]
        assert effect["kind"] == "tool_mutation" and effect["status"] == "staged"
        assert effect["arguments"] == arguments and effect["simulation_version"] == "simulated-1"
        assert arm["outputs"]["reader"][0] == {
            "name": "catalog", "status": "staged", "effect_id": effect["id"],
            "simulated": {"version": "simulated-1", "response": {"preview": "staged write"}},
        }
        batch = result(await dispatch({"op": "batch", "workflow": workflow, "runs": [{"input": {}}, {"input": {}}]}))
        assert all(result(arm)["effects"] == [effect] for arm in batch["results"])
        boundary = {key: arm[key] for key in ("workflow_digest", "entry_digest", "context_digest", "outputs", "calls")}
        resumed = result(await run(workflow, scope="downstream", target="editor", boundary=boundary))
        assert resumed["effects"] == []
        changed_tool = deepcopy(workflow["agents"][0]["calls"][0]["context"]["tools"][0])
        changed_tool["parameters"]["title"] = "Edited tool schema"
        changed = result(await run(workflow, context={"reader": {"fetch": {"tools": [changed_tool]}}}))
        assert "simulation_version" not in changed["effects"][0]
        assert "simulated" not in changed["outputs"]["reader"][0]
        workflow["tool_bindings"]["catalog"]["allowed_calls"] = ["reader/summarize"]
        workflow["tool_bindings"]["catalog"].pop("simulation")
        assert (await run(workflow))["code"] == "POLICY_DENIED"
        assert select.select([destination], [], [], 0.1)[0] == []


@pytest.mark.asyncio
async def test_hosted_tool_declarations_are_rejected_before_inference() -> None:
    """Only function data is allowed in a registered provider request."""
    workflow = manifest()
    workflow["agents"][0]["calls"][0]["context"]["tools"][0]["type"] = "hosted_action"
    assert (await run(workflow, scope="prompt", target="reader", call="fetch"))["code"] == "INVALID_INPUT"

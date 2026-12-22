"""Run-local visit selection and causal saved inputs."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from typing import Any

import pytest

from contextplay.runtime.worker import dispatch

WORKFLOW = {
    "id": "repeat", "entry_schema": {}, "output_agent": "writer",
    "models": {"synthetic": {"provider": "offline", "name": "test"}},
    "agents": [{"id": "writer", "calls": [{
        "id": "revise", "visits": 3, "offline_output": "{{ context.system_prompt }}",
        "context": {"system_prompt": "Original", "user_prompt": "{{ entry.topic }}", "model": {"id": "synthetic"}},
    }]}],
}


def version(prompt: str, signal: bool | int = True) -> dict[str, Any]:
    """Create distinct versions with typed, ordered content parts."""
    return {"writer": {"revise": {
        "system_prompt": prompt, "history": [{"role": "user", "content": [{"signal": signal}]}],
    }}}


def scoped(visit: int, prompt: str, signal: bool | int = True) -> dict[str, Any]:
    """Create the internal host-approved arm envelope."""
    return {"context": version(prompt, signal), "edit_scope": {
        "agent": "writer", "call": "revise", "visit": visit, "base_context": version("Pinned"),
    }}


async def execute(**fields: Any) -> dict[str, Any]:
    """Execute without any remote provider."""
    return await dispatch({"op": "execute", "workflow": WORKFLOW, "input": {"topic": "Draft"}, **fields})


def saved(report: dict[str, Any], **fields: Any) -> dict[str, Any]:
    """Extract only the saved boundary fields supplied by the host."""
    assert report["ok"], report
    return {key: report["result"][key] for key in (
        "workflow_digest", "entry_digest", "outputs", "context_digest", "calls",
    )} | fields


@pytest.mark.asyncio
async def test_scoped_siblings_and_boundary_prefix() -> None:
    """Apply an edit at visit two, retain both siblings and isolate overlapping runs."""
    second = scoped(2, "Edited")
    third = scoped(3, "Other")
    reports = await asyncio.gather(*(execute(**fields) for fields in (second, third, second, third)))
    for index, report in enumerate(reports):
        assert report["ok"], report
        result = report["result"]
        assert result["target_attempts"] == 1
        outputs = [item["response"]["output"] for item in result["calls"]]
        assert outputs == (["Pinned", "Pinned", "Other"] if index % 2 else ["Pinned", "Edited", "Pinned"])
        assert result["calls"][2]["source_inputs"]["internal"]["revise"]["output"] == outputs[1]
    prompt = {"scope": "prompt", "target": "writer", "call": "revise", "visit": 2}
    for boundary in [saved(reports[0], **second), saved(reports[1], **third)]:
        selected = await execute(**prompt, **second, boundary=boundary)
        assert selected["result"]["counts"]["model"] == 1
        assert selected["result"]["calls"][0]["transport"] == reports[0]["result"]["calls"][1]["transport"]
    changed = await execute(**(prompt | {"visit": 3}), **third, boundary=saved(reports[0], **second))
    assert changed["code"] == "STALE_BOUNDARY"
    altered = saved(reports[0], **third)
    assert (await execute(**prompt, **second, boundary=altered))["code"] == "BOUNDARY_REQUIRED"


@pytest.mark.asyncio
async def test_typed_prefix_and_invalid_edits() -> None:
    """Reject type changes hidden by Python numeric equality and unexecuted edits."""
    first = scoped(1, "Pinned", 1)
    boundary = saved(await execute(**first), **first)
    prompt = {"scope": "prompt", "target": "writer", "call": "revise", "visit": 2, "boundary": boundary}
    assert (await execute(**prompt, context=version("Pinned", True)))["code"] == "STALE_BOUNDARY"
    assert (await execute(**prompt, **first))["code"] == "UNKNOWN_TARGET"
    assert (await execute(**scoped(2, "Pinned")))["code"] == "INVALID_SCOPE"
    assert (await execute(**scoped(4, "Changed")))["code"] == "UNKNOWN_TARGET"


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["workflow", "agent"])
async def test_only_the_final_visit_must_answer(scope: str) -> None:
    """Let an earlier visit return only proposed tools, but not the visit that ends the agent."""
    workflow = deepcopy(WORKFLOW)
    call = workflow["agents"][0]["calls"][0]
    call["context"]["tools"] = [{"name": "note", "description": "Save a note.", "parameters": {"type": "object"}}]
    call["offline_tools"] = [{"name": "note", "arguments": {}}]
    workflow["tool_bindings"] = {"note": "stage"}
    selected = {"workflow": workflow, "scope": scope, **({"target": "writer"} if scope == "agent" else {})}
    for visit in (1, 2):
        report = await execute(**selected, **scoped(visit, ""))
        assert report["ok"], report
        assert report["result"]["outputs"] == {"writer": "Pinned"}
        assert report["result"]["counts"]["write"] == 0 and len(report["result"]["effects"]) == 3
    assert (await execute(**selected, **scoped(3, "")))["code"] == "MODEL_INCOMPLETE"

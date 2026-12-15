"""Generic runtime contracts, independent scopes, provenance and failure boundaries."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from contextplay import digest
from contextplay.runtime.worker import dispatch

MANIFEST = Path(__file__).parents[3] / "workflows" / "research.yaml"


@pytest.fixture
def research() -> dict[str, Any]:
    """Load a fresh copy of the documented research manifest."""
    return yaml.safe_load(MANIFEST.read_text())


async def run(workflow: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    """Run a single synthetic arm with optional scope controls."""
    return await dispatch({"op": "execute", "workflow": workflow,
                           "input": {"query": "battery storage"}, **overrides})


def result(report: dict[str, Any]) -> dict[str, Any]:
    """Return a successful result or include the typed failure in the assertion."""
    assert report["ok"], report
    return report["result"]


def prior(output: dict[str, Any], **extra: Any) -> dict[str, Any]:
    """Represent the fields that the service must derive from a stored run."""
    return {k: output[k] for k in ("workflow_digest", "entry_digest", "context_digest", "outputs", "calls")} | extra


@pytest.mark.asyncio
async def test_independent_scopes_and_native_join(research: dict[str, Any]) -> None:
    """Discovery, replay, agent, downstream and workflow have different observations."""
    discovery = result(await dispatch({"op": "validate", "workflow": research}))
    assert discovery["workflow_id"] == "research"
    assert len(discovery["dimensions"]) == 11
    assert {"from": "source_review", "to": "analysis"} in discovery["edges"]

    workflow = result(await run(research))
    assert workflow["counts"] == {"model": 8, "tool": 2, "fixture_read": 1, "write": 0}
    assert [call["visit"] for call in workflow["calls"] if call["agent"] == "source_review"] == [1, 2]
    completed = [(event["agent"], event["kind"]) for event in workflow["trace"]]
    assert completed.index(("analysis", "agent_start")) > completed.index(("source_review", "agent_end"))
    assert completed.index(("analysis", "agent_start")) > completed.index(("research", "agent_end"))
    assert workflow["effects"][0]["status"] == "staged"

    options = {"target": "analysis", "boundary": prior(workflow),
               "context": {"analysis": {"analyze": {"system_prompt": "Use plain wording."}}}}
    prompt, agent, downstream = [
        result(response) for response in await asyncio.gather(
            *(run(research, scope=scope, **options) for scope in ("prompt", "agent", "downstream"))
        )
    ]
    assert prompt["counts"]["model"] == 1 and prompt["counts"]["tool"] == 0
    assert [call["call"] for call in agent["calls"]] == ["analyze", "verify"]
    assert downstream["steps"] == ["analysis", "writing", "editing"]
    assert downstream["counts"]["model"] == 4 and downstream["counts"]["fixture_read"] == 0
    assert "Use plain wording." in downstream["output"]["report"]
    assert downstream["calls"][0]["source_inputs"]["upstream"] == {
        "research": workflow["outputs"]["research"], "source_review": workflow["outputs"]["source_review"],
    }

    missing = await run(research, scope="prompt", target="research", call="synthesize")
    assert missing["code"] == "BOUNDARY_REQUIRED"
    later = result(await run(research, scope="prompt", target="research", call="synthesize", boundary=prior(workflow)))
    assert later["counts"]["model"] == 1
    assert later["output"] == workflow["outputs"]["research"]
    assert not later["effects"]

    isolated_tool = result(await run(research, scope="prompt", target="research"))
    assert isolated_tool["calls"][0]["response"]["proposed_tools"][0]["name"] == "catalog"
    assert not isolated_tool["counts"]["tool"]


@pytest.mark.asyncio
async def test_boundaries_reject_stale_context_entry_and_changed_fixture_schema(research: dict[str, Any]) -> None:
    """Downstream verifies source identity and exact fixture reads."""
    workflow = result(await run(research))
    missing = await run(research, scope="downstream", target="analysis")
    assert missing["code"] == "BOUNDARY_REQUIRED"
    mismatched = await run(research, scope="downstream", target="analysis", boundary=prior(workflow),
                           input={"query": "heat pumps"})
    assert mismatched["code"] == "BOUNDARY_REQUIRED"
    stale = await run(research, scope="downstream", target="analysis", boundary=prior(workflow),
                      context={"research": {"gather": {"system_prompt": "Different upstream."}}})
    assert stale["code"] == "STALE_BOUNDARY"
    stale_internal = await run(research, scope="prompt", target="research", call="synthesize",
                               boundary=prior(workflow),
                               context={"research": {"gather": {"system_prompt": "Different earlier call."}}})
    assert stale_internal["code"] == "STALE_BOUNDARY"
    gather = research["agents"][0]["calls"][0]["context"]
    tool = gather["tools"][0]
    changed = {**tool, "parameters": {**tool["parameters"], "title": "Changed schema identity"}}
    rejected = await run(research, context={"research": {"gather": {"tools": [changed]}}})
    assert rejected["code"] == "FIXTURE_MISS"
    unknown = result(await run(research, input={"query": "other topic"}))
    assert unknown["counts"]["fixture_read"] == 0


@pytest.mark.asyncio
async def test_all_dimensions_replace_context_in_an_ordered_transport(research: dict[str, Any]) -> None:
    """The eleven editable dimensions carry digests and influence inference or evidence."""
    edits = {
        "system_prompt": "Edited instructions.",
        "user_prompt": "Consider {{ entry.query }} and {{ upstream.research.finding }}.",
        "few_shot": [{"user": "example request", "assistant": "example answer"}],
        "rag": {
            "query": "storage", "top_k": 2,
            "chunks": [
                {"id": "storage", "document": "manual", "version": "v2", "text": "storage guidance"},
                {"id": "other", "document": "manual", "version": "v2", "text": "other"},
            ],
        },
        "memory": [{"key": "style", "version": "v1", "text": "Use active voice."}],
        "tools": [{"name": "test_tool", "description": "Editable description", "parameters": {"type": "object"}}],
        "history": [{"role": "user", "content": "prior message"}],
        "model": {"id": "compact", "temperature": 0.4, "max_output_tokens": 256},
        "upstream": {"research": {"finding": "replacement", "evidence": "synthetic"},
                     "source_review": "injected review"},
        "output_schema": {"type": "object", "required": ["analysis", "model"]},
        "context_window": {"max_tokens": 6000, "truncate": "reject"},
    }
    enhanced = result(await run(research, scope="prompt", target="analysis",
                                context={"analysis": {"analyze": edits}}))
    call = enhanced["calls"][0]
    assert set(call["provenance"]["dimensions"]) == set(edits)
    assert call["provenance"]["request_digest"] == digest(call["transport"])
    assert call["request"]["messages"] == call["transport"]["messages"]
    assert [message["role"] for message in call["transport"]["messages"]] == [
        "system", "user", "assistant", "user", "user", "user", "user", "user",
    ]
    assert call["transport"]["messages"][-1]["content"] == "Consider battery storage and replacement."
    assert call["transport"]["options"]["temperature"] == 0.4
    assert call["transport"]["format"] == edits["output_schema"]
    assert call["transport"]["tools"][0]["function"] == edits["tools"][0]
    assert call["response"]["observed_model"] == "offline-compact:1"
    assert call["provenance"]["retrieval"]["candidates"][0]["id"] == "storage"
    assert any(read["substituted"] for read in call["provenance"]["reads"])

    edits["memory"][0]["text"] *= 1000
    edits["context_window"] = {"max_tokens": 1600, "drop_order": ["memory", "rag"]}
    truncated = result(await run(research, scope="prompt", target="analysis",
                                 context={"analysis": {"analyze": edits}}))
    assert truncated["calls"][0]["provenance"]["dropped"][0]["dimension"] == "memory"
    edits["context_window"]["truncate"] = "reject"
    assert (await run(research, scope="prompt", target="analysis",
                      context={"analysis": {"analyze": edits}}))["code"] == "CONTEXT_LIMIT"


@pytest.mark.asyncio
async def test_batch_and_unrelated_translation_workflow() -> None:
    """A second domain uses the same planner, engine and worker artifact."""
    workflow = {
        "id": "translation", "entry_schema": {"type": "object", "required": ["word"]},
        "models": {"offline": {"provider": "offline", "name": "translation-fixture"}},
        "output_agent": "formatting",
        "agents": [
            {"id": "lexicon", "calls": [
                {"id": "find", "context": {"user_prompt": "{{ entry.word }}", "model": {"id": "offline"}},
                 "offline_output": "bonjour"},
            ]},
            {"id": "formatting", "depends_on": ["lexicon"], "calls": [
                {"id": "label", "context": {"user_prompt": "{{ upstream.lexicon }}", "model": {"id": "offline"}},
                 "offline_output": "fr: {{ context.user_prompt }}"},
            ]},
        ],
    }
    response = await dispatch({
        "op": "batch", "workflow": workflow, "runs": [
            {"input": {"word": "hello"}, "probe": True}, {"input": {"word": "hello"}}, {"input": {}},
        ],
    })
    planned, executed, invalid = result(response)["results"]
    assert result(planned)["estimated_calls"] == 2
    assert result(executed)["output"] == "fr: bonjour"
    assert invalid["code"] == "ENTRY_SCHEMA"


def test_worker_stream_and_graph_import_boundary(research: dict[str, Any]) -> None:
    """Prompt execution never imports the workflow engine, even in a fresh process."""
    payload = {"op": "execute", "workflow": research, "input": {"query": "battery storage"},
               "scope": "prompt", "target": "research"}
    code = """import sys
from contextplay.runtime.worker import main
exit_code = main()
assert 'contextplay.runtime.graph' not in sys.modules
assert 'langgraph.graph' not in sys.modules
raise SystemExit(exit_code)
"""
    process = subprocess.run([sys.executable, "-c", code], input=json.dumps(payload), text=True,
                             capture_output=True, check=True, timeout=5)
    assert result(json.loads(process.stdout))["counts"]["model"] == 1


@pytest.mark.asyncio
async def test_bad_schemas_models_and_overrides_fail_closed(research: dict[str, Any]) -> None:
    """Unknown override targets and externally resolved schemas are rejected before inference."""
    unknown = await dispatch({"op": "validate", "workflow": research,
                              "context": {"analysis": {"missing": {"system_prompt": "blocked"}}}})
    assert unknown["code"] == "UNKNOWN_TARGET"
    remote_schema = await dispatch({"op": "validate", "workflow": research,
                                    "context": {"analysis": {"analyze": {
                                        "output_schema": {"$ref": "https://example.invalid/schema"},
                                    }}}})
    assert remote_schema["code"] == "INVALID_SCHEMA"
    local = await run(research, scope="prompt", target="research",
                      context={"research": {"gather": {"model": {"id": "local"}}}})
    assert local["code"] == "PROVIDER_DISABLED"
    research["models"]["local"]["endpoint"] = "https://example.invalid/api/chat"
    assert (await dispatch({"op": "validate", "workflow": research}))["code"] == "INVALID_INPUT"


@pytest.mark.asyncio
async def test_temporary_upstream_values_are_distinct_from_pinned_evidence(research: dict[str, Any]) -> None:
    """One-shot inputs are complete, schema-checked and explicitly attributed."""
    direct = {
        "research": {"finding": "Direct finding", "evidence": "Direct evidence"},
        "source_review": "Direct limitations",
    }
    query = {"scope": "prompt", "target": "analysis", "direct_upstream": direct}
    candidate = result(await run(research, **query))
    assert candidate["calls"][0]["provenance"]["upstream"] == {
        "research": "direct_input", "source_review": "direct_input",
    }
    assert "Direct finding" in candidate["output"]["analysis"]
    incomplete = await run(research, **{**query, "direct_upstream": {"research": direct["research"]}})
    assert incomplete["code"] == "INVALID_UPSTREAM"
    invalid = await run(research, **{**query, "direct_upstream": {**direct, "research": "wrong"}})
    assert invalid["code"] == "UPSTREAM_SCHEMA"
    forbidden = await run(research, direct_upstream=direct)
    assert forbidden["code"] == "INVALID_SCOPE"
    later = await run(research, **query, call="verify")
    assert later["code"] == "INVALID_SCOPE"

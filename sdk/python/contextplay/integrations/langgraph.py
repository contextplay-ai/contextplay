"""Discover native LangGraph declarations and explicitly bind safe replay ports."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from copy import deepcopy
from typing import Any
from uuid import uuid4

from langgraph.config import get_config
from langgraph.runtime import get_runtime

from ..runtime.spec import Workflow
from .core import Observer, capabilities, label


def discover(port: Any, workflow_id: str) -> dict[str, Any]:
    """Inspect the public compiled graph without executing application nodes."""
    graph = port.get_graph()
    nodes = [{"id": key, "path": [key]} for key in graph.nodes if key not in {"__start__", "__end__"}]
    edges = [{"from": edge.source, "to": edge.target, "conditional": edge.conditional}
             for edge in graph.edges if edge.source not in {"__start__", "__end__"}
             and edge.target not in {"__start__", "__end__"}]
    return {"format": 1, "workflow_id": workflow_id, "adapter": "langgraph", "declared_graph": True,
            "nodes": nodes, "edges": edges, "capabilities": capabilities("langgraph"),
            "coverage": {"model_calls": "requires_instrumented_provider", "nested_tasks": "unverified"}}


def bind_manifest(port: Any, manifest: dict[str, Any]) -> dict[str, Any]:
    """Verify explicit replay declarations against a native graph before registration."""
    validated = Workflow.model_validate(manifest)
    exported = discover(port, validated.id)
    declared = {(edge["from"], edge["to"]) for edge in exported["edges"]}
    portable = {(dependency, agent.id) for agent in validated.agents for dependency in agent.depends_on}
    if {node["id"] for node in exported["nodes"]} != set(validated.agent_map()):
        raise ValueError("registered agent IDs must match the declared native graph")
    if declared != portable or any(edge["conditional"] for edge in exported["edges"]):
        raise ValueError("portable replay requires explicit matching unconditional graph edges")
    return deepcopy(manifest)


def capture_node(
    observer: Observer, name: str, function: Callable[[Any], Awaitable[Any]],
) -> Callable[[Any], Awaitable[Any]]:
    """Wrap an explicitly registered asynchronous node and attach runtime ancestry."""
    async def invoke(state: Any) -> Any:
        config = get_config()
        metadata = config.get("metadata", {})
        run = get_runtime()
        execution = getattr(run, "execution_info", None)
        scope = config.get("configurable", {})
        checkpoint = getattr(execution, "checkpoint_id", None) or scope.get("checkpoint_id")
        task = getattr(execution, "task_id", None) or metadata.get("langgraph_checkpoint_ns")
        thread_id = getattr(execution, "thread_id", None) or scope.get("thread_id")
        if observer.current_run() and not observer.current():
            thread_id = observer.current_run()
        with observer.observed("langgraph", "task", name, run_id=label(thread_id), task_id=label(task),
                               checkpoint_id=label(checkpoint)):
            return await function(state)

    return invoke


async def fork_checkpoint(port: Any, config: dict[str, Any]) -> tuple[dict[str, Any], Any]:
    """Copy approved inspectable state to a new root thread without writing the original."""
    snapshot = await port.aget_state(config)
    source = snapshot.config.get("configurable", {})
    if not source.get("checkpoint_id") or snapshot.next or snapshot.interrupts:
        raise ValueError("fork requires an existing completed checkpoint")
    new_config = {"configurable": {"thread_id": f"contextplay-fork-{uuid4()}"}}
    updated = await port.aupdate_state(new_config, deepcopy(snapshot.values))
    return updated, await port.aget_state(updated)


async def run_node(function: Callable[[Any], Awaitable[Any]], approved_state: Any) -> Any:
    """Execute an explicitly supplied node entry against disposable input."""
    return await function(deepcopy(approved_state))

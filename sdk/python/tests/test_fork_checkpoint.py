"""Verify checkpoint continuity through the locked LangGraph checkpointer API."""

from __future__ import annotations

import json
import operator
from typing import Annotated, Any, TypedDict

import pytest
import rfc8785
from langgraph.graph import START, StateGraph
from langgraph.types import Command, Send, interrupt

from contextplay.integrations.fork_checkpoint import ForkMemorySaver, dump_checkpoint, load_checkpoint


class Trial(TypedDict):
    """State whose reducer would expose duplicate sibling writes."""

    labels: Annotated[list[str], operator.add]


@pytest.mark.asyncio
async def test_checkpoint_preserves_pending_siblings_and_fanout() -> None:
    """A completed send and sibling must never rerun when the other child pauses."""
    called: list[str] = []

    def distribute(state: Trial) -> list[Send]:
        return [Send("worker", {"name": s}) for s in ("second", "first", "blocked")]

    def worker(state: dict[str, str]) -> Trial:
        name = state["name"]
        called.append(name)
        if name == "blocked":
            name = interrupt({"name": name})
        return {"labels": [name]}

    def compile_graph(saver: ForkMemorySaver) -> Any:
        return StateGraph(Trial).add_node(worker).add_conditional_edges(START, distribute, ["worker"]).compile(checkpointer=saver)

    source = ForkMemorySaver()
    config = {"configurable": {"thread_id": "fork-test"}}
    graph = compile_graph(source)
    await graph.ainvoke({"labels": ["root"]}, config)
    before = await graph.aget_state(config)
    assert before.interrupts
    payload = json.loads(rfc8785.dumps(await dump_checkpoint(source, "fork-test")))
    await source.adelete_thread("fork-test")
    restored = ForkMemorySaver()
    await load_checkpoint(restored, "fork-test", payload)
    fresh = compile_graph(restored)
    assert (await fresh.aget_state(config)).interrupts == before.interrupts
    done = await fresh.ainvoke(Command(resume="accepted"), config)
    assert done == {"labels": ["root", "second", "first", "accepted"]}
    assert called.count("first") == called.count("second") == 1
    assert called.count("blocked") == 2


@pytest.mark.asyncio
async def test_checkpoint_keeps_reserved_user_keys_inert_and_rejects_mismatch() -> None:
    """No type inference from application keys or fallback to object deserialization."""
    saver = ForkMemorySaver()
    config = {"configurable": {"thread_id": "thread"}}
    target = ForkMemorySaver()

    def gate(state: Trial) -> Trial:
        return {"labels": [interrupt({"action": "review"})]}

    graph = StateGraph(Trial).add_node(gate).add_edge(START, "gate").compile(checkpointer=saver)
    original = [{"type": "interrupt", "args": ["fake"], "__class__": "send", "val": 1.0}]
    await graph.ainvoke({"labels": original}, config)
    packet = await dump_checkpoint(saver, "thread")
    with pytest.raises(ValueError):
        await load_checkpoint(target, "unrelated", packet)
    with pytest.raises(ValueError):
        await load_checkpoint(target, "thread", packet | {"format": "unsupported"})
    with pytest.raises(ValueError):
        await load_checkpoint(target, "thread", packet | {"rows": [*packet["rows"], packet["rows"][0]]})
    assert not list(target.list(None))
    await load_checkpoint(target, "thread", json.loads(rfc8785.dumps(packet)))
    current = await target.aget_tuple(config)
    assert current is not None
    labels = current.checkpoint["channel_values"]["labels"]
    assert labels == original and type(labels[0]["val"]) is float
    with pytest.raises(ValueError):
        await load_checkpoint(target, "thread", packet)
    assert await dump_checkpoint(target, "thread") == packet


@pytest.mark.asyncio
async def test_conversation_state_retains_parts_and_tool_linkage() -> None:
    """Preserve message roles, ordered content parts, tool identity and response metadata."""
    from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
    from langgraph.graph import MessagesState

    def propose(state: MessagesState) -> dict[str, Any]:
        return {"messages": [
            AIMessage(content="", id="a", response_metadata={"provider": "offline"},
                      tool_calls=[{"name": "lookup", "args": {"query": "wind"}, "id": "ref", "type": "tool_call"}]),
            ToolMessage(content="synthetic", id="t", tool_call_id="ref", artifact={"revision": 2}),
        ]}

    def confirm(state: MessagesState) -> dict[str, Any]:
        return {"messages": [AIMessage(content=interrupt({"confirm": True}), id="approved")]}

    def build(checkpointer: ForkMemorySaver) -> Any:
        return (
            StateGraph(MessagesState).add_node(propose).add_node(confirm)
            .add_edge(START, "propose").add_edge("propose", "confirm").compile(checkpointer=checkpointer)
        )

    config = {"configurable": {"thread_id": "native-messages"}}
    source = ForkMemorySaver()
    graph = build(source)
    await graph.ainvoke({"messages": [
        SystemMessage(content="Approved synthetic exercise.", id="s"),
        HumanMessage(content=[{"type": "text", "text": "Label"},
                              {"type": "image_url", "image_url": {"url": "fixture:one"}},
                              {"type": "text", "text": "caption"}], id="h"),
    ]}, config)
    before = (await graph.aget_state(config)).values["messages"]
    target = ForkMemorySaver()
    packet = await dump_checkpoint(source, "native-messages")
    await load_checkpoint(target, "native-messages", json.loads(rfc8785.dumps(packet)))
    done = await build(target).ainvoke(Command(resume="checked"), config)
    assert done["messages"][:-1] == before
    assert [message.id for message in done["messages"]] == ["s", "h", "a", "t", "approved"]
    assert done["messages"][2].tool_calls[0]["id"] == done["messages"][3].tool_call_id == "ref"

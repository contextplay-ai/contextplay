"""Delegate to a research subgraph and write from its result in a separate node."""

import asyncio

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph

from contextplay.integrations.langgraph import capture_node, fork_checkpoint
from examples.langgraph.prompt import State
from examples.langgraph.tools import lookup_node
from examples.shared import Lesson


def run(lesson: Lesson) -> str:
    """Execute on a fresh thread. Fork completed state for a preview without rerunning tools."""
    async def read(state: State) -> State:
        return {"text": await lookup_node(lesson, state["text"])}

    async def verify(state: State) -> State:
        return {"text": lesson.invoke("research", state["text"])}

    async def write(state: State) -> State:
        return {"text": lesson.invoke("answer", state["text"])}

    child = StateGraph(State)
    child.add_node("catalog", capture_node(lesson.observer, "catalog", read))
    child.add_node("verify", capture_node(lesson.observer, "verify", verify))
    child.add_edge(START, "catalog")
    child.add_edge("catalog", "verify")
    child.add_edge("verify", END)

    parent = StateGraph(State)
    parent.add_node("researcher", child.compile())
    parent.add_node("writer", capture_node(lesson.observer, "writer", write))
    parent.add_edge(START, "researcher")
    parent.add_edge("researcher", "writer")
    parent.add_edge("writer", END)
    port = parent.compile(checkpointer=InMemorySaver())

    async def preview() -> str:
        thread = {"configurable": {"thread_id": lesson.run_id}}
        await port.ainvoke({"text": lesson.exhibit}, thread)
        _, copy = await fork_checkpoint(port, thread)
        return lesson.stage(copy.values["text"])

    return asyncio.run(preview())

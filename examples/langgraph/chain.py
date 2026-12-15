"""Verify topology without running a node, then execute both bindings."""

import asyncio

from langgraph.graph import END, START, StateGraph

from contextplay.integrations.langgraph import capture_node, discover
from examples.langgraph.prompt import State
from examples.shared import Lesson


def run(lesson: Lesson) -> str:
    """Discover the research-to-writer edge on a compiled native graph."""
    async def research(state: State) -> State:
        return {"text": lesson.invoke("research", state["text"])}

    async def answer(state: State) -> State:
        return {"text": lesson.invoke("answer", state["text"])}

    graph = StateGraph(State)
    graph.add_node("researcher", capture_node(lesson.observer, "researcher", research))
    graph.add_node("writer", capture_node(lesson.observer, "writer", answer))
    graph.add_edge(START, "researcher")
    graph.add_edge("researcher", "writer")
    graph.add_edge("writer", END)
    port = graph.compile()
    if discover(port, "museum")["edges"] != [{"from": "researcher", "to": "writer", "conditional": False}]:
        raise ValueError("Unexpected handoff")
    return asyncio.run(port.ainvoke({"text": lesson.fact}))["text"]

"""Wrap a single application node with ContextPlay before compiling."""

import asyncio

from langgraph.graph import END, START, StateGraph
from typing_extensions import TypedDict

from contextplay.integrations.langgraph import capture_node
from examples.shared import Lesson


class State(TypedDict):
    """The plain-text handoff shared by the graph nodes."""

    text: str


def run(lesson: Lesson) -> str:
    """Call the observed writer once."""
    async def answer(state: State) -> State:
        return {"text": lesson.invoke("answer", state["text"])}

    graph = StateGraph(State)
    graph.add_node("writer", capture_node(lesson.observer, "writer", answer))
    graph.add_edge(START, "writer")
    graph.add_edge("writer", END)
    result = asyncio.run(graph.compile().ainvoke({"text": lesson.fact}))
    return result["text"]

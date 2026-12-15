"""Use a LangGraph ToolNode to run a structured lookup, then observe the writer."""

import asyncio

from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.graph import END, START, StateGraph
from langgraph.prebuilt import ToolNode

from contextplay.integrations.langgraph import capture_node
from examples.langgraph.prompt import State
from examples.shared import Lesson


async def lookup_node(lesson: Lesson, exhibit: str) -> str:
    """Send a synthetic tool request through the real native tool dispatcher."""
    @tool
    def lookup(exhibit: str) -> str:
        """Find opening information for one museum exhibit."""
        with lesson.observer.observed("langgraph", "tool", "lookup"):
            return lesson.lookup(exhibit)

    request = AIMessage(content="", tool_calls=[
        {"name": "lookup", "args": {"exhibit": exhibit}, "id": "catalog-read"}
    ])
    reply = await ToolNode([lookup], handle_tool_errors=False).ainvoke({"messages": [request]})
    message = reply["messages"][-1]
    if not isinstance(message, ToolMessage) or message.tool_call_id != "catalog-read":
        raise ValueError("Mismatched tool result")
    return message.text


def run(lesson: Lesson) -> str:
    """Route the tool's actual return value into the edited prompt."""
    async def read(state: State) -> State:
        return {"text": await lookup_node(lesson, state["text"])}

    async def answer(state: State) -> State:
        return {"text": lesson.invoke("answer", state["text"])}

    graph = StateGraph(State)
    graph.add_node("read", capture_node(lesson.observer, "read", read))
    graph.add_node("writer", capture_node(lesson.observer, "writer", answer))
    graph.add_edge(START, "read")
    graph.add_edge("read", "writer")
    graph.add_edge("writer", END)
    return asyncio.run(graph.compile().ainvoke({"text": lesson.exhibit}))["text"]

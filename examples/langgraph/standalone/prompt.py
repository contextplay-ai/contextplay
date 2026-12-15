"""Draft a reminder for the North Pier low-tide survey."""

import logging

from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langgraph.graph import END, START, MessagesState, StateGraph
from langsmith import tracing_context


def run() -> str:
    """Run one model node and return the reminder."""
    model = FakeListChatModel(responses=["Check the tide board before opening North Pier."])

    def draft(state: MessagesState) -> MessagesState:
        return {"messages": [model.invoke(state["messages"])]}

    graph = StateGraph(MessagesState)
    graph.add_node("draft", draft)
    graph.add_edge(START, "draft")
    graph.add_edge("draft", END)
    answer = graph.compile().invoke({"messages": [("user", "Draft a reminder for North Pier.")]})
    return answer["messages"][-1].text


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    with tracing_context(enabled=False):
        logging.info("%s", run())

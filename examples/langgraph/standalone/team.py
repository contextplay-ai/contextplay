"""Hand the tide tool result from the survey agent to the dispatch agent."""

import logging
from typing import Any

from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode, tools_condition
from langsmith import tracing_context


@tool
def read_tide_board(station: str) -> str:
    """Read the locally supplied low-tide time for a survey station."""
    return {"North Pier": "low tide at 06:40"}[station]


class SurveyModel(FakeMessagesListChatModel):
    """Request a native tool call, then phrase the reading returned by the tool."""

    dispatch: bool = False

    def bind_tools(self, tools: Any, **kwargs: Any) -> "SurveyModel":
        """Accept the tool bindings for this fixed offline scenario."""
        return self

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        latest = messages[-1]
        if self.dispatch:
            answer = AIMessage(content=f"Field dispatch for North Pier: {latest.text}.")
            return ChatResult(generations=[ChatGeneration(message=answer)])
        if isinstance(latest, ToolMessage):
            answer = AIMessage(content=f"North Pier: {latest.text}.")
        else:
            answer = AIMessage(content="", tool_calls=[{
                "name": "read_tide_board", "args": {"station": "North Pier"}, "id": "reading",
            }])
        return ChatResult(generations=[ChatGeneration(message=answer)])


def run() -> str:
    """Let the survey node request a tool and route its result through the graph."""
    model = SurveyModel(responses=[]).bind_tools([read_tide_board])

    def survey(state: MessagesState) -> MessagesState:
        return {"messages": [model.invoke(state["messages"])]}

    dispatch_model = SurveyModel(responses=[], dispatch=True)

    def dispatch(state: MessagesState) -> MessagesState:
        reading = next(message.text for message in state["messages"] if isinstance(message, ToolMessage))
        return {"messages": [dispatch_model.invoke([("user", reading)])]}

    graph = StateGraph(MessagesState)
    graph.add_node("survey", survey)
    graph.add_node("tools", ToolNode([read_tide_board]))
    graph.add_edge(START, "survey")
    graph.add_node("dispatch", dispatch)
    graph.add_conditional_edges("survey", tools_condition, {"tools": "tools", END: "dispatch"})
    graph.add_edge("dispatch", END)
    graph.add_edge("tools", "survey")
    result = graph.compile().invoke({"messages": [("user", "Check the tide at North Pier.")]})
    return result["messages"][-1].text


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    with tracing_context(enabled=False):
        logging.info("%s", run())

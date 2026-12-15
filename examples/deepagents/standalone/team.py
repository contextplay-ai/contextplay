"""Hand the tide tool result from the survey agent to the dispatch agent."""

import logging
from typing import Any

from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import tool
from deepagents import create_deep_agent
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
    """Run the survey agent with its native tool loop."""
    survey = create_deep_agent(model=SurveyModel(responses=[]), tools=[read_tide_board])
    result = survey.invoke({"messages": [("user", "Check the tide at North Pier.")]})
    reading = next(message.text for message in result["messages"] if isinstance(message, ToolMessage))
    dispatch = create_deep_agent(model=SurveyModel(responses=[], dispatch=True))
    result = dispatch.invoke({"messages": [("user", reading)]})
    return result["messages"][-1].text


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    with tracing_context(enabled=False):
        logging.info("%s", run())

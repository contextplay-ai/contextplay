"""Deterministic native chat model used by the LangChain and Deep Agents tracks."""

from collections.abc import Callable, Sequence
from typing import Any
from uuid import uuid4

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import BaseTool, tool
from pydantic import Field

from examples.shared import Lesson


class LocalChat(BaseChatModel):
    """Model port that makes explicit tool requests and consumes their actual results."""

    reply: Callable[[BaseMessage], AIMessage] = Field(exclude=True)

    @property
    def _llm_type(self) -> str:
        return "museum-offline"

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> "LocalChat":
        """Keep the fixed offline policy while the framework dispatches the registered tools."""
        return self

    def _generate(self, messages: list[BaseMessage], stop: list[str] | None = None,
                  run_manager: Any = None, **kwargs: Any) -> ChatResult:
        message = self.reply(messages[-1])
        return ChatResult(generations=[ChatGeneration(message=message)])


def writer(lesson: Lesson, step: str = "answer") -> LocalChat:
    """Send the final input to the Experiment binding selected by the application."""
    return LocalChat(reply=lambda msg: AIMessage(content=lesson.invoke(step, msg.text)))


def use_tool(lesson: Lesson, name: str, arguments: dict[str, str], step: str = "answer") -> LocalChat:
    """Request one native tool on the first turn. Require its result on the second."""
    def reply(last: BaseMessage) -> AIMessage:
        if isinstance(last, ToolMessage):
            if last.name != name or last.status != "success":
                raise ValueError("Expected a successful reply from the selected tool")
            return AIMessage(content=lesson.invoke(step, last.text))
        return AIMessage(content="", tool_calls=[{"name": name, "args": arguments, "id": str(uuid4())}])

    return LocalChat(reply=reply)


def catalog_tool(lesson: Lesson) -> BaseTool:
    """Attach the current run's lookup port as the sole catalog tool."""
    @tool
    def lookup(exhibit: str) -> str:
        """Read the opening time and room for an exhibit."""
        return lesson.lookup(exhibit)

    return lookup

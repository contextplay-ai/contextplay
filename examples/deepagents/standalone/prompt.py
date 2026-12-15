"""Draft a reminder for the North Pier low-tide survey."""

import logging
from typing import Any

from langchain_core.language_models.fake_chat_models import FakeListChatModel
from deepagents import create_deep_agent
from langsmith import tracing_context


class ReminderModel(FakeListChatModel):
    """Return the fixture response with Deep Agents' default tools bound."""

    def bind_tools(self, tools: Any, **kwargs: Any) -> "ReminderModel":
        """Accept tool bindings without requesting any tool calls."""
        return self


def run() -> str:
    """Ask a deep agent to draft a reminder."""
    model = ReminderModel(responses=["Check the tide board before opening North Pier."])
    agent = create_deep_agent(model=model, system_prompt="Draft concise field reminders.")
    answer = agent.invoke({"messages": [("user", "Draft a reminder for North Pier.")]})
    return answer["messages"][-1].text


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    with tracing_context(enabled=False):
        logging.info("%s", run())

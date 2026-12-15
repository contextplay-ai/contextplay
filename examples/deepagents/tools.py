"""Observe a lookup and identify the approved, synthetic source revision."""

from deepagents import create_deep_agent
from langchain_core.tools import tool

from contextplay import digest
from contextplay.integrations.deepagents import approved_read
from contextplay.integrations.langchain import CaptureMiddleware
from examples.chat import use_tool
from examples.shared import Lesson


def run(lesson: Lesson) -> str:
    """Emit source metadata only when the tool successfully reads the exhibit."""
    @tool
    def lookup(exhibit: str) -> str:
        """Look up a public exhibit from this demonstration's local fixture."""
        fact = lesson.lookup(exhibit)
        approved_read(lesson.observer, "museum", digest(fact), "memory")
        return fact

    agent = create_deep_agent(
        model=use_tool(lesson, "lookup", {"exhibit": lesson.exhibit}),
        tools=[lookup],
        middleware=[CaptureMiddleware(lesson.observer, name="guide", framework="deepagents")],
    )
    result = agent.invoke({"messages": [{"role": "user", "content": lesson.exhibit}]})
    return result["messages"][-1].text

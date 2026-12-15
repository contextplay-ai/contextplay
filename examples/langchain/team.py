"""Use one agent as a tool, with catalog access limited to the researcher."""

from langchain.agents import create_agent
from langchain_core.tools import tool

from contextplay.integrations.langchain import CaptureMiddleware
from examples.chat import catalog_tool, use_tool
from examples.shared import Lesson


def run(lesson: Lesson) -> str:
    """Observe the delegation, child lookup and final response separately."""
    @tool
    def research(exhibit: str) -> str:
        """Ask the catalog specialist to verify the opening information."""
        child = create_agent(
            model=use_tool(lesson, "lookup", {"exhibit": exhibit}, step="research"),
            tools=[catalog_tool(lesson)],
            middleware=[CaptureMiddleware(lesson.observer, name="researcher")],
        )
        result = child.invoke({"messages": [{"role": "user", "content": exhibit}]})
        return result["messages"][-1].text

    parent = create_agent(
        model=use_tool(lesson, "research", {"exhibit": lesson.exhibit}),
        tools=[research],
        middleware=[CaptureMiddleware(lesson.observer, name="writer")],
    )
    result = parent.invoke({"messages": [{"role": "user", "content": lesson.exhibit}]})
    return lesson.stage(result["messages"][-1].text)

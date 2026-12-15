"""Allow an observed model turn to select a real native tool."""

from langchain.agents import create_agent

from contextplay.integrations.langchain import CaptureMiddleware
from examples.chat import catalog_tool, use_tool
from examples.shared import Lesson


def run(lesson: Lesson) -> str:
    """LangChain runs lookup and sends its ToolMessage back to the model."""
    agent = create_agent(
        model=use_tool(lesson, "lookup", {"exhibit": lesson.exhibit}),
        tools=[catalog_tool(lesson)],
        middleware=[CaptureMiddleware(lesson.observer, name="guide")],
    )
    result = agent.invoke({"messages": [{"role": "user", "content": lesson.exhibit}]})
    return result["messages"][-1].text

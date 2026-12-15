"""Install ContextPlay middleware directly on a Deep Agent."""

from deepagents import create_deep_agent

from contextplay.integrations.langchain import CaptureMiddleware
from examples.chat import writer
from examples.shared import Lesson


def run(lesson: Lesson) -> str:
    """Answer once without requesting any built-in harness tool."""
    agent = create_deep_agent(
        model=writer(lesson),
        middleware=[CaptureMiddleware(lesson.observer, name="writer", framework="deepagents")],
    )
    return agent.invoke({"messages": [{"role": "user", "content": lesson.fact}]})["messages"][-1].text

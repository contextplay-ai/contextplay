"""Observe one native LangChain agent model invocation."""

from langchain.agents import create_agent

from contextplay.integrations.langchain import CaptureMiddleware
from examples.chat import writer
from examples.shared import Lesson


def run(lesson: Lesson) -> str:
    """A single model response with ContextPlay installed as middleware."""
    agent = create_agent(model=writer(lesson), middleware=[CaptureMiddleware(lesson.observer, name="writer")])
    result = agent.invoke({"messages": [{"role": "user", "content": lesson.fact}]})
    return result["messages"][-1].text

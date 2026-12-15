"""Compose two observed agents with a narrow handoff through a Runnable pipeline."""

from langchain.agents import create_agent
from langchain_core.messages import HumanMessage
from langchain_core.runnables import RunnableLambda

from contextplay.integrations.langchain import CaptureMiddleware
from examples.chat import writer
from examples.shared import Lesson


def run(lesson: Lesson) -> str:
    """Only the returned research text crosses into the writer's messages."""
    research = create_agent(model=writer(lesson, "research"),
                            middleware=[CaptureMiddleware(lesson.observer, name="researcher")])
    answer = create_agent(model=writer(lesson), middleware=[CaptureMiddleware(lesson.observer, name="writer")])
    handoff = RunnableLambda(lambda state: {"messages": [HumanMessage(content=state["messages"][-1].text)]})
    result = (research | handoff | answer).invoke({"messages": [HumanMessage(content=lesson.fact)]})
    return result["messages"][-1].text

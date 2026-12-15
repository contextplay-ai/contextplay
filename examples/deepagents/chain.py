"""Build independent Deep Agents and explicitly pass only verified evidence."""

from deepagents import create_deep_agent

from contextplay.integrations.langchain import CaptureMiddleware
from examples.chat import writer
from examples.shared import Lesson


def run(lesson: Lesson) -> str:
    """Run two fresh harnesses without sharing their message histories."""
    evidence = lesson.fact
    for step in ("research", "answer"):
        agent = create_deep_agent(
            model=writer(lesson, step),
            middleware=[CaptureMiddleware(lesson.observer, name=step, framework="deepagents")],
        )
        result = agent.invoke({"messages": [{"role": "user", "content": evidence}]})
        evidence = result["messages"][-1].text
    return evidence

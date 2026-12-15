"""Pass research to an ADK writer through native session state."""

from __future__ import annotations

import asyncio

from google.adk.agents import SequentialAgent

from examples.shared import Lesson

from .prompt import _agent, _execute


def run(lesson: Lesson) -> str:
    """Run research and answer turns in sequence."""
    researcher = _agent(lesson, "researcher", "research", "user", output_key="research")
    writer = _agent(lesson, "writer", "answer", "research")
    workflow = SequentialAgent(name="exhibit_chain", sub_agents=[researcher, writer])
    return asyncio.run(_execute(lesson, workflow, lesson.fact))

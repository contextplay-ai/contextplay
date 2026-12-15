"""Use an ADK function tool before answering from its result."""

from __future__ import annotations

import asyncio

from examples.shared import Lesson

from .prompt import _agent, _execute


def run(lesson: Lesson) -> str:
    """Request a native lookup and pass its result to the answer step."""
    agent = _agent(lesson, "writer", "answer", "tool")
    return asyncio.run(_execute(lesson, agent, lesson.exhibit))

"""Coordinate an ADK researcher, writer, and deterministic staging agent."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator

from google.adk.agents import BaseAgent, InvocationContext, SequentialAgent
from google.adk.events import Event
from google.genai import types

from examples.shared import Lesson

from .prompt import _agent, _execute


class _StageAnswer(BaseAgent):
    """Consume the writer's state and stage one message in the lesson."""

    lesson: Lesson

    async def _run_async_impl(self, ctx: InvocationContext) -> AsyncGenerator[Event, None]:
        answer = ctx.session.state.get("answer")
        if not isinstance(answer, str):
            raise ValueError("ADK did not supply the writer's answer")
        staged = self.lesson.stage(answer)
        yield Event(
            invocation_id=ctx.invocation_id,
            author=self.name,
            content=types.Content(role="model", parts=[types.Part(text=staged)]),
        )


def run(lesson: Lesson) -> str:
    """Run lookup, research, writing, and in-memory staging in order."""
    researcher = _agent(lesson, "researcher", "research", "tool", output_key="research")
    writer = _agent(lesson, "writer", "answer", "research", output_key="answer")
    stager = _StageAnswer(name="stager", lesson=lesson)
    workflow = SequentialAgent(name="exhibit_team", sub_agents=[researcher, writer, stager])
    return asyncio.run(_execute(lesson, workflow, lesson.exhibit))

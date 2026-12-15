"""One ADK model call backed by the offline ContextPlay experiment."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from typing import Literal

from google.adk.agents import BaseAgent, LlmAgent
from google.adk.models import BaseLlm, LlmRequest, LlmResponse
from google.adk.runners import InMemoryRunner
from google.genai import types

from contextplay.integrations.google_adk import Callbacks
from examples.shared import Lesson


class _OfflineModel(BaseLlm):
    """Translate ADK model requests into calls to the lesson's offline model port."""

    lesson: Lesson
    step: Literal["research", "answer"]
    source: Literal["user", "research", "tool"]

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        """Return a native function call or invoke the registered comparison step."""
        if self.source == "tool":
            fact = self._tool_fact(llm_request)
            if fact is None:
                exhibit = self._user_input(llm_request)
                yield LlmResponse(
                    content=types.Content(
                        role="model",
                        parts=[types.Part.from_function_call(name="lookup", args={"exhibit": exhibit})],
                    )
                )
                return
            inputs = fact
        elif self.source == "research":
            instruction = llm_request.config.system_instruction if llm_request.config else None
            prefix = "Write from the researcher output:\n<research>\n"
            if not isinstance(instruction, str) or not instruction.startswith(prefix):
                raise ValueError("ADK did not supply the research output")
            inputs, fence, _ = instruction.removeprefix(prefix).rpartition("\n</research>")
            if not fence:
                raise ValueError("ADK did not supply a complete research output")
        else:
            inputs = self._user_input(llm_request)
        result = self.lesson.invoke(self.step, inputs)
        yield LlmResponse(content=types.Content(role="model", parts=[types.Part(text=result)]))

    @staticmethod
    def _user_input(request: LlmRequest) -> str:
        for content in reversed(request.contents):
            if content.role == "user":
                for part in content.parts or ():
                    if part.text is not None:
                        return part.text
        raise ValueError("ADK did not supply a user message")

    @staticmethod
    def _tool_fact(request: LlmRequest) -> str | None:
        for content in reversed(request.contents):
            for part in content.parts or ():
                response = part.function_response
                if response and response.name == "lookup":
                    fact = (response.response or {}).get("fact")
                    if not isinstance(fact, str):
                        raise ValueError("ADK lookup did not return a fact")
                    return fact
        return None


def _agent(
    lesson: Lesson,
    name: str,
    step: Literal["research", "answer"],
    source: Literal["user", "research", "tool"],
    *,
    output_key: str | None = None,
) -> LlmAgent:
    callbacks = Callbacks(lesson.observer)
    agent = LlmAgent(
        name=name,
        model=_OfflineModel(model="contextplay-offline", lesson=lesson, step=step, source=source),
        instruction=(
            "Write from the researcher output:\n<research>\n{research}\n</research>"
            if source == "research"
            else "Use the supplied exhibit information."
        ),
        output_key=output_key,
        before_model_callback=callbacks.before_model_callback,
        after_model_callback=callbacks.after_model_callback,
        on_model_error_callback=callbacks.on_model_error_callback,
        before_tool_callback=callbacks.before_tool_callback,
        after_tool_callback=callbacks.after_tool_callback,
    )
    if source == "tool":
        def lookup(exhibit: str) -> dict[str, str]:
            """Look up the exhibit's opening time and location in the offline fixture."""
            return {"fact": lesson.lookup(exhibit)}

        agent.tools = [lookup]
    return agent


async def _execute(lesson: Lesson, agent: BaseAgent, message: str) -> str:
    callbacks = Callbacks(lesson.observer)
    runner = InMemoryRunner(agent=agent, app_name="contextplay_example")
    session = await runner.session_service.create_session(app_name=runner.app_name, user_id="learner")
    stream = runner.run_async(
        user_id="learner",
        session_id=session.id,
        invocation_id=lesson.run_id,
        new_message=types.Content(role="user", parts=[types.Part(text=message)]),
    )
    result = None
    async for event in callbacks.observe_events(stream, session_id=session.id):
        if event.is_final_response() and event.content:
            text = "".join(part.text or "" for part in event.content.parts or ())
            if text:
                result = text
    if result is None:
        raise ValueError("ADK did not emit a final text response")
    return result


def run(lesson: Lesson) -> str:
    """Answer from the fixture with one native ADK model turn."""
    agent = _agent(lesson, "writer", "answer", "user")
    return asyncio.run(_execute(lesson, agent, lesson.fact))

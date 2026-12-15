"""Local transport and task helpers for the native CrewAI lessons."""

from __future__ import annotations

import json
import re
from typing import Any, Literal, Iterator
from contextlib import contextmanager

import httpx
from crewai import Agent, Crew, Task
from crewai.llms.providers.openai.completion import OpenAICompletion
from crewai.tools import tool
from openai import OpenAI

from contextplay.integrations.crewai import Listener, listen
from examples.shared import Lesson

Step = Literal["research", "answer"]


def _line(pattern: str, text: str) -> str:
    match = re.search(pattern, text, re.MULTILINE)
    if not match or not match.group(1).strip():
        raise ValueError("CrewAI did not supply the expected lesson input")
    return match.group(1).strip()


def _message(lesson: Lesson, request: dict[str, Any]) -> dict[str, Any]:
    """Respond to the exact task, context or tool result in the native request."""
    messages = request["messages"]
    text = "\n".join(message["content"] for message in messages if isinstance(message.get("content"), str))
    step = _line(r"\[lesson-step:(research|answer)\]", text)
    if "[lesson-lookup]" in text:
        results = [
            message["content"] for message in messages
            if message["role"] == "tool" and isinstance(message.get("content"), str)
        ]
        if not results:
            exhibit = _line(r"^Fixture exhibit: ([^\n]+)$", text)
            return {"role": "assistant", "content": None, "tool_calls": [{
                "id": "lesson-lookup-1", "type": "function",
                "function": {"name": "lookup", "arguments": json.dumps({"exhibit": exhibit})},
            }]}
        inputs = results[-1]
    elif "[lesson-context]" in text:
        inputs = _line(r"^This is the context you're working with:\n([^\n]+)$", text)
    else:
        inputs = _line(r"^Fixture fact: ([^\n]+)$", text)
    return {"role": "assistant", "content": lesson.invoke(step, inputs)}


@contextmanager
def offline_model(lesson: Lesson) -> Iterator[OpenAICompletion]:
    """Keep the in-process transport open for exactly one crew."""
    def respond(raw: httpx.Request) -> httpx.Response:
        if raw.url.host != "fixture.invalid" or raw.url.path != "/v1/chat/completions":
            raise ValueError("Unexpected lesson provider destination")
        request = json.loads(raw.content)
        message = _message(lesson, request)
        return httpx.Response(200, json={
            "id": "lesson-completion", "object": "chat.completion", "created": 0,
            "model": request["model"],
            "choices": [{
                "index": 0, "finish_reason": "tool_calls" if "tool_calls" in message else "stop",
                "message": message,
            }],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
        })

    transport = httpx.MockTransport(respond)
    with httpx.Client(transport=transport) as session:
        class FixtureCompletion(OpenAICompletion):
            """Use CrewAI's native tool-capable model adapter over a local transport."""

            def _build_sync_client(self) -> OpenAI:
                return OpenAI(**self._get_client_params(), http_client=session)

        model = FixtureCompletion(
            model="gpt-4o-mini", base_url="https://fixture.invalid/v1", api_key="synthetic",
            temperature=0, max_retries=0,
        )

        yield model


def guide(model: OpenAICompletion, role: str) -> Agent:
    """Give a single role a bounded number of tool turns."""
    return Agent(
        role=role, goal="Use only approved museum information",
        backstory="You help visitors find the right exhibit.", llm=model,
        allow_delegation=False, max_iter=4, max_retry_limit=0,
    )


def task(lesson: Lesson, step: Step, agent: Agent, predecessor: Task | None = None,
         *, use_lookup: bool = False) -> Task:
    """Teach three input sources, namely a fact, prior task context or a tool result."""
    @tool("lookup")
    def lookup(exhibit: str) -> str:
        """Read the opening hours and hall for one configured museum exhibit."""
        return lesson.lookup(exhibit)

    if use_lookup:
        source = "[lesson-lookup]\nFixture exhibit: {exhibit}"
    elif predecessor is not None:
        source = "[lesson-context]"
    else:
        source = "Fixture fact: {fact}"
    return Task(
        name=step, description=f"[lesson-step:{step}]\n{source}",
        expected_output="One line using the approved exhibit fact.",
        agent=agent, context=[predecessor] if predecessor else None,
        tools=[lookup] if use_lookup else [],
    )


def kickoff(lesson: Lesson, model: OpenAICompletion, agents: list[Agent], tasks: list[Task]) -> str:
    """Register this crew with ContextPlay for the duration of its native run."""
    crew = Crew(
        agents=agents, tasks=tasks, memory=False, cache=False, tracing=False,
        planning=False, stream=False, share_crew=False, verbose=False,
    )
    listener = Listener(lesson.observer, lesson.run_id, [crew, *tasks, *agents, model])
    with listen(listener):
        answer_text = crew.kickoff(inputs={"exhibit": lesson.exhibit, "fact": lesson.fact}).raw
    return answer_text

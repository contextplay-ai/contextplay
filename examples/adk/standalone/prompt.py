"""Turn a repair request into a purchase note."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
import logging

from google.adk.agents import LlmAgent
from google.adk.models import BaseLlm, LlmRequest, LlmResponse
from google.adk.runners import InMemoryRunner
from google.genai import types


def user_text(request: LlmRequest) -> str:
    """Read the submitted text from the ADK conversation."""
    for content in request.contents:
        if content.role == "user":
            for part in content.parts or ():
                if part.text:
                    return part.text
    raise ValueError("The workflow requires a text input.")


class OfflineModel(BaseLlm):
    """Respond deterministically to the same requests an ADK model receives."""

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False,
    ) -> AsyncGenerator[LlmResponse, None]:
        """Read the request and emit one native ADK response."""
        answer = "Order note: " + user_text(llm_request)
        yield LlmResponse(content=types.Content(role="model", parts=[types.Part(text=answer)]))


async def execute() -> str:
    """Run a fresh in-memory ADK session."""
    agent = LlmAgent(
        name="writer", model=OfflineModel(model="offline-repair-model"),
        instruction="Write a concise purchase note.",
    )
    runner = InMemoryRunner(agent=agent, app_name="repair_orders")
    session = await runner.session_service.create_session(app_name=runner.app_name, user_id="buyer")
    message = types.Content(role="user", parts=[types.Part(text="Gasket kit GX-42 is needed Friday.")])
    answer = ""
    async for event in runner.run_async(user_id="buyer", session_id=session.id, new_message=message):
        if event.author == "writer" and event.is_final_response() and event.content:
            text = "".join(part.text or "" for part in event.content.parts or ())
            if text:
                answer = text
    if not answer:
        raise RuntimeError("The writer did not return a final answer.")
    return answer


def run() -> str:
    """Run the native ADK workflow with its local model."""
    return asyncio.run(execute())


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.info("%s", run())

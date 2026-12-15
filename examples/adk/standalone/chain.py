"""Extract repair order quantities and turn them into a dispatch note."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
import logging

from google.adk.agents import LlmAgent, SequentialAgent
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


def extract(entry: str) -> str:
    """Turn a repair order for two parts into a reservation request."""
    part, _, quantity = entry.partition(": ")
    if not part or quantity != "2":
        raise ValueError("This example expects a part and quantity of two.")
    return f"Reserve two {part} units."


def write(text: str, instruction: str = "Dispatch note") -> str:
    """Label the extracted reservation with the requested note heading."""
    return f"{instruction}: {text}"


class OfflineModel(BaseLlm):
    """Respond deterministically to the same requests an ADK model receives."""

    stage: str

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False,
    ) -> AsyncGenerator[LlmResponse, None]:
        """Read the request and emit one native ADK response."""
        if self.stage == "extract":
            answer = extract(user_text(llm_request))
        else:
            config = llm_request.config
            instruction = config.system_instruction if config else None
            if not isinstance(instruction, str) or not instruction.startswith("Draft from: <draft>"):
                raise ValueError("The previous agent did not supply a draft.")
            source, marker, _ = instruction.removeprefix("Draft from: <draft>").partition("</draft>")
            if not marker or not source:
                raise ValueError("The draft is empty or incomplete.")
            answer = write(source)
        yield LlmResponse(content=types.Content(role="model", parts=[types.Part(text=answer)]))


async def execute(entry: str) -> str:
    """Run a fresh in-memory ADK session."""
    extractor = LlmAgent(
        name="extractor", model=OfflineModel(model="offline-repair-model", stage="extract"),
        instruction="Extract the part name and quantity.", output_key="draft",
    )
    writer = LlmAgent(
        name="writer", model=OfflineModel(model="offline-repair-model", stage="write"),
        instruction="Draft from: <draft>{draft}</draft>",
    )
    agent = SequentialAgent(name="repair_chain", sub_agents=[extractor, writer])
    runner = InMemoryRunner(agent=agent, app_name="repair_orders")
    session = await runner.session_service.create_session(app_name=runner.app_name, user_id="buyer")
    message = types.Content(role="user", parts=[types.Part(text=entry)])
    answer = ""
    async for event in runner.run_async(user_id="buyer", session_id=session.id, new_message=message):
        if event.author == "writer" and event.is_final_response() and event.content:
            text = "".join(part.text or "" for part in event.content.parts or ())
            if text:
                answer = text
    if not answer:
        raise RuntimeError("The writer did not return a final answer.")
    return answer


def run(entry: str = "Gasket kit GX-42: 2") -> str:
    """Run the native ADK workflow with its local model."""
    return asyncio.run(execute(entry))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.info("%s", run())

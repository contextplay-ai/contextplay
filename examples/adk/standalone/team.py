"""Pass a researcher's supplier findings to a purchasing writer."""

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


def lookup_supplier(sku: str) -> dict[str, str]:
    """Read local inventory and the next dispatch day for a replacement part."""
    if sku != "GX-42":
        raise ValueError(f"Unknown part {sku!r}")
    return {"stock": f"Cedar Parts has 7 {sku} kits and ships Thursday."}


class OfflineModel(BaseLlm):
    """Respond deterministically to the same requests an ADK model receives."""

    stage: str

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False,
    ) -> AsyncGenerator[LlmResponse, None]:
        """Read the request and emit one native ADK response."""
        if self.stage == "lookup":
            for content in reversed(llm_request.contents):
                for part in content.parts or ():
                    result = part.function_response
                    if result and result.name == "lookup_supplier":
                        fact = (result.response or {}).get("stock")
                        if isinstance(fact, str):
                            yield LlmResponse(content=types.Content(
                                role="model", parts=[types.Part(text=fact)],
                            ))
                            return
            yield LlmResponse(content=types.Content(role="model", parts=[
                types.Part.from_function_call(name="lookup_supplier", args={"sku": user_text(llm_request)}),
            ]))
            return
        else:
            config = llm_request.config
            instruction = config.system_instruction if config else None
            if not isinstance(instruction, str) or not instruction.startswith("Draft from: <draft>"):
                raise ValueError("The previous agent did not supply a draft.")
            source, marker, _ = instruction.removeprefix("Draft from: <draft>").partition("</draft>")
            if not marker or not source:
                raise ValueError("The draft is empty or incomplete.")
            answer = "Buyer brief: " + source + " Reserve two kits today."
        yield LlmResponse(content=types.Content(role="model", parts=[types.Part(text=answer)]))


async def execute() -> str:
    """Run a fresh in-memory ADK session."""
    researcher = LlmAgent(
        name="researcher", model=OfflineModel(model="offline-repair-model", stage="lookup"),
        instruction="Look up the current supplier stock.", output_key="draft", tools=[lookup_supplier],
    )
    writer = LlmAgent(
        name="writer", model=OfflineModel(model="offline-repair-model", stage="write"),
        instruction="Draft from: <draft>{draft}</draft>",
    )
    agent = SequentialAgent(name="repair_team", sub_agents=[researcher, writer])
    runner = InMemoryRunner(agent=agent, app_name="repair_orders")
    session = await runner.session_service.create_session(app_name=runner.app_name, user_id="buyer")
    message = types.Content(role="user", parts=[types.Part(text="GX-42")])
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

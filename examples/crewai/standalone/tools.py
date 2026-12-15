"""Use a local supplier lookup to prepare a stock note."""

from __future__ import annotations

import logging
import os
import json
import re
from typing import Any

if __name__ == "__main__":
    # CrewAI reads its telemetry opt-out before the application creates a crew.
    os.environ["CREWAI_DISABLE_TELEMETRY"] = "true"
    os.environ["CREWAI_TRACING_ENABLED"] = "false"

from crewai import Agent, BaseLLM, Crew, Process, Task
from crewai.tools import tool


@tool("lookup_supplier")
def lookup_supplier(sku: str) -> str:
    """Read local inventory and the next dispatch day for a replacement part."""
    if sku != "GX-42":
        raise ValueError(f"Unknown part {sku!r}")
    return f"Cedar Parts has 7 {sku} kits and ships Thursday."


class OfflineModel(BaseLLM):
    """Answer the task from its actual CrewAI message history."""

    def call(self, messages: str | list[dict[str, Any]], **kwargs: Any) -> str:
        """Return a deterministic answer or request a tool through CrewAI."""
        text = messages if isinstance(messages, str) else "\n".join(
            item["content"] for item in messages if isinstance(item.get("content"), str)
        )
        result = re.search(r"^Observation: (Cedar Parts .+)$", text, re.MULTILINE)
        if result:
            return "Final Answer: " + "Stock note: " + result[1]
        sku = re.search(r"^Part SKU: (.+)$", text, re.MULTILINE)
        if not sku:
            raise ValueError("The task requires a part SKU.")
        arguments = json.dumps({"sku": sku[1]})
        return f"Thought: Look up the part.\nAction: lookup_supplier\nAction Input: {arguments}"


def run() -> str:
    """Run the native CrewAI workflow with its local model."""
    model = OfflineModel(model="offline-repair-model")
    writer = Agent(
        role="Writer", goal="Write concise repair shop purchase notes", backstory="You order spare parts.",
        llm=model, allow_delegation=False, max_iter=4, max_retry_limit=0,
    )
    write = Task(
        name="write", description="Check local supplier stock.\nPart SKU: {sku}",
        expected_output="A one-line purchasing note.", agent=writer, tools=[lookup_supplier],
    )
    crew = Crew(
        agents=[writer], tasks=[write], process=Process.sequential, tracing=False,
        verbose=False, cache=False, memory=False, planning=False, share_crew=False,
    )
    return crew.kickoff(inputs={"sku": "GX-42"}).raw


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.info("%s", run())

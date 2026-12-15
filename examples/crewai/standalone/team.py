"""Pass a researcher's supplier findings to a purchasing writer."""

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
        if "[Research]" in text:
            result = re.search(r"^Observation: (Cedar Parts .+)$", text, re.MULTILINE)
            if result:
                return "Final Answer: " + result[1]
            sku = re.search(r"^Part SKU: (.+)$", text, re.MULTILINE)
            if not sku:
                raise ValueError("The task requires a part SKU.")
            arguments = json.dumps({"sku": sku[1]})
            return f"Thought: Look up the part.\nAction: lookup_supplier\nAction Input: {arguments}"
        fact = re.search(r"^Cedar Parts .+$", text, re.MULTILINE)
        if not fact:
            raise ValueError("CrewAI did not pass the supplier research to the writer.")
        return "Final Answer: Buyer brief: " + fact[0] + " Reserve two kits today."


def run() -> str:
    """Run the native CrewAI workflow with its local model."""
    model = OfflineModel(model="offline-repair-model")
    writer = Agent(
        role="Writer", goal="Write concise repair shop purchase notes", backstory="You order spare parts.",
        llm=model, allow_delegation=False, max_iter=4, max_retry_limit=0,
    )
    researcher = Agent(
        role="Researcher", goal="Check current supplier stock", backstory="You source parts for a repair shop.",
        llm=model, allow_delegation=False, max_iter=4, max_retry_limit=0,
    )
    research = Task(
        name="research", description="[Research] Check local supplier stock.\nPart SKU: {sku}",
        expected_output="One concise finding.", agent=researcher, tools=[lookup_supplier],
    )
    write = Task(
        name="write", description="[Write] Draft a note from the preceding task.",
        expected_output="A one-line purchasing note.", agent=writer, context=[research],
    )
    crew = Crew(
        agents=[researcher, writer], tasks=[research, write], process=Process.sequential, tracing=False,
        verbose=False, cache=False, memory=False, planning=False, share_crew=False,
    )
    return crew.kickoff(inputs={"sku": "GX-42"}).raw


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.info("%s", run())

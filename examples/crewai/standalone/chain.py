"""Extract repair order quantities and turn them into a dispatch note."""

from __future__ import annotations

import logging
import os
import re
from typing import Any

if __name__ == "__main__":
    # CrewAI reads its telemetry opt-out before the application creates a crew.
    os.environ["CREWAI_DISABLE_TELEMETRY"] = "true"
    os.environ["CREWAI_TRACING_ENABLED"] = "false"

from crewai import Agent, BaseLLM, Crew, Process, Task


def extract(entry: str) -> str:
    """Turn a repair order for two parts into a reservation request."""
    part, _, quantity = entry.partition(": ")
    if not part or quantity != "2":
        raise ValueError("This example expects a part and quantity of two.")
    return f"Reserve two {part} units."


def write(text: str, instruction: str = "Dispatch note") -> str:
    """Label the extracted reservation with the requested note heading."""
    return f"{instruction}: {text}"


class OfflineModel(BaseLLM):
    """Answer the task from its actual CrewAI message history."""

    def call(self, messages: str | list[dict[str, Any]], **kwargs: Any) -> str:
        """Return a deterministic answer through CrewAI."""
        text = messages if isinstance(messages, str) else "\n".join(
            item["content"] for item in messages if isinstance(item.get("content"), str)
        )
        if "[Extract]" in text:
            entry = re.search(r"^Repair order: ([^\n]+)$", text, re.MULTILINE)
            if not entry:
                raise ValueError("The extraction task requires a repair order.")
            return f"Final Answer: {extract(entry[1])}"
        draft = re.search(r"^This is the context you're working with:\n([^\n]+)$", text, re.MULTILINE)
        if not draft:
            raise ValueError("CrewAI did not pass the extraction to the writer.")
        return f"Final Answer: {write(draft[1])}"


def run(entry: str = "Gasket kit GX-42: 2") -> str:
    """Run the native CrewAI workflow with its local model."""
    model = OfflineModel(model="offline-repair-model")
    writer = Agent(
        role="Writer", goal="Write concise repair shop purchase notes", backstory="You order spare parts.",
        llm=model, allow_delegation=False, max_iter=4, max_retry_limit=0,
    )
    extractor = Agent(
        role="Extractor", goal="Identify the part and quantity", backstory="You source parts for a repair shop.",
        llm=model, allow_delegation=False, max_iter=4, max_retry_limit=0,
    )
    extract_task = Task(
        name="extract", description="[Extract] Identify the part and quantity.\nRepair order: {order}",
        expected_output="One concise finding.", agent=extractor,
    )
    write_task = Task(
        name="write", description="[Write] Draft a note from the preceding task.",
        expected_output="A one-line purchasing note.", agent=writer, context=[extract_task],
    )
    crew = Crew(
        agents=[extractor, writer], tasks=[extract_task, write_task], process=Process.sequential, tracing=False,
        verbose=False, cache=False, memory=False, planning=False, share_crew=False,
    )
    return crew.kickoff(inputs={"order": entry}).raw


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.info("%s", run())

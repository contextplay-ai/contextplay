"""CrewAI museum guide · tools."""

from examples.crewai.native import guide, kickoff, offline_model, task
from examples.shared import Lesson


def run(lesson: Lesson) -> str:
    """Give one task access to the local catalog tool."""
    with offline_model(lesson) as model:
        writer = guide(model, "Museum writer")
        answer = task(lesson, "answer", writer, use_lookup=True)
        return kickoff(lesson, model, [writer], [answer])

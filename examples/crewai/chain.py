"""CrewAI museum guide · chain."""

from examples.crewai.native import guide, kickoff, offline_model, task
from examples.shared import Lesson


def run(lesson: Lesson) -> str:
    """Pass a research task to the writer as native task context."""
    with offline_model(lesson) as model:
        writer = guide(model, "Museum writer")
        research = task(lesson, "research", writer)
        answer = task(lesson, "answer", writer, predecessor=research)
        return kickoff(lesson, model, [writer], [research, answer])

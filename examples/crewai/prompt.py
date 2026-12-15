"""CrewAI museum guide · prompt."""

from examples.crewai.native import guide, kickoff, offline_model, task
from examples.shared import Lesson


def run(lesson: Lesson) -> str:
    """Answer one question in a single CrewAI task."""
    with offline_model(lesson) as model:
        writer = guide(model, "Museum writer")
        answer = task(lesson, "answer", writer)
        return kickoff(lesson, model, [writer], [answer])

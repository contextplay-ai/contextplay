"""CrewAI museum guide · team."""

from examples.crewai.native import guide, kickoff, offline_model, task
from examples.shared import Lesson


def run(lesson: Lesson) -> str:
    """Limit catalog access to the researcher and preview the writer’s answer."""
    with offline_model(lesson) as model:
        writer = guide(model, "Museum writer")
        researcher = guide(model, "Museum researcher")
        research = task(lesson, "research", researcher, use_lookup=True)
        answer = task(lesson, "answer", writer, predecessor=research)
        result = kickoff(lesson, model, [researcher, writer], [research, answer])
        return lesson.stage(result)

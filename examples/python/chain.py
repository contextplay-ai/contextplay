"""Use the first inference as the authorized input to the second."""

from examples.shared import Lesson


def run(lesson: Lesson) -> str:
    """Observe two named steps in one run."""
    with lesson.observer.observed("python", "model", "research"):
        evidence = lesson.invoke("research", lesson.fact)
    with lesson.observer.observed("python", "model", "answer"):
        return lesson.invoke("answer", evidence)

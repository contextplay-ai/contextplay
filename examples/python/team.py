"""Explicit local orchestration, with an in-memory outbox as the final consumer."""

from examples.shared import Lesson


def research(lesson: Lesson, exhibit: str) -> str:
    """Restrict catalog access to the research role."""
    with lesson.observer.observed("python", "agent", "researcher"):
        with lesson.observer.observed("python", "tool", "lookup"):
            found = lesson.lookup(exhibit)
        return lesson.invoke("research", found)


def run(lesson: Lesson) -> str:
    """Give the writer only the returned evidence and preview its message."""
    evidence = research(lesson, lesson.exhibit)
    with lesson.observer.observed("python", "agent", "writer"):
        answer = lesson.invoke("answer", evidence)
    return lesson.stage(answer)

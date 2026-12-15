"""Start with the smallest possible application binding."""

from examples.shared import Lesson


def run(lesson: Lesson) -> str:
    """Use the single editable answer step without an agent or a tool."""
    with lesson.observer.observed("python", "model", "answer"):
        return lesson.invoke("answer", lesson.fact)

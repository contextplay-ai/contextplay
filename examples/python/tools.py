"""Allow exactly one catalog read, then answer from the returned evidence."""

from examples.shared import Lesson


def run(lesson: Lesson) -> str:
    """Correlate the read with its caller through the observer context."""
    with lesson.observer.observed("python", "agent", "visitor_desk"):
        with lesson.observer.observed("python", "tool", "lookup"):
            found = lesson.lookup(lesson.exhibit)
        return lesson.invoke("answer", found)

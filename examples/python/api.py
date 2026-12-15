"""Plain Python launcher. Try python -m examples.python.api team --compare."""

from typing import Any

from examples.runner import application, main


def create_app() -> Any:
    """Serve this track locally with the optional Uvicorn factory command."""
    return application("python")


if __name__ == "__main__":
    main("python")

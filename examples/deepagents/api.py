"""Deep Agents launcher. Try python -m examples.deepagents.api team --compare."""

from typing import Any

from examples.runner import application, main


def create_app() -> Any:
    """Serve this track locally with the optional Uvicorn factory command."""
    return application("deepagents")


if __name__ == "__main__":
    main("deepagents")

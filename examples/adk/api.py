"""Google ADK launcher. Try python -m examples.adk.api team --compare."""

from typing import Any

from examples.runner import application, main


def create_app() -> Any:
    """Serve this track locally with the optional Uvicorn factory command."""
    return application("adk")


if __name__ == "__main__":
    main("adk")

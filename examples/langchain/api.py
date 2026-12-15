"""LangChain launcher. Try python -m examples.langchain.api team --compare."""

from typing import Any

from examples.runner import application, main


def create_app() -> Any:
    """Serve this track locally with the optional Uvicorn factory command."""
    return application("langchain")


if __name__ == "__main__":
    main("langchain")

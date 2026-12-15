"""Delegate through the native task tool and instrument the child before construction."""

from deepagents import create_deep_agent

from contextplay.integrations.deepagents import instrument
from contextplay.integrations.langchain import CaptureMiddleware
from examples.chat import catalog_tool, use_tool
from examples.shared import Lesson


def run(lesson: Lesson) -> str:
    """Reject missing child coverage and give the parent only the child result."""
    children, report = instrument(lesson.observer, [{
        "name": "researcher",
        "description": "Check the museum catalog for one exhibit.",
        "system_prompt": "Use lookup once, then return the catalog fact.",
        "tools": [catalog_tool(lesson)],
        "model": use_tool(lesson, "lookup", {"exhibit": lesson.exhibit}, step="research"),
    }])
    if report["children"][0]["coverage"] != "child_middleware":
        raise ValueError("Researcher is missing observation middleware")
    parent = create_deep_agent(
        model=use_tool(lesson, "task", {"subagent_type": "researcher", "description": lesson.exhibit}),
        subagents=children,
        middleware=[CaptureMiddleware(lesson.observer, name="writer", framework="deepagents")],
    )
    result = parent.invoke({"messages": [{"role": "user", "content": lesson.exhibit}]})
    return lesson.stage(result["messages"][-1].text)

"""Explicit middleware installation and coverage for Deep Agents child declarations."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .core import Observer, capabilities, label
from .langchain import CaptureMiddleware


def instrument(
    observer: Observer, children: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Install distinct middleware on declarative children and report compiled gaps."""
    configured = []
    coverage = []
    names = set()
    for child in children:
        name = label(child.get("name"))
        if name is None or name in names:
            raise ValueError("each Deep Agents child must have a distinct stable name")
        names.add(name)
        copy = dict(child)
        mode = "missing_child_middleware"
        if "runnable" not in child:
            middleware = list(child.get("middleware", ()))
            if not any(isinstance(item, CaptureMiddleware) for item in middleware):
                middleware.insert(0, CaptureMiddleware(observer, name=name, framework="deepagents"))
            copy["middleware"] = middleware
            mode = "child_middleware"
        coverage.append({"name": name, "coverage": mode})
        configured.append(copy)
    return configured, {"capabilities": capabilities("deepagents"), "children": coverage}


def approved_read(observer: Observer, source: str, version: str, kind: str) -> None:
    """Record an explicitly approved file or memory version without capturing content."""
    if kind not in {"file", "memory"} or not label(source) or not label(version):
        raise ValueError("approved read requires a safe identity, version and supported kind")
    span = observer.new("read", kind)
    observer.emit(span, "deepagents", "framework_hook", "complete", source=source, native_event_id=version)

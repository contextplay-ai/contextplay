"""Execute the registered offline slide application in an isolated native graph."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from collections.abc import Callable
from copy import deepcopy
from random import uniform
from typing import Any, Literal, TypedDict

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from .render import BINDING, Request, SlidesBundle, Sources, digest, render, scripted

LOG = logging.getLogger(__name__)
MAX_INPUT = 1_048_576
MAX_TITLE_VISITS = 8


class RetryablePreDispatchError(ValueError):
    """A local provider transient failure with positive evidence of no dispatch."""


class Entry(BaseModel):
    """Application input with optional test controls for routing and revisits."""

    model_config = ConfigDict(strict=True, extra="forbid")
    brief: str = Field(min_length=1, max_length=512)
    audience: str = Field(min_length=1, max_length=128)
    skip_title: bool = False
    title_visits: int = Field(default=1, ge=1, le=MAX_TITLE_VISITS)


class Job(BaseModel):
    """Versioned worker envelope admitted by the Rust execution host."""

    model_config = ConfigDict(strict=True, extra="forbid")
    format: Literal[1]
    run_id: str = Field(min_length=1)
    release: str = Field(pattern=r"^[0-9a-f]{64}$")
    effective: str = Field(pattern=r"^[0-9a-f]{64}$")
    target: Literal["slides/title#title.instruction"]
    scope: Literal["workflow", "node", "branch"]
    bundle: SlidesBundle
    baseline_bundle: SlidesBundle
    target_visit: int | None = Field(default=None, ge=1, le=MAX_TITLE_VISITS)
    max_attempts: int = Field(default=1, ge=1, le=3)
    layout_limit: int = Field(default=36, ge=1)
    entry: Entry | None = None
    inputs: Sources | None = None

    @model_validator(mode="after")
    def validate_boundary(self) -> Job:
        """Reject an envelope lacking the scope-specific input."""
        if self.scope == "workflow":
            if self.entry is None or self.inputs is not None:
                raise ValueError("workflow requires fresh entry input")
            Sources(topic=self.entry.brief.split(":", 1)[0], audience=self.entry.audience)
        else:
            if self.inputs is None or self.entry is not None:
                raise ValueError("pre-node inputs required")
            if self.target_visit is not None:
                raise ValueError("select a visit only in workflow scope")
        return self


class Call(TypedDict):
    """One attempt sharing a rendered request and causal identity with its visit."""

    step: str
    path: str
    turn: int
    visit: int
    attempt: int
    targeted: bool
    status: Literal["complete", "error"]
    dispatch: Literal["dispatched", "not_dispatched"]
    release: str
    inputs: dict[str, str]
    request: Request
    response: str | None


class State(TypedDict, total=False):
    """Private graph state for a single run arm."""

    brief: str
    topic: str
    audience: str
    title: str
    visits: int
    trace: list[str]
    calls: list[Call]
    result: dict[str, Any]


async def execute(
    job: Job, provider: Callable[[str, Request], str] = scripted,
) -> dict[str, Any]:
    """Run a fresh workflow or reconstruct the selected title boundary."""
    recipes = job.bundle.model_dump()
    baseline = job.baseline_bundle.model_dump()
    if job.effective != digest(recipes) or job.release != digest(baseline):
        raise ValueError("bundle digest mismatch")
    entry = job.entry

    async def invoke(step: Literal["outline", "title"], inputs: dict[str, str], state: State) -> State:
        title_step = step == "title"
        visit = state["visits"] + 1 if title_step else 1
        targeted = title_step and (job.target_visit is None or job.target_visit == visit)
        request = render(step, (recipes if targeted else baseline)[step], inputs)
        calls = state["calls"].copy()
        for attempt in range(1, job.max_attempts + 1):
            call = Call(
                step=step, path=BINDING if title_step else "slides/outline",
                visit=visit, turn=visit + int(title_step and job.scope == "workflow"),
                attempt=attempt, targeted=targeted, status="error", dispatch="not_dispatched",
                release=job.effective if targeted else job.release, inputs=inputs,
                request=request, response=None,
            )
            calls.append(call)
            try:
                response = provider(step, deepcopy(request))
            except RetryablePreDispatchError:
                if attempt == job.max_attempts:
                    raise
                await asyncio.sleep(uniform(0, 0.005 * 2 ** (attempt - 1)))
            else:
                call.update(status="complete", dispatch="dispatched", response=response)
                break
        updated: State = {
            "trace": [*state["trace"], step],
            "calls": calls,
        }
        if title_step:
            updated["title"] = response
            updated["visits"] = visit
        else:
            updated["topic"] = response
        return updated

    async def outline(state: State) -> State:
        return await invoke("outline", {"brief": state["brief"]}, state)

    async def title(state: State) -> State:
        return await invoke("title", {"topic": state["topic"], "audience": state["audience"]}, state)

    def outline_route(_state: State) -> Literal["title", "__end__"]:
        return END if entry and entry.skip_title else "title"

    def title_route(state: State) -> Literal["title", "layout"]:
        if job.scope == "workflow" and entry and state["visits"] < entry.title_visits:
            return "title"
        return "layout"

    def layout(state: State) -> State:
        text = state["title"]
        return {
            "trace": [*state["trace"], "layout"],
            "result": {
                "title": text, "characters": len(text),
                "layout": "single line" if len(text) <= job.layout_limit else "wrap",
            },
        }

    graph = StateGraph(State)
    graph.add_node("title", title)
    initial: State = {"trace": [], "calls": [], "visits": 0}
    if job.scope == "workflow":
        assert entry is not None
        initial.update(brief=entry.brief, audience=entry.audience)
        graph.add_node("outline", outline)
        graph.add_edge(START, "outline")
        graph.add_conditional_edges("outline", outline_route)
    else:
        assert job.inputs is not None
        initial.update(topic=job.inputs.topic, audience=job.inputs.audience)
        graph.add_edge(START, "title")
    if job.scope == "node":
        graph.add_edge("title", END)
    else:
        graph.add_node("layout", layout)
        graph.add_conditional_edges("title", title_route)
        graph.add_edge("layout", END)

    compiled = graph.compile(checkpointer=InMemorySaver())
    output = await compiled.ainvoke(initial, {"configurable": {"thread_id": job.run_id}, "recursion_limit": 16})
    calls = output["calls"]
    matching = [call for call in calls if call["targeted"]]
    visits = sum(call["dispatch"] == "dispatched" for call in matching)
    return {
        "status": "success" if visits else "target_not_reached", "visited": bool(visits), "visits": visits,
        "target_attempts": len(matching),
        "result": output.get("title") if job.scope == "node" else output.get("result"),
        "calls": calls, "trace": output["trace"],
        "counts": {"model": sum(call["dispatch"] == "dispatched" for call in calls),
                   "fixture_read": 0, "tool": 0, "write": 0},
    }


def main() -> int:
    """Read one bounded JSON document and emit one worker report."""
    try:
        payload = sys.stdin.buffer.read(MAX_INPUT + 1)
        if len(payload) > MAX_INPUT:
            raise ValueError("worker job exceeds size limit")
        report = asyncio.run(execute(Job.model_validate_json(payload)))
        sys.stdout.write(json.dumps(report, ensure_ascii=False) + "\n")
        return 0
    except ValidationError as error:
        LOG.error("invalid worker job fields: %s", [field["loc"] for field in error.errors()])
        return 2
    except ValueError as error:
        LOG.error("%s", error)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

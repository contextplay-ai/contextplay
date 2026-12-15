"""One synthetic museum, one editable binding and two independent execution paths."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from importlib import import_module
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from contextplay import Edit, Experiment, digest
from contextplay.integrations import InstrumentedClient, Observer

MODEL_ID = "museum-offline"
RENDERER_REVISION = "museum-v1"
TRACKS = ("python", "langgraph", "langchain", "deepagents", "adk", "crewai")
LESSONS = ("prompt", "chain", "tools", "team")
ROOT = Path(__file__).resolve().parent
Scope = Literal["prompt", "workflow"]


class Exhibit(BaseModel):
    """An approved, synthetic catalog entry and two versions of the answer prefix."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    exhibit: str = Field(min_length=1, max_length=60)
    room: str = Field(min_length=1, max_length=60)
    opening: str = Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    prefix: str = Field(max_length=80)
    draft: str = Field(max_length=80)

    @field_validator("exhibit", "room")
    @classmethod
    def single_line(cls, value: str) -> str:
        """Keep native task input on one line and separate from control markers."""
        if not value.isprintable() or value.strip() != value or "[lesson-" in value:
            raise ValueError("Use one trimmed line without reserved [lesson- markers")
        return value

    @property
    def fact(self) -> str:
        """Supply the same approved input before a first trace or through the catalog."""
        return f"{self.exhibit} opens at {self.opening} in {self.room}."


@dataclass
class Events:
    """A per-run metadata sink. No external exporter or recoverable capture."""

    rows: list[dict[str, Any]] = field(default_factory=list)

    def offer(self, event: dict[str, Any]) -> bool:
        """Record a framework or provider observation without logging prompt bodies."""
        self.rows.append(event)
        return True

    def matches(self, requests: list[tuple[str, str]]) -> bool:
        """Check the ordered terminal records of these sequential, single-attempt lessons."""
        records = [row for row in self.rows if row.get("kind") == "provider"]
        if not requests or len(records) != len(requests):
            return False
        seen: set[tuple[str, str]] = set()
        ids: set[str] = set()
        for row, (run, expected) in zip(records, requests, strict=True):
            event, invocation = row.get("id"), row.get("invocation_id")
            if not isinstance(event, str) or not event or not isinstance(invocation, str) or not invocation:
                return False
            if event in ids or (run, invocation) in seen or not (
                row.get("run_id") == run and
                row.get("framework") == "python" and row.get("boundary") == "client_request"
                and row.get("status") == "complete" and row.get("source") == MODEL_ID
                and type(row.get("attempt")) is int and row["attempt"] == 1
                and row.get("request_digest") == expected
            ):
                return False
            ids.add(event)
            seen.add((run, invocation))
        return True


@dataclass
class Lesson:
    """Application ports shared by the native workflows."""

    catalog: Exhibit
    observer: Observer
    invoke: Callable[[str, str], str]
    run_id: str = field(default_factory=lambda: str(uuid4()))
    reads: int = 0
    staged: list[str] = field(default_factory=list)

    @property
    def exhibit(self) -> str:
        """Return the selected exhibit."""
        return self.catalog.exhibit

    @property
    def fact(self) -> str:
        """Return the approved text used by the first two lessons."""
        return self.catalog.fact

    def lookup(self, exhibit: str) -> str:
        """Read a single explicitly allowed catalog record."""
        if exhibit != self.exhibit:
            raise ValueError("Unknown exhibit")
        self.reads += 1
        return self.fact

    def stage(self, answer: str) -> str:
        """Preview a message in this run only. No delivery client is installed."""
        self.staged.append(answer)
        return answer


class MuseumModel:
    """Predictable model substitute. The incoming request determines the entire result."""

    def generate(self, *, model: str, messages: list[dict[str, str]]) -> str:
        """Apply the requested prefix to the text actually received."""
        if model != MODEL_ID:
            raise ValueError("Only the offline model is available")
        return messages[0]["content"] + messages[1]["content"]


def render(step: str, recipe: dict[str, Any], inputs: str) -> dict[str, Any]:
    """Render only the selected binding. Never search and replace text in the input."""
    return {"model": MODEL_ID, "messages": [
        {"role": "system", "content": recipe["prefix"]},
        {"role": "user", "content": inputs},
    ]}


def execute(track: str, lesson: str, scope: Scope = "workflow", *, compare: bool = False,
            catalog: Exhibit | None = None, snapshot: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run one lesson. The isolated path never imports the framework or its tools."""
    if track not in TRACKS or lesson not in LESSONS:
        raise ValueError("Choose a listed framework and lesson")
    if scope == "workflow":
        from examples.startup import check

        # Check both requirements before even the baseline can invoke the model.
        check(track, lesson).require("workflow", "observe")
    config = catalog or Exhibit.model_validate(yaml.safe_load((ROOT / track / "config.yaml").read_text()))
    release = {"research": {"prefix": ""}, "answer": {"prefix": config.prefix}}
    events = Events()
    observer = Observer(events)
    model = InstrumentedClient(observer, MuseumModel(), provider=MODEL_ID)
    sessions: list[Lesson] = []
    run_ids: list[str] = []

    def infer(step: str, request: dict[str, Any]) -> str:
        if scope == "prompt":
            with observer.run() as run_id:
                run_ids.append(run_id)
                return model.generate(**request)
        return model.generate(**request)

    def workflow(entry: str, invoke: Callable[[str, str], str]) -> str:
        if entry != config.exhibit:
            raise ValueError("Entry does not match this catalog")
        native = import_module(f"examples.{track}.{lesson}")
        session = Lesson(config, observer, invoke)
        sessions.append(session)
        run_ids.append(session.run_id)
        with observer.run(session.run_id):
            return native.run(session)

    lab = Experiment(release, render, infer, workflow)
    draft = Edit("answer", "prefix", config.draft)
    selected = snapshot if snapshot is not None else {"step": "answer", "inputs": config.fact}
    arms = lab.run(scope, draft, entry=config.exhibit, snapshot=selected, compare=compare)
    if lab.release != release:
        raise RuntimeError("The experiment changed the release")

    # Experiment contains complete requests. Only expose the synthetic answer and
    # a digest of the selected request. Event paths teach which hooks really ran.
    results = {}
    requests: list[tuple[str, str]] = []
    for i, (arm, data) in enumerate(arms.items()):
        session = sessions[i] if scope == "workflow" else None
        requests.extend((run_ids[i], digest(call["request"])) for call in data["calls"])
        results[arm] = {
            "observations": dict(Counter(f'{e["framework"]}/{e["kind"]}' for e in events.rows
                                         if e.get("run_id") == run_ids[i])),
            "steps": [call["step"] for call in data["calls"]],
            "answer": data["result"],
            "answer_request": digest(data["calls"][-1]["request"]),
            "catalog_reads": session.reads if session else 0,
            "messages_staged": len(session.staged) if session else 0,
        }
    return {
        "track": track, "lesson": lesson, "scope": scope, "arms": results,
        "provider_evidence": "complete" if events.matches(requests) else "incomplete",
        "release": digest(lab.release),
        "observations": dict(Counter(f'{e["framework"]}/{e["kind"]}' for e in events.rows)),
        "paths": sorted({"/".join(e["path"]) for e in events.rows}),
    }

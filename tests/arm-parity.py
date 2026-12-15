"""Compare ordinary installed SDK arm reports with the shared golden Slides fixture."""

from __future__ import annotations

import json
import subprocess
import sys
from importlib.util import find_spec
from pathlib import Path
from typing import Any, Callable

import contextplay
from contextplay import Edit, Experiment, Request, digest, render
from contextplay.render import scripted

ROOT = Path(__file__).resolve().parent
Invoke = Callable[[str, dict[str, str]], str]


def workflow(entry: dict[str, Any], invoke: Invoke) -> dict[str, Any]:
    """Run two model calls and lay out the resulting title locally."""
    topic = invoke("outline", {"brief": entry["brief"]})
    if entry.get("skip_title"):
        return {"topic": topic}
    title = invoke("title", {"topic": topic, "audience": entry["audience"]})
    return {"title": title, "layout": "single line" if len(title) <= 40 else "wrap"}


def failures(fixture: dict[str, Any], entry: dict[str, Any], edit: Edit) -> list[dict[str, Any]]:
    """Exercise stale callbacks and the failure fence with exact provider counts."""
    reports = []
    for mode in ("success", "propagated", "caught"):
        dispatched: list[str] = []
        retained: list[Invoke] = []
        timeout = TimeoutError("synthetic title timeout")

        def infer(step: str, request: Request) -> str:
            dispatched.append(step)
            if step == "title" and mode != "success":
                raise timeout
            return scripted(step, request)

        def staged(inputs: dict[str, Any], invoke: Invoke) -> dict[str, Any]:
            retained.append(invoke)
            try:
                return workflow(inputs, invoke)
            except TimeoutError:
                if mode != "caught":
                    raise
                return {"discarded": True}

        experiment = Experiment(fixture["release"], render, infer, staged)
        try:
            result = experiment.run("workflow", edit, entry=entry, compare=mode != "success")
        except TimeoutError as error:
            assert mode != "success" and error is timeout
        else:
            assert mode == "success"
            assert len(result["candidate"]["calls"]) == 2
        assert dispatched == ["outline", "title"] and len(retained) == 1
        try:
            retained[0]("title", fixture["invocation"]["inputs"])
        except RuntimeError as error:
            assert "arm is closed" in str(error)
        else:
            raise AssertionError("retained invoke accepted")
        assert dispatched == ["outline", "title"]
        if mode == "success":
            assert len(result["candidate"]["calls"]) == 2
        reports.append({"mode": mode, "dispatched": dispatched, "closed": True})
    return reports


def shared_recipe() -> dict[str, Any]:
    """Verify a shared recipe object stays unchanged outside the edited binding."""
    recipe = {"instruction": "old"}
    bundle = {"outline": recipe, "title": recipe}

    def invoke_both(entry: str, invoke: Callable[[str, str], str]) -> list[str]:
        return [invoke("outline", entry), invoke("title", entry)]

    experiment = Experiment(bundle, lambda _, fields, __: fields["instruction"], lambda _, value: value, invoke_both)
    arms = experiment.run("workflow", Edit("title", "instruction", "new"), entry="topic", compare=True)
    assert arms["baseline"]["result"] == ["old", "old"]
    assert arms["candidate"]["result"] == ["old", "new"]
    assert arms["baseline"]["revision"] == digest({"outline": {"instruction": "old"}, "title": {"instruction": "old"}})
    assert arms["candidate"]["revision"] == digest({"outline": {"instruction": "old"}, "title": {"instruction": "new"}})
    assert experiment.release == bundle == {"outline": {"instruction": "old"}, "title": {"instruction": "old"}}
    return arms


def evidence(fixture: dict[str, Any]) -> dict[str, Any]:
    """Check both scope orders and return exact arm evidence for comparison."""
    snapshot = fixture["invocation"]
    edit = Edit("title", "instruction", fixture["candidate"]["title"]["instruction"])
    entry = {"brief": snapshot["inputs"]["topic"] + ": tutorial", "audience": snapshot["inputs"]["audience"]}
    assert digest(fixture["release"]) == snapshot["release"]
    assert digest(fixture["candidate"]) == fixture["candidate_revision"]
    assert digest(fixture["edge"]) == fixture["edge_digest"]
    outline_inputs = {"brief": entry["brief"]}
    outline_request = {"model": "offline", "messages": [
        {"role": "system", "content": fixture["release"]["outline"]["instruction"]},
        {"role": "user", "content": entry["brief"]},
    ]}
    suites = []
    for prompt_first in (True, False):
        for saved in (False, True):
            for compare in (False, True):
                experiment = Experiment(fixture["release"], render, scripted, workflow)
                chosen = snapshot if saved else {"step": "title", "inputs": snapshot["inputs"]}
                if prompt_first:
                    prompt = experiment.run("prompt", edit, snapshot=chosen, compare=compare)
                    full = experiment.run("workflow", edit, entry=entry, compare=compare)
                else:
                    full = experiment.run("workflow", edit, entry=entry, compare=compare)
                    prompt = experiment.run("prompt", edit, snapshot=chosen, compare=compare)
                skipped = experiment.run("workflow", edit, entry={**entry, "skip_title": True}, compare=compare)
                names = {"baseline", "candidate"} if compare else {"candidate"}
                assert set(prompt) == set(full) == set(skipped) == names
                assert experiment.release == fixture["release"]
                for name in names:
                    baseline = name == "baseline"
                    revision = snapshot["release"] if baseline else fixture["candidate_revision"]
                    request = snapshot["request"] if baseline else fixture["candidate_request"]
                    response = snapshot["response"] if baseline else (
                        snapshot["inputs"]["topic"] + " for " + snapshot["inputs"]["audience"]
                    )
                    title = {"step": "title", "inputs": snapshot["inputs"], "request": request,
                             "response": response, "release": revision}
                    outline = {"step": "outline", "inputs": outline_inputs, "request": outline_request,
                               "response": snapshot["inputs"]["topic"], "release": revision}
                    assert prompt[name] == {"scope": "prompt", "revision": revision, "visited": True,
                                            "calls": [title], "result": response}
                    assert full[name] == {"scope": "workflow", "revision": revision, "visited": True,
                                          "calls": [outline, title], "result": {
                                              "title": response, "layout": "wrap" if baseline else "single line",
                                          }}
                    assert skipped[name] == {"scope": "workflow", "revision": revision, "visited": False,
                                             "calls": [outline], "result": {"topic": outline["response"]}}
                suites.append({"prompt_first": prompt_first, "saved": saved, "compare": compare,
                               "prompt": prompt, "workflow": full, "skipped": skipped})
    return {"suites": suites, "failures": failures(fixture, entry, edit), "shared_recipe": shared_recipe()}


def main() -> None:
    """Verify the clean installation and compare canonical report digests."""
    assert Path(contextplay.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
    assert all(find_spec(name) is None for name in ("langgraph", "langchain", "deepagents", "crewai", "google"))
    fixture = json.loads((ROOT / "slides.json").read_text(encoding="utf-8"))
    report = evidence(fixture)
    node = subprocess.run(["node", str(ROOT / "arm-parity.mjs")], cwd=ROOT, check=True, stdout=subprocess.PIPE,
                          text=True, timeout=30)
    peer = json.loads(node.stdout)
    assert report == peer["evidence"], "Python and Node arm evidence differs"
    assert digest(report) == peer["sha256"], "Python and Node canonical arm digests differ"
    sys.stdout.write("Installed Python and Node SDK arm evidence matches the Slides fixture.\n")


if __name__ == "__main__":
    main()

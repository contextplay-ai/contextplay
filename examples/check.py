"""Exercise the examples as a learner would, using a fresh process for each command."""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
from typing import Any

import yaml
from pydantic import ValidationError

from contextplay import digest
from examples.shared import Exhibit, LESSONS, ROOT, TRACKS, render


def command(track: str, name: str, scope: str, comparison: bool = True) -> dict[str, Any]:
    """Launch the real CLI with credentials excluded from the child environment."""
    args = [sys.executable, "-m", f"examples.{track}.api", name, "--scope", scope]
    if comparison:
        args.append("--compare")
    env = {k: os.environ[k] for k in ("PATH", "PYTHONPATH", "SYSTEMROOT") if k in os.environ}
    child = subprocess.run(args, cwd=ROOT.parent, env=env, capture_output=True, text=True, timeout=90)
    if child.returncode:
        raise RuntimeError(f"{track}/{name} {scope} failed.\n{child.stderr[-1500:]}")
    report = json.loads(child.stdout.strip().splitlines()[-1])
    assert (report["track"], report["lesson"], report["scope"]) == (track, name, scope)
    assert set(report["arms"]) == ({"baseline", "candidate"} if comparison else {"candidate"})
    assert report["provider_evidence"] == "complete", (track, name, scope)
    return report


def verify_scope(config: Exhibit, track: str, name: str, scope: str, result: dict[str, Any]) -> None:
    """Validate compared answers, native observations and staged effects for one lesson."""
    release = digest({"research": {"prefix": ""}, "answer": {"prefix": config.prefix}})
    framework = "google-adk" if track == "adk" else track
    assert result["release"] == release
    native = scope == "workflow"
    steps = ["research", "answer"] if native and name in ("chain", "team") else ["answer"]
    read = native and name in ("tools", "team")
    for arm, prefix in (("candidate", config.draft), ("baseline", config.prefix)):
        row = result["arms"][arm]
        assert row["steps"] == steps and row["answer"] == prefix + config.fact, (track, name, row)
        assert row["catalog_reads"] == int(read)
        assert row["messages_staged"] == int(native and name == "team")
        assert row["answer_request"] == digest(render("answer", {"prefix": prefix}, config.fact))
        counts = row["observations"]
        assert counts["python/provider"] == len(steps)
        if native:
            kind = "agent" if track == "python" and read else "task" if track == "langgraph" else "model"
            assert counts.get(f"{framework}/{kind}", 0) >= 1, (track, name, arm, counts)
            if read:
                assert counts.get(framework + "/tool", 0) >= 1
    observed = result["observations"]
    assert observed["python/provider"] == len(steps) * 2
    if not native:
        assert observed == {"python/provider": 2}


def check(track: str, http: bool = False) -> None:
    """Compare native and isolated execution, effect counts and provider observations."""
    config = Exhibit.model_validate(yaml.safe_load((ROOT / track / "config.yaml").read_text()))
    for field in ("exhibit", "room"):
        for invalid in ("Two\nlines", " Hall ", "[lesson-lookup]"):
            try:
                Exhibit.model_validate({**config.model_dump(), field: invalid})
            except ValidationError as error:
                assert error.errors()[0]["loc"] == (field,)
            else:
                raise AssertionError(f"Accepted ambiguous {field} input")
    logging.info("%s rejected ambiguous catalog fields", track)
    for index, name in enumerate(LESSONS):
        order = ["prompt", "workflow"] if index % 2 == 0 else ["workflow", "prompt"]
        runs = {scope: command(track, name, scope) for scope in order}
        for scope, result in runs.items():
            verify_scope(config, track, name, scope, result)
        logging.info("%s/%s passed in both scopes", track, name)
    solo = command(track, "team", "workflow", comparison=False)
    assert solo["arms"]["candidate"] == runs["workflow"]["arms"]["candidate"]
    if http:
        from fastapi.testclient import TestClient
        from examples.runner import application

        with TestClient(application(track)) as client:
            response = client.post("/execute", json={"lesson": "team", "scope": "workflow"})
            assert response.status_code == 200 and response.json()["arms"] == solo["arms"]
            assert client.post("/execute", json={"lesson": "team", "scope": "prompt", "compare": True}).json()[
                "arms"
            ] == runs["prompt"]["arms"]
            assert client.post("/execute", json={"lesson": "team", "url": "disabled"}).status_code == 422
            assert client.post("/execute", json={"lesson": "../other"}).status_code == 422
        logging.info("%s HTTP runs and input restrictions passed", track)


def main() -> None:
    """Run the requested installed tracks. Missing optional packages are failures."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tracks", nargs="+", choices=TRACKS)
    parser.add_argument("--http", action="store_true")
    args = parser.parse_args()
    if not __debug__:
        raise SystemExit("Enable assertions to run these checks")
    for track in args.tracks:
        check(track, args.http)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    main()

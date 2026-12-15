"""Inspect a museum track's installed hooks and optionally exercise both scopes offline."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import logging
import platform
import sys
from typing import Any
from unittest.mock import patch

import yaml

from contextplay.integrations.startup import UnsupportedCapability
from examples.check import command, verify_scope
from examples.runner import isolated
from examples.shared import Exhibit, LESSONS, MuseumModel, ROOT, TRACKS, execute
from examples.startup import check


def exercise(track: str, lesson: str, admitted: bool) -> dict[str, str]:
    """Check a real isolated answer and either a full run or denial before inference."""
    config = Exhibit.model_validate(yaml.safe_load((ROOT / track / "config.yaml").read_text()))
    prompt = command(track, lesson, "prompt")
    verify_scope(config, track, lesson, "prompt", prompt)
    if admitted:
        workflow = command(track, lesson, "workflow")
        verify_scope(config, track, lesson, "workflow", workflow)
        return {"prompt": "passed", "workflow": "passed"}
    # A refusal counts only if the baseline also made zero model calls.
    with patch.object(MuseumModel, "generate", autospec=True) as model:
        try:
            execute(track, lesson, "workflow", compare=True)
        except UnsupportedCapability:
            model.assert_not_called()
            return {"prompt": "passed", "workflow": "blocked_before_inference"}
    raise AssertionError("Unexpected workflow admission")


def matrix(track: str, *, run: bool = False) -> dict[str, Any]:
    """Report capability decisions separately from observed behavior."""
    if run and not __debug__:
        raise RuntimeError("Enable assertions to exercise the examples")
    rows = {}
    ready = True
    for lesson in LESSONS:
        report = check(track, lesson)
        try:
            report.require("workflow", "observe")
            admitted = True
        except UnsupportedCapability:
            ready = admitted = False
        rows[lesson] = {"startup": report.as_dict(), "admitted": admitted}
        if run:
            rows[lesson]["exercise"] = exercise(track, lesson, admitted)
    return {"track": track, "python": platform.python_version(), "date_utc": datetime.now(timezone.utc).date().isoformat(),
            "ready": ready, "lessons": rows}


def main() -> None:
    """Run the trusted diagnostics in the same offline environment as the lessons."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("track", choices=TRACKS)
    parser.add_argument("--exercise", action="store_true", help="Run comparisons with synthetic responses")
    args = parser.parse_args()
    with isolated():
        result = matrix(args.track, run=args.exercise)
    logging.basicConfig(level=logging.INFO, stream=sys.stdout, format="%(message)s", force=True)
    logging.info("%s", json.dumps(result, sort_keys=True))
    if not result["ready"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()

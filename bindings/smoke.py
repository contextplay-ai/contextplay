"""Verify the installed abi3 wheel against the shared conformance fixtures."""

from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
import sys

from contextplay_plan_native import decide, render


def main(fixtures: Path) -> None:
    """Exercise the packaged extensions using only the standard library."""
    for case in json.loads((fixtures / "planner.json").read_bytes()):
        document = case["raw"].encode() if "raw" in case else json.dumps(case["input"]).encode()
        assert json.loads(decide(document)) == case["expected"], case["name"]
    data = json.loads((fixtures / "renderer.json").read_bytes())
    for case in data["cases"]:
        document = {
            **data["base"],
            **{key: case[key] for key in ("provider", "tool_choice") if key in case},
            "context": {**data["base"]["context"], **case["context"]},
        }
        result = render(json.dumps(document).encode())
        if case["code"]:
            assert json.loads(result) == {
                "code": case["code"], "format": "contextplay-render-v1", "ok": False,
            }, case["name"]
        else:
            assert sha256(result).hexdigest() == case["report_sha256"], case["name"]
    for operation, wire_format in ((decide, "contextplay-plan-v1"), (render, "contextplay-render-v1")):
        expected = {"code": "INVALID_INPUT", "format": wire_format, "ok": False}
        for invalid in (b"\xff", b'{"duplicate":1,"duplicate":2}', b" " * 262_145):
            assert json.loads(operation(invalid)) == expected


if __name__ == "__main__":
    main(Path(sys.argv[1]))

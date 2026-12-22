"""Run the Rust decision goldens through the Python subprocess boundary."""

from importlib.machinery import ExtensionFileLoader
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path

import pytest

from contextplay.planner import MAX_DOCUMENT_BYTES, PlannerUnavailable, _decode_decision, plan_decision

FIXTURE = Path(__file__).resolve().parents[2] / "fixtures" / "planner.json"


def test_shared_planner_decisions() -> None:
    """Check normalized decisions and strict parsing of serialized inputs."""
    configured = os.environ.get("CONTEXTPLAY_PLANNER_EXECUTABLE")
    if not configured:
        pytest.skip("set CONTEXTPLAY_PLANNER_EXECUTABLE to a built Rust planner")
    executable = Path(configured)
    for case in json.loads(FIXTURE.read_text(encoding="utf-8")):
        document = case["raw"].encode() if "raw" in case else case["input"]
        assert plan_decision(document, executable=executable) == case["expected"], case["name"]
    oversized = plan_decision(b" " * (MAX_DOCUMENT_BYTES + 1), executable=executable)
    assert not oversized["ok"] and oversized["code"] == "INVALID_INPUT"


def test_unavailable_planner(tmp_path: Path) -> None:
    """A host failure never falls back to inferred admission."""
    with pytest.raises(PlannerUnavailable):
        plan_decision({}, executable=tmp_path / "missing")
    with pytest.raises(ValueError):
        plan_decision({}, executable=Path("planner-from-path"))


@pytest.mark.skipif(os.name == "nt", reason="uses a disposable POSIX executable")
def test_malformed_decision_fails_closed(tmp_path: Path) -> None:
    """Reject malformed action lists and invalid inference counts."""
    executable = tmp_path / "invalid-planner"
    for output in json.loads(FIXTURE.with_name("planner-invalid-responses.json").read_text()):
        executable.write_text("#!/bin/sh\nprintf '%s\\n' '" + json.dumps(output) + "'\n")
        executable.chmod(0o700)
        with pytest.raises(PlannerUnavailable, match="incompatible decision"):
            plan_decision({}, executable=executable)
    rejected = json.dumps({"format": "contextplay-plan-v1", "ok": False, "code": "STALE"})
    for encoding in ("utf-16", "utf-32"):
        with pytest.raises(PlannerUnavailable, match="incompatible decision"):
            _decode_decision(rejected.encode(encoding))
    patch = '{"binding":"a/b","slot":"s","expected":"e","value":"v"}'
    accepted = ('{"format":"contextplay-plan-v1","ok":true,"actions":[{"kind":"infer_one","patch":'
                + patch + '}],"inferences":1}')
    assert _decode_decision(accepted.encode())["ok"] is True
    for original, repeated in (
        ('"ok":true', '"ok":false,"ok":true'),
        ('"ok":true', '"\\u006fk":false,"ok":true'),
        ('"kind":"infer_one"', '"kind":"run_root","kind":"infer_one"'),
        ('"value":"v"', '"value":"other","value":"v"'),
    ):
        with pytest.raises(PlannerUnavailable, match="incompatible decision"):
            _decode_decision(accepted.replace(original, repeated).encode())


def test_native_python_abi_decisions() -> None:
    """Run the shared goldens through the optional Python extension."""
    native = os.environ.get("CONTEXTPLAY_PLANNER_PYTHON_NATIVE")
    if not native:
        pytest.skip("set CONTEXTPLAY_PLANNER_PYTHON_NATIVE to the built extension")
    module_name = "contextplay_plan_native"
    loader = ExtensionFileLoader(module_name, native)
    spec = spec_from_file_location(module_name, native, loader=loader)
    assert spec is not None
    module = module_from_spec(spec)
    loader.exec_module(module)
    for case in json.loads(FIXTURE.read_text(encoding="utf-8")):
        document = case["raw"].encode() if "raw" in case else json.dumps(case["input"]).encode()
        assert json.loads(module.decide(document)) == case["expected"], case["name"]
    over_limit = json.loads(module.decide(b" " * (MAX_DOCUMENT_BYTES + 1)))
    assert over_limit == {"format": "contextplay-plan-v1", "ok": False, "code": "INVALID_INPUT"}

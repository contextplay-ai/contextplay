"""Verify complete registered rendering against reviewed cross-runtime fixtures."""

import json
import os
from importlib.machinery import ExtensionFileLoader
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from typing import Any

import pytest
import rfc8785
from pydantic import ValidationError

from contextplay.planner import PlannerUnavailable
from contextplay.render import digest
from contextplay.renderer import FORMAT, render_registered
from contextplay.runtime.assembly import build_request
from contextplay.runtime.spec import Call, Context, Model, RuntimeError

FIXTURE = Path(__file__).resolve().parents[2] / "fixtures" / "renderer.json"


def _check(**host: Any) -> None:
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    base = data["base"]
    for sample in data["cases"]:
        document = {**base, **{k: sample[k] for k in ("provider", "tool_choice") if k in sample},
                    "context": {**base["context"], **sample["context"]}}
        output = render_registered(document, **host)
        if sample["code"]:
            assert output == {"format": FORMAT, "ok": False, "code": sample["code"]}, sample["name"]
            context = Context.model_validate(document["context"])
            call = Call(id="probe", context=context, offline_output=None, tool_choice=document["tool_choice"])
            with pytest.raises((RuntimeError, ValidationError)) as rejected:
                build_request(call, context, Model.model_validate(document["provider"]), document["sources"])
            # An unregistered provider fails model validation, which carries no code.
            assert getattr(rejected.value, "code", "INVALID_INPUT") == sample["code"], sample["name"]
        else:
            assert digest(output) == sample["report_sha256"], sample["name"]
    invalid = {"ok": False, "format": FORMAT, "code": "INVALID_INPUT"}
    assert render_registered({**base, "provider": {**base["provider"], "style": "fancy"}}, **host) == invalid
    tool = {"name": "read", "description": "", "parameters": {"type": 5}}
    for fields in [{"output_schema": {"type": 5}}, {"tools": [tool]}]:
        assert render_registered({**base, "context": {**base["context"], **fields}}, **host) == invalid
    valid = rfc8785.dumps(base)
    duplicated = valid.replace(b'"system_prompt":', b'"system_prompt":"shadow","system_prompt":')
    for raw in [duplicated, b"\xff", b" " * 262_145, valid + b"{}"]:
        assert render_registered(raw, **host) == invalid


def test_resolved_cli_reports() -> None:
    """Check independently rendered bodies, metadata, truncation and stable refusals."""
    path = os.getenv("CONTEXTPLAY_PLANNER_EXECUTABLE")
    if not path:
        pytest.skip("set CONTEXTPLAY_PLANNER_EXECUTABLE to the Rust executable")
    _check(executable=Path(path))


def test_resolved_native_reports() -> None:
    """Exercise the same cases through the installed CPython ABI."""
    path = os.getenv("CONTEXTPLAY_PLANNER_PYTHON_NATIVE")
    if not path:
        pytest.skip("set CONTEXTPLAY_PLANNER_PYTHON_NATIVE to the native extension")
    module_name = "contextplay_plan_native"
    spec = spec_from_file_location(module_name, path, loader=ExtensionFileLoader(module_name, path))
    assert spec and spec.loader
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    _check(native=module.render)


def test_wrong_host_report_is_never_rendered() -> None:
    """Reject even a self-consistent digest when the message and its proof are invalid."""
    base = json.loads(FIXTURE.read_text(encoding="utf-8"))["base"]
    request = {"messages": [None]}
    fake = rfc8785.dumps({"format": FORMAT, "ok": True, "normalized": request, "transport": request,
                          "provenance": {"request_digest": digest(request), "parts": [False]}})
    with pytest.raises(PlannerUnavailable):
        render_registered(base, native=lambda _: fake)
    with pytest.raises(ValueError):
        render_registered(base, executable=Path("relative"))

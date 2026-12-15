"""Exercise fail-closed and independent local adapter startup checks."""

from __future__ import annotations

import json
import sys
from dataclasses import FrozenInstanceError, replace
from importlib.metadata import PackageNotFoundError
from typing import Any, cast

import pytest

from contextplay.integrations import startup


@pytest.fixture
def descriptor(monkeypatch: pytest.MonkeyPatch) -> startup.Descriptor:
    """Use exact synthetic metadata and the Python running this test."""
    monkeypatch.setattr(startup, "version", lambda _package: "1.2.3")
    return startup.Descriptor(
        adapter="example",
        package="example",
        version="1.2.3",
        provider="fixture-offline",
        call_type="model",
        hooks=("provider_request",),
        mutable=False,
        recursion_guard="contextvar",
        stream_mode="none",
        retry_owner="none",
        renderer_revision="fixture-renderer-v1",
        python_versions=(f"{sys.version_info.major}.{sys.version_info.minor}",),
    )


def test_startup_isolates_capabilities(descriptor: startup.Descriptor) -> None:
    """Independent checks retain working paths and discard exception text."""
    requests: list[str] = []

    def broken() -> bool:
        raise RuntimeError("private hook details")

    report = startup.probe(
        descriptor,
        {"observe": lambda: True, "call_replay": broken, "node": lambda: False, "workflow": lambda: True},
    )
    report.require("observe", "workflow")
    with pytest.raises(startup.UnsupportedCapability) as refused:
        report.require("observe", "call_replay")
        requests.append("dispatched")
    assert not requests
    assert refused.value.capability == "call_replay"
    assert refused.value.reason == "check_failed"
    with pytest.raises(startup.UnsupportedCapability, match="unknown_capability"):
        report.require("private unknown name")
    with pytest.raises(FrozenInstanceError):
        setattr(descriptor, "provider", "alternative")

    exported = json.loads(json.dumps(report.as_dict()))
    assert exported["installed_version"] == "1.2.3"
    assert exported["runtime"] == descriptor.python_versions[0]
    assert exported["hooks"] == ["provider_request"]
    assert "on_run_end" in exported["omitted_hooks"]
    assert "provider_request" not in exported["omitted_hooks"]
    assert set(exported["capabilities"]) == set(startup.CAPABILITIES)
    assert exported["capabilities"]["workflow"] == {"supported": True, "reason": "passed"}
    assert exported["capabilities"]["node"] == {"supported": False, "reason": "check_failed"}
    assert exported["capabilities"]["promotion"] == {"supported": False, "reason": "check_missing"}
    assert "private hook details" not in json.dumps(exported)


def test_startup_refuses_incompatible_metadata_before_probes(
    descriptor: startup.Descriptor, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing or mismatched descriptors block before any capability probe runs."""
    probes: list[str] = []

    def check() -> bool:
        probes.append("ran")
        return True

    def missing(_package: str) -> str:
        raise PackageNotFoundError("private path")

    for selected, reason in (
        (replace(descriptor, version="1.2.4"), "package_version_mismatch"),
        (replace(descriptor, python_versions=("1.0",)), "runtime_mismatch"),
        (replace(descriptor, hooks=("after_model", "provider_request")), "descriptor_invalid"),
        (replace(descriptor, hooks=("provider_request", "provider_request")), "descriptor_invalid"),
        (replace(descriptor, version=">=1.2.3"), "descriptor_invalid"),
        (replace(descriptor, provider="private provider"), "descriptor_invalid"),
    ):
        with pytest.raises(startup.UnsupportedCapability, match=reason):
            startup.probe(selected, {"observe": check}).require("observe")

    with pytest.raises(startup.UnsupportedCapability, match="descriptor_invalid"):
        startup.probe(cast(startup.Descriptor, None), {"observe": check}).require("observe")

    monkeypatch.setattr(startup, "version", missing)
    report = startup.probe(descriptor, {"observe": check})
    with pytest.raises(startup.UnsupportedCapability, match="package_missing"):
        report.require("observe")
    assert "private path" not in json.dumps(report.as_dict())
    assert not probes


def test_startup_requires_capability_specific_boundaries(descriptor: startup.Descriptor) -> None:
    """Missing prerequisites and unknown probe names leave other capabilities independent."""
    calls: list[str] = []

    def check() -> bool:
        calls.append("checked")
        return True

    report = startup.probe(
        replace(descriptor, hooks=(), renderer_revision=None),
        {name: check for name in ("observe", "call_replay", "rebuild", "workflow", "future")},
    )
    report.require("workflow")
    for capability, reason in (
        ("observe", "provider_hook_missing"),
        ("call_replay", "provider_hook_missing"),
        ("rebuild", "renderer_missing"),
    ):
        with pytest.raises(startup.UnsupportedCapability, match=reason):
            report.require(capability)
    assert calls == ["checked"]


def test_startup_requires_a_synchronous_boolean(descriptor: startup.Descriptor) -> None:
    """Reject omitted, asynchronous and non-boolean checks without scheduling work."""
    async def deferred() -> bool:
        raise AssertionError("probe scheduled asynchronous work")

    coroutine = deferred()
    report = startup.probe(
        descriptor,
        cast(dict[str, Any], {"workflow": deferred, "node": lambda: coroutine, "rebuild": lambda: 1}),
    )
    with pytest.raises(startup.UnsupportedCapability, match="capability_required"):
        report.require()
    for capability in ("workflow", "node", "rebuild"):
        with pytest.raises(startup.UnsupportedCapability):
            report.require(capability)
    assert coroutine.cr_frame is None

"""Check the installed offline museum adapter before starting a native lesson."""

from __future__ import annotations

from importlib import import_module, metadata
from inspect import isasyncgenfunction, iscoroutinefunction, signature, unwrap
from pathlib import Path
from typing import Any

import yaml

from contextplay.integrations.core import FRAMEWORKS
from contextplay.integrations.startup import Descriptor, Report, probe


def _symbol(target: str) -> Any:
    module_name, attributes = target.split(":", 1)
    value: Any = import_module(module_name)
    for attribute in attributes.split("."):
        value = getattr(value, attribute)
    return value


def _callable_ports(targets: list[str]) -> bool:
    return all(callable(_symbol(target)) for target in targets)


def _sync_port(port: Any, *args: object, **kwargs: object) -> bool:
    if not callable(port):
        return False
    original = unwrap(port)
    if iscoroutinefunction(original) or isasyncgenfunction(original):
        return False
    signature(port).bind(*args, **kwargs)
    return True


def _application_observation() -> bool:
    from contextplay.integrations import InstrumentedClient, Observer
    from examples.shared import Events, MuseumModel

    sample = object()
    request = {"model": sample, "messages": sample}
    return (
        _sync_port(Observer.run, sample, sample)
        and _sync_port(Observer.observed, sample, sample, sample, sample)
        and _sync_port(Observer.emit, sample, sample, sample, sample, sample)
        and _sync_port(
            Observer.emit, sample, sample, sample, sample, sample, kind=sample, acknowledge=sample,
            attempt=sample, request_digest=sample, messages_digest=sample,
            requested_model=sample, source=sample, started=sample,
        )
        and _sync_port(Events.offer, sample, sample)
        and _sync_port(InstrumentedClient.generate, sample, **request)
        and _sync_port(MuseumModel.generate, sample, **request)
    )


def _versions(packages: dict[str, str]) -> bool:
    return all(metadata.version(package) == version for package, version in packages.items())


def check(track: str, lesson: str) -> Report:
    """Check one trusted museum lesson without constructing a runner or calling a model."""
    config = yaml.safe_load(Path(__file__).with_suffix(".yaml").read_text(encoding="utf-8"))
    if track not in config["tracks"] or lesson not in ("prompt", "chain", "tools", "team"):
        raise ValueError("Choose a listed framework and lesson")
    native = config["tracks"][track]
    selected = native.get("lessons", {}).get(lesson, {})
    descriptor = Descriptor(
        adapter=native["adapter"],
        package=native["package"],
        version=native["version"],
        provider=config["provider"],
        call_type=config["call_type"],
        hooks=tuple(selected.get("hooks", native["hooks"])),
        mutable=config["mutable"],
        recursion_guard=config["recursion_guard"],
        stream_mode=config["stream_mode"],
        retry_owner=config["retry_owner"],
        renderer_revision=config["renderer_revision"],
        python_versions=tuple(native["python_versions"]),
    )
    packages = native.get("additional_packages", {})

    def identity_matches() -> bool:
        from examples.shared import MODEL_ID, RENDERER_REVISION

        adapter = "google-adk" if track == "adk" else track
        return (
            descriptor.adapter == adapter
            and descriptor.package == FRAMEWORKS[adapter][0]
            and descriptor.provider == MODEL_ID
            and descriptor.renderer_revision == RENDERER_REVISION
            and descriptor.call_type == "model"
            and descriptor.mutable is False
            and descriptor.recursion_guard == "contextvar"
            and descriptor.stream_mode == "none"
            and descriptor.retry_owner == "none"
        )

    def observe_ready() -> bool:
        fields = native.get("callback_fields", []) + selected.get("callback_fields", [])
        ports = native.get("observe", []) + selected.get("observe", [])
        if not (_versions(packages) and identity_matches() and _application_observation() and _callable_ports(ports)):
            return False
        if not fields:
            return True
        model_fields = _symbol("google.adk.agents:LlmAgent.model_fields")
        return all(name in model_fields for name in fields)

    def workflow_ready() -> bool:
        ports = native.get("workflow", []) + selected.get("workflow", [])
        if not _versions(packages) or not identity_matches() or not _callable_ports(ports):
            return False
        return _sync_port(_symbol(f"examples.{track}.{lesson}:run"), object())

    return probe(descriptor, {"observe": observe_ready, "workflow": workflow_ready})

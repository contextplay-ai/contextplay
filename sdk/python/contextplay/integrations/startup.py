"""Local startup checks for a trusted Python adapter descriptor."""

from __future__ import annotations

import re
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, fields
from importlib.metadata import PackageNotFoundError, version
from inspect import iscoroutinefunction
from types import CoroutineType, MappingProxyType
from typing import Literal

Hook = Literal[
    "on_run_start", "on_step_enter", "before_model", "provider_request",
    "stream_part", "after_model", "before_tool", "after_tool", "on_error", "on_run_end",
]
Capability = Literal["observe", "call_replay", "rebuild", "node", "branch", "workflow", "promotion"]
HOOKS: tuple[Hook, ...] = (
    "on_run_start", "on_step_enter", "before_model", "provider_request",
    "stream_part", "after_model", "before_tool", "after_tool", "on_error", "on_run_end",
)
CAPABILITIES: tuple[Capability, ...] = (
    "observe", "call_replay", "rebuild", "node", "branch", "workflow", "promotion",
)
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}")
_EXACT_VERSION = re.compile(r"[0-9][A-Za-z0-9.!+_-]{0,127}")
_PYTHON_VERSION = re.compile(r"[1-9][0-9]*\.(?:0|[1-9][0-9]*)")


@dataclass(frozen=True, slots=True)
class Descriptor:
    """Declare an adapter's trusted identity, runtime pin and installed boundaries."""

    adapter: str
    package: str
    version: str
    provider: str
    call_type: str
    hooks: tuple[Hook, ...]
    mutable: bool
    recursion_guard: Literal["contextvar", "explicit"]
    stream_mode: Literal["none", "pull", "push"]
    retry_owner: Literal["none", "adapter", "provider", "framework"]
    renderer_revision: str | None
    python_versions: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Decision:
    """Record a single capability outcome with a stable reason code."""

    supported: bool
    reason: str


class UnsupportedCapability(RuntimeError):
    """Signal a capability that the current adapter report cannot admit."""

    def __init__(self, capability: str, reason: str) -> None:
        """Attach the canonical capability and reason codes to the error."""
        self.capability = capability
        self.reason = reason
        super().__init__(f"{capability}: {reason}")


@dataclass(frozen=True, slots=True)
class Report:
    """Retain the startup decisions for one exact descriptor and runtime."""

    descriptor: Descriptor | None
    installed_version: str | None
    runtime: str
    capabilities: Mapping[Capability, Decision]

    def require(self, *capabilities: str) -> None:
        """Raise before dispatch when a required capability did not pass."""
        if not capabilities:
            raise UnsupportedCapability("unknown", "capability_required")
        for capability in capabilities:
            if capability not in CAPABILITIES:
                raise UnsupportedCapability("unknown", "unknown_capability")
            decision = self.capabilities[capability]
            if not decision.supported:
                raise UnsupportedCapability(capability, decision.reason)

    def as_dict(self) -> dict[str, object]:
        """Produce detached, JSON-compatible startup metadata."""
        descriptor = self.descriptor
        identity = {} if descriptor is None else {
            field.name: getattr(descriptor, field.name) for field in fields(descriptor)
        }
        if descriptor is not None:
            identity["hooks"] = list(descriptor.hooks)
            identity["python_versions"] = list(descriptor.python_versions)
        return {
            "format": 1,
            "language": "python",
            **identity,
            "runtime": self.runtime,
            "installed_version": self.installed_version,
            "omitted_hooks": [hook for hook in HOOKS if descriptor is None or hook not in descriptor.hooks],
            "capabilities": {
                capability: {"supported": decision.supported, "reason": decision.reason}
                for capability, decision in self.capabilities.items()
            },
        }


def _matches(value: object, pattern: re.Pattern[str]) -> bool:
    return type(value) is str and pattern.fullmatch(value) is not None


def _valid(descriptor: Descriptor) -> bool:
    return (
        type(descriptor) is Descriptor
        and all(_matches(value, _IDENTIFIER) for value in (
            descriptor.adapter, descriptor.package, descriptor.provider, descriptor.call_type,
        ))
        and _matches(descriptor.version, _EXACT_VERSION)
        and type(descriptor.hooks) is tuple
        and descriptor.hooks == tuple(hook for hook in HOOKS if hook in descriptor.hooks)
        and type(descriptor.mutable) is bool
        and descriptor.recursion_guard in ("contextvar", "explicit")
        and descriptor.stream_mode in ("none", "pull", "push")
        and descriptor.retry_owner in ("none", "adapter", "provider", "framework")
        and (descriptor.renderer_revision is None or _matches(descriptor.renderer_revision, _IDENTIFIER))
        and type(descriptor.python_versions) is tuple
        and bool(descriptor.python_versions)
        and all(_matches(value, _PYTHON_VERSION) for value in descriptor.python_versions)
        and len(set(descriptor.python_versions)) == len(descriptor.python_versions)
    )


def _package_version(package: str) -> tuple[str | None, str | None]:
    try:
        installed = version(package)
    except PackageNotFoundError:
        return None, "package_missing"
    except Exception:  # A broken metadata loader supplies no compatibility evidence.
        return None, "package_metadata_failed"
    if not _matches(installed, _EXACT_VERSION):
        return None, "package_metadata_failed"
    return installed, None


def _check(
    descriptor: Descriptor, capability: Capability, checks: Mapping[str, Callable[[], bool]],
) -> str:
    if capability in ("observe", "call_replay") and "provider_request" not in descriptor.hooks:
        return "provider_hook_missing"
    if capability == "rebuild" and descriptor.renderer_revision is None:
        return "renderer_missing"
    try:
        check = checks.get(capability)
        if check is None or not callable(check) or iscoroutinefunction(check):
            return "check_missing"
        result = check()
        if isinstance(result, CoroutineType):
            result.close()
        return "passed" if result is True else "check_failed"
    except Exception:  # Isolate incompatible optional hooks and discard their exception payloads.
        return "check_failed"


def probe(descriptor: Descriptor, checks: Mapping[str, Callable[[], bool]]) -> Report:
    """Check compatibility and run each admitted capability's local structural probe."""
    runtime = f"{sys.version_info.major}.{sys.version_info.minor}"
    installed = None
    admitted = descriptor if _valid(descriptor) else None
    if admitted is None:
        block = "descriptor_invalid"
    elif runtime not in descriptor.python_versions:
        block = "runtime_mismatch"
    else:
        installed, block = _package_version(descriptor.package)
        if block is None and installed != descriptor.version:
            block = "package_version_mismatch"

    decisions = {}
    for capability in CAPABILITIES:
        reason = _check(admitted, capability, checks) if admitted is not None and block is None else block
        decisions[capability] = Decision(reason == "passed", reason or "descriptor_invalid")
    return Report(admitted, installed, runtime, MappingProxyType(decisions))

"""Process-isolated client for the pure, versioned Rust replay decision protocol."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
from typing import Literal, TypedDict, cast

from .dispatch import _unique_object

FORMAT = "contextplay-plan-v1"
MAX_DOCUMENT_BYTES = 262_144
MAX_INFERENCES = (1 << 32) - 1
ERROR_CODES = frozenset({
    "NOT_FOUND", "AMBIGUOUS", "STALE", "WRONG_TARGET", "MISSING_INPUT",
    "EFFECT_RISK", "WRONG_BUILD", "BUDGET_EXCEEDED", "INVALID_INPUT",
})


class PlannerUnavailable(RuntimeError):
    """The trusted local planner failed to produce a compatible decision."""


class Patch(TypedDict):
    """Edit validated against a matching binding, slot and expected old token."""

    binding: str
    slot: str
    expected: str
    value: str


class InferOne(TypedDict):
    """One isolated inference, with a null patch for the base arm."""

    kind: Literal["infer_one"]
    patch: Patch | None


class RunRoot(TypedDict):
    """One root entry against the verified workflow build."""

    kind: Literal["run_root"]
    build: str
    patch: Patch | None


class Accepted(TypedDict):
    """Ordered execution arms with their total inference budget."""

    format: Literal["contextplay-plan-v1"]
    ok: Literal[True]
    actions: list[InferOne | RunRoot]
    inferences: int


class Rejected(TypedDict):
    """An admission failure from the Rust decision core."""

    format: Literal["contextplay-plan-v1"]
    ok: Literal[False]
    code: str


def plan_decision(document: object, *, executable: Path, timeout: float = 5.0) -> Accepted | Rejected:
    """Run the operator-selected local executable with one bounded JSON document.

    Supply UTF-8 bytes to preserve serialized input exactly, or a JSON-compatible
    object for convenience. The calling host must verify the environment facts.
    """
    if not executable.is_absolute():
        raise ValueError("the planner executable needs an absolute path")
    payload = _encode_decision(document)
    if payload is None:
        return _invalid_decision()
    try:
        result = subprocess.run(
            [executable], input=payload, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, env={}, check=True, timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        raise PlannerUnavailable("local replay planner could not provide a decision") from None
    return _decode_decision(result.stdout)


def _invalid_decision() -> Rejected:
    return {"format": FORMAT, "ok": False, "code": "INVALID_INPUT"}


def _encode_decision(document: object) -> bytes | None:
    try:
        payload = document if isinstance(document, bytes) else json.dumps(
            document, ensure_ascii=False, allow_nan=False, separators=(",", ":"),
        ).encode()
    except (TypeError, ValueError, RecursionError):
        return None
    return payload if len(payload) <= MAX_DOCUMENT_BYTES else None


def _decode_decision(payload: bytes) -> Accepted | Rejected:
    failure = PlannerUnavailable("local replay planner returned an incompatible decision")
    if len(payload) > MAX_DOCUMENT_BYTES + 1024:
        raise failure
    try:
        # Decode explicitly: json.loads(bytes) would also accept UTF-16 and UTF-32 output.
        decision = json.loads(payload.decode("utf-8"), object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        raise failure from None
    if not isinstance(decision, dict) or decision.get("format") != FORMAT:
        raise failure
    if decision.get("ok") is False and set(decision) == {"format", "ok", "code"}:
        code = decision["code"]
        if isinstance(code, str) and code in ERROR_CODES:
            return cast(Rejected, decision)
    if decision.get("ok") is True and set(decision) == {"format", "ok", "actions", "inferences"}:
        actions, count = decision["actions"], decision["inferences"]
        if (isinstance(actions, list) and 1 <= len(actions) <= 2
                and type(count) is int and len(actions) <= count <= MAX_INFERENCES
                and count % len(actions) == 0
                and _valid_action(actions[-1], baseline=False)):
            candidate = actions[-1]
            if candidate["kind"] == "infer_one" and count != len(actions):
                raise failure
            if len(actions) == 2 and (
                not _valid_action(actions[0], baseline=True)
                or actions[0]["kind"] != candidate["kind"]
                or actions[0].get("build") != candidate.get("build")
            ):
                raise failure
            return cast(Accepted, decision)
    raise failure


def _valid_action(action: object, *, baseline: bool) -> bool:
    if not isinstance(action, dict):
        return False
    if action.get("kind") == "infer_one":
        if set(action) != {"kind", "patch"}:
            return False
    elif action.get("kind") == "run_root":
        if set(action) != {"kind", "patch", "build"} or not isinstance(
            action["build"], str
        ) or not action["build"].strip():
            return False
    else:
        return False
    patch = action["patch"]
    if baseline:
        return patch is None
    return (isinstance(patch, dict) and set(patch) == {"binding", "slot", "expected", "value"}
            and all(isinstance(patch[key], str) and patch[key].strip()
                    for key in ("binding", "slot", "expected"))
            and isinstance(patch["value"], str))

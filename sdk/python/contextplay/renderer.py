"""Call the versioned Rust compiler on resolved, authorized registered inputs."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import rfc8785
from pydantic import ValidationError

from .planner import MAX_DOCUMENT_BYTES, PlannerUnavailable
from .runtime.assembly import build_request
from .runtime.spec import Call, Context, Model

FORMAT = "contextplay-render-v1"
MAX_REPORT = 16 * 1024 * 1024
ERRORS = frozenset({
    "INVALID_INPUT", "SOURCE_MISSING", "INVALID_TEMPLATE", "INVALID_HISTORY",
    "CONTEXT_LIMIT", "INVALID_MEDIA", "PROVIDER_UNSUPPORTED",
})


def render_registered(
    document: object, *, executable: Path | None = None,
    native: Callable[[bytes], bytes] | None = None, timeout: float = 5.0,
) -> dict[str, Any]:
    """Render using exactly one trusted host, without fallback, inference or I/O from templates.

    Arguments:
        document: Expanded renderer envelope, or raw UTF-8 bytes for strict decoding.
        executable: Absolute operator-supplied path to contextplay-plan.
        native: In-process contextplay_plan_native.render entry point.
        timeout: Deadline in seconds for the subprocess transport.
    """
    if (native is None) == (executable is None) or (executable is not None and not executable.is_absolute()):
        raise ValueError("select one trusted native renderer or absolute executable path")
    payload = _encode_render(document)
    if payload is None:
        return _invalid_render()
    try:
        if native is not None:
            output = native(payload)
        else:
            assert executable is not None
            output = subprocess.run(
                [executable, "--render"], input=payload, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, env={}, check=True, timeout=timeout,
            ).stdout.removesuffix(b"\n")
    except (OSError, subprocess.SubprocessError, RuntimeError) as error:
        raise PlannerUnavailable("trusted renderer unavailable") from error
    return _decode_report(payload, output)


def _invalid_render() -> dict[str, Any]:
    return {"format": FORMAT, "ok": False, "code": "INVALID_INPUT"}


def _encode_render(document: object) -> bytes | None:
    try:
        payload = document if isinstance(document, bytes) else rfc8785.dumps(document)
    except (ValueError, RecursionError, TypeError):
        return None
    return payload if len(payload) <= MAX_DOCUMENT_BYTES else None


def _decode_report(payload: bytes, output: bytes) -> dict[str, Any]:
    failure = PlannerUnavailable("incompatible renderer response")
    if not isinstance(output, bytes) or len(output) > MAX_REPORT:
        raise failure
    try:
        reply = json.loads(output)
        if (not isinstance(reply, dict) or reply.get("format") != FORMAT
                or rfc8785.dumps(reply) != output):
            raise failure
        if reply.get("ok") is False and set(reply) == {"ok", "code", "format"} and reply["code"] in ERRORS:
            return reply
        if reply.get("ok") is True:
            # Independently reconstruct the success envelope to detect incompatible host
            # versions, even when the returned body is internally self-consistent.
            source = json.loads(payload)
            if not isinstance(source, dict) or source.get("format") != FORMAT:
                raise failure
            try:
                context = Context.model_validate(source["context"])
            except ValidationError as error:
                # The host only checks schemas for references. A malformed schema is the caller's error.
                if all(item["type"] == "invalid_schema" for item in error.errors()):
                    return _invalid_render()
                raise
            call = Call(id="render", context=context, tool_choice=source["tool_choice"], offline_output=None)
            request = build_request(call, context, Model.model_validate(source["provider"]), source["sources"])
            expected = {"format": FORMAT, "ok": True, "normalized": request.normalized,
                        "transport": request.transport, "provenance": request.provenance}
            if rfc8785.dumps(expected) == output:
                return reply
    except (ValueError, RecursionError, TypeError, KeyError, AttributeError):
        raise failure from None
    raise failure

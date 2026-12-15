"""Bounded JSON worker entry point for the Rust execution service."""

from __future__ import annotations

import asyncio
import json
import sys
from typing import Any

import rfc8785
from pydantic import ValidationError

from ..render import digest
from .metering import ArmMetering, Metering
from .runner import Execution, effective_contexts, make_plan, preview
from .spec import Job, JsonObject, RunInput, RuntimeError, Workflow

MAX_INPUT = 2_097_152
MAX_OUTPUT = 8_388_608


def rejection(code: str, message: str) -> JsonObject:
    """Build a payload-safe, version-independent rejection envelope."""
    return {"ok": False, "code": code, "message": message}


async def execute(
    workflow: Workflow, workflow_digest: str, run: RunInput, operation: str,
    *, batch_evidence: bool = False, metering: tuple[Metering, ArmMetering] | None = None,
) -> JsonObject:
    """Run one arm with an optional compact pre-inference record from its validated plan."""
    try:
        plan = make_plan(workflow, workflow_digest, run)
        if operation == "plan":
            result = preview(workflow, run, plan)
        elif batch_evidence:
            boundaries = preview(workflow, run, plan)
            boundaries["requests"] = [
                {
                    "agent": request["agent"], "call": request["call"],
                    "request_digest": digest(request["request"]),
                    "transport_digest": request["provenance"]["request_digest"],
                    "provenance_digest": digest(request["provenance"]),
                }
                for request in boundaries["requests"]
            ]
            boundaries["format"] = "registered-evidence-v2"
            execution = await Execution(workflow, workflow_digest, run, plan, metering=metering).execute()
            result = {"preview": boundaries, "execution": execution}
        else:
            result = await Execution(workflow, workflow_digest, run, plan, metering=metering).execute()
        return {"ok": True, "result": result}
    except (RuntimeError, ValidationError, TimeoutError) as error:
        return failure(error)


def failure(error: Exception) -> JsonObject:
    """Translate safe runtime errors without serializing rejected values."""
    if isinstance(error, RuntimeError):
        return rejection(error.code, str(error))
    if isinstance(error, ValidationError):
        if any(detail["type"] == "ambiguous_fixture" for detail in error.errors()):
            return rejection("FIXTURE_AMBIGUOUS", "multiple approved fixtures have the same identity")
        if any(detail["type"] == "invalid_schema" for detail in error.errors()):
            return rejection("INVALID_SCHEMA", "schema failed validation or references external content")
        locations = [".".join(map(str, detail["loc"])) for detail in error.errors()[:8]]
        return rejection("INVALID_INPUT", f"invalid registered data at {', '.join(locations)}")
    if isinstance(error, TimeoutError):
        return rejection("TIME_BUDGET", "workflow exceeded its configured deadline")
    return rejection("INVALID_INPUT", "worker input must be canonical JSON")


async def dispatch(document: Any) -> JsonObject:
    """Validate an immutable manifest, plan an arm, or run a bounded batch."""
    try:
        required = isinstance(document, dict) and "dispatch_required" in document
        if required:
            document = dict(document)
            if document.pop("dispatch_required") is not True:
                return rejection("POLICY_DENIED", "registered dispatch admission must be explicit")
        job = Job.model_validate(document)
        workflow = Workflow.model_validate(job.workflow)
        workflow_digest = digest(job.workflow)
        if job.batch_evidence and job.op != "batch":
            return rejection("INVALID_INPUT", "batch evidence requires batch execution")
        meter = Metering.from_host(len(job.runs) if job.op == "batch" else 0, job.allow_ollama, required)
        if job.op == "validate":
            effective_contexts(workflow, job)
            return {"ok": True, "result": workflow.discover(workflow_digest)}
        if job.op == "batch":
            if not job.runs:
                return rejection("INVALID_INPUT", "an experiment batch must contain at least one arm")
            results = []
            for index, run in enumerate(job.runs):
                pinned = run.model_copy(update={"allow_ollama": job.allow_ollama and run.allow_ollama})
                operation = "plan" if run.probe else "execute"
                results.append(await execute(
                    workflow, workflow_digest, pinned, operation, batch_evidence=job.batch_evidence,
                    metering=(meter, meter.policy.arms[index]) if meter is not None else None,
                ))
            return {"ok": True, "result": {"results": results}}
        return await execute(workflow, workflow_digest, job, job.op)
    except (RuntimeError, ValidationError, rfc8785.CanonicalizationError, RecursionError) as error:
        return failure(error)


def unique_keys(pairs: list[tuple[str, Any]]) -> JsonObject:
    """Reject ambiguous JSON objects before validation and hashing."""
    value = dict(pairs)
    if len(pairs) != len(value):
        raise ValueError("duplicate JSON key")
    return value


def main() -> int:
    """Read one bounded document and write exactly one JSON response."""
    try:
        raw = sys.stdin.buffer.read(MAX_INPUT + 1)
        if len(raw) > MAX_INPUT:
            raise ValueError("input size")
        document = json.loads(raw, object_pairs_hook=unique_keys)
        # Prove every admitted value, including values ignored by dispatch, is finite JSON.
        rfc8785.dumps(document)
        result = asyncio.run(dispatch(document))
        response = rfc8785.dumps(result)
        if len(response) > MAX_OUTPUT:
            response = rfc8785.dumps(rejection("REPORT_LIMIT", "worker report exceeds the output size limit"))
    except (ValueError, UnicodeError, RecursionError) as error:
        response = rfc8785.dumps(failure(error))
    sys.stdout.buffer.write(response + b"\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

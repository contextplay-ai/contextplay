"""Verify queued Slides replay and restore through a disposable pilot gateway."""

from __future__ import annotations

import base64
import hashlib
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import re
import stat
import time
from typing import Any
from uuid import uuid4

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


class DrillApiError(RuntimeError):
    """The pilot did not produce the required application evidence."""


Document = dict[str, Any]
PROFILE_HEADER = "X-ContextPlay-Contract"
PROFILE = "kit-v1"
PROJECT = "/v1/projects/studio/"
SCOPES = ("prompt", "workflow")
INSTRUCTION = "Write a short title."
TARGET = "slides/title#title.instruction"
RESEARCH = "platform/workflows/research"
CHANNEL_DOMAIN = b"ContextPlay\0kit-channel\0v1\0"
RESEARCH_COUNTS = {"model": 8, "tool": 2, "fixture_read": 1, "write": 0}
RESPONSE_LIMIT = 1024 * 1024
JOB_TIMEOUT = 90.0
HTTP_TIMEOUT = 8.0
HEX = r"[0-9a-f]{64}"
UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise DrillApiError(reason)


def _matching(value: Any, pattern: str, field: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise DrillApiError(f"Invalid {field} in pilot evidence")
    return value


def _object(value: Any, name: str) -> Document:
    if not isinstance(value, dict):
        raise DrillApiError(f"Expected a JSON object for {name}")
    return value


def _canonical(value: Any) -> bytes:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                          allow_nan=False).encode("utf-8")
    except (ValueError, UnicodeError, RecursionError):
        raise DrillApiError("Invalid JSON value in pilot evidence") from None


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def _reject_constant(_: str) -> None:
    raise ValueError("Invalid JSON number")


def _unique(pairs: list[tuple[str, Any]]) -> Document:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("Repeated JSON object field")
    return value


def _secret(state: Path, name: str, pattern: bytes) -> bytes:
    secrets = state / "secrets"
    try:
        for folder in (state, secrets):
            info = folder.lstat()
            _require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
                     and info.st_mode & 0o077 == 0, "Pilot state must be owner-private")
        credential = secrets / name
        with os.fdopen(os.open(credential, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as source:
            info = os.fstat(source.fileno())
            _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid(),
                     "Expected a generated pilot credential file")
            raw = source.read(66)
    except OSError:
        raise DrillApiError("Unable to read a generated pilot credential") from None
    if not re.fullmatch(pattern, raw):
        raise DrillApiError("Invalid generated pilot credential")
    return raw[:-1]


class _Pilot:
    def __init__(self, url: str, state: Path) -> None:
        address = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})/?", url)
        if address is None or int(address[1]) > 65535:
            raise DrillApiError("Pilot URL must use HTTP on 127.0.0.1 with an explicit port")
        self.port = int(address[1])
        _require(state.is_absolute(), "Pilot state path must be absolute")
        self.tokens = {
            actor: _secret(state, f"CONTEXTPLAY_{actor.upper()}_TOKEN", rb"[a-f0-9]{64}\n").decode("ascii")
            for actor in ("author", "reviewer", "publisher")
        }
        seed = _secret(state, "CONTEXTPLAY_SIGNING_KEY", rb"[A-Za-z0-9+/]{43}=\n")
        self.release_key = Ed25519PrivateKey.from_private_bytes(base64.b64decode(seed)).public_key()
        _require(len(set(self.tokens.values())) == len(self.tokens), "Pilot credentials must differ")

    def call(self, path: str, *, body: Document | None = None, status: int = 200,
             actor: str | None = "author", kit: bool = True,
             timeout: float = HTTP_TIMEOUT) -> tuple[Document, dict[str, str]]:
        headers = {"Accept": "application/json"}
        if kit:
            headers[PROFILE_HEADER] = PROFILE
        if actor is not None:
            headers["Authorization"] = "Bearer " + self.tokens[actor]
        method = "GET"
        content = None
        if body is not None:
            method = "POST"
            content = _canonical(body)
            headers.update({"Content-Type": "application/json", "Idempotency-Key": str(uuid4())})
        conn = HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            conn.request(method, PROJECT + path, body=content, headers=headers)
            with conn.getresponse() as response:
                _require(response.status == status,
                         f"Pilot {method} {path.split('/')[0]} returned HTTP {response.status}, expected {status}")
                profile = response.headers.get_all(PROFILE_HEADER, [])
                _require(profile == ([PROFILE] if kit else []), "Unexpected pilot contract header")
                _require(response.headers.get_content_type() == "application/json",
                         "Expected a pilot JSON response")
                _require(response.headers.get("Content-Encoding", "identity") == "identity",
                         "Unexpected encoding in pilot response")
                raw = response.read(RESPONSE_LIMIT + 1)
                _require(len(raw) <= RESPONSE_LIMIT, "Pilot response exceeded its size limit")
                selected = {}
                for name in ("ETag", "X-ContextPlay-Signature"):
                    values = response.headers.get_all(name, [])
                    _require(len(values) <= 1, "Repeated pilot release header")
                    if values:
                        selected[name] = values[0]
        except (OSError, HTTPException):
            raise DrillApiError("Pilot HTTP transport failed") from None
        finally:
            conn.close()
        try:
            value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique,
                               parse_constant=_reject_constant)
        except (ValueError, RecursionError):
            raise DrillApiError("Invalid JSON in pilot response") from None
        return _object(value, "pilot response"), selected

    def denial(self, path: str, actor: str | None, status: int, code: str, *, kit: bool = True) -> None:
        body, _ = self.call(path, actor=actor, status=status, kit=kit)
        _require(body.get("code") == code and "result" not in body, "Unexpected pilot access denial")

    def release(self) -> Document:
        index, headers = self.call("channels/production")
        generation = index.get("generation")
        _require(index.keys() == {"channel", "generation", "manifest"}
                 and index["channel"] == "production" and type(generation) is int and generation > 0,
                 "Invalid pilot release index")
        manifest = _matching(index["manifest"], HEX, "release manifest")
        _require(headers.get("ETag") == f'"generation-{generation}"', "Invalid pilot release ETag")
        signature = _matching(headers.get("X-ContextPlay-Signature"), r"[A-Za-z0-9+/]{86}==",
                              "release signature")
        signature_bytes = base64.b64decode(signature)
        try:
            self.release_key.verify(signature_bytes, CHANNEL_DOMAIN + _canonical(["sandbox", "studio", index]))
        except InvalidSignature:
            raise DrillApiError("Invalid pilot release signature") from None
        return {"generation": generation, "manifest": manifest,
                "signature_sha256": hashlib.sha256(signature_bytes).hexdigest()}

    def wait_for_job(self, job_id: str, *, kit: bool = True) -> None:
        path = f"experiments/{job_id}" if kit else f"jobs/{job_id}"
        completed = "completed" if kit else "complete"
        deadline = time.monotonic() + JOB_TIMEOUT
        while (remaining := deadline - time.monotonic()) > 0:
            status, _ = self.call(path, kit=kit, timeout=min(HTTP_TIMEOUT, remaining))
            _require(status.get("id") == job_id, "Mismatched pilot job identity")
            if status.get("state") == completed:
                return
            _require(status.get("state") in ("queued", "running"), "Pilot job did not complete")
            time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))
        raise DrillApiError("Timed out waiting for the pilot worker")

    def result(self, job_id: str, scope: str, release: Document) -> tuple[Document, str]:
        self.denial(f"experiments/{job_id}", "reviewer", 404, "NOT_FOUND")
        self.denial(f"jobs/{job_id}", "publisher", 403, "FORBIDDEN", kit=False)
        job, _ = self.call(f"jobs/{job_id}", kit=False)
        return _check_result(job, job_id, scope, release)


def _check_result(job: Document, job_id: str, scope: str, release: Document) -> tuple[Document, str]:
    _require(job.get("id") == job_id and job.get("state") == "complete" and
             type(job.get("attempt")) is int and job["attempt"] == 1, "Invalid completed pilot job")
    report = _object(job.get("result"), "experiment report")
    report_id = _matching(report.get("id"), UUID, "experiment identity")
    _require(report.get("scope") == scope and report.get("status") == "completed" and
             "baseline" not in report, "Incomplete pilot experiment report")
    arm = _object(report.get("candidate"), "candidate run")
    run_id = _matching(arm.get("run_id"), UUID, "candidate run identity")
    effective = _matching(arm.get("effective"), HEX, "candidate revision")
    steps = ["title"] if scope == "prompt" else ["outline", "title"]
    trace = steps if scope == "prompt" else [*steps, "layout"]
    counts = {"model": len(steps), "tool": 0, "write": 0, "fixture_read": 0}
    plan = _object(report.get("plan"), "committed replay plan")
    _require(plan.get("scope") == scope and plan.get("target") == TARGET and
             plan.get("compare") is False and plan.get("baseline_generation") == release["generation"] and
             plan.get("revision") == release["manifest"] and plan.get("candidate_revision") == effective,
             "Pilot job does not match its release and planned edit")
    _require(arm.get("status") == "success" and arm.get("scope") == scope and
             arm.get("visited") is True and arm.get("visits") == 1 and arm.get("target_attempts") == 1 and
             arm.get("release") == release["manifest"] and effective != release["manifest"] and
             arm.get("target") == TARGET and arm.get("trace") == trace and arm.get("cost_usd") == 0 and
             _canonical(arm.get("counts")) == _canonical(counts),
             "Invalid pilot call counts, trace, release or effect evidence")

    calls = arm.get("calls")
    _require(isinstance(calls, list) and len(calls) == len(steps), "Missing pilot model call evidence")
    parents: list[str] = []
    for turn, (step, raw) in enumerate(zip(steps, calls), start=1):
        call = _object(raw, "model call")
        call_id = _matching(call.get("id"), UUID, "model call identity")
        is_title = step == "title"
        _require(call.get("step") == step and call.get("path") == f"slides/{step}" and
                 call.get("status") == "complete" and call.get("dispatch") == "dispatched" and
                 call.get("run_id") == run_id and call.get("parents") == parents and
                 call.get("visit") == 1 and call.get("turn") == turn and call.get("attempt") == 1 and
                 call.get("targeted") is is_title and call_id not in parents and
                 call.get("release") == (effective if is_title else release["manifest"]) and
                 call.get("pin") == release["manifest"] and call.get("boundary") == "local_provider" and
                 call.get("fixture_policy") == "synthetic-v1" and call.get("fidelity") == "exact",
                 "Invalid pilot model call evidence")
        parents = [call_id]
    title_call = _object(calls[-1], "title call")
    request = _object(title_call.get("request"), "title request")
    messages = request.get("messages")
    _require(request.get("model") == "offline" and isinstance(messages, list) and len(messages) > 0 and
             messages[0] == {"role": "system", "content": INSTRUCTION},
             "The pilot title request is missing the short-title edit")
    request_digest = _matching(title_call.get("request_hash"), HEX, "title request digest")
    _require(_digest(request) == request_digest, "Incorrect title request digest")
    result = arm.get("result")
    title = result if scope == "prompt" else _object(result, "layout result").get("title")
    _require(isinstance(title, str) and 0 < len(title) <= 512 and title == title_call.get("response"),
             "Missing pilot title result")
    if scope == "workflow":
        _require(result.get("characters") == len(title) and result.get("layout") in ("single line", "wrap"),
                 "Missing pilot layout result")
    return {"id": job_id, "report_id": report_id, "result_sha256": _digest(report),
            "candidate_revision": effective, "title_request_sha256": request_digest,
            "counts": counts, "trace": trace}, title


def _research_result(pilot: _Pilot, job_id: str) -> Document:
    pilot.denial(f"jobs/{job_id}", "publisher", 403, "FORBIDDEN", kit=False)
    job, _ = pilot.call(f"jobs/{job_id}", kit=False)
    _require(job.get("id") == job_id and job.get("state") == "complete" and
             type(job.get("attempt")) is int and job["attempt"] == 1,
             "Invalid completed research job")
    result = _object(job.get("result"), "research result")
    run_id = _matching(result.get("id"), UUID, "research run ID")
    version = _matching(result.get("candidate_version"), HEX, "research version")
    plan_id = _matching(result.get("plan"), UUID, "research plan ID")
    plan_digest = _matching(result.get("plan_digest"), HEX, "research plan digest")
    candidate = _object(result.get("candidate"), "research candidate")
    _require(result.get("status") == "completed" and result.get("call_count_complete") is True and
             result.get("actual_calls") == RESEARCH_COUNTS["model"] and result.get("baseline") is None and
             candidate.get("status") == "success" and
             _canonical(candidate.get("counts")) == _canonical(RESEARCH_COUNTS),
             "Incomplete research result or invalid call and effect counts")
    calls = candidate.get("calls")
    _require(isinstance(calls, list) and len(calls) == RESEARCH_COUNTS["model"] and
             all(_object(call, "research model call").get("status") == "complete" for call in calls),
             "Incomplete research model call records")
    effects = candidate.get("effects")
    _require(isinstance(effects, list) and len(effects) == 1 and
             _object(effects[0], "research effect").get("status") == "staged" and
             effects[0].get("kind") == "tool_mutation",
             "The expected research tool effect was not staged")
    plan, _ = pilot.call(f"{RESEARCH}/plans/{plan_id}", kit=False)
    worker = _matching(plan.get("worker_digest"), HEX, "research worker digest")
    _require(plan.get("id") == plan_id and plan.get("plan_digest") == plan_digest and
             plan.get("candidate") == version and plan.get("allow_ollama") is False,
             "Research report does not match the saved offline plan")
    stored, _ = pilot.call(f"{RESEARCH}/runs/{run_id}", kit=False)
    digest = _digest(result)
    _require(_digest(stored) == digest, "Research job and stored run differ")
    return {"id": job_id, "report_id": run_id, "result_sha256": digest, "version": version,
            "plan_id": plan_id, "plan_sha256": plan_digest, "counts": dict(RESEARCH_COUNTS),
            "staged_effects": len(effects), "worker_sha256": worker}


def _exercise_research(pilot: _Pilot) -> Document:
    flow, _ = pilot.call(RESEARCH, kit=False)
    version = _matching(flow.get("default_version"), HEX, "research default version")
    plan, _ = pilot.call(f"{RESEARCH}/plans", kit=False,
                         body={"candidate": version, "scope": "workflow", "max_calls": 8,
                               "input": {"query": "battery storage"}})
    _require(plan.get("estimated_calls") == RESEARCH_COUNTS["model"] and
             plan.get("allow_ollama") is False and plan.get("workflow") == "research" and
             plan.get("scope") == "workflow" and plan.get("candidate") == version,
             "Invalid offline research plan")
    worker = _matching(plan.get("worker_digest"), HEX, "research worker digest")
    plan_id = _matching(plan.get("id"), UUID, "research plan ID")
    plan_digest = _matching(plan.get("plan_digest"), HEX, "research plan digest")
    job, _ = pilot.call(f"{RESEARCH}/jobs", kit=False, status=202,
                        body={"operation": "runs", "request": {"plan": plan_id}})
    job_id = _matching(job.get("id"), UUID, "research job ID")
    _require(job.get("state") == "queued", "Research workflow was not queued")
    pilot.wait_for_job(job_id, kit=False)
    evidence = _research_result(pilot, job_id)
    _require(evidence["version"] == version and evidence["plan_sha256"] == plan_digest and
             evidence["plan_id"] == plan_id and evidence["worker_sha256"] == worker,
             "Research result differs from its queued plan")
    return evidence

def exercise(url: str, state: Path) -> Document:
    """Run both replay scopes through the worker and return metadata for restore."""
    pilot = _Pilot(url, state)
    pilot.denial("plan-inputs", None, 401, "UNAUTHORIZED")
    prior = pilot.release()
    refs, _ = pilot.call("plan-inputs")
    _require(refs.get("base") == prior["manifest"], "Plan inputs do not match the pilot release")
    edit = {"binding": "slides/title", "slot": "instruction", "operation": "replace",
            "expected_digest": _matching(refs.get("expected_digest"), HEX, "instruction digest"),
            "value": INSTRUCTION}
    sources = {
        "prompt": {"typed_input_id": _matching(refs.get("typed_input_id"), f"title-input-{HEX}", "typed inputs")},
        "workflow": {"entry_id": _matching(refs.get("entry_id"), f"slides-entry-{HEX}", "workflow entry"),
                     "build_digest": _matching(refs.get("build_digest"), HEX, "workflow build")},
    }
    jobs: dict[str, Document] = {}
    titles = []
    for scope, max_calls in zip(SCOPES, (1, 2)):
        plan, _ = pilot.call("plans", body={"base": prior["manifest"], "edit": edit, "scope": scope,
                                          "input": sources[scope], "compare": False,
                                          "max_calls": max_calls, "effect_policy": "inert"})
        _require(type(plan.get("max_calls")) is int and plan["max_calls"] == max_calls,
                 "Invalid pilot call allowance")
        job, _ = pilot.call("experiments", body={"plan_id": _matching(plan.get("id"), UUID, "plan ID"),
                                                "digest": _matching(plan.get("digest"), HEX, "plan digest")},
                            status=202)
        job_id = _matching(job.get("id"), UUID, "job ID")
        _require(job.get("state") == "queued", "Pilot experiment was not queued")
        pilot.wait_for_job(job_id)
        jobs[scope], title = pilot.result(job_id, scope, prior)
        titles.append(title)
    _require(titles[0] == titles[1] and jobs["prompt"]["id"] != jobs["workflow"]["id"] and
             all(jobs["prompt"][key] == jobs["workflow"][key] for key in (
                 "candidate_revision", "title_request_sha256")),
             "Pilot replay scopes disagree on the target edit or result")
    research = _exercise_research(pilot)
    _require(pilot.release() == prior, "Pilot release changed during replay")
    return {"release": prior, "jobs": jobs, "research": research}


def verify_restored(url: str, state: Path, evidence: Document) -> None:
    """Read the restored pilot and require identical completed jobs and release."""
    pilot = _Pilot(url, state)
    pilot.denial("plan-inputs", None, 401, "UNAUTHORIZED")
    release = pilot.release()
    _require(release == evidence.get("release"), "Restored pilot release differs from the source")
    jobs = _object(evidence.get("jobs"), "expected restored jobs")
    _require(jobs.keys() == set(SCOPES), "Expected evidence for both restored pilot scopes")
    for scope in SCOPES:
        expected = _object(jobs[scope], "expected restored job")
        job_id = _matching(expected.get("id"), UUID, "restored job ID")
        current, _ = pilot.result(job_id, scope, release)
        _require(current == expected, "Restored pilot job differs from the source")
    research = _object(evidence.get("research"), "expected restored research")
    research_id = _matching(research.get("id"), UUID, "restored research job ID")
    current = _research_result(pilot, research_id)
    _require(current == research,
             "Restored research job differs from the source")

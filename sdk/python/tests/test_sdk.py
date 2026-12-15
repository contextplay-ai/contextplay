"""Shared-contract, capture-isolation and native slide worker regression tests."""

from __future__ import annotations

import asyncio
import json
from base64 import b64encode
from concurrent.futures import Future, ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from threading import Barrier, Event
from typing import Any

import pytest
import rfc8785
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from contextplay import BINDING, TARGET, Delivery, Edit, Experiment, Lab, ManifestCache, Scope, Sources, digest, render
from contextplay.experiment import Invoke
from contextplay.render import Request, scripted
from contextplay.worker import Job, RetryablePreDispatchError, execute

FIXTURE = json.loads((Path(__file__).parents[2] / "fixtures" / "slides.json").read_text())
SNAPSHOT = FIXTURE["invocation"]


def _native_job(**fields: Any) -> Job:
    return Job.model_validate({
        "format": 1, "scope": "workflow", "run_id": "run-1", "target": TARGET,
        "release": SNAPSHOT["release"], "effective": FIXTURE["candidate_revision"],
        "bundle": FIXTURE["candidate"], "baseline_bundle": FIXTURE["release"], **fields,
    })


def _signer(scope: Scope) -> tuple[ManifestCache, Ed25519PrivateKey]:
    key = Ed25519PrivateKey.generate()
    return ManifestCache(scope, b64encode(key.public_key().public_bytes_raw()).decode()), key


def _signed(key: Ed25519PrivateKey, scope: Scope, bundle: dict[str, Any], generation: int) -> dict[str, Any]:
    payload = {
        "tenant": scope.tenant, "project": scope.project, "channel": scope.channel,
        "bundle": bundle, "expires_at": 4102444800, "revision": digest(bundle),
        "generation": generation,
    }
    return {"payload": payload, "signature": b64encode(key.sign(rfc8785.dumps(payload))).decode()}


def test_experiment_and_golden_requests() -> None:
    """Match the shared rendering fixture and block a modified request."""
    plan = FIXTURE["release"]
    assert digest(plan) == SNAPSHOT["release"]
    assert digest(FIXTURE["edge"]) == FIXTURE["edge_digest"]
    assert render("title", plan["title"], SNAPSHOT["inputs"]) == SNAPSHOT["request"]
    lab = Experiment(plan, render, scripted, lambda entry, invoke: invoke("title", entry))
    edit = Edit("title", "instruction", "Write a short title.")
    lanes = lab.run("prompt", edit, snapshot=SNAPSHOT, compare=True)
    assert lanes["candidate"]["revision"] == FIXTURE["candidate_revision"]
    assert lanes["candidate"]["calls"][0]["request"] == FIXTURE["candidate_request"]
    assert lanes["baseline"]["result"] == SNAPSHOT["response"]
    broken = deepcopy(SNAPSHOT)
    broken["request"]["messages"][0]["content"] = "changed"
    with pytest.raises(ValueError, match="cannot be reconstructed"):
        lab.run("prompt", edit, snapshot=broken)
    with pytest.raises(TypeError):
        lab.run("prompt", Edit("title", "include_audience", 1), snapshot=SNAPSHOT)
    assert list(lab.run("workflow", entry=SNAPSHOT["inputs"])) == ["candidate"]


def test_experiment_edits_only_one_binding_of_a_shared_recipe() -> None:
    """A shared template does not expand the scope of a field edit."""
    recipe = {"instruction": "old"}
    bundle = {"outline": recipe, "title": recipe}

    def workflow(entry: str, invoke: Invoke) -> list[str]:
        return [invoke("outline", entry), invoke("title", entry)]

    experiment = Experiment(bundle, lambda _, fields, __: fields["instruction"], lambda _, value: value, workflow)
    result = experiment.run("workflow", Edit("title", "instruction", "new"), entry="topic", compare=True)
    assert result["baseline"]["result"] == ["old", "old"]
    assert result["candidate"]["result"] == ["old", "new"]
    assert result["candidate"]["revision"] == digest({"outline": recipe, "title": {"instruction": "new"}})
    assert experiment.release == bundle == {"outline": {"instruction": "old"}, "title": {"instruction": "old"}}


def test_experiment_pins_saved_prompt_and_detaches_evidence() -> None:
    """Replay the verified baseline request even if rendering or caller state changes."""
    bundle = {"title": {"instruction": "original"}, "outline": {"instruction": "other"}}
    snapshot = {
        "step": "title", "inputs": {"topic": "A"},
        "request": ["original", "A"], "release": digest(bundle),
    }
    edit = Edit("title", "instruction", "candidate")
    renders: list[str] = []
    dispatches: list[tuple[str, list[str]]] = []
    response: list[str] = []

    def request(step: str, recipe: dict[str, str], inputs: dict[str, str]) -> list[str]:
        renders.append(step)
        value = [recipe["instruction"], inputs["topic"]]
        inputs["topic"] = "renderer mutation"
        return value if len(renders) == 1 or value[0] != "original" else ["drift"]

    def provider(step: str, payload: list[str]) -> list[str]:
        dispatches.append((step, payload.copy()))
        snapshot.update(step="outline", inputs={"topic": "B"})
        experiment.render = experiment.infer = pytest.fail
        payload.append("provider mutation")
        response[:] = payload
        return response

    async def unused_workflow(_entry: Any, _invoke: Invoke) -> None:
        pytest.fail("prompt ran the workflow")

    experiment = Experiment(bundle, request, provider, unused_workflow)
    arms = experiment.run("prompt", edit, snapshot=snapshot, compare=True)
    response.append("late mutation")
    assert renders == ["title", "title"]
    assert dispatches == [("title", ["original", "A"]), ("title", ["candidate", "A"])]
    for name, instruction in (("baseline", "original"), ("candidate", "candidate")):
        arm = arms[name]
        assert arm["result"] == [instruction, "A", "provider mutation"]
        assert arm["calls"][0]["request"] == [instruction, "A"]
        assert arm["calls"][0]["inputs"] == {"topic": "A"}


@pytest.mark.parametrize("failure", [None, TimeoutError("provider timeout"), asyncio.CancelledError()])
def test_experiment_closes_retained_invokes_and_preserves_failure(failure: BaseException | None) -> None:
    """Late invokes are fenced and a swallowed timeout cannot start a candidate."""
    bundle = {"title": {"instruction": "original"}}
    retained: list[Invoke] = []
    dispatches: list[str] = []
    entry = {"topic": "A"}

    def provider(_step: str, payload: str) -> str:
        dispatches.append(payload)
        if isinstance(failure, TimeoutError):
            raise failure
        return payload

    def workflow(inputs: dict[str, str], invoke: Invoke) -> dict[str, str]:
        retained.append(invoke)
        try:
            invoke("title", inputs)
        except TimeoutError:
            pass
        if isinstance(failure, asyncio.CancelledError):
            raise failure
        entry["topic"] = "mutation"
        return inputs

    experiment = Experiment(bundle, lambda _, recipe, inputs: recipe["instruction"] + inputs["topic"], provider, workflow)
    edit = Edit("title", "instruction", "candidate")
    if failure is None:
        arms = experiment.run("workflow", edit, entry=entry, compare=True)
        assert dispatches == ["originalA", "candidateA"]
        assert [len(arm["calls"]) for arm in arms.values()] == [1, 1]
    else:
        with pytest.raises(type(failure)) as exc:
            experiment.run("workflow", edit, entry=entry, compare=True)
        assert exc.value is failure
        assert dispatches == ["originalA"]
    expected = dispatches.copy()
    for invoke in retained:
        with pytest.raises(RuntimeError, match="arm is closed"):
            invoke("title", entry)
    assert dispatches == expected


def test_experiment_parallel_joins_and_unfinished_renderer() -> None:
    """Joined threads may render in parallel, while unjoined work cannot dispatch late."""
    bundle = {"title": {}}
    gate = Barrier(2, timeout=5)

    def parallel_render(_step: str, _recipe: dict[str, Any], inputs: int) -> int:
        gate.wait()
        return inputs

    def joined(entry: int, invoke: Invoke) -> list[int]:
        with ThreadPoolExecutor(2) as pool:
            return list(pool.map(lambda item: invoke("title", item), [entry, entry + 1]))

    experiment = Experiment(bundle, parallel_render, lambda _, value: value, joined)
    assert experiment.run("workflow", entry=1)["candidate"]["result"] == [1, 2]

    rendering = Event()
    release = Event()
    dispatches: list[int] = []
    outstanding: list[Future[int]] = []

    def blocked_render(_step: str, _recipe: dict[str, Any], inputs: int) -> int:
        rendering.set()
        assert release.wait(5)
        return inputs

    def detached(entry: int, invoke: Invoke) -> int:
        outstanding.append(pool.submit(invoke, "title", entry))
        assert rendering.wait(5)
        return entry

    with ThreadPoolExecutor(1) as pool:
        experiment = Experiment(bundle, blocked_render, lambda _, value: dispatches.append(value), detached)
        try:
            with pytest.raises(RuntimeError, match="unfinished invocations"):
                experiment.run("workflow", entry=1, compare=True)
        finally:
            release.set()
        with pytest.raises(RuntimeError, match="arm is closed"):
            outstanding[0].result(timeout=5)
    assert dispatches == []


@pytest.mark.parametrize("boundary", ["render", "infer", "workflow"])
def test_experiment_rejects_deferred_callbacks(boundary: str) -> None:
    """Reject known deferred callbacks at preflight and close a returned coroutine."""
    bundle = {"title": {}}
    called: list[str] = []

    async def deferred(*_args: Any) -> int:
        pytest.fail("started deferred work")

    def generator(*_args: Any) -> Any:
        yield 1

    def request(*_args: Any) -> int:
        called.append("render")
        return 1

    def provider(*_args: Any) -> int:
        called.append("infer")
        return 1

    def workflow(entry: int, invoke: Invoke) -> int:
        return invoke("title", entry)

    callbacks: dict[str, Any] = {"render": request, "infer": provider, "workflow": workflow}
    for callback in (deferred, generator):
        experiment = Experiment(bundle, **{**callbacks, boundary: callback})
        with pytest.raises(TypeError, match=f"{boundary} must be a synchronous callback"):
            experiment.run("workflow", entry=1, compare=True)
        assert called == []
    coroutine = deferred()
    experiment = Experiment(bundle, **{**callbacks, boundary: lambda *_: coroutine})
    with pytest.raises(TypeError, match=f"{boundary} must return a synchronous result"):
        experiment.run("workflow", entry=1, compare=True)
    assert coroutine.cr_frame is None
    with pytest.raises(TypeError, match="compare must be a boolean"):
        experiment.run("workflow", entry=1, compare=1)


class _Provider:
    """Fixture provider retaining the SDK caller's exact keyword payload."""

    def generate(self, **request: Any) -> str:
        """Respond using the deterministic title model."""
        return scripted("title", request)


def test_pin_refresh_and_capture() -> None:
    """Scope signed manifests, preserve old run pins and capture only opted-in data."""
    scope = Scope("local", "studio")
    cache, key = _signer(scope)
    initial = _signed(key, scope, FIXTURE["release"], 1)
    cache.refresh(initial)
    assert cache.resolve().revision == SNAPSHOT["release"]
    with pytest.raises(ValueError, match="scope mismatch"):
        cache.refresh(_signed(key, Scope("foreign", "studio"), FIXTURE["release"], 2))

    events: list[dict[str, Any]] = []
    delivery = Delivery(events.extend)
    exact = Lab(delivery, cache=cache, capture="approved-fixtures")
    metadata = Lab(delivery)
    try:
        with exact.run("run-1") as run:
            manifest = run.manifest
            assert manifest is not None
            manifest.bundle["title"]["instruction"] = "mutated"
            cache.refresh(_signed(key, scope, FIXTURE["candidate"], 2))
            with exact.run() as nested:
                assert nested.render(BINDING, **SNAPSHOT["inputs"]) == SNAPSHOT["request"]
            request = run.render(BINDING, **SNAPSHOT["inputs"])
            sources = Sources.model_validate(SNAPSHOT["inputs"])
            assert exact.wrap(_Provider()).generate(sources=sources, **request) == SNAPSHOT["response"]
            with metadata.run("other"):
                metadata.wrap(_Provider()).generate(**request)
        with pytest.raises(ValueError, match="regressed"):
            cache.refresh(initial)
    finally:
        delivery.close()
    first, second = [item["invocation"] for item in events]
    assert first["run_id"] == "run-1" and first["fidelity"] == "exact" and first["inputs"] == SNAPSHOT["inputs"]
    assert first["slots"][0]["hash"] == digest(FIXTURE["release"]["title"]["instruction"])
    assert second["run_id"] == "other" and second["fidelity"] == "metadata" and second["release"] == ""
    assert not {"inputs", "request", "response"}.intersection(second)


@pytest.mark.parametrize(
    ("scope", "scope_input", "trace", "visited"),
    [
        ("workflow", {"entry": {"brief": "Keyboard shortcuts: Tips", "audience": "beginners"}},
         ["outline", "title", "layout"], True),
        ("workflow", {"entry": {"brief": "Keyboard shortcuts: Tips", "audience": "beginners", "skip_title": True}},
         ["outline"], False),
        ("workflow", {"entry": {"brief": "Keyboard shortcuts: Tips", "audience": "beginners", "title_visits": 2}},
         ["outline", "title", "title", "layout"], True),
        ("node", {"inputs": SNAPSHOT["inputs"]}, ["title"], True),
        ("branch", {"inputs": SNAPSHOT["inputs"]}, ["title", "layout"], True),
    ],
)
async def test_native_scopes(scope: str, scope_input: dict[str, Any], trace: list[str], visited: bool) -> None:
    """Execute each declared graph boundary and verify write-free native behavior."""
    arm = await execute(_native_job(scope=scope, **scope_input))
    assert arm["trace"] == trace
    assert arm["visited"] == visited
    assert arm["counts"]["write"] == 0
    assert arm["visits"] == trace.count("title")
    if scope == "node":
        assert arm["result"] == "Keyboard shortcuts for beginners"
    elif visited:
        assert arm["result"]["layout"] == "single line"
    else:
        assert arm["status"] == "target_not_reached" and arm["result"] is None


async def test_only_selected_visit_is_changed_and_retried() -> None:
    """A proven pre-dispatch failure repeats the same render and stays in the visit."""
    sent: list[Request] = []
    edited = FIXTURE["candidate_request"]

    def provider(step: str, request: Request) -> str:
        sent.append(deepcopy(request))
        if request == edited and sent.count(edited) == 1:
            request["messages"].clear()
            raise RetryablePreDispatchError
        return scripted(step, request)

    job = _native_job(
        entry={"brief": "Keyboard shortcuts: Tips", "audience": "beginners", "title_visits": 3},
        target_visit=2, max_attempts=2,
    )
    arm = await execute(job, provider)
    assert arm["visited"] and arm["visits"] == 1 and arm["target_attempts"] == 2
    assert arm["result"]["title"] == SNAPSHOT["response"]
    assert arm["counts"]["model"] == 4
    calls = arm["calls"]
    assert [(c["path"], c["visit"], c["turn"], c["attempt"]) for c in calls] == [
        ("slides/outline", 1, 1, 1),
        (BINDING, 1, 2, 1),
        (BINDING, 2, 3, 1),
        (BINDING, 2, 3, 2),
        (BINDING, 3, 4, 1),
    ]
    assert calls[2]["dispatch"] == "not_dispatched" and calls[2]["response"] is None
    assert calls[3]["dispatch"] == "dispatched"
    assert all(call["request"] == request for call, request in zip(calls, sent, strict=True))
    assert calls[2]["request"] == calls[3]["request"] == edited
    assert [call["release"] for call in calls if call["targeted"]] == [FIXTURE["candidate_revision"]] * 2
    assert all(call["release"] == SNAPSHOT["release"] for call in calls if not call["targeted"])

    absent = await execute(job.model_copy(update={"target_visit": 4}))
    assert absent["result"] == arm["result"]
    assert absent["status"] == "target_not_reached"
    assert absent["visits"] == absent["target_attempts"] == 0
    assert all(not call["targeted"] for call in absent["calls"])


@pytest.mark.parametrize(("error", "attempts"), [
    (TimeoutError, 1), (RetryablePreDispatchError, 3),
])
async def test_retry_ownership_and_ceiling(error: type[Exception], attempts: int) -> None:
    """Ambiguous exceptions stop immediately and pre-dispatch failures reach their ceiling."""
    calls = 0

    def provider(_step: str, _request: Request) -> str:
        nonlocal calls
        calls += 1
        raise error

    with pytest.raises(error):
        await execute(_native_job(scope="node", inputs=SNAPSHOT["inputs"], max_attempts=3), provider)
    assert calls == attempts

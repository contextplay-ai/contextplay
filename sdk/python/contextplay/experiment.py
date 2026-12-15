"""Framework-neutral experiments over an injected renderer, provider and workflow."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future
from copy import deepcopy
from dataclasses import dataclass
from inspect import (
    isasyncgen, isasyncgenfunction, isawaitable, iscoroutine, iscoroutinefunction, isgenerator, isgeneratorfunction,
)
from threading import Lock
from typing import Any, Literal

from .render import Bundle, digest

Invoke = Callable[[str, Any], Any]


def _require_sync(callback: object, name: str) -> None:
    if not callable(callback):
        raise TypeError(f"{name} must be a synchronous callback")
    for implementation in (callback, callback.__call__):
        if (iscoroutinefunction(implementation) or isgeneratorfunction(implementation)
                or isasyncgenfunction(implementation)):
            raise TypeError(f"{name} must be a synchronous callback")


def _completed(value: Any, name: str) -> Any:
    if iscoroutine(value):
        value.close()
    if isawaitable(value) or isgenerator(value) or isasyncgen(value) or isinstance(value, Future):
        raise TypeError(f"{name} must return a synchronous result")
    return value


@dataclass(frozen=True, slots=True)
class Edit:
    """Change one existing field on one binding."""

    step: str
    field: str
    value: Any


class Experiment:
    """Run immutable release variants against caller-owned application functions."""

    def __init__(
        self,
        release: Bundle,
        render: Callable[[str, dict[str, Any], Any], Any],
        infer: Invoke,
        workflow: Callable[[Any, Invoke], Any],
    ) -> None:
        """Snapshot the release and register the application functions."""
        digest(release)
        self._release = deepcopy(release)
        self.render = render
        self.infer = infer
        self.workflow = workflow

    @property
    def release(self) -> Bundle:
        """Return a detached copy of the original release."""
        return deepcopy(self._release)

    def run(
        self, scope: Literal["prompt", "workflow"], edit: Edit | None = None, *,
        entry: Any = None, snapshot: dict[str, Any] | None = None, compare: bool = False,
    ) -> dict[str, Any]:
        """Run the candidate alone or pair it with an independently executed baseline."""
        if type(compare) is not bool:
            raise TypeError("compare must be a boolean")
        if scope == "prompt":
            if not snapshot or "inputs" not in snapshot:
                raise ValueError("prompt invocation inputs required")
            snapshot = deepcopy(snapshot)
        elif scope == "workflow":
            if entry is None:
                raise ValueError("workflow entry required")
            entry = deepcopy(entry)
        else:
            raise ValueError("choose prompt or workflow")

        edit = deepcopy(edit)
        render, infer = self.render, self.infer
        _require_sync(render, "render")
        _require_sync(infer, "infer")
        workflow = self.workflow if scope == "workflow" else None
        if scope == "workflow":
            _require_sync(workflow, "workflow")

        original = self.release
        original_revision = digest(original)
        draft = deepcopy(original)
        if edit:
            if edit.step not in draft or edit.field not in draft[edit.step]:
                raise ValueError("unknown step or field")
            if type(edit.value) is not type(draft[edit.step][edit.field]):
                raise TypeError("incompatible field type")
            draft[edit.step] = {**draft[edit.step], edit.field: edit.value}
        digest(draft)

        verified_request: tuple[Any] | None = None
        if scope == "prompt" and snapshot is not None:
            step = snapshot.get("step")
            if step not in original or (edit and step != edit.step):
                raise ValueError("wrong selected step")
            if "request" in snapshot or "release" in snapshot:
                if snapshot.get("release") != original_revision:
                    raise ValueError("release mismatch")
                rebuilt = deepcopy(_completed(
                    render(step, deepcopy(original[step]), deepcopy(snapshot["inputs"])), "render"
                ))
                if "request" not in snapshot or digest(rebuilt) != digest(snapshot["request"]):
                    raise ValueError("original request cannot be reconstructed")
                verified_request = (rebuilt,)

        def execute(plan: Bundle) -> dict[str, Any]:
            calls: list[dict[str, Any]] = []
            revision = digest(plan)
            lock = Lock()
            active = 0
            closed = False
            failure: BaseException | None = None

            def invoke(step: str, inputs: Any) -> Any:
                nonlocal active, failure
                with lock:
                    if closed:
                        raise RuntimeError("experiment arm is closed")
                    if failure is not None:
                        raise failure
                    active += 1
                try:
                    captured_inputs = deepcopy(inputs)
                    if verified_request is not None and revision == original_revision:
                        request = deepcopy(verified_request[0])
                    else:
                        request = deepcopy(_completed(
                            render(step, deepcopy(plan[step]), deepcopy(captured_inputs)), "render"
                        ))
                    provider_request = deepcopy(request)
                    with lock:
                        if closed:
                            raise RuntimeError("experiment arm is closed")
                        if failure is not None:
                            raise failure
                        # Admit the dispatch while the arm is still open.
                    response = _completed(infer(step, provider_request), "infer")
                    call = {
                        "step": step, "inputs": captured_inputs, "request": request,
                        "response": deepcopy(response), "release": revision,
                    }
                    with lock:
                        if closed:
                            raise RuntimeError("experiment arm is closed")
                        calls.append(call)
                    return response
                except BaseException as error:
                    with lock:
                        if not closed and failure is None:
                            failure = error
                    raise
                finally:
                    with lock:
                        active -= 1

            try:
                if scope == "prompt" and snapshot is not None:
                    result = invoke(snapshot["step"], snapshot["inputs"])
                else:
                    assert workflow is not None
                    result = workflow(deepcopy(entry), invoke)
            finally:
                with lock:
                    closed = True
                    unfinished = active
            try:
                if scope == "workflow":
                    _completed(result, "workflow")
            except TypeError:
                if failure is not None:
                    raise failure from None
                raise
            if failure is not None:
                raise failure
            if unfinished:
                raise RuntimeError("experiment arm returned with unfinished invocations")
            visited = any(call["step"] == edit.step for call in calls) if edit else None
            return dict(scope=scope, revision=revision, calls=calls, result=deepcopy(result), visited=visited)

        lanes = {"baseline": execute(original)} if compare else {}
        lanes["candidate"] = execute(draft)
        return lanes

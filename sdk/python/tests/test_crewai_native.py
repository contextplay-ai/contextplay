"""Native CrewAI 1.15.52 certification with an offline OpenAI transport."""

from __future__ import annotations

import json
import socket
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from threading import Barrier
from typing import Any

import httpx
import pytest

from contextplay import Edit, Experiment, digest
from contextplay.integrations import InstrumentedClient, Observer
from contextplay.integrations.crewai import Listener, discover, listen


class Sink:
    """Keep detached metadata for assertions without contacting a service."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def offer(self, event: dict[str, Any]) -> bool:
        """Record one observation."""
        self.events.append(event)
        return True


@pytest.fixture
def native(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Any]:
    """Use the real package with telemetry disabled and fail on any IP socket."""
    monkeypatch.setenv("CREWAI_DISABLE_TELEMETRY", "true")
    monkeypatch.setenv("CREWAI_TRACING_ENABLED", "false")
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    monkeypatch.setenv("CREWAI_STORAGE_DIR", str(tmp_path / "crew"))
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.chdir(tmp_path)
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def connect(sock: socket.socket, address: Any) -> None:
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            pytest.fail("CrewAI fixture attempted an external connection")
        real_connect(sock, address)

    def connect_ex(sock: socket.socket, address: Any) -> int:
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            pytest.fail("CrewAI fixture attempted an external connection")
        return real_connect_ex(sock, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    crewai = pytest.importorskip("crewai")
    if not all(hasattr(crewai, name) for name in ("Agent", "Task", "Crew")):
        pytest.skip("native CrewAI package required beyond the event-bus harness")
    yield crewai
    from crewai.events import crewai_event_bus

    assert crewai_event_bus.flush(timeout=3)


@contextmanager
def provider(
    respond: Callable[[dict[str, Any]], str | dict[str, Any]], *, observer: Observer | None = None,
    listener: Callable[[], Listener] | None = None, replay_only: bool = False,
) -> Iterator[tuple[Any, list[dict[str, Any]]]]:
    """Open a real CrewAI provider with a synthetic Chat Completions endpoint."""
    from crewai.llms.base_llm import get_current_call_id
    from crewai.llms.providers.openai.completion import OpenAICompletion
    from openai import AsyncOpenAI, OpenAI

    requests: list[dict[str, Any]] = []

    class Fixture:
        def generate(self, **request: Any) -> dict[str, Any]:
            requests.append(request)
            content = respond(request)
            if isinstance(content, str):
                reason, message = "stop", {"role": "assistant", "content": content}
            else:
                reason, message = "tool_calls", {"role": "assistant", "content": None, **content}
            return {
                "id": "completion-fixture", "object": "chat.completion", "created": 0,
                "model": request["model"],
                "choices": [{"index": 0, "finish_reason": reason, "message": message}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
            }

    fixture = Fixture()
    client = InstrumentedClient(observer, fixture, provider="openai-fixture") if observer else None

    def dispatch(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "fixture.invalid" and request.url.path == "/v1/chat/completions"
        body = json.loads(request.content)
        if observer is not None and listener is not None and client is not None:
            span = listener().model_span(get_current_call_id())
            assert span is not None
            with observer.attach(span):
                response = client.generate(**body)
        else:
            response = fixture.generate(**body)
        return httpx.Response(200, json=response)

    transport = httpx.MockTransport(dispatch)
    with httpx.Client(transport=transport) as sync_http:
        settings = {"base_url": "https://fixture.invalid/v1", "api_key": "synthetic-key", "max_retries": 0}
        if replay_only:
            yield OpenAI(**settings, http_client=sync_http), requests
            return

        class OfflineCompletion(OpenAICompletion):
            def _build_sync_client(self) -> Any:
                return OpenAI(**self._get_client_params(), http_client=sync_http)

            def _build_async_client(self) -> Any:
                return AsyncOpenAI(**self._get_client_params(), http_client=httpx.AsyncClient(transport=transport))

        yield OfflineCompletion(model="gpt-4o-mini", temperature=0.25, **settings), requests


def make_crew(native: Any, model: Any, instruction: str, *, task_tools: list[Any] | None = None) -> Any:
    """Register title as an explicit task-description binding on a fresh crew."""
    agent = native.Agent(
        role="Writer", goal="Use only the synthetic fixture", backstory="Writes concise slides",
        llm=model, allow_delegation=False, max_retry_limit=0, verbose=False,
    )
    outline = native.Task(name="outline", description="Outline the synthetic brief: {brief}",
                          expected_output="One topic", agent=agent)
    title = native.Task(name="title", description=f"{instruction} for the supplied topic.",
                        expected_output="One title", agent=agent, context=[outline], tools=task_tools or [])
    return native.Crew(
        agents=[agent], tasks=[outline, title], memory=False, cache=False, tracing=False,
        planning=False, stream=False, share_crew=False, verbose=False,
    )


def test_native_kickoff_correlates_the_transport_and_replays_without_the_crew(native: Any) -> None:
    """Exercise a real two-task kickoff and one independently admitted model replay."""
    from crewai.hooks.dispatch import InterceptionPoint, scoped_hooks

    sink = Sink()
    observer = Observer(sink)
    binding = "Use the default format"
    variant = "Use the alternate format"
    same_words = f"Synthetic topic. Quoted notes: {binding}"
    transports = []
    layout_calls = []

    def respond(request: dict[str, Any]) -> str:
        transports.append(request)
        messages = json.dumps(request["messages"])
        if "Outline the synthetic brief" in messages:
            assert variant not in messages and binding not in messages
            return same_words
        assert "Synthetic topic" in messages
        return "Edited title" if variant in messages else "Default title"

    def layout(title: str) -> str:
        layout_calls.append(title)
        return f"Layout for {title}"

    def transport_update(ctx: Any) -> None:
        if ctx.executor is None and isinstance(ctx.messages, list):
            ctx.messages.append({"role": "user", "content": "Transport-only synthetic marker"})

    with provider(respond, observer=observer, listener=lambda: native_listener) as (model, requests):
        crew = make_crew(native, model, binding)
        outline, title = crew.tasks
        native_listener = Listener(observer, "native-kickoff", [crew, outline, title, *crew.agents, model])
        assert discover(crew)["edges"] == [
            {"from": str(outline.id), "to": str(title.id), "conditional": False},
        ]
        with listen(native_listener), scoped_hooks({InterceptionPoint.PRE_MODEL_CALL: [transport_update]}):
            output = crew.kickoff(inputs={"brief": "Synthetic brief A"})
        assert layout(output.raw) == "Layout for Default title"
        assert [item.raw for item in output.tasks_output] == [same_words, "Default title"]
        assert len(requests) == 2 and requests == transports
        assert [event["status"] for event in sink.events if event["kind"] == "graph"] == ["attempted", "complete"]
        for task, request in zip(crew.tasks, requests, strict=True):
            events = [event for event in sink.events if event.get("task_id") == str(task.id)]
            nodes = [event for event in events if event["kind"] == "task"]
            roles = [event for event in events if event["kind"] == "agent"]
            models = [event for event in events if event["kind"] == "model"]
            provider_events = [event for event in events if event["kind"] == "provider"]
            assert [event["status"] for event in nodes] == ["attempted", "complete"]
            assert len({event["invocation_id"] for event in nodes}) == 1
            assert {event["path"][-1] for event in roles} == {"Writer"}
            assert [event["status"] for event in models] == ["attempted", "unknown"]
            assert len(provider_events) == 1
            actual = provider_events[0]
            assert models[0]["invocation_id"] == actual["invocation_id"] == models[1]["invocation_id"]
            assert models[0]["parent_id"] == actual["parent_id"] == nodes[0]["invocation_id"]
            assert actual["attempt"] == 1 and actual["status"] == "complete"
            assert actual["messages_digest"] == digest(request["messages"])
            assert models[0]["messages_digest"] != actual["messages_digest"]
        assert all(term not in repr(sink.events) for term in ("Synthetic topic", "Transport-only", binding, "synthetic-key"))
        saved = deepcopy(requests[1])

    def render(_step: str, recipe: dict[str, Any], approved: dict[str, Any]) -> dict[str, Any]:
        request = deepcopy(approved)
        task_message = request["messages"][1]
        task_prefix = f"\nCurrent Task: {binding} for the supplied topic.\n"
        if task_message["role"] != "user" or not task_message["content"].startswith(task_prefix):
            raise ValueError("unrecognized certified task instruction slot")
        replacement = f"\nCurrent Task: {recipe['instruction']} for the supplied topic.\n"
        task_message["content"] = replacement + task_message["content"][len(task_prefix):]
        return request

    def fail_workflow(*_args: Any) -> Any:
        pytest.fail("Prompt replay invoked the registered workflow instead of only the model")

    def direct_inference(_step: str, request: dict[str, Any]) -> str:
        return replay_client.chat.completions.create(**request).choices[0].message.content

    registered = {"title": {"instruction": binding}}
    snapshot = {"step": "title", "inputs": saved, "request": {**saved, "temperature": 0.99},
                "release": digest(registered)}
    edit = Edit("title", "instruction", variant)
    with provider(respond, replay_only=True) as (replay_client, replay_requests):
        experiment = Experiment(registered, render, direct_inference, fail_workflow)
        with pytest.raises(ValueError, match="cannot be reconstructed"):
            experiment.run("prompt", edit, snapshot=snapshot)
        assert not replay_requests
        snapshot["request"] = saved
        result = experiment.run("prompt", edit, snapshot=snapshot)
    assert result["candidate"]["result"] == "Edited title"
    assert len(replay_requests) == 1 and len(requests) == 2
    assert list(replay_requests[0]) == list(saved)
    assert replay_requests[0] == render("title", {"instruction": variant}, saved)
    assert same_words in replay_requests[0]["messages"][1]["content"]
    assert len(layout_calls) == 1


def test_same_role_concurrent_drafts_are_isolated(native: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Overlap two real kickoffs while retaining separate task slots and output stores."""
    concurrent = Barrier(2, timeout=5)
    sink = Sink()
    observer = Observer(sink)

    def run(draft: str, other: str, model: Any, crew: Any) -> str:
        bound = Listener(observer, draft, [crew, *crew.tasks, *crew.agents, model])
        with listen(bound):
            output = crew.kickoff(inputs={"brief": f"Brief for {draft}"})
        assert draft in output.tasks_output[0].raw and other not in output.raw
        return output.raw

    def response(draft: str, other: str) -> Callable[[dict[str, Any]], str]:
        def respond(request: dict[str, Any]) -> str:
            messages = json.dumps(request["messages"])
            assert other not in messages and draft in messages
            if "Outline the synthetic brief" in messages:
                concurrent.wait()
                return f"Topic for {draft}"
            assert f"Instruction for {draft}" in messages
            return f"Title for {draft}"
        return respond

    with provider(response("variant-alpha", "variant-beta")) as (alpha_model, alpha_requests), \
         provider(response("variant-beta", "variant-alpha")) as (beta_model, beta_requests):
        monkeypatch.setenv("CREWAI_STORAGE_DIR", str(tmp_path / "alpha"))
        alpha = make_crew(native, alpha_model, "Instruction for variant-alpha")
        monkeypatch.setenv("CREWAI_STORAGE_DIR", str(tmp_path / "beta"))
        beta = make_crew(native, beta_model, "Instruction for variant-beta")
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(run, "variant-alpha", "variant-beta", alpha_model, alpha)
            second = pool.submit(run, "variant-beta", "variant-alpha", beta_model, beta)
            assert first.result(timeout=10) == "Title for variant-alpha"
            assert second.result(timeout=10) == "Title for variant-beta"
    assert len(alpha_requests) == len(beta_requests) == 2
    assert alpha.agents[0].role == beta.agents[0].role
    assert (tmp_path / "alpha" / "latest_kickoff_task_outputs.db").is_file()
    assert (tmp_path / "beta" / "latest_kickoff_task_outputs.db").is_file()
    for run_id, crew in [("variant-alpha", alpha), ("variant-beta", beta)]:
        observed = [event for event in sink.events if event["run_id"] == run_id]
        assert {event["task_id"] for event in observed if "task_id" in event} == {str(task.id) for task in crew.tasks}
        assert [event["status"] for event in observed if event["kind"] == "graph"] == ["attempted", "complete"]


def test_native_model_hook_blocks_before_sending(native: Any) -> None:
    """The native model guard emits an error and invokes neither provider nor tool."""
    from crewai.hooks.dispatch import InterceptionPoint, scoped_hooks
    from crewai.llms.base_llm import LLMCallBlockedError

    sink = Sink()
    observer = Observer(sink)
    with provider(lambda _request: pytest.fail("Guard reached the provider")) as (model, requests):
        crew = make_crew(native, model, "Use the default format")
        bound = Listener(observer, "blocked-run", [crew, *crew.tasks, *crew.agents, model])
        with listen(bound), scoped_hooks({InterceptionPoint.PRE_MODEL_CALL: [lambda _context: False]}):
            with pytest.raises(LLMCallBlockedError):
                crew.kickoff(inputs={"brief": "Blocked synthetic brief"})
        assert not requests
    assert [event["status"] for event in sink.events if event["kind"] == "graph"] == ["attempted", "error"]
    denied = [event for event in sink.events if event["kind"] == "model" and event["status"] == "error"]
    assert denied and denied[0]["path"][-1] == "pre_model_call"
    assert not any(event["kind"] in ("provider", "tool") for event in sink.events)


def test_native_provider_timeout_preserves_failed_attempt(native: Any) -> None:
    """Preserve CrewAI's exception and record one unsuccessful transport attempt."""
    from openai import APITimeoutError

    sink = Sink()
    observer = Observer(sink)

    def timeout(_request: dict[str, Any]) -> str:
        raise httpx.ReadTimeout("Synthetic private timeout")

    with provider(timeout, observer=observer, listener=lambda: bound) as (model, requests):
        crew = make_crew(native, model, "Use the default format")
        bound = Listener(observer, "native-timeout", [crew, *crew.tasks, *crew.agents, model])
        with listen(bound), pytest.raises(ConnectionError, match="Request timed out") as error:
            crew.kickoff(inputs={"brief": "Synthetic brief"})
        assert isinstance(error.value.__cause__, APITimeoutError)
        assert len(requests) == 1 and all(task.output is None for task in crew.tasks)

    attempt, = [event for event in sink.events if event["kind"] == "provider"]
    assert attempt["attempt"] == 1 and attempt["status"] == "error"
    outcomes = [event for event in sink.events if event["invocation_id"] == attempt["invocation_id"]]
    assert [(event["kind"], event["status"]) for event in outcomes] == [
        ("model", "attempted"), ("provider", "error"), ("model", "error"), ("model", "error"),
    ]
    assert [event["status"] for event in sink.events if event["kind"] == "graph"] == ["attempted", "error"]
    assert "Synthetic private timeout" not in repr(sink.events)


def test_registered_native_task_stages_external_write(native: Any, tmp_path: Path) -> None:
    """Execute one native task against supplied state with one staged tool intent."""
    from crewai.tools import tool

    sink = Sink()
    observer = Observer(sink)
    writes = []
    destination = tmp_path / "slides.txt"

    @tool("stage_export")
    def stage_export(title: str) -> str:
        """Stage a proposed slide export for later approval."""
        writes.append({"operation": "export", "title": title})
        return "Staged export"

    def respond(request: dict[str, Any]) -> str | dict[str, Any]:
        messages = json.dumps(request["messages"])
        assert "Approved isolated topic" in messages
        assert "Outline the synthetic brief" not in messages
        if "Staged export" in messages:
            return "Approved draft title"
        return {"tool_calls": [{"id": "export-request", "type": "function", "function": {
            "name": "stage_export", "arguments": json.dumps({"title": "Approved draft title"}),
        }}]}

    with provider(respond) as (model, requests):
        crew = make_crew(native, model, "Stage export", task_tools=[stage_export])
        outline, title = crew.tasks
        bound = Listener(observer, "isolated-task", [crew, title, *crew.agents, model])
        crew.agents[0].crew = crew
        with listen(bound):
            result = title.execute_sync(context="Approved isolated topic", tools=[stage_export])
        assert result.raw == "Approved draft title"
        assert outline.output is None and len(requests) == 2
    assert writes == [{"operation": "export", "title": "Approved draft title"}]
    assert not destination.exists()
    events = [event for event in sink.events if event["kind"] == "tool"]
    assert [event["status"] for event in events] == ["attempted", "complete"]
    assert events[0]["invocation_id"] == events[1]["invocation_id"]
    assert all(event["task_id"] == str(title.id) and event["path"][-1] == "stage_export" for event in events)
    assert "Approved draft title" not in repr(sink.events)

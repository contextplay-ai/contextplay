"""Native observer test kit for async isolation, framework scope and redaction."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any, TypedDict

import pytest

from contextplay import digest
from contextplay.integrations import InstrumentedClient, Observer, capabilities
from contextplay.integrations.otlp import import_traces


class Sink:
    """Deterministic test sink with the same bounded delivery interface."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []

    def offer(self, event: dict[str, Any]) -> bool:
        """Store one detached metadata observation."""
        self.events.append(event)
        return True


@pytest.mark.asyncio
async def test_provider_preserves_retries_async_isolation_and_cancelled_stream() -> None:
    """Shared async clients inherit independent run IDs and close abandoned streams."""
    marker = object()
    closed = asyncio.Event()

    class Native:
        async def agenerate(self, **request: Any) -> object:
            if request.get("fail"):
                raise LookupError("private provider state")
            return marker

        async def astream(self, **request: Any) -> AsyncIterator[object]:
            try:
                yield marker
                await asyncio.sleep(60)
            finally:
                closed.set()

    sink = Sink()
    observer = Observer(sink)
    client = InstrumentedClient(observer, Native(), provider="stub")

    async def arm(run_id: str) -> None:
        with observer.run(run_id), observer.observed("langchain", "model", "analysis"):
            with pytest.raises(LookupError, match="private provider state"):
                await client.agenerate(fail=True)
            assert await client.agenerate(model="stub-v1", reasoning="private") is marker

    await asyncio.gather(arm("first"), arm("second"))
    for name in ("first", "second"):
        arm_events = [event for event in sink.events if event["run_id"] == name]
        assert len({event["invocation_id"] for event in arm_events}) == 1
        assert [event["attempt"] for event in arm_events] == [1, 2, 0]
    with observer.run("stream"):
        stream = client.astream(headers={"Authorization": "Bearer secret"})
        assert await anext(stream) is marker
        waiter = asyncio.create_task(anext(stream))
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
    assert closed.is_set()
    assert sink.events[-1]["status"] == "cancelled"
    assert "request_digest" not in sink.events[-1]
    assert "private" not in repr(sink.events) and "Bearer" not in repr(sink.events)
    assert capabilities("python")["replay"] == []


@pytest.mark.asyncio
async def test_native_langgraph_discovery_task_and_checkpoint_fork() -> None:
    """Use a real StateGraph with checkpointed calls and an isolated copy."""
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.graph import END, START, StateGraph

    from contextplay.integrations.langgraph import bind_manifest, capture_node, discover, fork_checkpoint, run_node

    class State(TypedDict):
        amount: int

    async def increment(state: State) -> State:
        return {"amount": state["amount"] + 1}

    async def double(state: State) -> State:
        return {"amount": state["amount"] * 2}

    sink = Sink()
    observer = Observer(sink)
    graph = StateGraph(State)
    graph.add_node("increment", capture_node(observer, "increment", increment))
    graph.add_node("double", capture_node(observer, "double", double))
    graph.add_edge(START, "increment")
    graph.add_edge("increment", "double")
    graph.add_edge("double", END)
    port = graph.compile(checkpointer=InMemorySaver())
    export = discover(port, "arithmetic")
    assert export["edges"] == [{"from": "increment", "to": "double", "conditional": False}]
    assert not sink.events

    manifest = {
        "id": "arithmetic", "entry_schema": {"type": "object"}, "output_agent": "double",
        "models": {"fixture": {"provider": "offline", "name": "fixture"}},
        "agents": [
            {"id": name, "depends_on": dependencies, "calls": [
                {"id": "render", "context": {"model": {"id": "fixture"}, "user_prompt": name},
                 "offline_output": name},
            ]}
            for name, dependencies in [("increment", []), ("double", ["increment"])]
        ],
    }
    assert bind_manifest(port, manifest) == manifest
    config = {"configurable": {"thread_id": "native-original"}}
    assert await port.ainvoke({"amount": 3}, config) == {"amount": 8}
    assert [event["path"] for event in sink.events] == [["increment"], ["double"]]
    assert all(event.get("task_id") and event.get("checkpoint_id") for event in sink.events)
    assert await run_node(increment, {"amount": 4}) == {"amount": 5}
    original = await port.aget_state(config)
    fork, state = await fork_checkpoint(port, original.config)
    assert fork["configurable"]["thread_id"] != "native-original"
    assert state.values == original.values
    await port.aupdate_state(fork, {"amount": 999}, as_node="double")
    assert (await port.aget_state(config)).values == {"amount": 8}


@pytest.mark.asyncio
async def test_native_langchain_correlates_model_tool_and_late_mutation() -> None:
    """Exercise real agent middleware and a tool through a local fake model client."""
    pytest.importorskip("langchain")
    from langchain.agents import create_agent
    from langchain.agents.middleware import AgentMiddleware
    from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
    from langchain_core.messages import AIMessage, HumanMessage, convert_to_openai_messages
    from langchain_core.tools import tool

    from contextplay.integrations.langchain import CaptureMiddleware

    sink = Sink()
    observer = Observer(sink)

    class Stub:
        async def agenerate(self, **request: Any) -> dict[str, Any]:
            assert any(item["content"] == "Provider-only message." for item in request["messages"])
            return {"model": "observed-stub"}

    client = InstrumentedClient(observer, Stub(), provider="stub")

    class Model(FakeMessagesListChatModel):
        def bind_tools(self, tools: Any, **kwargs: Any) -> Model:
            return self

        async def _agenerate(self, messages: Any, **kwargs: Any) -> Any:
            await client.agenerate(messages=convert_to_openai_messages(messages), model="requested-stub")
            return self._generate(messages, **kwargs)

    class Modify(AgentMiddleware):
        async def awrap_model_call(self, request: Any, handler: Any) -> Any:
            message = HumanMessage(content="Provider-only message.")
            return await handler(request.override(messages=[*request.messages, message]))

    @tool
    def catalogue() -> str:
        """Provide a synthetic catalogue item."""
        return "available"

    model = Model(responses=[
        AIMessage(content="", tool_calls=[{"name": "catalogue", "args": {}, "id": "native-tool"}]),
        AIMessage(content="Result"),
    ])
    graph = create_agent(model=model, tools=[catalogue], middleware=[CaptureMiddleware(observer), Modify()])
    with observer.run("native-chain"):
        output = await graph.ainvoke({"messages": [HumanMessage(content="Original message.")]})
    assert output["messages"][-1].content == "Result"
    models = [event for event in sink.events if event["kind"] == "model"]
    providers = [event for event in sink.events if event["kind"] == "provider"]
    tools = [event for event in sink.events if event["kind"] == "tool"]
    assert len(models) == len(providers) == 2 and len(tools) == 1
    assert models[0]["invocation_id"] == providers[0]["invocation_id"] == tools[0]["parent_id"]
    assert models[0]["messages_digest"] == digest([{"role": "user", "content": "Original message."}])
    assert models[0]["messages_digest"] != providers[0]["messages_digest"]
    assert providers[0]["observed_model"] == "observed-stub"


def test_native_langchain_sync_invoke_correlates_model_and_tool() -> None:
    """Observe the synchronous model and tool hooks through a real agent."""
    pytest.importorskip("langchain")
    from langchain.agents import create_agent
    from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
    from langchain_core.messages import AIMessage, HumanMessage
    from langchain_core.tools import tool

    from contextplay.integrations.langchain import CaptureMiddleware

    class Model(FakeMessagesListChatModel):
        def bind_tools(self, tools: Any, **kwargs: Any) -> Model:
            return self

    @tool
    def catalogue() -> str:
        """Provide a synthetic catalogue item."""
        return "available"

    sink = Sink()
    observer = Observer(sink)
    model = Model(responses=[
        AIMessage(content="", tool_calls=[{"name": "catalogue", "args": {}, "id": "native-tool"}]),
        AIMessage(content="Result"),
    ])
    graph = create_agent(model=model, tools=[catalogue], middleware=[CaptureMiddleware(observer)])
    with observer.run("native-sync"):
        output = graph.invoke({"messages": [HumanMessage(content="Original message.")]})
    assert output["messages"][-1].content == "Result"
    assert [event["kind"] for event in sink.events] == ["model", "tool", "model"]
    assert all(event["status"] == "complete" for event in sink.events)
    assert sink.events[1]["parent_id"] == sink.events[0]["invocation_id"]
    assert sink.events[0]["messages_digest"] == digest([{"role": "user", "content": "Original message."}])


def test_otlp_import_keeps_exact_ids_and_discards_private_attributes() -> None:
    """A partial import uses identifiers and allowlisted semantic metadata only."""
    trace = "f" * 32
    root = "1" * 16
    child = "2" * 16
    document = {"resourceSpans": [{"scopeSpans": [{"spans": [
        {"traceId": trace, "spanId": root, "name": "analysis"},
        {"traceId": trace, "spanId": child, "name": "reply", "parentSpanId": root,
         "attributes": [{"key": "gen_ai.request.model", "value": {"stringValue": "stub"}},
                        {"key": "gen_ai.input.messages", "value": {"stringValue": "private"}},
                        {"key": "authorization", "value": {"stringValue": "Bearer secret"}}]},
    ]}]}]}
    parent, imported = import_traces(document)
    assert imported["id"] == digest(["otlp", trace, child])
    assert imported["parent_id"] == parent["invocation_id"]
    assert imported["fidelity"] == "metadata" and imported["kind"] == "model"
    assert "private" not in repr(imported) and "Bearer" not in repr(imported)


@pytest.mark.asyncio
async def test_native_deepagents_installs_distinct_child_middleware() -> None:
    """Run a native delegated task on a synthetic child and record missing compiled coverage."""
    deepagents = pytest.importorskip("deepagents")
    from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
    from langchain_core.messages import AIMessage

    from contextplay.integrations.deepagents import approved_read, instrument
    from contextplay.integrations.langchain import CaptureMiddleware

    class Model(FakeMessagesListChatModel):
        def bind_tools(self, tools: Any, **kwargs: Any) -> Model:
            return self

    sink = Sink()
    observer = Observer(sink)
    child = Model(responses=[AIMessage(content="Child completed.")])
    root = Model(responses=[
        AIMessage(content="", tool_calls=[{
            "name": "task", "id": "child-task",
            "args": {"description": "Inspect the synthetic input.", "subagent_type": "analyst"},
        }]),
        AIMessage(content="Root completed."),
    ])
    children, report = instrument(observer, [
        {"name": "analyst", "description": "Inspect synthetic input.", "model": child},
        {"name": "unverified", "description": "Compiled example", "runnable": object()},
    ])
    assert report["children"][1]["coverage"] == "missing_child_middleware"
    native = deepagents.create_deep_agent(
        model=root, subagents=children[:1],
        middleware=[CaptureMiddleware(observer, name="root", framework="deepagents")],
    )
    with observer.run("delegated"):
        result = await native.ainvoke({"messages": [{"role": "user", "content": "Delegate inspection."}]})
        approved_read(observer, "memo", "v2", "memory")
    assert result["messages"][-1].content == "Root completed."
    tool = next(event for event in sink.events if event["kind"] == "tool")
    delegated = next(event for event in sink.events if event["path"][-1] == "analyst")
    assert delegated["parent_id"] == tool["invocation_id"]
    assert sink.events[-1]["kind"] == "read" and sink.events[-1]["native_event_id"] == "v2"


@pytest.mark.asyncio
async def test_native_google_adk_distinguishes_guard_output_and_model_inference() -> None:
    """Run ADK against an offline BaseLlm and preserve native run and event identities."""
    pytest.importorskip("google.adk")
    from google.adk.agents import LlmAgent
    from google.adk.models import BaseLlm, LlmRequest, LlmResponse
    from google.adk.runners import InMemoryRunner
    from google.genai import types

    from contextplay.integrations.google_adk import Callbacks, discover

    sink = Sink()
    observer = Observer(sink)
    callbacks = Callbacks(observer)
    model_calls = []

    class Offline(BaseLlm):
        async def generate_content_async(self, llm_request: LlmRequest, stream: bool = False) -> AsyncIterator[LlmResponse]:
            model_calls.append(llm_request.model)
            yield LlmResponse(content=types.Content(role="model", parts=[types.Part(text="Native output")]))

    def guard(callback_context: Any, llm_request: LlmRequest) -> LlmResponse | None:
        if any(part.text == "blocked" for content in llm_request.contents for part in content.parts or []):
            return LlmResponse(content=types.Content(role="model", parts=[types.Part(text="Synthetic output")]))
        return None

    agent = LlmAgent(
        name="analysis", model=Offline(model="test-adk"),
        before_model_callback=[callbacks.before_model_callback, callbacks.wrap_guard(guard)],
        after_model_callback=callbacks.after_model_callback,
    )
    assert discover(agent)["nodes"] == [{"id": "analysis", "path": ["analysis"]}]
    runner = InMemoryRunner(agent=agent, app_name="synthetic")
    for run_id, text, output in [("adk-1", "normal", "Native output"), ("adk-2", "blocked", "Synthetic output")]:
        session = await runner.session_service.create_session(app_name="synthetic", user_id="user")
        stream = runner.run_async(
            user_id="user", session_id=session.id, invocation_id=run_id,
            new_message=types.Content(role="user", parts=[types.Part(text=text)]),
        )
        events = [event async for event in callbacks.observe_events(stream, session_id=session.id)]
        assert events[-1].content.parts[0].text == output
    assert len(model_calls) == 1
    assert any(event["run_id"] == "adk-2" and event["status"] == "synthetic" for event in sink.events)
    assert all(event["framework"] == "google-adk" for event in sink.events)
    assert any(event.get("session_id") and event.get("native_event_id") for event in sink.events)


def test_crewai_native_event_fields_are_correlated_without_request_content() -> None:
    """Exercise CrewAI translation with ordered native-shaped events and disjoint sources."""
    from types import SimpleNamespace

    from contextplay.integrations.crewai import Listener, discover

    sink = Sink()
    observer = Observer(sink)
    crew = SimpleNamespace(id="crew-a")
    unrelated = SimpleNamespace(id="crew-b")
    agent = SimpleNamespace(role="analyst")
    task = SimpleNamespace(id="task-a", agent=agent)
    crew.tasks = [task]
    graph = discover(crew)
    assert graph["nodes"] == [{"id": "task-a", "path": ["task-a"], "agent": "analyst"}]
    listener = Listener(observer, "crew-run", [crew, task])
    first = SimpleNamespace(event_id="event-1", call_id="call-a", task_id="task-a",
                            model="synthetic", messages=[{"role": "user", "content": "private"}])
    second = SimpleNamespace(event_id="event-2", call_id="call-a", task_id="task-a", response="private")
    listener.handle(unrelated, SimpleNamespace(task_id="other"), "model", "attempted")
    listener.handle(crew, first, "model", "attempted")
    listener.handle(crew, second, "model", "unknown")
    assert [event["invocation_id"] for event in sink.events] == ["call-a", "call-a"]
    assert [event["native_event_id"] for event in sink.events] == ["event-1", "event-2"]
    assert "private" not in repr(sink.events)


def test_crewai_native_bus_installation_preserves_other_handlers() -> None:
    """Install the adapter on CrewAI's real dispatcher without removing other handlers."""
    pytest.importorskip("crewai.events")
    from types import SimpleNamespace

    from crewai.events import LLMCallStartedEvent, crewai_event_bus

    from contextplay.integrations.crewai import Listener, listen

    sink = Sink()
    source = SimpleNamespace(id="native-crew")
    seen = []

    def unrelated(sender: Any, event: Any) -> None:
        seen.append(event.call_id)

    def publish(call_id: str) -> None:
        event = LLMCallStartedEvent(call_id=call_id, model="native-fixture", messages="private")
        task = crewai_event_bus.emit(source, event)
        if task is not None:
            task.result(timeout=3)

    crewai_event_bus.on(LLMCallStartedEvent)(unrelated)
    try:
        with listen(Listener(Observer(sink), "native-crew-run", [source])):
            publish("call-inside")
        publish("call-outside")
    finally:
        crewai_event_bus.off(LLMCallStartedEvent, unrelated)
    assert seen == ["call-inside", "call-outside"]
    assert [event["invocation_id"] for event in sink.events] == ["call-inside"]
    assert "private" not in repr(sink.events)

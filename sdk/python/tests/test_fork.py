"""Exercise native suffix execution using a synthetic caller-owned LangGraph."""

from dataclasses import replace
from typing import Any, TypedDict

import pytest
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langgraph.types import interrupt

from contextplay.integrations.langgraph_fork import ForkEntry, ForkIO, ReadFixture, RegisteredFork


class Research(TypedDict, total=False):
    """Synthetic application state with a restricted field."""

    query: str
    route: str
    internal: str
    analysis: str
    report: str


def application() -> StateGraph[Research, ForkIO, Any, Any]:
    """Declare a conditional workflow with a human approval branch."""
    def prepare(state: Research) -> Research:
        return {"internal": "restricted", "route": state.get("route", "draft")}

    def analyze(state: Research, runtime: Runtime[ForkIO]) -> Research:
        source = runtime.context.read("catalog", "v1", {"query": state["query"]})
        return {"analysis": f"{state['query']}: {source}"}

    def choose(state: Research) -> str:
        return state["route"]

    def review(state: Research, runtime: Runtime[ForkIO]) -> Research:
        decision = interrupt({"review": state["analysis"]})
        runtime.context.stage("report", {"approved": decision})
        return {"report": f"Reviewed {state['analysis']}: {decision}"}

    def draft(state: Research, runtime: Runtime[ForkIO]) -> Research:
        runtime.context.stage("report", {"state": "draft"})
        return {"report": f"Draft {state['analysis']}"}

    return (
        StateGraph(Research, context_schema=ForkIO)
        .add_node("prepare", prepare)
        .add_node("analyze", analyze)
        .add_node("review", review)
        .add_node("draft", draft)
        .add_edge(START, "prepare")
        .add_edge("prepare", "analyze")
        .add_conditional_edges("analyze", choose, {"review": "review", "draft": "draft"})
        .add_edge("review", END)
        .add_edge("draft", END)
    )


READS = {"query": "entry-v1", "route": "decision-v1"}
FIXTURES = {"catalog": ReadFixture("v1", {"query": "wind"}, "synthetic evidence")}


async def test_native_suffix_isolates_checkpoints_and_resumes_new_interrupt() -> None:
    """Apply a branch-only routing change and resume its new human interrupt."""
    original_saver = MemorySaver()
    source = application().compile(checkpointer=original_saver)
    source_io = ForkIO(FIXTURES)
    config = {"configurable": {"thread_id": "original"}}
    assert (await source.ainvoke({"query": "wind"}, config, context=source_io))["report"].startswith("Draft")
    original = await source.aget_state(config)
    history = [item async for item in source.aget_state_history(config)]
    boundary = next(item for item in history if item.next == ("analyze",))
    registration = RegisteredFork(
        application,
        revision="research-v1",
        entries=(ForkEntry("analyze", "prepare", frozenset(READS), frozenset({"route"})),),
        outputs=frozenset({"analysis", "report"}),
    )
    exported = await registration.export_checkpoint(
        source, thread_id="original", checkpoint_id=boundary.config["configurable"]["checkpoint_id"],
        node="analyze", versions=READS,
    )
    assert "restricted" not in exported.state_json

    async with await registration.fork(exported, versions=READS, fixtures=FIXTURES) as direct:
        assert (await direct.run()).state["report"] == "Draft wind: synthetic evidence"

    async with await registration.fork(exported, versions=READS, edits={"route": "review"}, fixtures=FIXTURES) as branch:
        paused = await branch.run()
        assert paused.status == "paused"
        assert paused.effects == []
        assert list(paused.interrupts.values()) == [{"review": "wind: synthetic evidence"}]
        with pytest.raises(ValueError, match="pending fork interrupts"):
            await branch.resume({"original-interrupt": "approved"})
        interrupt_id = next(iter(paused.interrupts))
        finished = await branch.resume({interrupt_id: "approved"})
        assert finished.status == "complete"
        assert finished.state == {
            "analysis": "wind: synthetic evidence",
            "report": "Reviewed wind: synthetic evidence: approved",
        }
        assert finished.effects == [{"name": "report", "arguments": {"approved": "approved"}}]
        with pytest.raises(ValueError, match="pending fork interrupts"):
            await branch.resume({interrupt_id: "duplicate"})

    assert (await source.aget_state(config)).config == original.config
    assert [item.config async for item in source.aget_state_history(config)] == [item.config for item in history]
    assert source_io.effects() == [{"name": "report", "arguments": {"state": "draft"}}]
    with pytest.raises(ValueError, match="no longer ready"):
        await branch.run()


async def test_export_and_fork_reject_missing_reads_stale_versions_and_fixtures() -> None:
    """Fail safe before executing with incomplete or altered state or fixtures."""
    source = application().compile(checkpointer=MemorySaver())
    config = {"configurable": {"thread_id": "original"}}
    await source.ainvoke({"query": "wind"}, config, context=ForkIO(FIXTURES), interrupt_before=["analyze"])
    snapshot = await source.aget_state(config)
    checkpoint_id = snapshot.config["configurable"]["checkpoint_id"]
    registration = RegisteredFork(
        application, revision="research-v1",
        entries=(ForkEntry("analyze", "prepare", frozenset(READS)),),
        outputs=frozenset({"report"}),
    )
    arguments = {"thread_id": "original", "checkpoint_id": checkpoint_id, "node": "analyze"}
    with pytest.raises(ValueError, match="version for every approved"):
        await registration.export_checkpoint(source, versions={"query": "entry-v1"}, **arguments)
    with pytest.raises(ValueError, match="checkpoint is unavailable"):
        await registration.export_checkpoint(source, versions=READS, **(arguments | {"checkpoint_id": "missing"}))
    missing = RegisteredFork(
        application, revision="research-v1",
        entries=(ForkEntry("analyze", "prepare", frozenset({"query", "report"})),),
        outputs=frozenset(),
    )
    with pytest.raises(ValueError, match="checkpoint is missing"):
        await missing.export_checkpoint(source, versions={"query": "v1", "report": "v1"}, **arguments)
    exported = await registration.export_checkpoint(source, versions=READS, **arguments)
    with pytest.raises(ValueError, match="versions or registration"):
        await registration.fork(exported, versions=READS | {"query": "entry-v2"})
    with pytest.raises(ValueError, match="approved digest"):
        await registration.fork(replace(exported, state_json='{"query":"sun","route":"draft"}'), versions=READS)
    with pytest.raises(ValueError, match="outside the approved"):
        await registration.fork(exported, versions=READS, edits={"internal": "unexpected"})
    with pytest.raises(ValueError, match="approved node"):
        await registration.export_checkpoint(source, versions=READS, **(arguments | {"node": "review"}))
    async with await registration.fork(exported, versions=READS) as branch:
        with pytest.raises(ValueError, match="no matching approved fork fixture"):
            await branch.run()
    assert (await source.aget_state(config)).config == snapshot.config


async def test_fork_from_a_native_pause_creates_an_independent_human_interrupt() -> None:
    """Re-trigger an approved paused node without inheriting its pending writes."""
    source = application().compile(checkpointer=MemorySaver())
    source_io = ForkIO(FIXTURES)
    config = {"configurable": {"thread_id": "original"}}
    await source.ainvoke({"query": "wind", "route": "review"}, config, context=source_io)
    checkpoint = await source.aget_state(config)
    ids = frozenset(item.id for item in checkpoint.interrupts)
    assert ids
    versions = {"analysis": "analysis-v1"}
    registration = RegisteredFork(
        application, revision="research-v1",
        entries=(ForkEntry("review", "analyze", frozenset(versions)),),
        outputs=frozenset({"report"}),
    )
    # Seeding as Analyze also re-evaluates its routing function, so Route is a
    # required read at this boundary even though Review itself only reads Analysis.
    exported = await registration.export_checkpoint(
        source, thread_id="original", checkpoint_id=checkpoint.config["configurable"]["checkpoint_id"],
        node="review", versions=versions,
    )
    with pytest.raises(ValueError, match="routing requires a state read"):
        await registration.fork(exported, versions=versions)
    versions["route"] = "decision-v1"
    registration = RegisteredFork(
        application, revision="research-v1",
        entries=(ForkEntry("review", "analyze", frozenset(versions)),),
        outputs=frozenset({"report"}),
    )
    exported = await registration.export_checkpoint(
        source, thread_id="original", checkpoint_id=checkpoint.config["configurable"]["checkpoint_id"],
        node="review", versions=versions,
    )
    async with await registration.fork(exported, versions=versions) as branch:
        opened = await branch.run()
        assert opened.status == "paused" and opened.interrupts.keys().isdisjoint(ids)
        result = await branch.resume({next(iter(opened.interrupts)): "branch answer"})
        assert result.state["report"].endswith("branch answer")
    assert (await source.aget_state(config)).interrupts == checkpoint.interrupts
    assert source_io.effects() == []


async def test_fork_rejects_a_downstream_join_with_an_unreplayed_sibling() -> None:
    """Keep an omitted branch's pending barrier writes out of replay evidence."""
    def pass_through(state: Research) -> Research:
        return {"query": state["query"]}

    def joined() -> StateGraph[Research, ForkIO, Any, Any]:
        return (
            StateGraph(Research, context_schema=ForkIO)
            .add_node("sibling", pass_through)
            .add_node("prepare", pass_through)
            .add_node("selected", pass_through)
            .add_node("join", pass_through)
            .add_edge(START, "sibling")
            .add_edge("sibling", "prepare")
            .add_edge("prepare", "selected")
            .add_edge(["sibling", "selected"], "join")
            .add_edge("join", END)
        )

    source = joined().compile(checkpointer=MemorySaver())
    config = {"configurable": {"thread_id": "original"}}
    await source.ainvoke({"query": "wind"}, config, interrupt_before=["selected"])
    boundary = await source.aget_state(config)
    registration = RegisteredFork(
        joined, revision="join-v1",
        entries=(ForkEntry("selected", "prepare", frozenset({"query"})),),
        outputs=frozenset({"query"}),
    )
    with pytest.raises(ValueError, match="downstream dependency outside"):
        await registration.export_checkpoint(
            source, thread_id="original", checkpoint_id=boundary.config["configurable"]["checkpoint_id"],
            node="selected", versions={"query": "v1"},
        )

"""Exercise approved interruption and reentry on locked native LangGraph."""

import asyncio
import time
from collections.abc import Callable
from typing import Annotated, Any

import pytest
from langgraph.checkpoint.memory import MemorySaver
from langgraph.config import get_stream_writer
from langgraph.graph import START, StateGraph
from langgraph.runtime import Runtime
from langgraph.types import RetryPolicy, interrupt
from typing_extensions import TypedDict

from contextplay.integrations.langgraph_fork import (
    ForkApprovalPolicy,
    ForkAuthorization,
    ForkEntry,
    ForkIO,
    ForkPermissions,
    ReadFixture,
    RegisteredFork,
)
from contextplay.platform import PlatformAuthority
from test_platform import Issuer


def add_labels(previous: list[str], updates: list[str]) -> list[str]:
    """Prefix incoming labels to detect treating restored state as a new delta."""
    return previous + [f"label:{value}" for value in updates]


class RootInput(TypedDict):
    """Required native workflow entry fields."""

    query: str


class ReviewState(RootInput, total=False):
    """Shared fields at the native review subgraph boundary."""

    report: str
    visits: int


class TrialState(ReviewState, total=False):
    """Root state with an accumulator only its original parent and siblings write."""

    labels: Annotated[list[str], add_labels]


def build_trial(
    authority: PlatformAuthority, builds: dict[str, str],
) -> StateGraph[TrialState, ForkIO, RootInput, Any]:
    """Declare the reducer join and a child with two native human pauses."""
    build = builds["active"]

    def prepare(state: TrialState) -> dict[str, list[str]]:
        return {"labels": ["root"]}

    def begin(state: TrialState) -> dict[str, Any]:
        return {}

    def left(state: TrialState) -> dict[str, list[str]]:
        return {"labels": ["left"]}

    def right(state: TrialState) -> dict[str, list[str]]:
        return {"labels": ["right"]}

    def preflight(state: ReviewState, runtime: Runtime[ForkIO]) -> dict[str, Any]:
        runtime.context.stage("audit", {"preflight": state["query"]})
        return {}

    def review(state: ReviewState, runtime: Runtime[ForkIO]) -> dict[str, str]:
        io = runtime.context
        assert io.pin is not None and io.run is not None
        with authority.run() as native_child:
            assert native_child.pin == io.pin
        evidence = io.read("catalog", "fixture-v1", {"query": state["query"]})
        get_stream_writer()({"partial": "synthetic context"})
        io.stage("audit", {"query": state["query"]})
        first = interrupt({"question": "Confirm evidence", "evidence": evidence})
        second = interrupt({"question": "Confirm the resulting report"})
        return {"report": f"{build}/{io.run.revision}/{io.pin.generation}/{first}/{second}"}

    child = (
        StateGraph(ReviewState, context_schema=ForkIO)
        .add_node(preflight).add_node(review)
        .add_edge(START, "preflight").add_edge("preflight", "review").compile()
    )
    return (
        StateGraph(TrialState, context_schema=ForkIO, input_schema=RootInput)
        .add_node(prepare)
        .add_node(begin)
        .add_node(left)
        .add_node(right)
        .add_node("child", child)
        .add_edge(START, "prepare")
        .add_edge("prepare", "begin")
        .add_edge("begin", "left")
        .add_edge("begin", "right")
        .add_edge(["left", "right"], "child")
    )


@pytest.mark.asyncio
async def test_native_fork_keeps_signed_release_build_and_nested_checkpoint_on_resume() -> None:
    """Exercise pinned native branch and root scopes with stale and concurrent approvals."""
    now = int(time.time())
    issuer = Issuer()
    authority = PlatformAuthority(issuer.scope, issuer.public)
    previous = authority.install(issuer.lease(1, now=now))
    builds = {"active": "build-one"}
    observed: list[ForkAuthorization] = []
    allowed = True

    async def authorize(request: ForkAuthorization) -> bool:
        observed.append(request)
        with authority.run() as scoped:
            assert request.pause.run.release_version == scoped.pin.version
            assert request.pause.run.release_scope == issuer.scope
        return request.actor == "reviewer" and allowed

    def factory() -> StateGraph[TrialState, ForkIO, RootInput, Any]:
        return build_trial(authority, builds)

    registration = RegisteredFork(
        factory, revision="revision-one",
        entries=(ForkEntry("begin", "prepare", frozenset({"query", "labels"})),),
        outputs=frozenset({"report", "labels"}),
        authority=authority, approval=ForkApprovalPolicy(authorize),
        child_permissions={
            ("child",): ForkPermissions(frozenset({"catalog"}), frozenset({"audit"})),
        },
    )
    source = factory().compile(checkpointer=MemorySaver())
    production = {"configurable": {"thread_id": "original-native"}}
    versions = {"query": "query-v1", "labels": "labels-v1"}
    fixtures = {"catalog": ReadFixture("fixture-v1", {"query": "wind"}, "synthetic")}
    await source.ainvoke({"query": "wind"}, production, interrupt_before=["begin"])
    checkpoint = await source.aget_state(production)
    assert checkpoint.values["labels"] == ["label:root"]
    history = [item.config async for item in source.aget_state_history(production)]
    snapshot = await registration.export_checkpoint(
        source, thread_id="original-native", checkpoint_id=checkpoint.config["configurable"]["checkpoint_id"],
        node="begin", versions=versions,
    )
    with pytest.raises(ValueError, match="declared schema"):
        registration.workflow({"query": 42})
    async with (
        await registration.fork(snapshot, versions=versions, fixtures=fixtures, arm="candidate") as candidate,
        registration.workflow({"query": "wind"}, fixtures=fixtures, arm="control") as control,
    ):
        branch, root = await asyncio.gather(candidate.run(), control.run())
        assert branch.status == root.status == "paused"
        assert branch.effects == root.effects == []
        assert branch.custom_chunks == root.custom_chunks == 1
        assert branch.pause is not None and root.pause is not None
        assert branch.pause.checkpoint_id and branch.pause.reason == "human_interrupt"
        assert branch.pause.run.release_version == root.pause.run.release_version == previous.version
        assert (branch.pause.run.scope, branch.pause.run.arm, branch.pause.run.read_versions) == (
            "branch", "candidate", tuple(sorted(versions.items())),
        )
        assert (root.pause.run.scope, root.pause.run.arm, root.pause.run.source_checkpoint) == (
            "workflow", "control", None,
        )
        for result in (branch, root):
            assert result.state["labels"] == ["label:root", "label:left", "label:right"]
            assert ("child", "review") in {event.path for event in result.events if event.phase == "paused"}
        assert ("prepare",) not in {event.path for event in branch.events}
        assert ("prepare",) in {event.path for event in root.events}
        answers = {next(iter(branch.interrupts)): "allow"}
        root_answers = {next(iter(root.interrupts)): "allow"}
        with pytest.raises(ValueError, match="current fork approval"):
            await candidate.resume(answers)
        with pytest.raises(ValueError, match="denied"):
            await candidate.approve(branch.pause, answers, actor="visitor")
        approval = await candidate.approve(branch.pause, answers, actor="reviewer")
        with pytest.raises(ValueError, match="current fork approval"):
            await control.resume(root_answers, approval=approval)
        with pytest.raises(ValueError, match="for these responses"):
            await candidate.resume(dict.fromkeys(answers, "altered"), approval=approval)

        # Change both the active release and what a subsequent factory will build.
        builds["active"] = "build-two"
        current = authority.install(issuer.lease(2, now=now))
        allowed = False
        with pytest.raises(ValueError, match="denied"):
            await candidate.resume(answers, approval=approval)
        allowed = True
        resumed = await candidate.resume(answers, approval=approval)
        assert resumed.status == "paused" and resumed.pause is not None
        assert resumed.pause.id != branch.pause.id and resumed.effects == []
        assert resumed.pause.run.release_version == previous.version
        assert {event.task_id for event in branch.events if event.path == ("child", "review")} == {
            event.task_id for event in resumed.events if event.path == ("child", "review")
        }
        second_answers = {next(iter(resumed.interrupts)): "yes"}
        with pytest.raises(ValueError, match="current fork approval"):
            await candidate.resume(second_answers, approval=approval)
        second_approval = await candidate.approve(resumed.pause, second_answers, actor="reviewer")
        results = await asyncio.gather(
            candidate.resume(second_answers, approval=second_approval),
            candidate.resume(second_answers, approval=second_approval),
            return_exceptions=True,
        )
        completed, duplicate = results
        assert not isinstance(completed, BaseException)
        assert isinstance(duplicate, ValueError) and "pending fork interrupts" in str(duplicate)
        assert completed.state == {
            "labels": ["label:root", "label:left", "label:right"],
            "report": "build-one/revision-one/1/allow/yes",
        }
        assert completed.effects == [
            {"name": "audit", "arguments": {"preflight": "wind"}},
            {"name": "audit", "arguments": {"query": "wind"}},
        ]
        assert any(event.path == ("child", "review") and event.phase == "complete" for event in completed.events)
        assert authority.resolve() == current

        fresh = await control.approve(root.pause, root_answers, actor="reviewer")
        revocation = issuer.sign("revoke", {
            "environment": "production", "workflow_digest": issuer.scope.workflow_digest, "generation": 2,
            "actor": "publisher", "version": previous.version, "state": {"id": "production", "generation": 2},
        }, now=now, actor="publisher", cohort=None)
        authority.observe_revocation(revocation)
        with pytest.raises(ValueError, match="revoked"):
            await control.resume(root_answers, approval=fresh)

    assert (await source.aget_state(production)).config == checkpoint.config
    assert [item.config async for item in source.aget_state_history(production)] == history
    assert {request.action for request in observed} == {"approve", "resume"}


async def test_expiring_approval_must_be_renewed_and_bound_to_fresh_answers() -> None:
    """Renew through host authorization, then reject the detached previous grant."""
    now = 100.0
    allowed = True

    def clock() -> float:
        return now

    async def authorize(request: ForkAuthorization) -> bool:
        return allowed and request.actor == "reviewer"

    def ask(state: ReviewState) -> dict[str, str]:
        return {"report": interrupt({"question": "Approve the synthetic report?"})}

    def factory() -> StateGraph[ReviewState, ForkIO, Any, Any]:
        return StateGraph(ReviewState, context_schema=ForkIO).add_node(ask).add_edge(START, "ask")

    registration = RegisteredFork(
        factory, revision="local-v1", entries=(), outputs=frozenset({"report"}),
        approval=ForkApprovalPolicy(authorize, ttl_seconds=5, clock=clock),
    )
    async with registration.workflow({"query": "wind"}) as workflow:
        opened = await workflow.run()
        assert opened.pause is not None
        answers = {next(iter(opened.interrupts)): "approved"}
        stale = await workflow.approve(opened.pause, answers, actor="reviewer")
        now = 105.0
        with pytest.raises(ValueError, match="expired"):
            await workflow.resume(answers, approval=stale)
        allowed = False
        with pytest.raises(ValueError, match="denied"):
            await workflow.renew_pause(opened.pause, actor="reviewer")
        allowed = True
        renewed = await workflow.renew_pause(opened.pause, actor="reviewer")
        assert renewed.checkpoint_id == opened.pause.checkpoint_id and renewed.expires_at == 110.0
        with pytest.raises(ValueError, match="current pause"):
            await workflow.approve(opened.pause, answers, actor="reviewer")
        fresh = await workflow.approve(renewed, answers, actor="reviewer")
        with pytest.raises(ValueError, match="current fork approval"):
            await workflow.resume(answers, approval=stale)
        done = await workflow.resume(answers, approval=fresh)
        assert done.state == {"report": "approved"}


def leaf_factory(
    node: Callable[[ReviewState, Runtime[ForkIO]], dict[str, str]],
    *, saver: MemorySaver | None = None,
) -> StateGraph[ReviewState, ForkIO, Any, Any]:
    """Return a root with a two-level native subgraph for grant and retry checks."""
    leaf = (
        StateGraph(ReviewState, context_schema=ForkIO)
        .add_node("leaf", node, retry_policy=RetryPolicy(
            retry_on=RuntimeError, max_attempts=2, initial_interval=0, jitter=False,
        ))
        .add_edge(START, "leaf")
        .compile(checkpointer=saver)
    )
    parent = StateGraph(ReviewState, context_schema=ForkIO).add_node("inner", leaf).add_edge(START, "inner").compile()
    return StateGraph(ReviewState, context_schema=ForkIO).add_node("outer", parent).add_edge(START, "outer")


async def test_native_child_grants_do_not_widen_and_retries_drop_failed_proposals() -> None:
    """A failed attempt's proposal must stay out even if its retry stages nothing."""
    with pytest.raises(ValueError, match="complete port names"):
        ForkPermissions(effects="rejected-proposal")  # type: ignore[arg-type]

    calls = 0

    def retry(state: ReviewState, runtime: Runtime[ForkIO]) -> dict[str, str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            runtime.context.stage("proposal", {"invalid": True})
            raise RuntimeError("retry once")
        return {"report": "recovered"}

    def read(state: ReviewState, runtime: Runtime[ForkIO]) -> dict[str, str]:
        return {"report": runtime.context.read("catalog", "v1", {"query": state["query"]})}

    grants = ForkPermissions(effects=frozenset({"proposal"}))
    registration = RegisteredFork(
        lambda: leaf_factory(retry), revision="retry-v1", entries=(), outputs=frozenset({"report"}),
        child_permissions={("outer",): grants, ("outer", "inner"): grants},
    )
    async with registration.workflow({"query": "wind"}) as workflow:
        done = await workflow.run()
        assert done.state == {"report": "recovered"} and done.effects == []
        assert calls == 2
        assert any(event.path == ("outer", "inner", "leaf") for event in done.events)

    nested_grants = ForkPermissions(reads=frozenset({"catalog"}))
    denied = RegisteredFork(
        lambda: leaf_factory(read), revision="denied-v1", entries=(), outputs=frozenset(),
        child_permissions={("outer", "inner"): nested_grants},
    )
    fixtures = {"catalog": ReadFixture("v1", {"query": "wind"}, "synthetic")}
    async with denied.workflow({"query": "wind"}, fixtures=fixtures) as workflow:
        with pytest.raises(ValueError, match="no grant for this fork port"):
            await workflow.run()

    mismatch = RegisteredFork(
        lambda: leaf_factory(read), revision="mismatch-v1", entries=(), outputs=frozenset(),
        child_permissions={("outer",): nested_grants, ("outer", "inner"): nested_grants},
    )
    async with mismatch.workflow({"query": "sun"}, fixtures=fixtures) as workflow:
        with pytest.raises(ValueError, match="no matching approved fork fixture"):
            await workflow.run()

    own_saver = RegisteredFork(
        lambda: leaf_factory(read, saver=MemorySaver()), revision="persistent-v1", entries=(), outputs=frozenset(),
    )
    with pytest.raises(ValueError, match="must inherit checkpointing"):
        own_saver.workflow({"query": "wind"})


async def test_native_repeated_visit_receives_its_own_approval_and_task_identity() -> None:
    """Distinguish repeated graph visits from reentry into the paused native task."""
    async def authorize(request: ForkAuthorization) -> bool:
        return request.actor == "reviewer"

    def review(state: ReviewState) -> dict[str, int]:
        visits = state.get("visits", 0)
        interrupt({"visit": visits + 1})
        return {"visits": visits + 1}

    def route(state: ReviewState) -> str:
        return "review" if state["visits"] < 2 else "__end__"

    def factory() -> StateGraph[ReviewState, ForkIO, Any, Any]:
        return (
            StateGraph(ReviewState, context_schema=ForkIO)
            .add_node(review).add_edge(START, "review")
            .add_conditional_edges("review", route, {"review": "review", "__end__": "__end__"})
        )

    registration = RegisteredFork(
        factory, revision="loop-v1", entries=(), outputs=frozenset({"visits"}),
        approval=ForkApprovalPolicy(authorize),
    )
    async with registration.workflow({"query": "wind"}) as workflow:
        first = await workflow.run()
        assert first.pause is not None
        first_answers = dict.fromkeys(first.interrupts, "approved")
        first_approval = await workflow.approve(first.pause, first_answers, actor="reviewer")
        second = await workflow.resume(first_answers, approval=first_approval)
        assert second.pause is not None and second.pause.checkpoint_id != first.pause.checkpoint_id
        assert first.events[-1].task_id != second.events[-1].task_id
        second_answers = dict.fromkeys(second.interrupts, "approved")
        with pytest.raises(ValueError, match="current fork approval"):
            await workflow.resume(second_answers, approval=first_approval)
        second_approval = await workflow.approve(second.pause, second_answers, actor="reviewer")
        done = await workflow.resume(second_answers, approval=second_approval)
        assert done.status == "complete" and done.state == {"visits": 2}

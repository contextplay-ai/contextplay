"""Verify native pause transfers against a disposable local vault."""

import asyncio
import base64
import time
from pathlib import Path
from typing import Any

import pytest
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import StateGraph

from contextplay.integrations.fork_claims import ForkClaims
from contextplay.integrations.fork_store import ForkStore, ForkStoreConfig, ForkStoreScope, ForkTicket
from contextplay.integrations.langgraph_fork import (
    ForkApprovalPolicy,
    ForkAuthorization,
    ForkDurability,
    ForkEntry,
    ForkIO,
    ForkPermissions,
    ReadFixture,
    RegisteredFork,
)
from contextplay.platform import PlatformAuthority
from test_fork_resume import RootInput, TrialState, build_trial
from test_platform import Issuer


FIXTURES = {"catalog": ReadFixture("fixture-v1", {"query": "wind"}, "durable-synthetic-fixture")}
VERSIONS = {"query": "query-v1", "labels": "labels-v1"}
ENTRY = ForkEntry("begin", "prepare", frozenset(VERSIONS))


@pytest.fixture
async def vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ForkStore:
    """Open an enabled vault under an isolated synthetic key."""
    monkeypatch.setenv("TEST_FORK_VAULT_KEY", base64.b64encode(bytes(range(32))).decode())
    return await ForkStore.open(ForkStoreConfig(tmp_path / "vault.sqlite3", "TEST_FORK_VAULT_KEY", enabled=True))


def register(
    vault: ForkStore, issuer: Issuer, *, generation: int = 1, policy_revision: str = "source-policy-1",
    resume_limit: int = 2, decisions: dict[str, bool] | None = None, claims: ForkClaims | None = None,
) -> RegisteredFork:
    """Provision an independent authority and recreate the registered test build."""
    authority = PlatformAuthority(issuer.scope, issuer.public)
    authority.install(issuer.lease(generation, now=int(time.time())))

    async def authorize(request: ForkAuthorization) -> bool:
        with authority.run() as active:
            assert active.pin.version == request.pause.run.release_version
        return request.actor == "reviewer" and (decisions is None or decisions.get(request.action, True))

    def factory() -> StateGraph[TrialState, ForkIO, RootInput, Any]:
        return build_trial(authority, {"active": "one"})

    scope = authority.scope
    return RegisteredFork(
        factory, revision="build-one", entries=(ENTRY,), outputs=frozenset({"labels", "report"}),
        authority=authority, approval=ForkApprovalPolicy(authorize), resume_limit=resume_limit,
        child_permissions={("child",): ForkPermissions(frozenset({"catalog"}), frozenset({"audit"}))},
        durability=ForkDurability(
            store=vault, tenant=scope.tenant, project=scope.project, workflow=scope.workflow,
            policy_revision=policy_revision, claims=claims,
        ),
    )


@pytest.mark.parametrize("branch", [False, True], ids=["root", "suffix"])
async def test_nested_transfers_keep_pin_child_identity_and_effects(vault: ForkStore, branch: bool) -> None:
    """Recover a native child twice with its first response and private proposals intact."""
    issuer = Issuer()
    registration = register(vault, issuer)
    source = build_trial(PlatformAuthority(issuer.scope, issuer.public), {"active": "one"}).compile(
        checkpointer=MemorySaver(),
    )
    original = {"configurable": {"thread_id": "durable-original"}}
    versions = VERSIONS if branch else None
    if branch:
        await source.ainvoke({"query": "wind"}, original, interrupt_before=["begin"])
        state = await source.aget_state(original)
        checkpoint = await registration.export_checkpoint(
            source, thread_id="durable-original", checkpoint_id=state.config["configurable"]["checkpoint_id"],
            node="begin", versions=VERSIONS,
        )
        run = await registration.fork(checkpoint, versions=VERSIONS, fixtures=FIXTURES, arm="candidate")
    else:
        run = registration.workflow({"query": "wind"}, fixtures=FIXTURES, arm="candidate")
    result = await run.run()
    assert result.pause is not None and result.effects == []
    initial = dict.fromkeys(result.interrupts, "first")
    old_approval = await run.approve(result.pause, initial, actor="reviewer")
    with pytest.raises(ValueError, match="denied"):
        await run.suspend(result.pause, actor="visitor")
    ticket = await run.suspend(result.pause, actor="reviewer")
    with pytest.raises(ValueError, match="pending fork interrupts"):
        await run.resume(initial, approval=old_approval)

    restarted = register(vault, issuer, generation=2)
    if branch:
        with pytest.raises(ValueError, match="versions changed"):
            await restarted.restore(
                ticket, actor="reviewer", arm="candidate", fixtures=FIXTURES,
                versions={**VERSIONS, "query": "query-v2"},
            )
    async with await restarted.restore(
        ticket, actor="reviewer", arm="candidate", fixtures=FIXTURES, versions=versions,
    ) as first:
        restored = await first.paused_result()
        assert restored.interrupts == result.interrupts and restored.effects == []
        assert restored.pause is not None and restored.pause.run == result.pause.run
        assert restored.pause.checkpoint_id == result.pause.checkpoint_id
        assert restored.pause.expires_at == result.pause.expires_at and restored.pause.id != result.pause.id
        with pytest.raises(ValueError, match="current fork approval"):
            await first.resume(initial, approval=old_approval)
        approval = await first.approve(restored.pause, initial, actor="reviewer")
        second_pause = await first.resume(initial, approval=approval)
        assert second_pause.pause is not None and second_pause.effects == []
        assert {e.task_id for e in result.events if e.path == ("child", "review")} == {
            e.task_id for e in second_pause.events if e.path == ("child", "review")
        }
        assert not {("child", "preflight"), ("prepare",)} & {e.path for e in second_pause.events}
        new_ticket = await first.suspend(second_pause.pause, actor="reviewer")

    async with await restarted.restore(
        new_ticket, actor="reviewer", arm="candidate", fixtures=FIXTURES, versions=versions,
    ) as second:
        remaining = await second.paused_result()
        assert remaining.pause is not None
        responses = dict.fromkeys(remaining.interrupts, "second")
        approval = await second.approve(remaining.pause, responses, actor="reviewer")
        completed = await second.resume(responses, approval=approval)
        assert completed.state == {
            "labels": ["label:root", "label:left", "label:right"], "report": "one/build-one/1/first/second",
        }
        assert completed.effects == [
            {"name": "audit", "arguments": {"preflight": "wind"}},
            {"name": "audit", "arguments": {"query": "wind"}},
        ]
    if branch:
        assert await source.aget_state(original) == state


async def test_restore_rechecks_evidence_and_claims_once(vault: ForkStore) -> None:
    """Require exact current configuration and allow only one concurrent restore."""
    issuer = Issuer()
    registration = register(vault, issuer)
    run = registration.workflow({"query": "wind"}, fixtures=FIXTURES)
    result = await run.run()
    assert result.pause is not None
    ticket = await run.suspend(result.pause, actor="reviewer")
    for changed in (register(vault, issuer, policy_revision="source-policy-2"),
                    register(vault, issuer, resume_limit=1)):
        with pytest.raises(ValueError, match="registration"):
            await changed.restore(ticket, actor="reviewer", fixtures=FIXTURES)
    with pytest.raises(ValueError, match="fixtures changed"):
        await registration.restore(ticket, actor="reviewer", fixtures={})
    with pytest.raises(ValueError, match="unavailable"):
        await registration.restore(ticket, actor="reviewer", fixtures=FIXTURES, arm="other")
    with pytest.raises(ValueError, match="denied"):
        await registration.restore(ticket, actor="visitor", fixtures=FIXTURES)
    settlements = await asyncio.gather(*(
        registration.restore(ticket, actor="reviewer", fixtures=FIXTURES) for _ in range(4)
    ), return_exceptions=True)
    winners = [item for item in settlements if not isinstance(item, BaseException)]
    assert len(winners) == 1
    assert all(isinstance(item, ValueError) and "unavailable" in str(item)
               for item in settlements if item is not winners[0])
    await winners[0].close()


async def test_grant_withdrawal_while_claiming_denies_activation(
    vault: ForkStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Recheck actor and source grants after the vault commits its claim."""
    decisions: dict[str, bool] = {}
    registration = register(vault, Issuer(), decisions=decisions)
    run = registration.workflow({"query": "wind"}, fixtures=FIXTURES)
    result = await run.run()
    assert result.pause is not None
    ticket = await run.suspend(result.pause, actor="reviewer")
    consume = vault.consume

    async def withdraw(scope: ForkStoreScope, ticket: ForkTicket) -> None:
        await consume(scope, ticket)
        decisions["restore"] = False

    monkeypatch.setattr(vault, "consume", withdraw)
    with pytest.raises(ValueError, match="denied"):
        await registration.restore(ticket, actor="reviewer", fixtures=FIXTURES)
    decisions["restore"] = True
    with pytest.raises(ValueError, match="unavailable"):
        await registration.restore(ticket, actor="reviewer", fixtures=FIXTURES)


async def test_cancelled_save_fences_live_instance(vault: ForkStore, monkeypatch: pytest.MonkeyPatch) -> None:
    """Handle a vault commit followed by cancellation without leaving a dispatchable copy."""
    registration = register(vault, Issuer())
    run = registration.workflow({"query": "wind"}, fixtures=FIXTURES)
    result = await run.run()
    assert result.pause is not None
    responses = dict.fromkeys(result.interrupts, "first")
    old_approval = await run.approve(result.pause, responses, actor="reviewer")
    written: asyncio.Future[ForkTicket] = asyncio.get_running_loop().create_future()
    original_save = vault.save

    async def delayed_save(scope: ForkStoreScope, payload: dict[str, Any], *, expires_at: float) -> ForkTicket:
        ticket = await original_save(scope, payload, expires_at=expires_at)
        written.set_result(ticket)
        await asyncio.Event().wait()
        return ticket

    monkeypatch.setattr(vault, "save", delayed_save)
    save = asyncio.create_task(run.suspend(result.pause, actor="reviewer"))
    ticket = await asyncio.wait_for(written, timeout=5)
    save.cancel()
    with pytest.raises(asyncio.CancelledError):
        await save
    with pytest.raises(ValueError, match="pending fork interrupts"):
        await run.resume(responses, approval=old_approval)
    restored = await registration.restore(ticket, actor="reviewer", fixtures=FIXTURES)
    await restored.close()


async def test_claim_ledger_cancellation_wins_against_pending_restore(
    vault: ForkStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancel during restoration and deny any later use of that transfer."""
    issuer = Issuer()
    claims = await ForkClaims.provision(tmp_path / "claims")
    registration = register(vault, issuer, claims=claims)
    run = registration.workflow({"query": "wind"}, fixtures=FIXTURES)
    result = await run.run()
    assert result.pause is not None
    ticket = await run.suspend(result.pause, actor="reviewer")
    entered = asyncio.Event()
    proceed = asyncio.Event()
    consume = vault.consume

    async def delayed_consume(scope: ForkStoreScope, ticket: ForkTicket) -> None:
        entered.set()
        await proceed.wait()
        await consume(scope, ticket)

    monkeypatch.setattr(vault, "consume", delayed_consume)
    restoring = asyncio.create_task(registration.restore(ticket, actor="reviewer", fixtures=FIXTURES))
    await asyncio.wait_for(entered.wait(), timeout=5)
    try:
        scope = issuer.scope
        await claims.cancel(vault, ForkStoreScope(scope.tenant, scope.project, scope.workflow, "local"), ticket)
    finally:
        proceed.set()
    with pytest.raises(ValueError, match="unavailable"):
        await restoring
    assert await claims.claim(ticket) is False


async def test_restore_keeps_exhausted_resume_budget(vault: ForkStore) -> None:
    """A second pause cannot reset the only resume allocation."""
    registration = register(vault, Issuer(), resume_limit=1)
    run = registration.workflow({"query": "wind"}, fixtures=FIXTURES)
    first = await run.run()
    assert first.pause is not None
    responses = dict.fromkeys(first.interrupts, "approved")
    approval = await run.approve(first.pause, responses, actor="reviewer")
    second = await run.resume(responses, approval=approval)
    assert second.pause is not None
    ticket = await run.suspend(second.pause, actor="reviewer")
    async with await registration.restore(ticket, actor="reviewer", fixtures=FIXTURES) as restored:
        pending = await restored.paused_result()
        responses = dict.fromkeys(pending.interrupts, "again")
        with pytest.raises(ValueError, match="resume limit reached"):
            await restored.resume(responses)

"""Run trusted LangGraph workflows in isolated threads and transfer approved pauses."""

from __future__ import annotations

import asyncio
import json
import math
import time
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, aclosing, nullcontext, suppress
from dataclasses import asdict, dataclass, replace
from importlib.metadata import version
from threading import Lock
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID, uuid4

import rfc8785
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.runnables import RunnableConfig
from langgraph.channels import BinaryOperatorAggregate
from langgraph.checkpoint.memory import MemorySaver
from langgraph.config import get_config
from langgraph.errors import GraphInterrupt
from langgraph.graph import END, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command, Overwrite, StateSnapshot
from pydantic import ValidationError

from ..platform import PlatformAuthority, PlatformPin, PlatformRun
from ..render import digest
from .langgraph_fork_durable import ForkDurability, SuspendedFork
from .langgraph_fork_policy import (
    ForkApproval,
    ForkApprovalPolicy,
    ForkAuthorization,
    ForkPause,
    ForkPermissions,
    ForkRun,
    ForkTaskEvent,
)

if TYPE_CHECKING:
    from .fork_store import ForkTicket

Graph = CompiledStateGraph[Any, Any, Any, Any]


def _encode(value: Any) -> str:
    try:
        encoded = rfc8785.dumps(value)
    except (TypeError, ValueError) as error:
        raise ValueError("fork data must be canonical JSON") from error
    if len(encoded) > 256 * 1024:
        raise ValueError("fork data exceeds the JSON limit")
    return encoded.decode("utf-8")


def _selection(state: Any, fields: frozenset[str]) -> dict[str, Any]:
    if not isinstance(state, dict):
        raise ValueError("fork requires a dictionary state")
    return {key: state[key] for key in sorted(fields) if key in state}


def _graph_path(namespace: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(part.rsplit(":", 1)[0] for part in namespace)


def _policy_now(policy: ForkApprovalPolicy | None) -> float:
    now = time.time() if policy is None else policy.clock()
    if not math.isfinite(now):
        raise ValueError("fork approval clock is invalid")
    return now


def _assert_unexpired(pause: ForkPause, policy: ForkApprovalPolicy | None) -> None:
    if _policy_now(policy) >= pause.expires_at:
        raise ValueError("the fork approval challenge expired")


async def _authorize_pause(
    policy: ForkApprovalPolicy | None,
    pinned: AbstractContextManager[PlatformRun | None],
    request: ForkAuthorization,
) -> None:
    if policy is None or not isinstance(request.actor, str) or not request.actor or len(request.actor) > 128:
        raise ValueError("a fork approval policy and authenticated actor are required")
    if request.action != "renew":
        _assert_unexpired(request.pause, policy)
    with pinned:
        if await policy.authorize(request) is not True:
            raise ValueError("the fork approval policy denied this actor or action")
    if request.action != "renew":
        _assert_unexpired(request.pause, policy)


@dataclass(frozen=True)
class ForkEntry:
    """Explicit node boundary, predecessor writer, and approved state fields."""

    node: str
    after: str
    reads: frozenset[str]
    edits: frozenset[str] = frozenset()


@dataclass(frozen=True)
class ForkSnapshot:
    """Approved canonical state and version metadata from a native checkpoint."""

    revision: str
    thread_id: str
    checkpoint_id: str
    entry: ForkEntry
    reads: tuple[tuple[str, str], ...]
    state_json: str
    state_digest: str


@dataclass(frozen=True)
class ReadFixture:
    """Versioned synthetic fixture with an exact argument match."""

    version: str
    arguments: Any
    result: Any


class ForkIO:
    """Fixture and staged-effect port for trusted replay nodes."""

    def __init__(
        self,
        fixtures: Mapping[str, ReadFixture],
        *,
        run: ForkRun | None = None,
        pin: PlatformPin | None = None,
        child_permissions: Mapping[tuple[str, ...], ForkPermissions] | None = None,
    ) -> None:
        self._fixtures = {
            name: (item.version, _encode(item.arguments), _encode(item.result))
            for name, item in fixtures.items()
        }
        self._run = run
        self._pin = pin
        self._child_permissions = dict(child_permissions or {})
        self._effects: list[dict[str, Any]] = []
        self._pending: dict[str, list[dict[str, Any]]] = {}
        self._child_effects: dict[tuple[str, ...], list[dict[str, Any]]] = {}
        self._lock = Lock()

    @property
    def run(self) -> ForkRun | None:
        """Return the immutable branch or workflow identity shared with native children."""
        return self._run

    @property
    def pin(self) -> PlatformPin | None:
        """Return the verified release pin selected once at native run creation."""
        return self._pin

    def _task(self, name: str, action: Literal["reads", "effects"]) -> str:
        namespace = get_config().get("metadata", {}).get("langgraph_checkpoint_ns", "")
        task = namespace.split("|")
        if ":" not in task[-1]:
            raise ValueError("fork ports require a native task identity")
        parent = _graph_path(tuple(task[:-1]))
        if any(name not in getattr(self._child_permissions.get(parent[:depth], ForkPermissions()), action)
               for depth in range(1, len(parent) + 1)):
            raise ValueError("native child has no grant for this fork port")
        return task[-1].rsplit(":", 1)[1]

    def read(self, name: str, version: str, arguments: Any) -> Any:
        """Read a fixture when its name, version and canonical arguments match."""
        if self._run is not None:
            self._task(name, "reads")
        fixture = self._fixtures.get(name)
        if fixture is None or fixture[:2] != (version, _encode(arguments)):
            raise ValueError("no matching approved fork fixture")
        return json.loads(fixture[2])

    def stage(self, name: str, arguments: Any) -> None:
        """Stage a proposal for the current native task attempt."""
        if not isinstance(name, str) or not name or len(name) > 128:
            raise ValueError("fork effect limit or identity is invalid")
        proposal = {"name": name, "arguments": json.loads(_encode(arguments))}
        task_id = self._task(name, "effects") if self._run is not None else None
        with self._lock:
            target = self._effects
            if task_id is not None:
                target = self._pending.get(task_id)
                if target is None:
                    raise ValueError("fork effects require an observed native task attempt")
            count = len(self._effects) + sum(map(len, self._pending.values()))
            if count + sum(map(len, self._child_effects.values())) >= 32:
                raise ValueError("fork effect limit or identity is invalid")
            target.append(proposal)

    def _begin_attempt(self, task_id: str) -> None:
        with self._lock:
            self._pending[task_id] = []

    def _discard_attempt(self, namespace: tuple[str, ...], *, paused: bool) -> None:
        with self._lock:
            task_id = namespace[-1].rsplit(":", 1)[1]
            self._pending.pop(task_id, None)
            if not paused:
                stale = [path for path in self._child_effects if path[:len(namespace)] == namespace]
                for path in stale:
                    del self._child_effects[path]

    def _finish_task(self, event: ForkTaskEvent) -> None:
        with self._lock:
            pending = self._pending.pop(event.task_id, [])
            if event.phase != "complete":
                return
            task_namespace = (*event.namespace, f"{event.path[-1]}:{event.task_id}")
            pending.extend(self._child_effects.pop(task_namespace, ()))
            if pending:
                target = self._child_effects.setdefault(event.namespace, []) if event.namespace else self._effects
                target.extend(pending)

    def _end_dispatch(self) -> None:
        with self._lock:
            self._pending.clear()

    def effects(self) -> list[dict[str, Any]]:
        """Return a detached copy of the proposed effects."""
        with self._lock:
            return json.loads(_encode(self._effects))

    def _fixture_evidence(self) -> dict[str, list[str]]:
        return {
            name: [version, digest(json.loads(arguments)), digest(json.loads(result))]
            for name, (version, arguments, result) in self._fixtures.items()
        }

    def _effect_state(self) -> dict[str, Any]:
        with self._lock:
            return {
                "effects": json.loads(_encode(self._effects)),
                "child_effects": [[list(path), json.loads(_encode(effects))]
                                  for path, effects in sorted(self._child_effects.items())],
            }

    def _restore_effects(self, saved: SuspendedFork) -> None:
        buffered = dict(saved.child_effects)
        if (len(buffered) != len(saved.child_effects)
                or len(saved.effects) + sum(map(len, buffered.values())) > 32):
            raise ValueError("invalid durable fork effect count or child paths")
        self._effects = saved.effects
        self._child_effects = buffered


class _TaskAttempts(BaseCallbackHandler):
    """Keep failed attempt proposals out of the successful native task result."""

    run_inline = True

    def __init__(self, io: ForkIO) -> None:
        self._io = io
        self._tasks: dict[UUID, tuple[str, ...]] = {}
        self._lock = Lock()

    def on_chain_start(
        self, serialized: dict[str, Any] | None, inputs: Any, *, run_id: UUID,
        name: str | None = None, metadata: dict[str, Any] | None = None,
        tags: list[str] | None = None, **kwargs: Any,
    ) -> None:
        """Open a proposal buffer only at the native graph task boundary."""
        details = metadata or {}
        namespace = details.get("langgraph_checkpoint_ns", "")
        step = details.get("langgraph_step")
        if name == details.get("langgraph_node") and f"graph:step:{step}" in (tags or ()) and ":" in namespace:
            task_id = namespace.rsplit(":", 1)[1]
            with self._lock:
                self._tasks[run_id] = tuple(namespace.split("|"))
                self._io._begin_attempt(task_id)

    def on_chain_error(self, error: BaseException, *, run_id: UUID, **kwargs: Any) -> None:
        """Discard proposals from an errored or interrupted attempt."""
        with self._lock:
            namespace = self._tasks.pop(run_id, None)
            if namespace is not None:
                self._io._discard_attempt(namespace, paused=isinstance(error, GraphInterrupt))

    def on_chain_end(self, outputs: Any, *, run_id: UUID, **kwargs: Any) -> None:
        """Leave successful proposals pending until the native task result arrives."""
        with self._lock:
            self._tasks.pop(run_id, None)


@dataclass(frozen=True)
class ForkResult:
    """Approved state, pending human prompts, and staged effects from a fork."""

    status: Literal["complete", "paused"]
    state: dict[str, Any]
    interrupts: dict[str, Any]
    effects: list[dict[str, Any]]
    pause: ForkPause | None = None
    events: tuple[ForkTaskEvent, ...] = ()
    custom_chunks: int = 0


class LangGraphFork:
    """One isolated execution behind an in-memory checkpoint saver."""

    def __init__(
        self,
        graph: Graph,
        saver: MemorySaver,
        config: RunnableConfig,
        io: ForkIO,
        outputs: frozenset[str],
        *,
        authority: PlatformAuthority | None = None,
        policy: ForkApprovalPolicy | None = None,
        entry_input: dict[str, Any] | None = None,
        resume_limit: int = 20,
        durability: ForkDurability | None = None,
        seed_json: str | None = None,
        topology_digest: str | None = None,
    ) -> None:
        self._graph, self._saver, self._config = graph, saver, config
        self._thread = config["configurable"]["thread_id"]
        self._io, self._outputs = io, outputs
        self._authority, self._policy = authority, policy
        self._entry_input = entry_input
        self._resume_limit = resume_limit
        self._durability, self._seed_json = durability, seed_json
        self._topology_digest = topology_digest
        self._lock = asyncio.Lock()
        self._phase = "ready"
        self._interrupts: frozenset[str] = frozenset()
        self._pause: ForkPause | None = None
        self._approval: ForkApproval | None = None

    def _pinned(self) -> AbstractContextManager[PlatformRun | None]:
        if self._authority is None:
            return nullcontext()
        pin = self._io.pin
        if pin is None:
            raise ValueError("native fork has no verified release pin")
        return self._authority.run(pin.export())

    async def __aenter__(self) -> LangGraphFork:
        """Return this branch for context-managed cleanup."""
        return self

    async def __aexit__(self, *exc: object) -> None:
        """Delete the branch and its checkpoints."""
        await self.close()

    async def close(self) -> None:
        """Discard the branch, including pending human responses and effects."""
        async with self._lock:
            self._clear("closed")

    def _clear(self, phase: Literal["closed", "detached"]) -> None:
        self._phase = phase
        self._io = ForkIO({})
        self._entry_input = self._pause = self._approval = self._seed_json = None
        self._interrupts = frozenset()
        self._saver.delete_thread(self._thread)

    async def suspend(self, pause: ForkPause, *, actor: str) -> ForkTicket:
        """Authorize and transfer the current pause to a single-use host vault ticket."""
        from .fork_checkpoint import dump_checkpoint

        async with self._lock:
            if self._durability is None or self._phase != "paused" or pause != self._pause:
                raise ValueError("durable suspension requires the current pause and an enabled vault")
            await self._verify_checkpoint(pause)
            request = ForkAuthorization("suspend", pause, actor)
            await self._authorize(request)
            checkpoint = await dump_checkpoint(self._saver, self._thread)
            _assert_unexpired(pause, self._policy)
            with self._pinned():
                pin = self._io.pin
                data = {
                    "format": "contextplay.native-fork.v1",
                    "pause": json.loads(rfc8785.dumps(asdict(pause))),
                    "envelope": None if pin is None else pin.export(),
                    "claim_authority": self._durability.claim_authority,
                    "seed_json": self._seed_json,
                    "topology_digest": self._topology_digest,
                    "resume_remaining": self._resume_limit,
                    "checkpoint": checkpoint,
                    **self._io._effect_state(),
                }
            scope = self._durability.scope(pause.run.arm)
            # Even a cancelled writer may commit. Retire the live copy when saving starts.
            try:
                ticket = await self._durability.store.save(scope, data, expires_at=pause.expires_at)
                authorized = False
                try:
                    await self._authorize(request)
                    with self._pinned():
                        _assert_unexpired(pause, self._policy)
                    authorized = True
                finally:
                    if not authorized:
                        # The ticket may have expired while the host callback was in flight.
                        with suppress(ValueError):
                            if self._durability.claims is None:
                                await self._durability.store.cancel(scope, ticket)
                            else:
                                await self._durability.claims.cancel(self._durability.store, scope, ticket)
                return ticket
            finally:
                self._clear("detached")

    async def paused_result(self) -> ForkResult:
        """Read the current approved pause and prompts without dispatching native work."""
        async with self._lock:
            pause = self._pause
            if self._phase != "paused" or pause is None:
                raise ValueError("fork has no active approval challenge")
            with self._pinned():
                snapshot, interrupts = await self._verify_checkpoint(pause)
            return self._result(snapshot, interrupts, pause)

    async def run(self) -> ForkResult:
        """Run the approved entry and its native downstream edges once."""
        async with self._lock:
            if self._phase != "ready":
                raise ValueError("fork is no longer ready")
            with self._pinned():
                return await self._advance(self._entry_input)

    async def approve(self, pause: ForkPause, responses: Mapping[str, Any], *, actor: str) -> ForkApproval:
        """Authorize exact human responses to the currently displayed challenge."""
        async with self._lock:
            if self._policy is None or pause != self._pause:
                raise ValueError("fork approval requires the current pause")
            answers = self._answers(responses)
            await self._verify_checkpoint(pause)
            response_digest = digest(answers)
            await self._authorize(ForkAuthorization("approve", pause, actor, response_digest))
            self._approval = ForkApproval(str(uuid4()), pause.id, actor, response_digest)
            return self._approval

    async def renew_pause(self, pause: ForkPause, *, actor: str) -> ForkPause:
        """Reauthorize the same pinned checkpoint and replace its approval challenge."""
        async with self._lock:
            if self._policy is None or pause != self._pause or self._phase != "paused":
                raise ValueError("fork challenge renewal requires the current pause")
            await self._verify_checkpoint(pause)
            await self._authorize(ForkAuthorization("renew", pause, actor))
            self._pause = replace(pause, id=str(uuid4()), expires_at=self._expires())
            self._approval = None
            return self._pause

    async def resume(self, responses: Mapping[str, Any], *, approval: ForkApproval | None = None) -> ForkResult:
        """Resume the active native interrupts with an exact approval when configured."""
        async with self._lock:
            answers = self._answers(responses)
            if self._resume_limit <= 0:
                raise ValueError("fork resume limit reached")
            pause = self._pause
            if self._policy is not None:
                if (pause is None or approval is None or approval != self._approval
                        or approval.pause_id != pause.id or approval.response_digest != digest(answers)):
                    raise ValueError("resume requires the current fork approval for these responses")
                await self._verify_checkpoint(pause)
                await self._authorize(ForkAuthorization("resume", pause, approval.actor, approval.response_digest))
            elif approval is not None:
                raise ValueError("this local fork does not issue approvals")
            with self._pinned():
                self._approval = self._pause = None
                self._resume_limit -= 1
                return await self._advance(Command(resume=answers))

    def _answers(self, responses: Mapping[str, Any]) -> dict[str, Any]:
        if self._phase != "paused" or set(responses) != self._interrupts:
            raise ValueError("responses must match the pending fork interrupts")
        return json.loads(_encode(dict(responses)))

    def _expires(self) -> float:
        return _policy_now(self._policy) + (300 if self._policy is None else self._policy.ttl_seconds)

    async def _authorize(self, request: ForkAuthorization) -> None:
        await _authorize_pause(self._policy, self._pinned(), request)

    async def _verify_checkpoint(self, pause: ForkPause) -> tuple[StateSnapshot, dict[str, Any]]:
        snapshot = await self._graph.aget_state(self._config)
        interrupts = json.loads(_encode({item.id: item.value for item in snapshot.interrupts}))
        if (snapshot.config["configurable"].get("checkpoint_id") != pause.checkpoint_id
                or not interrupts or digest(interrupts) != pause.interrupt_digest):
            raise ValueError("the native checkpoint or pending interrupts changed")
        return snapshot, interrupts

    def _result(
        self, snapshot: StateSnapshot, interrupts: dict[str, Any], pause: ForkPause | None, *,
        events: tuple[ForkTaskEvent, ...] = (), custom_chunks: int = 0,
    ) -> ForkResult:
        return ForkResult(
            "paused" if interrupts else "complete",
            json.loads(_encode(_selection(snapshot.values, self._outputs))),
            interrupts, self._io.effects(), pause, events, custom_chunks,
        )

    async def _advance(self, command: dict[str, Any] | Command | None) -> ForkResult:
        self._phase = "failed"
        # The seed checkpoint is only used on the first invocation.
        events: list[ForkTaskEvent] = []
        custom_chunks = 0
        try:
            stream = self._graph.astream(
                command, {**self._config, "callbacks": [_TaskAttempts(self._io)]}, context=self._io,
                stream_mode=["tasks", "custom"], subgraphs=True,
            )
            async with aclosing(stream):
                async for namespace, mode, data in stream:
                    if mode == "custom":
                        custom_chunks += 1
                        continue
                    phase: Literal["started", "paused", "complete", "failed"] = "started"
                    if "result" in data:
                        phase = "failed" if data["error"] else "paused" if data["interrupts"] else "complete"
                    event = ForkTaskEvent((*_graph_path(namespace), data["name"]), data["id"], namespace, phase)
                    if len(events) >= 4096:
                        raise ValueError("fork native task event limit reached")
                    if phase != "started":
                        self._io._finish_task(event)
                    events.append(event)
        finally:
            self._io._end_dispatch()
        self._config["configurable"].pop("checkpoint_id", None)
        self._entry_input = None
        snapshot = await self._graph.aget_state(self._config)
        interrupts = {item.id: item.value for item in snapshot.interrupts}
        if snapshot.next and not interrupts:
            raise ValueError("fork stopped without a dynamic human interrupt")
        checked_interrupts = json.loads(_encode(interrupts))
        if interrupts and self._io.run is not None and self._policy is not None:
            self._pause = ForkPause(
                str(uuid4()), self._io.run, snapshot.config["configurable"]["checkpoint_id"],
                digest(checked_interrupts), self._expires(),
            )
        result = self._result(snapshot, checked_interrupts, self._pause,
                              events=tuple(events), custom_chunks=custom_chunks)
        self._interrupts = frozenset(interrupts)
        self._phase = result.status
        return result


class RegisteredFork:
    """Caller-owned registration for a replay-safe native state graph."""

    def __init__(
        self,
        factory: Callable[[], StateGraph[Any, ForkIO, Any, Any]],
        *,
        revision: str,
        entries: tuple[ForkEntry, ...],
        outputs: frozenset[str],
        recursion_limit: int = 20,
        resume_limit: int = 20,
        approval: ForkApprovalPolicy | None = None,
        authority: PlatformAuthority | None = None,
        child_permissions: Mapping[tuple[str, ...], ForkPermissions] | None = None,
        durability: ForkDurability | None = None,
    ) -> None:
        if not revision or not 1 <= recursion_limit <= 100 or not 0 <= resume_limit <= 100:
            raise ValueError("fork registration requires a revision and valid execution limits")
        if authority is not None and approval is None:
            raise ValueError("pinned native execution requires a fork approval policy")
        if durability is not None:
            if approval is None:
                raise ValueError("durable native execution requires a fork approval policy")
            if authority is not None:
                scope = authority.scope
                if (scope.tenant, scope.project, scope.workflow) != (
                    durability.tenant, durability.project, durability.workflow,
                ):
                    raise ValueError("durable fork vault scope must match its release authority")
        if any(not entry.reads or entry.edits - entry.reads for entry in entries):
            raise ValueError("fork edits must be among approved state reads")
        self._entries = {entry.node: entry for entry in entries}
        if len(self._entries) != len(entries):
            raise ValueError("fork entries must be unique")
        self._factory, self._revision = factory, revision
        self._outputs, self._recursion_limit = frozenset(outputs), recursion_limit
        self._resume_limit, self._approval, self._authority = resume_limit, approval, authority
        self._child_permissions = dict(child_permissions or {})
        self._durability = durability

    async def export_checkpoint(
        self,
        source: Graph,
        *,
        thread_id: str,
        checkpoint_id: str,
        node: str,
        versions: Mapping[str, str],
    ) -> ForkSnapshot:
        """Export allowlisted state from an exact caller-approved root checkpoint."""
        entry = self._entries.get(node)
        if entry is None or not thread_id or not checkpoint_id:
            raise ValueError("fork requires an approved node and exact checkpoint identity")
        self._validate_suffix(source, entry)
        approved = self._versions(entry, versions)
        config: RunnableConfig = {"configurable": {"thread_id": thread_id, "checkpoint_id": checkpoint_id}}
        snapshot: StateSnapshot = await source.aget_state(config)
        saved = snapshot.config.get("configurable", {})
        if (not snapshot.created_at or saved.get("thread_id") != thread_id
                or saved.get("checkpoint_id") != checkpoint_id or saved.get("checkpoint_ns")
                or snapshot.next != (entry.node,) or any(task.error for task in snapshot.tasks)):
            raise ValueError("checkpoint is unavailable at the approved node boundary")
        selected = _selection(snapshot.values, entry.reads)
        if selected.keys() != entry.reads:
            raise ValueError("checkpoint is missing approved state reads")
        return ForkSnapshot(
            self._revision, thread_id, checkpoint_id, entry, approved, _encode(selected), digest(selected),
        )

    async def fork(
        self,
        snapshot: ForkSnapshot,
        *,
        versions: Mapping[str, str],
        edits: Mapping[str, Any] | None = None,
        fixtures: Mapping[str, ReadFixture] | None = None,
        arm: str = "local",
        envelope: object | None = None,
    ) -> LangGraphFork:
        """Validate the read set and seed a disposable suffix execution."""
        entry = self._entries.get(snapshot.entry.node)
        if (entry is None or entry != snapshot.entry or self._revision != snapshot.revision
                or snapshot.reads != self._versions(entry, versions)):
            raise ValueError("fork read versions or registration do not match")
        state = json.loads(snapshot.state_json)
        if not isinstance(state, dict) or state.keys() != entry.reads or digest(state) != snapshot.state_digest:
            raise ValueError("fork state does not match its approved digest")
        changes = dict(edits or {})
        if changes.keys() - entry.edits:
            raise ValueError("fork edit is outside the approved state fields")
        seed = json.loads(_encode(state | changes))
        with self._select_pin(envelope) as pinned:
            graph, saver = self._compile()
            self._validate_suffix(graph, entry)
            io, config = self._prepare(seed, arm, fixtures, pinned, snapshot=snapshot)
            # A saved reducer value is a materialized checkpoint value, not a delta.
            writes = {
                key: Overwrite(value) if isinstance(graph.channels.get(key), BinaryOperatorAggregate) else value
                for key, value in seed.items()
            }
            try:
                updated = await graph.aupdate_state(config, writes, as_node=entry.after)
            except KeyError as error:
                raise ValueError("predecessor routing requires a state read absent from the approved snapshot") from error
            restored: StateSnapshot = await graph.aget_state(updated)
            if restored.next != (entry.node,) or _selection(restored.values, entry.reads) != seed:
                raise ValueError("registered graph could not restore the exact approved node entry")
        return self._session(graph, saver, {**updated, "recursion_limit": self._recursion_limit}, io, seed)

    def workflow(
        self,
        entry_input: Mapping[str, Any],
        *,
        fixtures: Mapping[str, ReadFixture] | None = None,
        arm: str = "local",
        envelope: object | None = None,
    ) -> LangGraphFork:
        """Create an isolated native root run with no source checkpoint."""
        entry_json = _encode(dict(entry_input))
        seed = json.loads(entry_json)
        with self._select_pin(envelope) as pinned:
            graph, saver = self._compile()
            try:
                graph.get_input_schema().model_validate_json(entry_json, strict=True)
            except ValidationError:
                raise ValueError("native workflow input does not satisfy its declared schema") from None
            io, config = self._prepare(seed, arm, fixtures, pinned)
        return self._session(graph, saver, config, io, seed, entry_input=seed)

    async def restore(
        self,
        ticket: ForkTicket,
        *,
        actor: str,
        arm: str = "local",
        fixtures: Mapping[str, ReadFixture] | None = None,
        versions: Mapping[str, str] | None = None,
    ) -> LangGraphFork:
        """Reauthorize, restore and consume a paused run using current host inputs."""
        from .fork_checkpoint import load_checkpoint

        durability = self._durability
        if durability is None or self._approval is None:
            raise ValueError("fork restoration requires an enabled vault and approval policy")
        scope = durability.scope(arm)
        saved = SuspendedFork.parse(await durability.store.load(scope, ticket))
        pause, envelope = saved.pause, saved.envelope
        run = pause.run
        seed = json.loads(saved.seed_json)
        if (run.arm != arm or run.revision != self._revision or pause.expires_at != ticket.expires_at
                or not isinstance(seed, dict) or _encode(seed) != saved.seed_json
                or run.registration_digest != self._registration_digest()
                or saved.claim_authority != durability.claim_authority
                or not 0 <= saved.resume_remaining <= self._resume_limit):
            raise ValueError("durable fork registration, scope, or budget changed")
        expected_scope = self._authority.scope if self._authority is not None else None
        if run.release_scope != expected_scope or (envelope is None) != (expected_scope is None):
            raise ValueError("durable fork release authority changed")
        entry = self._entries.get(run.entry or "")
        if run.scope == "branch":
            if (entry is None or not run.source_checkpoint or not run.source_thread or not run.source_state_digest
                    or seed.keys() != entry.reads or run.read_versions != self._versions(entry, versions or {})):
                raise ValueError("durable fork source or read versions changed")
        elif any((run.entry, run.source_checkpoint, run.source_thread, run.source_state_digest,
                  run.read_versions, versions)):
            raise ValueError("a durable workflow root has no source checkpoint read versions")
        with self._select_pin(envelope) as pinned:
            pin = pinned.pin if pinned is not None else None
            if (run.release_pin_digest, run.release_version, run.release_generation) != (
                digest(pin.export()) if pin is not None else None,
                pin.version if pin is not None else None,
                pin.generation if pin is not None else None,
            ):
                raise ValueError("durable fork release pin changed")
        io = ForkIO(fixtures or {}, run=run, pin=pin, child_permissions=self._child_permissions)
        evidence = io._fixture_evidence()
        if (run.fixture_versions != tuple(sorted((name, item[0]) for name, item in evidence.items()))
                or run.fixture_digest != digest(evidence)
                or run.input_digest != digest({"state": seed, "fixtures": evidence})):
            raise ValueError("durable fork input or approved fixtures changed")
        request = ForkAuthorization("restore", pause, actor)
        # Authorize before invoking the factory or decoding native checkpoint values.
        await _authorize_pause(self._approval, self._select_pin(envelope), request)
        with self._select_pin(envelope):
            graph, saver = self._compile()
            if entry is not None and run.scope == "branch":
                self._validate_suffix(graph, entry)
            session = self._session(graph, saver, self._config(run.id), io, seed)
            if session._topology_digest != saved.topology_digest:
                raise ValueError("durable fork graph topology changed")
        activated = False
        try:
            with session._pinned():
                await load_checkpoint(saver, run.id, saved.checkpoint)
                _, interrupts = await session._verify_checkpoint(pause)
                io._restore_effects(saved)
            with session._pinned():
                _assert_unexpired(pause, self._approval)
            # The vault compares the ticket again within its cross-process write transaction.
            await durability.store.consume(scope, ticket)
            if durability.claims is not None:
                with session._pinned():
                    _assert_unexpired(pause, self._approval)
                    if await durability.claims.claim_transfer(request, ticket) is not True:
                        raise ValueError("durable fork transfer claim was denied")
            await session._authorize(request)
            with session._pinned():
                _assert_unexpired(pause, self._approval)
                session._phase = "paused"
                session._interrupts = frozenset(interrupts)
                session._resume_limit = saved.resume_remaining
                session._pause = replace(pause, id=str(uuid4()))
                activated = True
        finally:
            if not activated:
                session._clear("closed")
        return session

    def _config(self, thread_id: str) -> RunnableConfig:
        return {"recursion_limit": self._recursion_limit, "configurable": {"thread_id": thread_id}}

    def _session(
        self, graph: Graph, saver: MemorySaver, config: RunnableConfig, io: ForkIO,
        seed: dict[str, Any], *, entry_input: dict[str, Any] | None = None,
    ) -> LangGraphFork:
        durable = self._durability is not None
        return LangGraphFork(
            graph, saver, config, io, self._outputs, entry_input=entry_input,
            authority=self._authority, policy=self._approval, resume_limit=self._resume_limit,
            durability=self._durability, seed_json=_encode(seed) if durable else None,
            topology_digest=self._topology(graph) if durable else None,
        )

    def _registration_digest(self) -> str | None:
        if self._durability is None or self._approval is None:
            return None
        return digest({
            "revision": self._revision,
            "policy_revision": self._durability.policy_revision,
            "approval_ttl": self._approval.ttl_seconds,
            "claim_authority": self._durability.claim_authority,
            "store_scope": asdict(self._durability.scope("local")),
            "entries": [[entry.node, entry.after, sorted(entry.reads), sorted(entry.edits)]
                        for _, entry in sorted(self._entries.items())],
            "outputs": sorted(self._outputs),
            "recursion_limit": self._recursion_limit,
            "resume_limit": self._resume_limit,
            "child_permissions": [[list(path), sorted(grants.reads), sorted(grants.effects)]
                                  for path, grants in sorted(self._child_permissions.items())],
            "packages": {name: version(name) for name in ("langgraph", "langgraph-checkpoint", "langchain-core")},
        })

    @staticmethod
    def _topology(graph: Graph) -> str:
        builders = [("", graph), *graph.get_subgraphs(recurse=True)]
        shapes = {}
        for path, native in builders:
            diagram = native.get_graph()
            shapes[path] = {
                "nodes": sorted(diagram.nodes),
                "edges": sorted([edge.source, edge.target, edge.conditional, str(edge.data)]
                                for edge in diagram.edges),
                "channels": [[key, type(channel).__module__, type(channel).__qualname__]
                             for key, channel in sorted(native.channels.items())],
            }
        return digest(shapes)

    def _select_pin(self, envelope: object | None) -> AbstractContextManager[PlatformRun | None]:
        if self._authority is None:
            if envelope is not None:
                raise ValueError("a release envelope requires a fork platform authority")
            return nullcontext()
        return self._authority.run(envelope)

    def _compile(self) -> tuple[Graph, MemorySaver]:
        builder = self._factory()
        if not isinstance(builder, StateGraph):
            raise TypeError("fork factory must return an uncompiled StateGraph")
        if self._durability is not None:
            from .fork_checkpoint import ForkMemorySaver

            saver = ForkMemorySaver()
        else:
            saver = MemorySaver()
        graph = builder.compile(checkpointer=saver)
        paths = set()
        for path, child in graph.get_subgraphs(recurse=True):
            if (child.checkpointer is not None or child.store is not None or child.cache is not None
                    or child.interrupt_before_nodes or child.interrupt_after_nodes):
                raise ValueError("native child must inherit checkpointing without its own store, cache or breakpoints")
            paths.add(tuple(path.split("|")))
        if set(self._child_permissions) - paths:
            raise ValueError("fork child grants require a declared native graph path")
        return graph, saver

    def _prepare(
        self,
        seed: dict[str, Any],
        arm: str,
        fixtures: Mapping[str, ReadFixture] | None,
        pinned: PlatformRun | None,
        *,
        snapshot: ForkSnapshot | None = None,
    ) -> tuple[ForkIO, RunnableConfig]:
        if not isinstance(arm, str) or not arm.strip() or len(arm) > 128:
            raise ValueError("fork arm must be a non-empty application identifier")
        supplied = dict(fixtures or {})
        pin = pinned.pin if pinned is not None else None
        io = ForkIO(supplied, pin=pin, child_permissions=self._child_permissions)
        evidence = io._fixture_evidence()
        run = ForkRun(
            id=f"contextplay-fork-{uuid4()}", revision=self._revision,
            scope="branch" if snapshot else "workflow", arm=arm,
            input_digest=digest({
                "state": seed,
                "fixtures": evidence,
            }),
            release_version=pin.version if pin else None,
            release_generation=pin.generation if pin else None,
            release_scope=self._authority.scope if self._authority else None,
            release_pin_digest=digest(pin.export()) if pin else None,
            entry=snapshot.entry.node if snapshot else None,
            source_thread=snapshot.thread_id if snapshot else None,
            source_checkpoint=snapshot.checkpoint_id if snapshot else None,
            read_versions=snapshot.reads if snapshot else (),
            source_state_digest=snapshot.state_digest if snapshot else None,
            fixture_versions=tuple(sorted((name, item[0]) for name, item in evidence.items())),
            fixture_digest=digest(evidence),
            registration_digest=self._registration_digest(),
        )
        io._run = run
        return io, self._config(run.id)

    @staticmethod
    def _validate_suffix(graph: Graph, entry: ForkEntry) -> None:
        edges = graph.get_graph().edges
        if not any(edge.source == entry.after and edge.target == entry.node for edge in edges):
            raise ValueError("registered predecessor does not lead to the approved node")
        suffix = {entry.node}
        while True:
            reachable = suffix | {edge.target for edge in edges if edge.source in suffix and edge.target != END}
            if reachable == suffix:
                break
            suffix = reachable
        if any(edge.target in suffix - {entry.node} and edge.source not in suffix for edge in edges):
            raise ValueError("fork suffix has a downstream dependency outside the approved replay boundary")

    @staticmethod
    def _versions(entry: ForkEntry, versions: Mapping[str, str]) -> tuple[tuple[str, str], ...]:
        if set(versions) != entry.reads or any(
            not isinstance(version, str) or not version or len(version) > 128 for version in versions.values()
        ):
            raise ValueError("fork requires a version for every approved state read")
        return tuple(sorted(versions.items()))

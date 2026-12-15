"""Local approval and evidence types for registered LangGraph executions."""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

from ..platform import PlatformScope


@dataclass(frozen=True, slots=True)
class ForkRun:
    """Identity and input evidence shared by the parent and its native children."""

    id: str
    revision: str
    scope: Literal["branch", "workflow"]
    arm: str
    input_digest: str
    release_version: str | None
    release_generation: int | None
    release_scope: PlatformScope | None = None
    release_pin_digest: str | None = None
    entry: str | None = None
    source_thread: str | None = None
    source_checkpoint: str | None = None
    read_versions: tuple[tuple[str, str], ...] = ()
    source_state_digest: str | None = None
    fixture_versions: tuple[tuple[str, str], ...] = ()
    fixture_digest: str | None = None
    registration_digest: str | None = None


@dataclass(frozen=True, slots=True)
class ForkPause:
    """One expiring human challenge tied to an isolated native checkpoint."""

    id: str
    run: ForkRun
    checkpoint_id: str
    interrupt_digest: str
    expires_at: float
    reason: Literal["human_interrupt"] = "human_interrupt"


@dataclass(frozen=True, slots=True)
class ForkAuthorization:
    """Facts available to the host application when checking a human principal."""

    action: Literal["renew", "approve", "resume", "suspend", "restore"]
    pause: ForkPause
    actor: str
    response_digest: str | None = None


@dataclass(frozen=True, slots=True)
class ForkApproval:
    """Single-use approval issued for an exact challenge and answer digest."""

    id: str
    pause_id: str
    actor: str
    response_digest: str


@dataclass(frozen=True, slots=True)
class ForkApprovalPolicy:
    """Host-provided authorization and validity window for native human approvals."""

    authorize: Callable[[ForkAuthorization], Awaitable[bool]]
    ttl_seconds: int = 300
    clock: Callable[[], float] = time.time

    def __post_init__(self) -> None:
        """Validate the host-configured lifetime."""
        if type(self.ttl_seconds) is not int or not 1 <= self.ttl_seconds <= 86_400:
            raise ValueError("fork approval lifetime must be in 1–86400 seconds")


@dataclass(frozen=True, slots=True)
class ForkPermissions:
    """Synthetic fixture and staged-effect grants for one native child path."""

    reads: frozenset[str] = frozenset()
    effects: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        """Keep child grants immutable and compare complete port names."""
        for names in (self.reads, self.effects):
            if not isinstance(names, frozenset) or any(
                not isinstance(name, str) or not name or len(name) > 128 for name in names
            ):
                raise ValueError("fork child grants must be frozensets of complete port names")


@dataclass(frozen=True, slots=True)
class ForkTaskEvent:
    """Metadata from a native task stream, scoped to one graph dispatch."""

    path: tuple[str, ...]
    task_id: str
    namespace: tuple[str, ...]
    phase: Literal["started", "paused", "complete", "failed"]

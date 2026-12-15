"""Configuration and encrypted handoff format for paused native LangGraph runs."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

import rfc8785
from pydantic import TypeAdapter

from .langgraph_fork_policy import ForkPause

if TYPE_CHECKING:
    from .fork_claims import ForkClaims
    from .fork_store import ForkStore, ForkStoreScope


@dataclass(frozen=True, slots=True, kw_only=True)
class ForkDurability:
    """Bind an explicitly enabled host vault to a workflow and approval policy revision."""

    store: ForkStore
    tenant: str
    project: str
    workflow: str
    policy_revision: str
    claims: ForkClaims | None = None

    def __post_init__(self) -> None:
        """Verify the host's isolated workflow scope and policy identity."""
        if (not isinstance(self.policy_revision, str) or not self.policy_revision.strip()
                or len(self.policy_revision) > 128):
            raise ValueError("durable forks require a versioned approval policy")
        if self.claims is not None:
            from .fork_claims import ForkClaims

            if not isinstance(self.claims, ForkClaims):
                raise ValueError("durable fork claim authority is invalid")
        self.scope("local")

    @property
    def claim_authority(self) -> str | None:
        """Return the independently provisioned claim ledger identity when configured."""
        return None if self.claims is None else self.claims.authority_id

    def scope(self, arm: str) -> ForkStoreScope:
        """Return the tenant, project, workflow and arm bound to one transfer."""
        from .fork_store import ForkStoreScope

        return ForkStoreScope(self.tenant, self.project, self.workflow, arm)


@dataclass(frozen=True, slots=True)
class SuspendedFork:
    """Authenticated host-only wire data for restoring one native pause."""

    format: Literal["contextplay.native-fork.v1"]
    pause: ForkPause
    envelope: dict[str, Any] | None
    claim_authority: str | None
    topology_digest: str
    seed_json: str
    resume_remaining: int
    checkpoint: dict[str, Any]
    effects: list[dict[str, Any]]
    child_effects: list[tuple[tuple[str, ...], list[dict[str, Any]]]]

    @classmethod
    def parse(cls, data: dict[str, Any]) -> SuspendedFork:
        """Reject unknown handoff versions and invalid metadata before hydration."""
        if set(data) != set(cls.__dataclass_fields__):
            raise ValueError("invalid durable fork handoff")
        try:
            return _SUSPENDED.validate_json(rfc8785.dumps(data), strict=True)
        except (TypeError, ValueError):
            raise ValueError("invalid durable fork handoff") from None


_SUSPENDED = TypeAdapter(SuspendedFork)

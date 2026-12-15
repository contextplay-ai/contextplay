"""Host-owned accounting for registered Ollama calls."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from time import monotonic, time
from typing import Annotated, Literal, TypeVar

import httpx
import rfc8785
from pydantic import BaseModel, ConfigDict, Field

from ..dispatch import DispatchConfig, DispatchError, DispatchLedger, DispatchPermit, _unique_object
from ..local import PROVIDER, Profile
from ..render import digest
from .spec import JsonObject, RuntimeError

HOST_ENV = "CONTEXTPLAY_DISPATCH_HOST"
KEY_ENV = "CONTEXTPLAY_RECONCILE_PUBLIC_KEY"
ENDPOINT_ENV = "CONTEXTPLAY_OLLAMA_ENDPOINT"
Hash = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Scope = Literal["prompt", "workflow", "agent", "downstream"]
T = TypeVar("T")


class ArmMetering(BaseModel):
    """One trusted arm identity in the same order as the job's runs."""

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")
    run_id: str = Field(pattern=r"^[A-Za-z0-9._:-]{1,128}$")
    arm: Literal["candidate", "baseline"]
    run_digest: Hash
    pair: Literal[""] | Hash


class MeteringPolicy(DispatchConfig):
    """Trusted worker launch data with the hashes pinned by the host."""

    config_sha256: Hash
    executable_sha256: Hash
    parent_pid: int = Field(gt=1)
    arms: list[ArmMetering] = Field(min_length=1)


class Metering:
    """Serialize guarded dispatches and stop sending after uncertainty or denial."""

    def __init__(self, policy: MeteringPolicy, endpoint: str) -> None:
        """Bind operator files and model destination for this batch."""
        self.policy = policy
        self.endpoint = endpoint
        self._lock = asyncio.Lock()
        self._blocked = False

    @classmethod
    def from_host(cls, arm_count: int, enabled: bool, required: bool) -> Metering | None:
        """Parse launch-only metadata when present and reject inconsistent admission."""
        raw = os.environ.get(HOST_ENV)
        if (raw is not None) != required:
            raise RuntimeError("POLICY_DENIED", "registered dispatch metadata does not match admission")
        if raw is None:
            if enabled and KEY_ENV in os.environ:
                raise RuntimeError("POLICY_DENIED", "registered dispatch metadata is required")
            return None
        try:
            policy = MeteringPolicy.model_validate(json.loads(raw, object_pairs_hook=_unique_object))
            endpoint = Profile.local_endpoint(os.environ[ENDPOINT_ENV])
            key = os.environ[KEY_ENV]
            if not enabled or len(policy.arms) != arm_count or not key or os.getppid() != policy.parent_pid:
                raise ValueError("inconsistent dispatch policy")
        except (ValueError, KeyError, TypeError, RecursionError):
            raise RuntimeError("POLICY_DENIED", "registered dispatch policy is invalid") from None
        return cls(policy, endpoint)

    def _verify_files(self) -> None:
        for name, expected in (
            (self.policy.executable, self.policy.executable_sha256),
            (self.policy.config, self.policy.config_sha256),
        ):
            with Path(name).open("rb") as data:
                if hashlib.file_digest(data, "sha256").hexdigest() != expected:
                    raise DispatchError("POLICY_MISMATCH")

    def _require_parent(self) -> None:
        if os.getppid() != self.policy.parent_pid:
            raise DispatchError("STALE_FENCE")

    def _reserve(
        self, arm: ArmMetering, scope: Scope, agent: str, call: str, visit: int, request: JsonObject,
    ) -> tuple[DispatchLedger, DispatchPermit]:
        self._require_parent()
        self._verify_files()
        self._require_parent()
        ledger = DispatchLedger(self.policy)
        options = request["options"]
        permit = ledger.reserve(
            run_id=arm.run_id, arm=arm.arm, run_digest=arm.run_digest, scope=scope,
            step=digest([arm.pair, agent, call]), visit=visit, request_digest=digest(request),
            request_bytes=len(rfc8785.dumps(request)),
            provider=PROVIDER, model=request["model"], endpoint=self.endpoint,
            max_input_tokens=options["num_ctx"], max_output_tokens=options["num_predict"],
        )
        return ledger, permit

    async def send(
        self, arm: ArmMetering, scope: Scope, agent: str, call: str, visit: int, request: JsonObject,
        timeout: float, revalidate: Callable[[], None],
        provider: Callable[[float, DispatchPermit], Awaitable[tuple[T, int, int]]],
    ) -> T:
        """Send one reserved request and release its response only after settlement."""
        deadline = monotonic() + timeout
        async with self._lock:
            if self._blocked:
                raise RuntimeError("DISPATCH_BLOCKED", "registered dispatch stopped after an earlier denial")
            try:
                ledger, permit = await asyncio.to_thread(self._reserve, arm, scope, agent, call, visit, request)
            except asyncio.CancelledError:
                self._blocked = True
                raise RuntimeError("DISPATCH_UNCERTAIN", "registered reservation did not finish") from None
            except (DispatchError, OSError) as error:
                self._blocked = True
                code = error.code if isinstance(error, DispatchError) else "POLICY_MISMATCH"
                outcome = {
                    "BUDGET_EXHAUSTED": "BUDGET_EXCEEDED", "DISPATCH_BLOCKED": "DISPATCH_BLOCKED",
                    "RATE_LIMITED": "BUDGET_EXCEEDED",
                    "RUN_MISMATCH": "DISPATCH_BLOCKED", "REQUEST_MISMATCH": "DISPATCH_BLOCKED",
                }.get(code, "POLICY_DENIED")
                raise RuntimeError(outcome, "registered dispatch reservation was denied") from None

            try:
                await asyncio.to_thread(self._verify_files)
            except (DispatchError, OSError, asyncio.CancelledError):
                self._blocked = True
                raise RuntimeError("POLICY_DENIED", "registered dispatch policy could not be reverified") from None
            try:
                self._require_parent()
                revalidate()
            except (DispatchError, RuntimeError):
                await self._hold(ledger, permit)
                raise RuntimeError("POLICY_DENIED", "registered dispatch inputs are no longer authorized") from None

            try:
                remaining = min(deadline - monotonic(), permit.expires_at - time() - 0.1)
                if remaining <= 0:
                    raise TimeoutError
                async with asyncio.timeout(remaining):
                    result, input_tokens, output_tokens = await provider(remaining, permit)
            except (asyncio.CancelledError, TimeoutError, httpx.HTTPError, OSError, ValueError, KeyError, TypeError, RecursionError):
                await self._hold(ledger, permit)
                raise RuntimeError("DISPATCH_UNCERTAIN", "registered provider outcome could not be verified") from None

            try:
                self._require_parent()
                await asyncio.to_thread(self._verify_files)
                self._require_parent()
                await asyncio.to_thread(ledger.complete, permit, input_tokens=input_tokens, output_tokens=output_tokens)
            except (DispatchError, OSError, asyncio.CancelledError):
                self._blocked = True
                raise RuntimeError("DISPATCH_UNCERTAIN", "registered provider usage could not be settled") from None
            return result

    async def _hold(self, ledger: DispatchLedger, permit: DispatchPermit) -> None:
        self._blocked = True
        try:
            await asyncio.to_thread(self._verify_files)
            await asyncio.to_thread(ledger.uncertain, permit)
        except (DispatchError, OSError, asyncio.CancelledError):
            # The durable intent is still held if the worker cannot record this transition.
            pass

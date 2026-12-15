"""Fail-closed client for the local Rust provider dispatch ledger."""

from __future__ import annotations

import json
import os
import re
import subprocess
from base64 import b64decode
from binascii import Error as Base64Error
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from time import time
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    data: dict[str, Any] = {}
    for key, value in pairs:
        if key in data:
            raise ValueError("reply repeated an object field")
        data[key] = value
    return data


class DispatchConfig(BaseModel):
    """Operator-owned paths to the ledger executable and campaign YAML."""

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")
    executable: str
    config: str
    config_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @field_validator("executable", "config")
    @classmethod
    def absolute_path(cls, value: str) -> str:
        """Require explicit absolute paths, avoiding shell or PATH resolution."""
        if not Path(value).is_absolute() or "\0" in value:
            raise ValueError("absolute operator path required")
        return value


class DispatchError(RuntimeError):
    """A ledger command failed or could not confirm its outcome."""

    def __init__(self, code: str, *, uncertain: bool = False) -> None:
        """Carry only the ledger's bounded diagnostic code."""
        super().__init__(code)
        self.code = code
        self.uncertain = uncertain


@dataclass(frozen=True, slots=True)
class DispatchPermit:
    """One fenced authorization issued after durable reservation."""

    intent: str
    fence: str = field(repr=False)
    expires_at: int


class DispatchLedger:
    """Reserve and settle model attempts through the operator's local CLI."""

    def __init__(self, settings: DispatchConfig) -> None:
        """Resolve the campaign's public verification key for the child process."""
        self.settings = settings
        try:
            with Path(settings.config).open("rb") as policy_file:
                raw = policy_file.read(16_385)
            if len(raw) > 16_384:
                raise DispatchError("DISPATCH_CONFIG_INVALID")
            self._policy_digest = sha256(raw).hexdigest()
            if settings.config_sha256 is not None and settings.config_sha256 != self._policy_digest:
                raise DispatchError("POLICY_MISMATCH")
            policy = yaml.safe_load(raw.decode("utf-8"))
        except (OSError, UnicodeError, yaml.YAMLError) as error:
            raise DispatchError("DISPATCH_CONFIG_INVALID") from error
        key_env = policy.get("reconcile_key_env") if isinstance(policy, dict) else None
        if not isinstance(key_env, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key_env):
            raise DispatchError("DISPATCH_CONFIG_INVALID")
        key = os.environ.get(key_env, "")
        try:
            if len(b64decode(key, validate=True)) != 32:
                raise DispatchError("DISPATCH_CONFIG_INVALID")
        except (ValueError, Base64Error) as error:
            raise DispatchError("DISPATCH_CONFIG_INVALID") from error
        self._env = {key_env: key}

    def _command(self, operation: dict[str, Any]) -> dict[str, Any]:
        # The executable is operator-provisioned and emits a bounded protocol reply.
        try:
            process = subprocess.run(
                [self.settings.executable, "--config", self.settings.config,
                 "--expected-config-sha256", self._policy_digest],
                input=json.dumps(operation), capture_output=True, text=True, timeout=5, env=self._env,
            )
            reply = json.loads(process.stdout, object_pairs_hook=_unique_object)
        except (OSError, UnicodeError, subprocess.TimeoutExpired, ValueError, TypeError) as error:
            raise DispatchError("DISPATCH_LEDGER_UNAVAILABLE") from error
        if isinstance(reply, dict):
            if process.returncode == 0 and reply.get("ok") is True:
                return reply
            code = reply.get("code")
            if (process.returncode == 2 and reply.get("ok") is False
                and isinstance(code, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", code)):
                raise DispatchError(code)
        raise DispatchError("DISPATCH_LEDGER_UNAVAILABLE")

    def reserve(
        self, *, run_id: str, scope: Literal["prompt", "workflow", "agent", "downstream"],
        arm: Literal["candidate", "baseline"],
        step: str, visit: int, run_digest: str, request_digest: str, provider: str, model: str, endpoint: str,
        max_input_tokens: int, max_output_tokens: int, request_bytes: int | None = None,
    ) -> DispatchPermit:
        """Bind a visit to its exact request, encoded body length and maximum usage.

        Hosts with a byte quota must supply the length of the outgoing UTF-8 JSON body.
        """
        reply = self._command({
            "op": "reserve", "run_id": run_id, "scope": scope, "arm": arm, "step": step, "visit": visit,
            "run_digest": run_digest, "request_digest": request_digest, "provider": provider, "model": model,
            "endpoint": endpoint, "max_input_tokens": max_input_tokens, "max_output_tokens": max_output_tokens,
            **({"request_bytes": request_bytes} if request_bytes is not None else {}),
        })
        intent, fence, expires_at = reply.get("intent"), reply.get("fence"), reply.get("expires_at")
        if (set(reply) != {"ok", "intent", "fence", "expires_at"}
            or not isinstance(intent, str)
            or not re.fullmatch(r"[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}", intent)
            or not isinstance(fence, str) or not re.fullmatch(r"[a-f0-9]{64}", fence)
            or type(expires_at) is not int or not 0 < expires_at - time() <= 86_400):
            raise DispatchError("DISPATCH_PERMIT_INVALID")
        return DispatchPermit(intent, fence, expires_at)

    def complete(self, permit: DispatchPermit, *, input_tokens: int, output_tokens: int) -> None:
        """Settle a provider's measured usage and require a fenced acknowledgement."""
        self._settle(permit, "complete", "completed", input_tokens=input_tokens, output_tokens=output_tokens)

    def uncertain(self, permit: DispatchPermit) -> None:
        """Hold an attempt's reservation for independent reconciliation."""
        self._settle(permit, "uncertain", "uncertain")

    def _settle(self, permit: DispatchPermit, operation: str, state: str, **usage: int) -> None:
        reply = self._command({"op": operation, "intent": permit.intent, "fence": permit.fence, **usage})
        if reply != {"ok": True, "state": state}:
            raise DispatchError("DISPATCH_SETTLEMENT_INVALID")

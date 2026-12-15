"""Verify signed releases off the inference path and resolve immutable local pins."""

from __future__ import annotations

import math
import time
from base64 import b64decode
from dataclasses import dataclass
from threading import RLock
from typing import Literal

import rfc8785
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import BaseModel, ConfigDict, Field

from .trust import SigningTrust
from .render import Bundle, digest


@dataclass(frozen=True, slots=True)
class Scope:
    """The partition and channel this cache is authorized to consume."""

    tenant: str
    project: str
    channel: str = "production"


class ManifestPayload(BaseModel):
    """Signed claims defining the revision and the lifetime of a release pin."""

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")
    tenant: str
    project: str
    channel: str
    generation: int = Field(ge=0, le=9007199254740991)
    revision: str
    bundle: Bundle
    expires_at: int = Field(ge=0, le=9007199254740991)


class KeyedManifest(ManifestPayload):
    """Domain-separated release claims for a named signing key."""

    format: Literal[2]
    key_id: str
    issued_at: int = Field(ge=0, le=9007199254740991)
    epoch: int = Field(gt=0, le=9007199254740991)


class Envelope(BaseModel):
    """Ed25519-signed release payload from the ContextPlay registry."""

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")
    payload: KeyedManifest | ManifestPayload
    signature: str


class ManifestCache:
    """A local, thread-safe cache with monotonic release generations."""

    def __init__(self, scope: Scope, trusted_key: str | SigningTrust) -> None:
        """Load the configured raw, standard-base64 Ed25519 public key."""
        self._scope = scope
        self._key = trusted_key if isinstance(trusted_key, SigningTrust) else Ed25519PublicKey.from_public_bytes(b64decode(trusted_key, validate=True))
        self._manifest: ManifestPayload | None = None
        self._lock = RLock()
        self._signature = ""

    def refresh(self, value: object, *, now: float | None = None) -> ManifestPayload:
        """Verify and install a new envelope without changing existing run pins."""
        envelope = Envelope.model_validate(value).model_copy(deep=True)
        payload = envelope.payload
        signature = b64decode(envelope.signature, validate=True)
        message = rfc8785.dumps(payload.model_dump())
        if isinstance(self._key, SigningTrust):
            if not isinstance(payload, KeyedManifest):
                raise ValueError("versioned manifest required")
            self._key.verify(payload.key_id, payload.epoch, "manifest", message, signature)
            if payload.issued_at > (time.time() if now is None else now):
                raise ValueError("manifest issued in the future")
        elif isinstance(payload, KeyedManifest):
            raise ValueError("named signing trust required")
        else:
            self._key.verify(signature, message)
        if Scope(payload.tenant, payload.project, payload.channel) != self._scope:
            raise ValueError("manifest scope mismatch")
        if digest(payload.bundle) != payload.revision:
            raise ValueError("manifest revision mismatch")
        if payload.expires_at <= (time.time() if now is None else now):
            raise ValueError("manifest expired")
        with self._lock:
            self.check_signer(payload, now=now)
            previous = self._manifest
            if isinstance(previous, KeyedManifest) and isinstance(payload, KeyedManifest) and previous.epoch > payload.epoch:
                raise ValueError("signing epoch regressed")
            if previous and (
                payload.generation < previous.generation
                or (payload.generation == previous.generation and payload.revision != previous.revision)
            ):
                raise ValueError("manifest generation regressed or was reused")
            if (
                previous
                and payload.generation == previous.generation
                and getattr(payload, "key_id", None) == getattr(previous, "key_id", None)
                and getattr(payload, "epoch", None) == getattr(previous, "epoch", None)
                and payload.expires_at < previous.expires_at
            ):
                return previous.model_copy(deep=True)
            self._manifest = payload
            self._signature = envelope.signature
        return payload.model_copy(deep=True)

    def _snapshot(self) -> dict[str, object]:
        with self._lock:
            if not isinstance(self._key, SigningTrust):
                raise ValueError("named signing trust required for snapshots")
            return {"kind": "channel-lease-v1", "trust": self._key.fingerprint(),
                    "pin": {"payload": self.resolve().model_dump(), "signature": self._signature}}

    async def save_snapshot(self, path: str, key: str) -> str:
        """Encrypt a verified lease and return its external checkpoint digest."""
        from .snapshot import write_snapshot

        value = self._snapshot()
        receipt = await write_snapshot(path, key, value)
        if value != self._snapshot():
            raise ValueError("release state changed while writing snapshot")
        return receipt

    @classmethod
    async def from_snapshot(cls, scope: Scope, trust: SigningTrust, path: str,
                            key: str, expected_digest: str) -> ManifestCache:
        """Restore an unexpired channel only under matching independently provisioned trust."""
        from .snapshot import read_snapshot

        value = await read_snapshot(path, key, expected_digest)
        if (set(value) != {"kind", "trust", "pin"} or value["kind"] != "channel-lease-v1"
                or value["trust"] != trust.fingerprint()):
            raise ValueError("invalid release snapshot or changed signing trust")
        cache = cls(scope, trust)
        cache.refresh(value["pin"])
        return cache

    def check_signer(self, manifest: ManifestPayload, *, now: float | None = None) -> None:
        """Fence a previously pinned run on operator key retirement."""
        if isinstance(self._key, SigningTrust) and (
            not isinstance(manifest, KeyedManifest) or not self._key.active(manifest.key_id)
        ):
            raise ValueError("retired signing key")
        stamp = time.time() if now is None else now
        if not math.isfinite(stamp) or stamp < 0 or stamp >= manifest.expires_at:
            raise ValueError("manifest expired or invalid clock")
        if isinstance(manifest, KeyedManifest) and stamp < manifest.issued_at:
            raise ValueError("manifest issued in the future")

    def resolve(self, *, now: float | None = None) -> ManifestPayload:
        """Resolve a verified pin for a new run using local memory only."""
        with self._lock:
            manifest = self._manifest
        if manifest is None or manifest.expires_at <= (time.time() if now is None else now):
            raise ValueError("no unexpired verified release")
        self.check_signer(manifest, now=now)
        return manifest.model_copy(deep=True)

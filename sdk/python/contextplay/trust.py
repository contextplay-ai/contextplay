"""Operator-provisioned trust for versioned ContextPlay release signatures."""

from __future__ import annotations

import re
from base64 import b64decode, b64encode
from threading import RLock
from typing import Literal, Mapping

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .render import digest

_DOMAINS = {
    "manifest": b"ContextPlay\0manifest\0v2\0",
    "platform": b"ContextPlay\0platform\0v2\0",
    "distribution-ack": b"ContextPlay\0distribution-ack\0v1\0",
}


class SigningTrust:
    """Maintain a process-local allowlist with monotonic, irreversible retirement."""

    def __init__(self, epoch: int, keys: Mapping[str, str]) -> None:
        """Initialize from independently provisioned standard-base64 Ed25519 keys."""
        self._epoch = 0
        self._keys: dict[str, Ed25519PublicKey] = {}
        self._history: dict[str, str] = {}
        self._lock = RLock()
        self.rotate(epoch, keys)

    def rotate(self, epoch: int, keys: Mapping[str, str]) -> None:
        """Install a complete trust snapshot atomically. An empty mapping retires all keys."""
        with self._lock:
            if type(epoch) is not int or not self._epoch < epoch <= 9007199254740991:
                raise ValueError("trust epoch must increase")
            incoming = dict(keys)
            parsed = {}
            seen = set(self._history.values())
            for name, encoded in incoming.items():
                if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name):
                    raise ValueError("invalid signing key identifier")
                raw = b64decode(encoded, validate=True)
                if b64encode(raw).decode() != encoded:
                    raise ValueError("invalid signing key encoding")
                if name in self._history:
                    if name not in self._keys or self._history[name] != encoded:
                        raise ValueError("retired or reassigned signing key")
                elif encoded in seen:
                    raise ValueError("aliased signing key")
                parsed[name] = Ed25519PublicKey.from_public_bytes(raw)
                seen.add(encoded)
            self._keys = parsed
            self._history.update(incoming)
            self._epoch = epoch

    def fingerprint(self) -> str:
        """Bind local checkpoints to the exact operator-provisioned active keys and epoch."""
        with self._lock:
            return digest({"epoch": self._epoch, "keys": sorted(
                [name, self._history[name]] for name in self._keys
            )})

    def active(self, name: object) -> bool:
        """Return whether a previously verified key remains authorized."""
        with self._lock:
            return isinstance(name, str) and name in self._keys

    def verify(self, name: object, epoch: object, purpose: Literal["manifest", "platform", "distribution-ack"],
               message: bytes, signature: bytes) -> None:
        """Verify a canonical payload in an authorized protocol domain."""
        with self._lock:
            if not isinstance(name, str) or name not in self._keys:
                raise ValueError("unknown or retired signing key")
            if type(epoch) is not int or not 0 < epoch <= self._epoch:
                raise ValueError("invalid signing epoch")
            domain = _DOMAINS.get(purpose)
            if domain is None:
                raise ValueError("invalid signature domain")
            self._keys[name].verify(signature, domain + message)


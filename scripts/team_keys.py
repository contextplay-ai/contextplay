"""Create and rotate pinned operator envelopes for team data keys."""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
from dataclasses import asdict, dataclass, replace
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

DOMAIN = "contextplay.team-key.v1"
MAX_ENVELOPE_BYTES = 4096
MAX_EPOCH = 9_007_199_254_740_991
SHA256 = re.compile(r"[0-9a-f]{64}")
KEY_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
PIN_FIELDS = {"path", "key_env", "key_id", "epoch", "sha256"}
ENVELOPE_FIELDS = {"format", "tenant", "project", "region", "key_id", "epoch", "wrapped_key"}


@dataclass(frozen=True)
class KeyIdentity:
    """Identity authenticated by a team data key envelope."""

    tenant: str
    project: str
    region: str
    key_id: str
    epoch: int

    def aad(self) -> bytes:
        """Validate and encode the identity as the versioned authenticated data."""
        if (
            any(not isinstance(value, str) or not value for value in (self.tenant, self.project))
            or not isinstance(self.region, str)
            or not self.region.strip()
            or not isinstance(self.key_id, str)
            or not KEY_ID.fullmatch(self.key_id)
            or type(self.epoch) is not int
            or not 1 <= self.epoch <= MAX_EPOCH
        ):
            raise ValueError("Invalid team key identity")
        return json.dumps(
            [DOMAIN, self.tenant, self.project, self.region, self.key_id, self.epoch],
            ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8")


def decode_key(value: str, size: int) -> bytes:
    """Decode only canonical standard Base64 of the expected size."""
    try:
        decoded = base64.b64decode(value, validate=True)
    except (TypeError, ValueError):
        raise ValueError("Invalid team key encoding") from None
    if len(decoded) != size or base64.b64encode(decoded).decode("ascii") != value:
        raise ValueError("Invalid team key encoding")
    return decoded


def environment_key(name: str) -> bytes:
    """Read a canonical 256-bit key from an operator environment variable."""
    if not isinstance(name, str) or not name.strip() or "=" in name or "\0" in name:
        raise ValueError("Invalid team key environment variable name")
    return decode_key(os.environ.get(name, ""), 32)


def unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject duplicate JSON fields at every level."""
    fields: dict[str, Any] = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError("Duplicate key envelope field")
        fields[key] = value
    return fields


def read_envelope(
    path: Path, expected: str, kek: bytes, identity: KeyIdentity | None = None,
) -> tuple[KeyIdentity, bytes]:
    """Authenticate an exact envelope file and its scoped data key."""
    if not isinstance(expected, str) or not SHA256.fullmatch(expected):
        raise ValueError("Expected key envelope SHA-256 must be lowercase hex")
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                raise ValueError("Expected a regular team key envelope file")
            raw = file.read(MAX_ENVELOPE_BYTES + 1)
    except OSError:
        raise ValueError("Unable to read team key envelope file") from None
    if len(raw) > MAX_ENVELOPE_BYTES:
        raise ValueError("Team key envelope exceeds the byte limit")
    if not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), expected):
        raise ValueError("Team key envelope digest mismatch")
    try:
        envelope = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields)
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        raise ValueError("Invalid team key envelope JSON") from None
    if (
        not isinstance(envelope, dict) or envelope.keys() != ENVELOPE_FIELDS
        or type(envelope["format"]) is not int or envelope["format"] != 1
        or not isinstance(envelope["wrapped_key"], str)
    ):
        raise ValueError("Invalid team key envelope format")
    actual = KeyIdentity(
        envelope["tenant"], envelope["project"], envelope["region"],
        envelope["key_id"], envelope["epoch"],
    )
    aad = actual.aad()
    if identity is not None and identity.aad() != aad:
        raise ValueError("Team key envelope identity does not match its pin")
    wrapped = decode_key(envelope["wrapped_key"], 12 + 32 + 16)
    try:
        return actual, AESGCM(kek).decrypt(wrapped[:12], wrapped[12:], aad)
    except InvalidTag:
        raise ValueError("Unable to authenticate team key envelope") from None


def envelope_pin(
    config_path: Path, pin: Any, tenant: str, project: str, region: Any,
) -> tuple[Path, str, str, KeyIdentity]:
    """Bind the operator's relative envelope pin to a tenant, project and region."""
    if (
        not isinstance(pin, dict) or pin.keys() != PIN_FIELDS
        or not isinstance(pin["path"], str) or not pin["path"].strip()
        or Path(pin["path"]).is_absolute() or "\0" in pin["path"]
        or not isinstance(pin["sha256"], str) or not SHA256.fullmatch(pin["sha256"])
        or not isinstance(pin["key_env"], str) or not isinstance(region, str)
    ):
        raise ValueError("Invalid team key envelope pin")
    return (
        config_path.resolve(strict=True).parent / pin["path"], pin["sha256"], pin["key_env"],
        KeyIdentity(tenant, project, region, pin["key_id"], pin["epoch"]),
    )


def publish(path: Path, identity: KeyIdentity, dek: bytes, kek: bytes) -> str:
    """Write, authenticate and atomically publish a private immutable envelope."""
    nonce = os.urandom(12)
    wrapped = nonce + AESGCM(kek).encrypt(nonce, dek, identity.aad())
    payload = {"format": 1, **asdict(identity), "wrapped_key": base64.b64encode(wrapped).decode("ascii")}
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
    if len(raw) > MAX_ENVELOPE_BYTES:
        raise ValueError("Team key envelope exceeds the byte limit")
    digest = hashlib.sha256(raw).hexdigest()
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent) as file:
            file.write(raw)
            file.flush()
            os.fsync(file.fileno())
            _, recovered = read_envelope(Path(file.name), digest, kek, identity)
            if not hmac.compare_digest(dek, recovered):
                raise ValueError("Team key envelope readback failed")
            os.link(file.name, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except FileExistsError:
        raise ValueError("Team key envelope output already exists") from None
    except OSError:
        raise ValueError("Unable to publish team key envelope") from None
    return digest


def main() -> None:
    """Run an operator-only key initialization or rewrap command."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    init = commands.add_parser("init")
    for option in ("--tenant", "--project", "--region", "--key-id", "--key-env"):
        init.add_argument(option, required=True)
    init.add_argument("--import-key-env")
    init.add_argument("--output", type=Path, required=True)
    rewrap = commands.add_parser("rewrap")
    rewrap.add_argument("--input", type=Path, required=True)
    rewrap.add_argument("--output", type=Path, required=True)
    for option in ("--sha256", "--key-env", "--new-key-id", "--new-key-env"):
        rewrap.add_argument(option, required=True)
    args = parser.parse_args()

    try:
        key = environment_key(args.key_env)
        if args.action == "init":
            identity = KeyIdentity(args.tenant, args.project, args.region, args.key_id, 1)
            dek = environment_key(args.import_key_env) if args.import_key_env is not None else os.urandom(32)
            if hmac.compare_digest(dek, key):
                raise ValueError("Use distinct team data and wrapping keys")
        else:
            identity, dek = read_envelope(args.input, args.sha256, key)
            new_key = environment_key(args.new_key_env)
            if identity.key_id == args.new_key_id or hmac.compare_digest(key, new_key):
                raise ValueError("Rewrap requires a new key ID and wrapping key")
            if hmac.compare_digest(dek, new_key):
                raise ValueError("Use distinct team data and wrapping keys")
            key = new_key
            identity = replace(identity, key_id=args.new_key_id, epoch=identity.epoch + 1)
        digest = publish(args.output, identity, dek, key)
    except UnicodeError:
        parser.exit(1, "Team key operation refused. Invalid UTF-8 in team key identity\n")
    except ValueError as error:
        parser.exit(1, f"Team key operation refused. {error}\n")
    sys.stdout.write(json.dumps({"sha256": digest, "key_id": identity.key_id, "epoch": identity.epoch}) + "\n")


if __name__ == "__main__":
    main()

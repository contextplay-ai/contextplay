"""Opt-in, authenticated local storage for already-verified release snapshots."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from hashlib import sha256
from hmac import compare_digest
from pathlib import Path
from typing import Any

import rfc8785
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_MAGIC = b"CPSNAP\x01"
_AAD = b"contextplay.release-snapshot.v1"
_NONCE_BYTES = 12
_TAG_BYTES = 16
_OVERHEAD = len(_MAGIC) + _NONCE_BYTES + _TAG_BYTES
_MAX_PLAINTEXT = 4 * 1024 * 1024
_MAX_WIRE = _OVERHEAD + _MAX_PLAINTEXT
_KEY_FORMAT = re.compile(r"[A-Za-z0-9+/]{43}=")
_DIGEST_FORMAT = re.compile(r"[a-f0-9]{64}")


def _secret(key: str) -> bytes:
    if not isinstance(key, str) or not _KEY_FORMAT.fullmatch(key):
        raise ValueError("Snapshot key must be 32 bytes in canonical standard Base64")
    secret = base64.b64decode(key, validate=True)
    if base64.b64encode(secret).decode("ascii") != key:
        raise ValueError("Snapshot key must be 32 bytes in canonical standard Base64")
    return secret


def _validate_numbers(value: Any) -> None:
    if isinstance(value, float) and value.is_integer() and 2**53 <= abs(value) < 1e21:
        raise ValueError("Snapshot contains an ambiguous interoperable integer")
    if isinstance(value, dict):
        for item in value.values():
            _validate_numbers(item)
    elif isinstance(value, (tuple, list)):
        for item in value:
            _validate_numbers(item)


def _canonical(value: Any) -> bytes:
    if not isinstance(value, dict):
        raise ValueError("Snapshot payload must be a JSON object")
    _validate_numbers(value)
    return rfc8785.dumps(value)


@contextmanager
def _directory(path: Path, *, create: bool) -> Iterator[int]:
    if create:
        path.parent.mkdir(mode=0o700, exist_ok=True)
    descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(descriptor)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError("Snapshot directory must be owned by the current user with mode 0700")
        yield descriptor
    finally:
        os.close(descriptor)


def _write(path: Path, secret: bytes, plaintext: bytes) -> str:
    nonce = os.urandom(_NONCE_BYTES)
    wire = _MAGIC + nonce + AESGCM(secret).encrypt(nonce, plaintext, _AAD)
    with _directory(path, create=True) as directory:
        temporary = ".contextplay-snapshot-" + os.urandom(16).hex()
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
        renamed = False
        try:
            with os.fdopen(descriptor, "wb") as file:
                os.fchmod(file.fileno(), 0o600)
                file.write(wire)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temporary, path.name, src_dir_fd=directory, dst_dir_fd=directory)
            renamed = True
            os.fsync(directory)
            ancestor = os.open(path.parent.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(ancestor)
            finally:
                os.close(ancestor)
        finally:
            if not renamed:
                try:
                    os.unlink(temporary, dir_fd=directory)
                except FileNotFoundError:
                    pass
    return sha256(wire).hexdigest()


def _read(path: Path, secret: bytes, expected: str) -> dict[str, Any]:
    with _directory(path, create=False) as directory:
        descriptor = os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
        with os.fdopen(descriptor, "rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
                raise ValueError("Snapshot must be a regular owner-only file with mode 0600")
            if not _OVERHEAD < info.st_size <= _MAX_WIRE:
                raise ValueError("Snapshot size exceeds its format limits")
            wire = file.read(_MAX_WIRE + 1)
    if not _OVERHEAD < len(wire) <= _MAX_WIRE or not wire.startswith(_MAGIC):
        raise ValueError("Invalid snapshot header or size")
    if not compare_digest(sha256(wire).hexdigest(), expected):
        raise ValueError("Snapshot digest mismatch")
    start = len(_MAGIC)
    end = start + _NONCE_BYTES
    try:
        plaintext = AESGCM(secret).decrypt(wire[start:end], wire[end:], _AAD)
    except InvalidTag as error:
        raise ValueError("Snapshot authentication failed") from error
    try:
        value = json.loads(plaintext)
        if _canonical(value) != plaintext:
            raise ValueError("Noncanonical snapshot payload")
    except (ValueError, UnicodeError, RecursionError) as error:
        raise ValueError("Invalid canonical snapshot payload") from error
    return value


async def write_snapshot(path: str, key: str, value: dict[str, Any]) -> str:
    """Atomically store an encrypted JSON object and return its file's SHA-256 digest."""
    secret = _secret(key)
    plaintext = _canonical(value)
    if len(plaintext) > _MAX_PLAINTEXT:
        raise ValueError("Snapshot payload exceeds 4 MiB")
    return await asyncio.to_thread(_write, Path(path).absolute(), secret, plaintext)


async def read_snapshot(path: str, key: str, digest: str) -> dict[str, Any]:
    """Authenticate the file against an external SHA-256 digest and decrypt its JSON."""
    if not isinstance(digest, str) or not _DIGEST_FORMAT.fullmatch(digest):
        raise ValueError("Expected snapshot digest must be lowercase SHA-256 hex")
    return await asyncio.to_thread(_read, Path(path).absolute(), _secret(key), digest)

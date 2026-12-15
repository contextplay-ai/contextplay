"""Opt-in encrypted storage for paused native executions on one local host."""

from __future__ import annotations

import asyncio
import base64
import json
import math
import os
import re
import sqlite3
import stat
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from hmac import compare_digest
from pathlib import Path
from threading import Lock
from typing import Any

import yaml
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_SCHEMA_VERSION = 1
_APPLICATION_ID = 0x4350464B  # CPFK
_AAD_DOMAIN = b"contextplay.native-fork.pause.v1\x00"
_NONCE_LENGTH = 12
_WIRE_OVERHEAD = _NONCE_LENGTH + 16
_DEFAULT_BYTES = 4 * 1024 * 1024
_MAX_BYTES = 16 * 1024 * 1024
_MAX_CONFIG_BYTES = 16 * 1024
_MAX_JSON_DEPTH = 64
_MAX_SECONDS = 86_400
_HEX_DIGEST = re.compile(r"[0-9a-f]{64}")
_ENV_NAME = re.compile(r"[A-Z_][A-Z0-9_]{0,127}")
_BASE64_KEY = re.compile(r"[A-Za-z0-9+/]{43}=")
_UNAVAILABLE = "durable fork ticket is unavailable"
_OPEN_LOCK = Lock()


class ForkStoreError(ValueError):
    """Sanitized error from durable fork storage or its operator configuration."""


class _ConfigLoader(yaml.SafeLoader):
    def construct_mapping(self, node: yaml.nodes.MappingNode, deep: bool = False) -> dict[Any, Any]:
        values = super().construct_mapping(node, deep)
        if len(values) != len(node.value):
            raise ForkStoreError("duplicate durable fork store setting")
        return values


@dataclass(frozen=True, slots=True)
class ForkStoreConfig:
    """Host-owned path, AES key environment variable, and plaintext size limit."""

    database: Path
    encryption_key_env: str
    enabled: bool = False
    max_payload_bytes: int = _DEFAULT_BYTES

    def __post_init__(self) -> None:
        """Reject invalid operator settings before touching disk or loading a key."""
        if not isinstance(self.database, Path) or not self.database.name:
            raise ForkStoreError("durable fork store requires a database path")
        if not isinstance(self.encryption_key_env, str) or not _ENV_NAME.fullmatch(self.encryption_key_env):
            raise ForkStoreError("durable fork store requires a valid key environment name")
        if type(self.enabled) is not bool:
            raise ForkStoreError("durable fork store enabled must be a boolean")
        if type(self.max_payload_bytes) is not int or not 1 <= self.max_payload_bytes <= _MAX_BYTES:
            raise ForkStoreError("durable fork store payload limit must be in 1–16777216 bytes")

    @classmethod
    def load(cls, path: str | Path) -> ForkStoreConfig:
        """Read trusted YAML at application startup and resolve its relative path."""
        source = Path(path).absolute()
        try:
            with source.open("rb") as settings:
                raw = settings.read(_MAX_CONFIG_BYTES + 1)
            if len(raw) > _MAX_CONFIG_BYTES:
                raise ForkStoreError("durable fork store settings exceed the size limit")
            parsed = yaml.load(raw.decode("utf-8"), Loader=_ConfigLoader)
        except (OSError, UnicodeError, yaml.YAMLError, RecursionError):
            raise ForkStoreError("invalid durable fork store settings") from None
        allowed = {"database", "encryption_key_env", "enabled", "max_payload_bytes"}
        if not isinstance(parsed, dict) or parsed.keys() - allowed:
            raise ForkStoreError("invalid durable fork store settings")
        database = parsed.get("database")
        if not isinstance(database, str) or not database or "\x00" in database:
            raise ForkStoreError("durable fork store requires a database path")
        return cls(
            source.parent / database, parsed.get("encryption_key_env"), parsed.get("enabled", False),
            parsed.get("max_payload_bytes", _DEFAULT_BYTES),
        )


@dataclass(frozen=True, slots=True)
class ForkStoreScope:
    """Trusted tenant, project, workflow and experimental arm of a paused run."""

    tenant: str
    project: str
    workflow: str
    arm: str

    def __post_init__(self) -> None:
        """Bound and validate each scope component before using it for authentication."""
        for value in (self.tenant, self.project, self.workflow, self.arm):
            if not isinstance(value, str) or not value or len(value) > 128 or not value.isprintable():
                raise ForkStoreError("invalid durable fork scope")


def _timestamp(value: float) -> float:
    if type(value) not in (float, int) or not 0 <= value < 2**53:
        raise ForkStoreError("invalid durable fork time")
    return float(value)


@dataclass(frozen=True, slots=True)
class ForkTicket:
    """Opaque handle, expected ciphertext digest, and UTC expiry in Unix seconds."""

    handle: str
    digest: str
    expires_at: float

    def __post_init__(self) -> None:
        """Validate a ticket obtained from the host's independent trusted record."""
        for value in (self.handle, self.digest):
            if not isinstance(value, str) or not _HEX_DIGEST.fullmatch(value):
                raise ForkStoreError("invalid durable fork ticket")
        object.__setattr__(self, "expires_at", _timestamp(self.expires_at))


def _json_budget(value: Any, remaining: int, depth: int = 0) -> int:
    # A conservative lower bound prevents allocating the serialized form of oversized values.
    if remaining < 0 or depth > _MAX_JSON_DEPTH:
        raise ForkStoreError("durable fork payload exceeds JSON limits")
    kind = type(value)
    if kind is dict:
        remaining -= 2
        for key, item in value.items():
            if type(key) is not str:
                raise ForkStoreError("durable fork payload must be strict JSON")
            remaining = _json_budget(key, remaining - 1, depth + 1)
            remaining = _json_budget(item, remaining, depth + 1)
        return remaining
    if kind is list:
        remaining -= 2
        for item in value:
            remaining = _json_budget(item, remaining, depth + 1)
        return remaining
    if kind is str:
        return remaining - len(value) - 2
    if value is None or kind is bool or (kind is int and abs(value) < 2**53):
        return remaining - 1
    if kind is float and math.isfinite(value):
        return remaining - 1
    raise ForkStoreError("durable fork payload must be strict JSON")


def _encode(value: dict[str, Any], limit: int) -> bytes:
    if type(value) is not dict:
        raise ForkStoreError("durable fork payload must be a JSON object")
    if _json_budget(value, limit) < 0:
        raise ForkStoreError("durable fork payload exceeds JSON limits")
    encoder = json.JSONEncoder(sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    data = bytearray()
    try:
        for chunk in encoder.iterencode(value):
            data.extend(chunk.encode("utf-8"))
            if len(data) > limit:
                raise ForkStoreError("durable fork payload exceeds JSON limits")
    except UnicodeError:
        raise ForkStoreError("durable fork payload must be strict JSON") from None
    return bytes(data)


def _aad(scope: ForkStoreScope, handle: str, expiry: float) -> bytes:
    fields = [scope.tenant, scope.project, scope.workflow, scope.arm, handle, expiry]
    return _AAD_DOMAIN + json.dumps(fields, separators=(",", ":")).encode("ascii") + b"\x00"


def _key_from_env(name: str) -> bytes:
    key = os.environ.get(name, "")
    if _BASE64_KEY.fullmatch(key):
        decoded = base64.b64decode(key, validate=True)
        if base64.b64encode(decoded).decode("ascii") == key:
            return decoded
    raise ForkStoreError("durable fork store key must be canonical Base64 for 32 bytes")


def _private_file(info: os.stat_result) -> bool:
    return (stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600
            and info.st_uid == os.getuid() and info.st_nlink == 1)


def _check_storage(path: Path, *, create: bool) -> None:
    if create:
        path.parent.mkdir(mode=0o700, exist_ok=True)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(directory)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ForkStoreError("durable fork directory must be owner-only with mode 0700")
        try:
            info = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            if not create:
                raise
            try:
                descriptor = os.open(path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                     0o600, dir_fd=directory)
            except FileExistsError:
                pass  # Another process created the empty database during startup.
            else:
                try:
                    os.fchmod(descriptor, 0o600)
                finally:
                    os.close(descriptor)
            info = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
        if not _private_file(info):
            raise ForkStoreError("durable fork database must be a mode-0600 regular file without hard links")
        for suffix in ("-journal", "-wal", "-shm"):
            try:
                sidecar = os.stat(path.name + suffix, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if suffix != "-journal" or not _private_file(sidecar):
                raise ForkStoreError("invalid durable fork database journal")
    finally:
        os.close(directory)


class ForkStore:
    """Private SQLite ciphertext store with a single committed consume or cancel per ticket."""

    def __init__(self, config: ForkStoreConfig, clock: Callable[[], float]) -> None:
        """Bind validated startup settings. Host applications create stores with open()."""
        if not config.enabled:
            raise ForkStoreError("durable fork storage is disabled")
        self._path = config.database.absolute()
        self._limit = config.max_payload_bytes
        self._cipher = AESGCM(_key_from_env(config.encryption_key_env))
        self._clock = clock

    @classmethod
    async def open(cls, config: ForkStoreConfig, *, clock: Callable[[], float] = time.time) -> ForkStore:
        """Open the explicitly enabled local store using the key from the operator environment."""
        store = cls(config, clock)
        await asyncio.to_thread(store._initialize)
        return store

    @contextmanager
    def _database(self, *, create: bool = False) -> Iterator[sqlite3.Connection]:
        connection = None
        try:
            # Never open a raw descriptor to an existing SQLite database. Closing it
            # could release fcntl locks held by another connection in this process.
            with _OPEN_LOCK:
                _check_storage(self._path, create=create)
                connection = sqlite3.connect(self._path.as_uri() + "?mode=rw", uri=True, isolation_level=None)
            connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, self._limit + 16_384)
            connection.execute("PRAGMA trusted_schema=OFF")
            connection.execute("PRAGMA synchronous=EXTRA")
            connection.execute("PRAGMA temp_store=MEMORY")
            connection.execute("PRAGMA secure_delete=ON")
            yield connection
        except (OSError, sqlite3.Error):
            raise ForkStoreError("durable fork storage is unavailable") from None
        finally:
            if connection is not None:
                connection.close()

    def _initialize(self) -> None:
        with self._database(create=True) as connection:
            if connection.execute("PRAGMA journal_mode").fetchone() != ("delete",):
                raise ForkStoreError("durable fork store requires SQLite rollback journaling")
            connection.execute("BEGIN IMMEDIATE")
            identity = connection.execute("PRAGMA application_id").fetchone()[0]
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if (identity, version) == (0, 0) and not connection.execute("SELECT 1 FROM sqlite_schema").fetchone():
                connection.execute("CREATE TABLE pauses(handle TEXT PRIMARY KEY, expires_at REAL NOT NULL, "
                                   "wire BLOB NOT NULL) WITHOUT ROWID")
                connection.execute("CREATE INDEX pauses_expiry ON pauses(expires_at)")
                connection.execute(f"PRAGMA application_id={_APPLICATION_ID}")
                connection.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
            elif (identity, version) != (_APPLICATION_ID, _SCHEMA_VERSION):
                raise ForkStoreError("incompatible durable fork database")
            connection.commit()

    async def save(self, scope: ForkStoreScope, payload: dict[str, Any], *, expires_at: float) -> ForkTicket:
        """Encrypt an eligible pause and return a ticket for the host's independent receipt store."""
        return await asyncio.to_thread(self._save, scope, payload, _timestamp(expires_at))

    def _save(self, scope: ForkStoreScope, payload: dict[str, Any], expires_at: float) -> ForkTicket:
        now = _timestamp(self._clock())
        if not now < expires_at <= now + _MAX_SECONDS:
            raise ForkStoreError("durable fork pause expiry must be within the next 86400 seconds")
        plaintext = _encode(payload, self._limit)
        handle = os.urandom(32).hex()
        aad = _aad(scope, handle, expires_at)
        nonce = os.urandom(_NONCE_LENGTH)
        wire = nonce + self._cipher.encrypt(nonce, plaintext, aad)
        ticket = ForkTicket(handle, sha256(aad + wire).hexdigest(), expires_at)
        with self._database() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._check_expiry(ticket)
            connection.execute("INSERT INTO pauses VALUES (?, ?, ?)", (handle, expires_at, wire))
            connection.commit()
        return ticket

    def _check_expiry(self, ticket: ForkTicket) -> None:
        if _timestamp(self._clock()) >= ticket.expires_at:
            raise ForkStoreError(_UNAVAILABLE)

    def _decrypt(self, connection: sqlite3.Connection, scope: ForkStoreScope, ticket: ForkTicket) -> bytes:
        self._check_expiry(ticket)
        row = connection.execute(
            "SELECT wire FROM pauses WHERE handle=? AND expires_at=? AND length(wire) BETWEEN ? AND ?",
            (ticket.handle, ticket.expires_at, _WIRE_OVERHEAD + 2, _WIRE_OVERHEAD + self._limit),
        ).fetchone()
        if not row or not isinstance(row[0], bytes):
            raise ForkStoreError(_UNAVAILABLE)
        wire = row[0]
        aad = _aad(scope, ticket.handle, ticket.expires_at)
        if not compare_digest(sha256(aad + wire).hexdigest(), ticket.digest):
            raise ForkStoreError(_UNAVAILABLE)
        try:
            return self._cipher.decrypt(wire[:_NONCE_LENGTH], wire[_NONCE_LENGTH:], aad)
        except InvalidTag:
            raise ForkStoreError(_UNAVAILABLE) from None

    async def load(self, scope: ForkStoreScope, ticket: ForkTicket) -> dict[str, Any]:
        """Authenticate a trusted current ticket and privately load its payload for validation."""
        return await asyncio.to_thread(self._load, scope, ticket)

    def _load(self, scope: ForkStoreScope, ticket: ForkTicket) -> dict[str, Any]:
        with self._database() as connection:
            plaintext = self._decrypt(connection, scope, ticket)
        try:
            value = json.loads(plaintext)
            if _encode(value, self._limit) != plaintext:
                raise ForkStoreError(_UNAVAILABLE)
        except (ValueError, RecursionError):
            raise ForkStoreError(_UNAVAILABLE) from None
        self._check_expiry(ticket)
        return value

    async def consume(self, scope: ForkStoreScope, ticket: ForkTicket) -> None:
        """Commit single-use consumption before the freshly authorized caller dispatches work."""
        await asyncio.to_thread(self._discard, scope, ticket)

    async def cancel(self, scope: ForkStoreScope, ticket: ForkTicket) -> None:
        """Remove an authenticated pending pause before any caller can consume it."""
        await asyncio.to_thread(self._discard, scope, ticket)

    async def retire_claimed(self, scope: ForkStoreScope, ticket: ForkTicket) -> None:
        """Clean up a fenced transfer even if a concurrent restore has already deleted the row."""
        await asyncio.to_thread(self._discard, scope, ticket, already_claimed=True)

    def _discard(self, scope: ForkStoreScope, ticket: ForkTicket, *, already_claimed: bool = False) -> None:
        with self._database() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if already_claimed and not connection.execute(
                "SELECT 1 FROM pauses WHERE handle=?", (ticket.handle,),
            ).fetchone():
                return
            self._decrypt(connection, scope, ticket)
            cursor = connection.execute(
                "DELETE FROM pauses WHERE handle=? AND expires_at=?", (ticket.handle, ticket.expires_at),
            )
            if cursor.rowcount != 1 or connection.execute(
                "SELECT 1 FROM pauses WHERE handle=?", (ticket.handle,),
            ).fetchone():
                raise ForkStoreError(_UNAVAILABLE)
            self._check_expiry(ticket)
            connection.commit()

    async def purge_expired(self) -> int:
        """Remove up to 128 expired records from the operator-owned database."""
        return await asyncio.to_thread(self._purge_expired)

    def _purge_expired(self) -> int:
        with self._database() as connection:
            cursor = connection.execute(
                "DELETE FROM pauses WHERE handle IN (SELECT handle FROM pauses "
                "WHERE expires_at<=? ORDER BY expires_at LIMIT 128)", (_timestamp(self._clock()),),
            )
            return cursor.rowcount

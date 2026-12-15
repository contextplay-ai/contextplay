"""Optional independent single-use receipts for recovery of a local fork vault."""

from __future__ import annotations

import asyncio
import os
import re
import stat
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from hmac import compare_digest
from pathlib import Path
from typing import Self

from .fork_store import ForkStore, ForkStoreScope, ForkTicket
from .langgraph_fork_policy import ForkAuthorization

_IDENTITY = ".contextplay-claims-v1"
_CREATE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW


@contextmanager
def _open_directory(path: Path) -> Iterator[int]:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
        try:
            info = os.fstat(fd)
            if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
                raise ValueError("claim directory must be owner-only with mode 0700")
            yield fd
        finally:
            os.close(fd)
    except OSError:
        raise ValueError("independent fork claim authority unavailable") from None


def _initialize(path: Path) -> str:
    # Provisioning is explicit. A worker must never replace a missing authority.
    path.mkdir(mode=0o700, exist_ok=False)
    with _open_directory(path) as directory:
        identity = os.urandom(32)
        descriptor = os.open(_IDENTITY, _CREATE, 0o600, dir_fd=directory)
        with os.fdopen(descriptor, "wb") as file:
            file.write(identity)
            file.flush()
            os.fsync(file.fileno())
        os.fsync(directory)
        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    return sha256(identity).hexdigest()


@dataclass(frozen=True, slots=True)
class ForkClaims:
    """Claim opaque ticket digests once on a separately protected POSIX volume.

    All processes must use one current directory. Restoring the directory itself
    to an earlier state is outside this local recovery protocol.
    """

    directory: Path
    authority_id: str

    def __post_init__(self) -> None:
        """Require a host-pinned directory identity and a stable absolute path."""
        if not isinstance(self.directory, Path) or not self.directory.is_absolute():
            raise ValueError("claim authority requires an absolute path")
        if not isinstance(self.authority_id, str) or not re.fullmatch(r"[0-9a-f]{64}", self.authority_id):
            raise ValueError("invalid claim authority identity")

    @classmethod
    async def provision(cls, directory: Path) -> Self:
        """Create a new private directory once and return the identity to pin independently."""
        path = directory.absolute()
        return cls(path, await asyncio.to_thread(_initialize, path))

    def _claim(self, ticket: ForkTicket) -> bool:
        with _open_directory(self.directory) as directory:
            descriptor = os.open(_IDENTITY, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            with os.fdopen(descriptor, "rb") as identity:
                info = os.fstat(descriptor)
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid()
                        or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size != 32
                        or not compare_digest(sha256(identity.read(33)).hexdigest(), self.authority_id)):
                    raise ValueError("independent fork claim authority changed")
            if time.time() >= ticket.expires_at:
                return False
            # The marker never contains answers, task data, a ticket handle or an actor.
            name = sha256(b"contextplay.claim.v1\x00" + bytes.fromhex(ticket.digest)).hexdigest()
            try:
                marker = os.open(name, _CREATE, 0o600, dir_fd=directory)
            except FileExistsError:
                return False
            try:
                os.fsync(marker)
            finally:
                os.close(marker)
            os.fsync(directory)
            return time.time() < ticket.expires_at

    async def claim(self, ticket: ForkTicket) -> bool:
        """Return true once for an authenticated ticket under the configured authority."""
        return await asyncio.to_thread(self._claim, ticket)

    async def claim_transfer(self, request: ForkAuthorization, ticket: ForkTicket) -> bool:
        """Fence a previously authorized restore before handing out the native session."""
        if request.action != "restore" or request.pause.expires_at != ticket.expires_at:
            return False
        return await self.claim(ticket)

    async def cancel(self, store: ForkStore, scope: ForkStoreScope, ticket: ForkTicket) -> None:
        """Fence an authenticated pause across backups before retiring its local ciphertext."""
        pause = await store.load(scope, ticket)
        if pause.get("claim_authority") != self.authority_id:
            raise ValueError("pause belongs to a different claim authority")
        if not await self.claim(ticket):
            raise ValueError("durable fork ticket already claimed or expired")
        await store.retire_claimed(scope, ticket)

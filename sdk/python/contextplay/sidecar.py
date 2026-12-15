"""Authenticated asynchronous transport for the bounded local planner and renderer."""

from __future__ import annotations

import asyncio
import math
import os
import stat
import sys
from hmac import compare_digest, new
from pathlib import Path
from secrets import token_bytes
from typing import Any

from .planner import (
    MAX_DOCUMENT_BYTES,
    Accepted,
    PlannerUnavailable,
    Rejected,
    _decode_decision,
    _encode_decision,
    _invalid_decision,
)
from .renderer import MAX_REPORT, _decode_report, _encode_render, _invalid_render

_TAG_BYTES = 32
_MAX_SOCKET_PATH = 107 if sys.platform.startswith("linux") else 103


class Sidecar:
    """Use one authenticated Unix socket connection per planning or rendering call."""

    def __init__(self, path: Path, key: bytes, timeout: float = 5.0) -> None:
        """Configure an operator-owned socket, 32-byte key and round-trip deadline."""
        if not isinstance(path, Path) or not path.is_absolute():
            raise ValueError("the sidecar socket needs an absolute path")
        encoded = os.fsencode(path)
        if b"\0" in encoded or len(encoded) > _MAX_SOCKET_PATH:
            raise ValueError("invalid sidecar socket path")
        if not isinstance(key, bytes) or len(key) != _TAG_BYTES:
            raise ValueError("the sidecar key needs 32 bytes")
        if (not isinstance(timeout, (int, float)) or isinstance(timeout, bool)
                or not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("the sidecar timeout must be finite and positive")
        self._path = path
        self._key = key
        self._timeout = timeout

    async def plan(self, document: object) -> Accepted | Rejected:
        """Request one isolated replay decision without launching a fallback process."""
        deadline = asyncio.get_running_loop().time() + self._timeout
        payload = _encode_decision(document)
        if payload is None:
            return _invalid_decision()
        output = await self._exchange(1, payload, MAX_DOCUMENT_BYTES + 1024, deadline)
        result = _decode_decision(output, strict_utf8=True)
        self._check_deadline(deadline)
        return result

    async def render(self, document: object) -> dict[str, Any]:
        """Render resolved inputs and independently validate the host's response."""
        deadline = asyncio.get_running_loop().time() + self._timeout
        payload = _encode_render(document)
        if payload is None:
            return _invalid_render()
        output = await self._exchange(2, payload, MAX_REPORT, deadline)
        result = _decode_report(payload, output)
        self._check_deadline(deadline)
        return result

    @staticmethod
    def _check_deadline(deadline: float) -> None:
        if asyncio.get_running_loop().time() >= deadline:
            raise PlannerUnavailable("trusted sidecar deadline elapsed")

    def _check_path(self) -> None:
        uid = os.geteuid()
        parent = self._path.parent.lstat()
        socket = self._path.lstat()
        if (self._path.resolve(strict=True) != self._path
                or parent.st_uid != uid or stat.S_IMODE(parent.st_mode) != 0o700
                or not stat.S_ISDIR(parent.st_mode)
                or socket.st_uid != uid or stat.S_IMODE(socket.st_mode) != 0o600
                or not stat.S_ISSOCK(socket.st_mode)):
            raise ValueError("sidecar socket permissions or ownership are unsafe")

    def _mac(self, *parts: bytes) -> bytes:
        signer = new(self._key, digestmod="sha256")
        for part in parts:
            signer.update(part)
        return signer.digest()

    async def _exchange(self, op: int, payload: bytes, maximum: int, deadline: float) -> bytes:
        writer: asyncio.StreamWriter | None = None
        try:
            async with asyncio.timeout_at(deadline):
                self._check_path()
                self._check_deadline(deadline)
                reader, writer = await asyncio.open_unix_connection(self._path)
                hello = b"CP01" + bytes([op]) + token_bytes(_TAG_BYTES)
                writer.write(hello)
                await writer.drain()
                challenge = await reader.readexactly(2 * _TAG_BYTES)
                nonce = challenge[:_TAG_BYTES]
                if not compare_digest(challenge[_TAG_BYTES:], self._mac(b"server", hello, nonce)):
                    raise ValueError("invalid sidecar challenge")

                size = len(payload).to_bytes(4, "big")
                request_mac = self._mac(b"request", hello, nonce, size, payload)
                self._check_deadline(deadline)
                writer.writelines((size, payload, request_mac))
                await writer.drain()
                writer.write_eof()

                header = await reader.readexactly(4)
                length = int.from_bytes(header, "big")
                if length > maximum:
                    raise ValueError("oversized sidecar response")
                response = await reader.readexactly(length)
                tag = await reader.readexactly(_TAG_BYTES)
                if not compare_digest(tag, self._mac(b"response", hello, nonce, request_mac, header, response)):
                    raise ValueError("invalid sidecar response signature")
                if await reader.read(1):
                    raise ValueError("trailing sidecar response")
                self._check_deadline(deadline)
                return response
        except (OSError, EOFError, RuntimeError, ValueError):
            raise PlannerUnavailable("trusted sidecar unavailable or incompatible") from None
        finally:
            if writer is not None:
                writer.transport.abort()

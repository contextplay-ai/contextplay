"""Sign customer control requests and verify replies before exposing a grant."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import ipaddress
import json
import logging
import os
import re
import time
from base64 import b64decode, b64encode
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
import rfc8785
import yaml
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

REQUEST = b"ContextPlay\0customer-request\0v1\0"
RESPONSE = b"ContextPlay\0customer-response\0v1\0"
SIGNATURE = "x-contextplay-signature"
MAX_BYTES = 16384
OPERATIONS = {
    "enroll",
    "pull",
    "heartbeat",
    "complete",
    "fail",
    "submit",
    "status",
    "cancel",
}


class CustomerError(Exception):
    """Sanitized failure without server text, key material or job contents."""

    def __init__(self, code: str, status: int = 0) -> None:
        super().__init__(code)
        self.code = code
        self.status = status


def _decode(value: str, length: int) -> bytes:
    data = b64decode(value, validate=True)
    if len(data) != length or b64encode(data).decode() != value:
        raise ValueError("Noncanonical key or signature")
    return data


class Client:
    """Use an operator-pinned control identity with one scoped signing key."""

    def __init__(self, config: dict[str, Any]) -> None:
        fields = {
            "url",
            "actor",
            "tenant",
            "project",
            "region",
            "signing_key_env",
            "control_public_key",
        }
        if (
            not isinstance(config, dict)
            or set(config) != fields
            or not all(isinstance(v, str) for v in config.values())
        ):
            raise CustomerError("CONFIG_ERROR")
        self.config = config.copy()
        self._scope = {k: config[k] for k in ("actor", "tenant", "project", "region")}
        try:
            url = urlsplit(config["url"])
            if (
                url.username is not None
                or url.password is not None
                or not url.hostname
                or url.path not in ("", "/")
                or url.query
                or url.fragment
                or url.port == 0
                or url.scheme not in {"http", "https"}
                or not re.fullmatch(r"https?://[A-Za-z0-9.\[\]:-]+/?", config["url"])
                or (
                    url.scheme == "http"
                    and not ipaddress.ip_address(url.hostname).is_loopback
                )
                or any(
                    not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", v)
                    for v in self._scope.values()
                )
            ):
                raise ValueError
            self._base = config["url"].rstrip("/")
            self._key = Ed25519PrivateKey.from_private_bytes(
                _decode(os.environ[config["signing_key_env"]], 32)
            )
            self._pin = config["control_public_key"]
            self._control = Ed25519PublicKey.from_public_bytes(_decode(self._pin, 32))
            if (
                self._key.public_key().public_bytes_raw()
                == self._control.public_bytes_raw()
            ):
                raise ValueError
        except (ValueError, TypeError, KeyError):
            raise CustomerError("CONFIG_ERROR") from None

    def prepare(self, op: str, body: dict[str, Any]) -> tuple[bytes, str]:
        """Create a canonical request with a new nonce for every transport attempt."""
        if op not in OPERATIONS or not isinstance(body, dict):
            raise CustomerError("INVALID_REQUEST")
        message = rfc8785.dumps(
            {
                **self._scope,
                "control": self._pin,
                "op": op,
                "nonce": str(uuid4()),
                "timestamp": int(time.time()),
                "body": body,
            }
        )
        if len(message) > MAX_BYTES:
            raise CustomerError("INVALID_REQUEST")
        return message, b64encode(self._key.sign(REQUEST + message)).decode()

    def verify(
        self, request: bytes, raw: bytes, status: int, signature: str
    ) -> dict[str, Any]:
        """Verify audience, operation, nonce and body through the signed request hash."""
        try:
            self._control.verify(_decode(signature, 64), RESPONSE + raw)
            envelope = json.loads(raw)
            if (
                not isinstance(envelope, dict)
                or set(envelope) != {"request_sha256", "timestamp", "status", "body"}
                or rfc8785.dumps(envelope) != raw
                or envelope["request_sha256"] != hashlib.sha256(request).hexdigest()
                or type(envelope["timestamp"]) is not int
                or abs(int(time.time()) - envelope["timestamp"]) > 15
                or envelope["status"] != status
                or not isinstance(envelope["body"], dict)
            ):
                raise ValueError
        except (InvalidSignature, ValueError, TypeError, RecursionError):
            raise CustomerError("INVALID_REPLY") from None
        body = envelope["body"]
        if status not in (200, 202):
            code = body.get("code")
            if isinstance(code, str) and re.fullmatch(r"[A-Z_]{1,64}", code):
                raise CustomerError(code, status)
            raise CustomerError("INVALID_REPLY")
        return body

    def call(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        """Send one signed request without redirects, retries, ambient proxies or cookies."""
        return asyncio.run(self._exchange(op, body))

    async def _exchange(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        message, signature = self.prepare(op, body)
        headers = {
            SIGNATURE: signature,
            "content-type": "application/json",
            "accept-encoding": "identity",
        }
        try:
            async with (
                asyncio.timeout(2),
                httpx.AsyncClient(
                    timeout=2,
                    trust_env=False,
                    follow_redirects=False,
                ) as client,
                client.stream(
                    "POST",
                    self._base + "/v1/customer/" + op,
                    content=message,
                    headers=headers,
                ) as response,
            ):
                signatures = response.headers.get_list(SIGNATURE)
                if len(signatures) != 1 or "content-encoding" in response.headers:
                    raise CustomerError("INVALID_REPLY")
                raw = bytearray()
                async for block in response.aiter_raw():
                    if len(raw) + len(block) > MAX_BYTES:
                        raise CustomerError("INVALID_REPLY")
                    raw.extend(block)
                return self.verify(
                    message, bytes(raw), response.status_code, signatures[0]
                )
        except (httpx.HTTPError, TimeoutError):
            raise CustomerError("UNAVAILABLE") from None


def descriptor(path: Path) -> dict[str, Any]:
    """Refuse a private fixture or other accidental payload before any upload."""
    if path.stat().st_size > MAX_BYTES:
        raise CustomerError("INVALID_DESCRIPTOR")
    task = yaml.safe_load(path.read_bytes())
    hashes = {"application", "cli", "artifact", "policy"}
    limits = {"cpu", "memory_mb", "max_calls"}
    if (
        not isinstance(task, dict)
        or set(task)
        != hashes
        | limits
        | {"framework", "codec", "scope", "compare", "policy_expires_at"}
        or any(
            not isinstance(task[k], str) or not re.fullmatch("[a-f0-9]{64}", task[k])
            for k in hashes
        )
        or any(type(task[k]) is not int or not 1 <= task[k] <= 1048576 for k in limits)
        or type(task["policy_expires_at"]) is not int
        or not 1 <= task["policy_expires_at"] < 2**53
        or task["framework"] != "contextplay-0.1.0"
        or task["codec"] != "slides-v1"
        or task["scope"] not in ("prompt", "workflow")
        or type(task["compare"]) is not bool
    ):
        raise CustomerError("INVALID_DESCRIPTOR")
    return task


def main() -> None:
    """Submit an approved descriptor, inspect status or cancel a job as its owner."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    commands = parser.add_subparsers(dest="op", required=True)
    submit = commands.add_parser("submit")
    submit.add_argument("--task", type=Path, required=True)
    submit.add_argument("--key", required=True, help="Reuse this UUID on retry")
    for name in ("status", "cancel"):
        commands.add_parser(name).add_argument("job_id")
    args = parser.parse_args()
    try:
        client = Client(yaml.safe_load(args.config.read_bytes()))
        identifier = args.key if args.op == "submit" else args.job_id
        if str(UUID(identifier)) != identifier:
            raise CustomerError("INVALID_IDENTIFIER")
        body = (
            {"key": args.key, "task": descriptor(args.task)}
            if args.op == "submit"
            else {"job_id": args.job_id}
        )
        reply = client.call(args.op, body)
        os.write(1, rfc8785.dumps(reply) + b"\n")
    except (CustomerError, OSError, yaml.YAMLError, ValueError, TypeError) as exc:
        logging.getLogger(__name__).error(
            "%s",
            exc.code if isinstance(exc, CustomerError) else "INVALID_CONFIGURATION",
        )
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()

"""Verify a complete governance decision chain with an independent Ed25519 key."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, NoReturn

import rfc8785
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

DOMAIN = b"ContextPlay\0governance\0v1\0"
FORMAT = "contextplay-governance-checkpoint-v1"
DIGEST = re.compile(r"[a-f0-9]{64}", re.ASCII)
MAX_SAFE_INTEGER = (1 << 53) - 1


def _unique_object(entries: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for name, value in entries:
        if name in result:
            raise ValueError("JSON contains a duplicate key")
        result[name] = value
    return result


def _reject_constant(_: str) -> NoReturn:
    raise ValueError("JSON contains a non-finite number")


def _load(path: Path) -> Any:
    return json.loads(
        path.read_text(encoding="utf-8"),
        object_pairs_hook=_unique_object,
        parse_constant=_reject_constant,
    )


def _fields(value: Any, fields: set[str], name: str) -> dict[str, Any]:
    if not isinstance(value, dict) or value.keys() != fields:
        raise ValueError(f"{name} has missing or unexpected fields")
    return value


def _base64(value: Any, size: int, name: str) -> bytes:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be standard Base64")
    try:
        raw = base64.b64decode(value, validate=True)
    except ValueError as error:
        raise ValueError(f"{name} must be standard Base64") from error
    if len(raw) != size or value != base64.b64encode(raw).decode("ascii"):
        raise ValueError(f"{name} has an invalid encoding or length")
    return raw


def _integer(value: Any, minimum: int) -> bool:
    return type(value) is int and minimum <= value <= MAX_SAFE_INTEGER


def _digest(value: Any) -> bool:
    return isinstance(value, str) and DIGEST.fullmatch(value) is not None


def _checkpoint(
    document: Any,
    key: Ed25519PublicKey,
    tenant: str,
    project: str,
    workflow: str,
) -> dict[str, Any]:
    envelope = _fields(document, {"payload", "signature"}, "Checkpoint envelope")
    payload = _fields(
        envelope["payload"],
        {"format", "tenant", "project", "workflow", "count", "head", "issued_at"},
        "Checkpoint payload",
    )
    if payload["format"] != FORMAT:
        raise ValueError("Unsupported checkpoint format")
    if (payload["tenant"], payload["project"], payload["workflow"]) != (tenant, project, workflow):
        raise ValueError("Checkpoint scope does not match the requested tenant, project and workflow")
    if not _integer(payload["count"], 0) or not _integer(payload["issued_at"], 1):
        raise ValueError("Checkpoint count or timestamp is invalid")
    if (payload["head"] is not None if payload["count"] == 0 else not _digest(payload["head"])):
        raise ValueError("Checkpoint head is invalid")
    signature = _base64(envelope["signature"], 64, "Checkpoint signature")
    try:
        key.verify(signature, DOMAIN + rfc8785.dumps(payload))
    except InvalidSignature as error:
        raise ValueError("Checkpoint signature does not match the trusted key") from error
    return payload


def verify(
    response: Any,
    *,
    key: Ed25519PublicKey,
    tenant: str,
    project: str,
    workflow: str,
    previous: Any = None,
) -> dict[str, Any]:
    """Verify a complete newest-first response and return its signed checkpoint."""
    document = _fields(response, {"items", "checkpoint"}, "Decision response")
    current = _checkpoint(document["checkpoint"], key, tenant, project, workflow)
    items = document["items"]
    if not isinstance(items, list) or len(items) != current["count"]:
        raise ValueError("Decision count does not match the signed checkpoint")

    parent = None
    seen: set[str] = set()
    for ordinal, entry in enumerate(reversed(items), start=1):
        if not isinstance(entry, dict):
            raise ValueError(f"Decision {ordinal} must be an object")
        identifier = entry.get("id")
        if not isinstance(identifier, str) or not identifier or identifier in seen:
            raise ValueError(f"Decision {ordinal} has a missing or duplicate ID")
        seen.add(identifier)
        if (entry.get("project"), entry.get("workflow")) != (project, workflow):
            raise ValueError(f"Decision {ordinal} has the wrong scope")
        if not _integer(entry.get("ordinal"), 1) or entry["ordinal"] != ordinal:
            raise ValueError(f"Decision {ordinal} has the wrong ordinal")
        if "parent" not in entry or entry["parent"] != parent:
            raise ValueError(f"Decision {ordinal} does not extend the prior digest")
        content = {name: value for name, value in entry.items() if name != "digest"}
        parent = hashlib.sha256(rfc8785.dumps(content)).hexdigest()
        if entry.get("digest") != parent:
            raise ValueError(f"Decision {ordinal} digest does not match its contents")
    if current["head"] != parent:
        raise ValueError("Decision chain head does not match the signed checkpoint")

    if previous is not None:
        prior = _checkpoint(previous, key, tenant, project, workflow)
        if prior["issued_at"] > current["issued_at"] or prior["count"] > len(items):
            raise ValueError("Checkpoint regresses behind the trusted prior checkpoint")
        prior_head = items[-prior["count"]]["digest"] if prior["count"] else None
        if prior["head"] != prior_head:
            raise ValueError("Decision history does not contain the trusted prior checkpoint")
    return document["checkpoint"]


def main(argv: list[str] | None = None) -> int:
    """Read a response and write only its independently verified checkpoint."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("response", type=Path)
    for option in ("tenant", "project", "workflow", "key-env"):
        parser.add_argument(f"--{option}", required=True)
    parser.add_argument("--previous", type=Path)
    args = parser.parse_args(argv)
    if not all((args.tenant, args.project, args.workflow, args.key_env)):
        parser.error("Scope and key environment variable name are required")
    try:
        raw_key = os.environ.get(args.key_env)
        key = Ed25519PublicKey.from_public_bytes(_base64(raw_key, 32, "Trusted public key"))
        previous = _load(args.previous) if args.previous is not None else None
        if args.previous is not None and previous is None:
            raise ValueError("Previous checkpoint must be a signed object")
        checkpoint = verify(
            _load(args.response),
            key=key,
            tenant=args.tenant,
            project=args.project,
            workflow=args.workflow,
            previous=previous,
        )
    except (OSError, ValueError, rfc8785.CanonicalizationError, RecursionError) as error:
        print(f"Governance verification failed: {error}", file=sys.stderr)
        return 1
    sys.stdout.write(rfc8785.dumps(checkpoint).decode("utf-8") + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

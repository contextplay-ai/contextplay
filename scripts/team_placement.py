"""Issue signed ContextPlay placement files on an independent operator host."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Literal, Annotated

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import BaseModel, ConfigDict, Field
import yaml

DOMAIN = b"contextplay.placement.v1\0"
LIMIT = 1_048_576
Label = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")]


class RequestLoader(yaml.SafeLoader):
    """Keep YAML scalar safety and reject duplicate or merged operator fields."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[str, object]:
        """Require explicit, unique field names in every request."""
        fields: dict[str, object] = {}
        for name, value in node.value:
            if name.tag != "tag:yaml.org,2002:str" or name.value in fields:
                raise ValueError("Use unique explicit placement fields")
            fields[name.value] = self.construct_object(value, deep=deep)
        return fields


class Destination(BaseModel):
    """Operator authorization for one workspace and placement transition."""

    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    tenant: str
    project: str
    authority: Label
    region: Label
    cell: Label
    legal_regions: list[Label] = Field(min_length=1, max_length=64)
    state: Literal["active", "frozen"]

    def scope(self) -> tuple[str, str]:
        """Validate the named workspace and its allowed geographic region."""
        for label in (self.tenant, self.project):
            if not 1 <= len(label.encode()) <= 256 or re.search(r"[\x00-\x1f\x7f-\x9f]", label):
                raise ValueError("Invalid workspace name")
        if self.region not in self.legal_regions or len(set(self.legal_regions)) != len(self.legal_regions):
            raise ValueError("Use a unique legal region list including the destination region")
        return self.tenant, self.project


class Request(Destination):
    """Requested lifetime and independently reviewed predecessor digest."""

    lifetime_seconds: int = Field(ge=1, le=86400)
    previous_sha256: str | None = Field(pattern="^[0-9a-f]{64}$")


class Route(Destination):
    """One domain-separated signed record."""

    format: Literal[1]
    epoch: int = Field(ge=1, le=9_007_199_254_740_991)
    previous_sha256: str | None
    issued_at: int
    expires_at: int


class Envelope(BaseModel):
    """Transport encoding shared with the Rust installer."""

    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    payload: str
    signature: str


def read_file(path: Path) -> bytes:
    """Bound the operator file size before decoding."""
    if not path.is_file():
        raise ValueError("Expected a regular placement file")
    with path.open("rb") as source:
        data = source.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise ValueError("Placement file exceeds 1 MiB")
    return data


def predecessors(path: Path | None, key: Ed25519PrivateKey) -> dict[tuple[str, str], tuple[Route, str]]:
    """Verify predecessor signatures without requiring the old lease to be live."""
    result: dict[tuple[str, str], tuple[Route, str]] = {}
    if path is None:
        return result
    values = json.loads(read_file(path))
    if not isinstance(values, list):
        raise ValueError("Expected a signed placement array")
    for item in values:
        envelope = Envelope.model_validate(item)
        raw = base64.b64decode(envelope.payload, validate=True)
        key.public_key().verify(base64.b64decode(envelope.signature, validate=True), DOMAIN + raw)
        route = Route.model_validate_json(raw)
        scope = route.scope()
        if scope in result:
            raise ValueError("Duplicate previous workspace")
        result[scope] = route, hashlib.sha256(raw).hexdigest()
    return result


def issue(path: Path, previous: Path | None, key: Ed25519PrivateKey) -> bytes:
    """Validate an entire proposed batch before signing or publishing it."""
    parents = predecessors(previous, key)
    requests = yaml.load(read_file(path), Loader=RequestLoader)
    if not isinstance(requests, list) or not 1 <= len(requests) <= 1024:
        raise ValueError("Supply 1 to 1024 placement requests")
    now = int(time.time())
    records: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in requests:
        request = Request.model_validate(item)
        scope = request.scope()
        if scope in seen:
            raise ValueError("Duplicate workspace")
        seen.add(scope)
        parent = parents.get(scope)
        epoch = 1
        if parent:
            old, digest = parent
            if (request.previous_sha256 != digest or request.authority != old.authority
                    or request.region != old.region or (old.state == "active" and old.cell != request.cell)
                    or (old.state == "frozen" and request.state != "active")):
                raise ValueError("Placement needs the reviewed predecessor and a valid transfer")
            epoch = old.epoch + 1
        elif request.previous_sha256 is not None or request.state != "active":
            raise ValueError("First placement requires active state and null previous_sha256")
        route = Route(**request.model_dump(exclude={"lifetime_seconds"}), format=1,
                      issued_at=now, expires_at=now + request.lifetime_seconds, epoch=epoch)
        raw = json.dumps(route.model_dump(), sort_keys=True, separators=(",", ":")).encode()
        if len(raw) > 65536:
            raise ValueError("Signed placement record exceeds 64 KiB")
        records.append({"payload": base64.b64encode(raw).decode(),
                        "signature": base64.b64encode(key.sign(DOMAIN + raw)).decode()})
        logging.info("Epoch %d payload SHA-256 %s", epoch, hashlib.sha256(raw).hexdigest())
    output = json.dumps(records, separators=(",", ":")).encode() + b"\n"
    if len(output) > LIMIT:
        raise ValueError("Signed routes exceed 1 MiB")
    return output


def main() -> None:
    """Write a public key or signed routes to a new operator file."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--key-env", default="CONTEXTPLAY_PLACEMENT_SEED")
    parser.add_argument("--output", type=Path, required=True)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--public-key", action="store_true")
    group.add_argument("--requests", type=Path)
    parser.add_argument("--previous", type=Path)
    args = parser.parse_args()
    if args.public_key and args.previous:
        parser.error("Use --previous only with --requests")
    try:
        seed = base64.b64decode(os.environ.get(args.key_env, ""), validate=True)
        key = Ed25519PrivateKey.from_private_bytes(seed)
        raw = (base64.b64encode(key.public_key().public_bytes_raw()) + b"\n" if args.public_key
               else issue(args.requests, args.previous, key))
        with tempfile.NamedTemporaryFile(dir=args.output.parent) as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
            os.link(stream.name, args.output)
    except InvalidSignature:
        parser.error("Invalid placement predecessor signature")
    except (OSError, ValueError, yaml.YAMLError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()

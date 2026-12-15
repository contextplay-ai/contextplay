"""Verify an operator-signed native graph package before authorizing a continuation."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import sys
import time
from dataclasses import dataclass, field
from importlib.metadata import version
from pathlib import Path
from typing import Any, Self

import rfc8785
import yaml
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from pydantic import BaseModel, ConfigDict, Field

from .langgraph_fork_policy import ForkAuthorization


class _Config(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_min_length=1)
    application: str
    attestation: str
    verify_key_env: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    tenant: str
    project: str
    workflow: str


class _Seal(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    expires_at: int = Field(gt=0, le=2**53 - 1)
    signature: str = Field(max_length=88)


def _unique(items: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(items)
    if len(fields) != len(items):
        raise ValueError("duplicate native build field")
    return fields


class _Loader(yaml.SafeLoader):
    def construct_mapping(self, node: yaml.nodes.MappingNode, deep: bool = False) -> dict[Any, Any]:
        fields = super().construct_mapping(node, deep)
        if len(fields) != len(node.value):
            raise ValueError("duplicate native build setting")
        return fields


def _hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _inventory(root: Path) -> dict[str, str]:
    if root.is_symlink() or not root.is_dir():
        raise ValueError("expected a physical native build directory")
    files: dict[str, str] = {}

    def visit(directory: Path) -> None:
        for entry in directory.iterdir():
            if entry.is_symlink():
                raise ValueError("native build contains a symlink")
            if entry.is_dir():
                if entry.name != "__pycache__":
                    visit(entry)
            elif entry.is_file() and entry.suffix != ".pyc":
                files[entry.relative_to(root).as_posix()] = _hash(entry)
            else:
                raise ValueError("unexpected native build entry")

    visit(root)
    return files


def _measure(config: Path, settings: _Config, key: bytes) -> tuple[str, bytes]:
    root = config.parent / settings.application
    files = _inventory(root)
    if not any(name.endswith(".py") for name in files) or not {"settings.json", "uv.lock"} <= files.keys():
        raise ValueError("native package requires source, settings.json and uv.lock")
    options = (root / "settings.json").read_bytes()
    if len(options) > 262_144 or hashlib.sha256(options).hexdigest() != files["settings.json"]:
        raise ValueError("changed or oversized native settings")
    decoded = json.loads(options.decode("utf-8"), object_pairs_hook=_unique)
    if type(decoded) is not dict:
        raise ValueError("native settings must be a JSON object")
    rfc8785.dumps(decoded)
    manifest = {
        "format": "contextplay.native-build.v1",
        "scope": [settings.tenant, settings.project, settings.workflow],
        "signer": hashlib.sha256(key).hexdigest(),
        "application": files,
        "sdk": _inventory(Path(__file__).parents[1]),
        "interpreter": _hash(Path(sys.executable)),
        "runtime": {name: version(name) for name in ("langgraph", "langgraph-checkpoint", "langchain-core")},
    }
    return hashlib.sha256(rfc8785.dumps(manifest)).hexdigest(), options


def _message(revision: str, expires_at: int) -> bytes:
    return rfc8785.dumps({"format": "contextplay.native-seal.v1", "revision": revision, "expires_at": expires_at})


def sign_build(config: Path, expires_at: int, key: Ed25519PrivateKey) -> dict[str, Any]:
    """Produce a time-limited receipt on the independent build host."""
    settings = _Config.model_validate(yaml.load(config.read_bytes(), Loader=_Loader))
    revision, _ = _measure(config, settings, key.public_key().public_bytes_raw())
    if type(expires_at) is not int or expires_at <= time.time():
        raise ValueError("build expiry must be in the future")
    signature = key.sign(_message(revision, expires_at))
    return _Seal(revision=revision, expires_at=expires_at, signature=base64.b64encode(signature).decode()).model_dump()


@dataclass(frozen=True, slots=True)
class NativeBuild:
    """A verified revision and its original option bytes for a trusted graph factory."""

    revision: str
    _file: Path
    _scope: tuple[str, str, str]
    _options: bytes = field(repr=False)

    @property
    def settings(self) -> dict[str, Any]:
        """Return an independent copy for each factory call."""
        return json.loads(self._options)

    @classmethod
    def _read(cls, config: Path, scope: tuple[str, str, str]) -> Self:
        try:
            settings = _Config.model_validate(yaml.load(config.read_bytes(), Loader=_Loader))
            if scope != (settings.tenant, settings.project, settings.workflow):
                raise ValueError("scope changed")
            seal = _Seal.model_validate(json.loads(
                (config.parent / settings.attestation).read_bytes(), object_pairs_hook=_unique,
            ))
            key = base64.b64decode(os.environ[settings.verify_key_env], validate=True)
            Ed25519PublicKey.from_public_bytes(key).verify(
                base64.b64decode(seal.signature, validate=True), _message(seal.revision, seal.expires_at),
            )
            if time.time() < seal.expires_at:
                revision, options = _measure(config, settings, key)
                if revision == seal.revision and time.time() < seal.expires_at:
                    return cls(revision, config, scope, options)
        except (InvalidSignature, OSError, LookupError, ValueError, TypeError, RecursionError, yaml.YAMLError):
            pass
        raise ValueError("native build verification failed")

    @classmethod
    async def verify(cls, config: Path, *, tenant: str, project: str, workflow: str) -> Self:
        """Require a current seal for the independently selected application scope."""
        return await asyncio.to_thread(cls._read, config.absolute(), (tenant, project, workflow))

    async def check(self, request: ForkAuthorization) -> None:
        """Recheck the installed files and signer in the host's authorization callback."""
        run = request.pause.run
        scope = run.release_scope
        if run.revision != self.revision or (
            scope is None or (scope.tenant, scope.project, scope.workflow) != self._scope
        ):
            raise ValueError("wrong native build for this run")
        current = await asyncio.to_thread(self._read, self._file, self._scope)
        if current != self:
            raise ValueError("native build changed during run")

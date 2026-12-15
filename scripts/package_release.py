"""Sign an offline ContextPlay build or verify and stage its exact artifacts."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import logging
import os
from pathlib import Path
import platform
import re
import stat
import sys
from tempfile import TemporaryDirectory
import time
import tomllib
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

ROOT = Path(__file__).resolve().parents[1]
FORMAT = "contextplay-offline-release-v1"
DOMAIN = b"ContextPlay\0offline-release\0v1\0"
MAX_FILE = 128 * 1024 * 1024
MAX_METADATA = 64 * 1024
PROTOCOLS = ["contextplay-plan-v1", "contextplay-render-v1", "CP01"]
ROLES = {
    "planner": "contextplay-plan",
    "service": "contextplay-sidecar",
    "python": "contextplay-{}-py3-none-any.whl",
    "node": "contextplay-sdk-{}.tgz",
    "inventory": "dependencies.json",
}


def _require(condition: bool) -> None:
    if not condition:
        raise ValueError("Release verification failed")


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def _target() -> str:
    _require(sys.platform in ("darwin", "linux"))
    return sys.platform + "-" + platform.machine().lower()


def _key(encoded: str) -> bytes:
    raw = base64.b64decode(encoded, validate=True)
    _require(len(raw) == 32 and base64.b64encode(raw).decode() == encoded)
    return raw


def _read(path: Path, limit: int = MAX_FILE) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        meta = os.fstat(fd)
        _require(stat.S_ISREG(meta.st_mode) and 0 < meta.st_size <= limit)
        data = source.read(limit + 1)
        _require(len(data) == meta.st_size)
        return data


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fields(version: str) -> dict[str, dict[str, Any]]:
    _require(isinstance(version, str) and bool(re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version)))
    runtimes = {"planner": "native", "service": "native", "node": "node>=20",
                "python": "python>=3.11", "inventory": "json"}
    return {role: {"file": template.format(version), "version": version,
                   "runtime": runtimes[role],
                   "target": _target() if runtimes[role] == "native" else "portable",
                   "protocols": [] if role == "inventory" else PROTOCOLS[:2] if role == "planner" else PROTOCOLS}
            for role, template in ROLES.items()}


def _inventory() -> tuple[str, bytes]:
    """Record all resolutions, including build tools and alternate platforms."""
    cargo = tomllib.loads(_read(ROOT / "Cargo.lock").decode())["package"]
    uv = tomllib.loads(_read(ROOT / "uv.lock").decode())["package"]
    node = json.loads(_read(ROOT / "sdk/typescript/package-lock.json"))["packages"]
    version = node[""]["version"]
    _require(all(any(r["name"] == name and r["version"] == version for r in records)
                 for records, name in [(cargo, "contextplay"), (cargo, "contextplay-plan"), (uv, "contextplay")]))
    components = [{"ecosystem": eco, "name": item["name"], "version": item["version"]}
                  for eco, records in [("cargo", cargo), ("python", uv)] for item in records]
    components += [{"ecosystem": "npm", "name": path.removeprefix("node_modules/") or item["name"],
                    "version": item["version"]} for path, item in node.items()]
    locks = {path: _sha(_read(ROOT / path)) for path in
             ["Cargo.lock", "uv.lock", "sdk/typescript/package-lock.json"]}
    source = [ROOT / name for name in ["Cargo.toml", "pyproject.toml", "sdk/typescript/package.json",
                                         "sdk/typescript/tsconfig.json", "crates/contextplay-plan/Cargo.toml",
                                         "scripts/package_release.py"]]
    for folder, suffix in [("src", "*.rs"), ("src", "*.sql"), ("crates/contextplay-plan/src", "*.rs"),
                           ("sdk/python/contextplay", "*.py"), ("sdk/typescript/src", "*.ts")]:
        source.extend((ROOT / folder).rglob(suffix))
    sources = {p.relative_to(ROOT).as_posix(): _sha(_read(p)) for p in source}
    return version, _canonical({"format": "contextplay-lock-inventory-v1", "locks": locks,
                                 "sources": sources, "components": components})


def _publish(target: Path, files: dict[str, bytes]) -> None:
    # One private staging directory. Never reopen input paths for installation.
    _require(not target.exists() and not target.is_symlink())
    with TemporaryDirectory(dir=target.parent, prefix=".cp-stage-") as temp:
        stage = Path(temp)
        for name, data in files.items():
            path = stage / name
            path.write_bytes(data)
            path.chmod(0o500 if name in (ROLES["planner"], ROLES["service"]) else 0o400)
        _require(not target.exists() and not target.is_symlink())
        stage.rename(target)


def _build(args: argparse.Namespace) -> dict[str, str]:
    version, inventory = _inventory()
    issued = int(time.time())
    _require(issued < args.expires_at <= issued + 366 * 86400)
    key = Ed25519PrivateKey.from_private_bytes(_key(sys.stdin.readline(128).strip()))
    artifacts = _fields(version)
    files = {}
    for role, spec in artifacts.items():
        name = spec["file"]
        folder = args.bin_dir if spec["runtime"] == "native" else args.sdk_dir
        data = inventory if role == "inventory" else _read(folder / name)
        files[name] = data
        spec.update(sha256=_sha(data), size=len(data))
    claims = {"format": FORMAT, "target": _target(), "version": version, "issued_at": issued,
              "expires_at": args.expires_at, "profile": args.profile, "artifacts": artifacts}
    signed = DOMAIN + _canonical(claims)
    manifest = _canonical({"claims": claims, "signature": base64.b64encode(key.sign(signed)).decode()})
    files["release.json"] = manifest
    _publish(args.output, files)
    return {"sha256": _sha(manifest), "public_key": base64.b64encode(key.public_key().public_bytes_raw()).decode()}


def _verify(args: argparse.Namespace) -> dict[str, str]:
    raw = _read(args.release / "release.json", MAX_METADATA)
    _require(_sha(raw) == args.sha256)
    document = json.loads(raw)
    _require(_canonical(document) == raw and set(document) == {"claims", "signature"})
    claims = document["claims"]
    key = Ed25519PublicKey.from_public_bytes(_key(os.environ[args.key_env]))
    key.verify(base64.b64decode(document["signature"], validate=True), DOMAIN + _canonical(claims))
    _require(set(claims) == {"format", "target", "version", "issued_at", "expires_at", "profile", "artifacts"})
    _require(claims["format"] == FORMAT and claims["target"] == _target() and claims["profile"] == args.profile)
    start, end = claims["issued_at"], claims["expires_at"]
    _require(type(start) is int and type(end) is int and start <= time.time() < end <= start + 366 * 86400)
    specs = _fields(claims["version"])
    _require(set(claims["artifacts"]) == set(specs))
    files = {"release.json": raw}
    for role, spec in specs.items():
        name = spec["file"]
        expected = claims["artifacts"][role]["size"]
        _require(type(expected) is int and 0 < expected <= MAX_FILE)
        data = _read(args.release / name, expected)
        spec.update(size=len(data), sha256=_sha(data))
        _require(_canonical(claims["artifacts"][role]) == _canonical(spec))
        files[name] = data
    remaining = set(files)
    with os.scandir(args.release) as entries:
        for item in entries:
            _require(item.name in remaining)
            remaining.remove(item.name)
    _require(not remaining)
    _require(time.time() < end)
    if args.stage:
        _publish(args.stage, files)
    return {"verified": args.sha256, "target": _target(), "version": claims["version"]}


def main() -> int:
    """Accept a signing seed on stdin or verify with explicit independent pins."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="operation", required=True)
    build = commands.add_parser("build")
    build.add_argument("--bin-dir", type=Path, required=True)
    build.add_argument("--sdk-dir", type=Path, required=True)
    build.add_argument("--output", type=Path, required=True)
    build.add_argument("--expires-at", type=int, required=True)
    verify = commands.add_parser("verify")
    verify.add_argument("--release", type=Path, required=True)
    verify.add_argument("--key-env", required=True)
    verify.add_argument("--sha256", required=True)
    verify.add_argument("--stage", type=Path)
    for command in (build, verify):
        command.add_argument("--profile", choices=("release", "debug"), default="release")
    args = parser.parse_args()
    try:
        result = _build(args) if args.operation == "build" else _verify(args)
        sys.stdout.buffer.write(_canonical(result) + b"\n")
        return 0
    except (InvalidSignature, OSError, TypeError, AttributeError, ValueError, KeyError, RecursionError):
        logging.error("Offline release rejected. Check signatures, pins, target, profile, expiry and files.")
        return 1


if __name__ == "__main__":
    sys.exit(main())

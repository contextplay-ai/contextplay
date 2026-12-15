"""Sign worker build evidence and independent offline admission reviews."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import stat
import sys
import time
import tomllib
from pathlib import Path
from typing import Any

import rfc8785
import yaml
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

BUILD_FORMAT = "contextplay-worker-v2"
REVIEW_FORMAT = "contextplay-worker-review-v1"
DIGEST = re.compile(r"[a-f0-9]{64}", re.ASCII)
IDENTITY = re.compile(r"[A-Za-z0-9_-]{1,64}", re.ASCII)
NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,62}[A-Za-z0-9])?", re.ASCII)
VERSION = re.compile(r"[A-Za-z0-9.+!_-]{1,128}", re.ASCII)
RECORD_LIMIT = 1024 * 1024
MAX_SAFE_INTEGER = (1 << 53) - 1
REVIEW_MAX_AGE_SECONDS = 7 * 24 * 60 * 60


def unique_object(items: list[tuple[str, Any]]) -> dict[str, Any]:
    """Decode an object with unique string keys."""
    fields: dict[str, Any] = {}
    for key, value in items:
        if not isinstance(key, str) or key in fields:
            raise ValueError("mapping has an invalid or duplicate key")
        fields[key] = value
    return fields


class StrictYaml(yaml.SafeLoader):
    """Read trusted operator YAML while rejecting ambiguous mappings."""

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[str, Any]:
        """Apply unique-key checks to each mapping."""
        self.flatten_mapping(node)
        return unique_object(self.construct_pairs(node, deep=deep))


def fields(value: Any, expected: str) -> dict[str, Any]:
    """Require the exact field names in a versioned record."""
    if not isinstance(value, dict) or value.keys() != set(expected.split()):
        raise ValueError("unexpected or missing fields")
    return value


def match(value: Any, pattern: re.Pattern[str], label: str) -> str:
    """Require a string that matches the entire allowed format."""
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ValueError(f"invalid {label}")
    return value


def unix(value: Any) -> int:
    """Check a positive Unix timestamp representable in canonical JSON."""
    if type(value) is not int or not 0 < value <= MAX_SAFE_INTEGER:
        raise ValueError("invalid Unix timestamp")
    return value


def sha256(value: bytes) -> str:
    """Return the lowercase SHA-256 digest of bytes."""
    return hashlib.sha256(value).hexdigest()


def fingerprint(path: Path) -> str:
    """Hash the selected regular file, allowing the configured interpreter link."""
    if not path.is_file():
        raise ValueError("expected a regular file")
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def inventory(root: Path) -> dict[str, str]:
    """Hash regular files under a physical root, excluding bytecode cache directories."""
    files: dict[str, str] = {}

    def collect(path: Path) -> None:
        for entry in path.iterdir():
            mode = entry.lstat().st_mode
            if stat.S_ISDIR(mode):
                if entry.name != "__pycache__":
                    collect(entry)
            elif stat.S_ISREG(mode):
                files[entry.relative_to(root).as_posix()] = fingerprint(entry)
            else:
                raise ValueError("inventory contains a symlink or nonregular entry")

    if not stat.S_ISDIR(root.lstat().st_mode):
        raise ValueError("expected a physical inventory directory")
    collect(root)
    return files


def normalized(name: str) -> str:
    """Normalize package names for duplicate detection, sorting and lockfile matching."""
    return re.sub(r"[-_.]+", "-", name).lower()


def read_record(path: Path) -> bytes:
    """Read a bounded regular operator record or distribution METADATA file."""
    if not path.is_file():
        raise ValueError("expected a regular record file")
    with path.open("rb") as stream:
        record = stream.read(RECORD_LIMIT + 1)
    if len(record) > RECORD_LIMIT:
        raise ValueError("record exceeds 1 MiB")
    return record


def metadata_fields(data: bytes) -> dict[bytes, str]:
    """Read the exact Name and Version headers for runtime comparison."""
    values: dict[bytes, str] = {}
    for line in data.split(b"\n"):
        if line in (b"", b"\r"):
            break
        key, separator, value = line.partition(b":")
        key = key.lower()
        if separator and key in (b"name", b"version"):
            if key in values:
                raise ValueError("duplicate distribution metadata header")
            values[key] = value.decode("utf-8").strip()
    if len(values) != 2:
        raise ValueError("distribution needs exactly one Name and Version")
    return values


def component_list(site: Path, files: dict[str, str], lock: bytes) -> list[dict[str, str]]:
    """Collect installed distribution metadata and match it to uv.lock."""
    packages = tomllib.loads(lock.decode("utf-8")).get("package")
    if not isinstance(packages, list) or not packages:
        raise ValueError("missing uv.lock package entries")
    locked: set[tuple[str, str]] = set()
    for package in packages:
        if not isinstance(package, dict):
            raise ValueError("invalid lockfile package entry")
        name = match(package.get("name"), NAME, "lockfile package name")
        version = match(package.get("version"), VERSION, "lockfile package version")
        locked.add((normalized(name), version))
    installed: dict[str, dict[str, str]] = {}
    for entry in site.iterdir():
        if not entry.name.endswith(".dist-info"):
            continue
        key = f"{entry.name}/METADATA"
        if key not in files:
            raise ValueError("missing distribution METADATA")
        metadata = read_record(site / key)
        if sha256(metadata) != files[key]:
            raise ValueError("distribution METADATA changed during collection")
        headers = metadata_fields(metadata)
        name = match(headers[b"name"], NAME, "distribution name")
        version = match(headers[b"version"], VERSION, "distribution version")
        package_name = normalized(name)
        if package_name in installed:
            raise ValueError("duplicate installed distribution")
        if (package_name, version) not in locked:
            raise ValueError("installed distribution is missing from uv.lock")
        installed[package_name] = {"name": name, "version": version, "metadata_sha256": files[key]}
    if not installed:
        raise ValueError("missing installed distribution metadata")
    return [installed[name] for name in sorted(installed)]


class OperatorConfig:
    """Resolve files and separate verification keys from trusted operator YAML."""

    def __init__(self, path: Path) -> None:
        self.directory = path.absolute().parent
        data = yaml.load(read_record(path), Loader=StrictYaml)
        if not isinstance(data, dict) or not isinstance(data.get("worker"), dict):
            raise ValueError("missing worker configuration")
        self.worker = data["worker"]
        self.admission = fields(self.worker.get("admission"),
                                "site_packages lockfile review review_key_env revocations")
        self.build_key_name = self.worker.get("verify_key_env")
        self.review_key_name = self.admission["review_key_env"]
        if (not isinstance(self.build_key_name, str) or not self.build_key_name
                or not isinstance(self.review_key_name, str) or not self.review_key_name
                or self.build_key_name == self.review_key_name):
            raise ValueError("build and review need independent verification keys")

    def path(self, name: str) -> Path:
        """Resolve a configured file relative to the operator YAML directory."""
        value = self.admission.get(name) if name in self.admission else self.worker.get(name)
        if not isinstance(value, str) or not value:
            raise ValueError(f"missing worker path for {name}")
        return self.directory / value

    def public_keys(self) -> tuple[bytes, bytes]:
        """Load distinct raw public keys through their configured environment variables."""
        build = decode(os.environ.get(self.build_key_name), 32)
        review = decode(os.environ.get(self.review_key_name), 32)
        if build == review:
            raise ValueError("build and review need independent verification keys")
        return build, review


def build_payload(config: OperatorConfig, expires: int, source: str, builder: str) -> dict[str, Any]:
    """Fingerprint the installed worker, dependencies, and exact lockfile bytes."""
    package = inventory(config.path("pythonpath") / "contextplay")
    if not {"__init__.py", "worker.py", "runtime/worker.py"} <= package.keys():
        raise ValueError("missing worker entry module")
    site = config.path("site_packages")
    dependencies = inventory(site)
    lock_path = config.path("lockfile")
    if not lock_path.is_file():
        raise ValueError("expected a regular lockfile")
    lock = lock_path.read_bytes()
    return {
        "format": BUILD_FORMAT,
        "expires_at": unix(expires),
        "builder": match(builder, IDENTITY, "builder identity"),
        "source_revision": match(source, DIGEST, "source revision"),
        "interpreter": fingerprint(config.path("executable")),
        "package_sha256": sha256(rfc8785.dumps(package)),
        "dependencies_sha256": sha256(rfc8785.dumps(dependencies)),
        "lock_sha256": sha256(lock),
        "components": component_list(site, dependencies, lock),
    }


def decode(value: Any, size: int) -> bytes:
    """Accept only canonical standard Base64 for a fixed-size key or signature."""
    if not isinstance(value, (str, bytes)):
        raise ValueError("missing key or signature")
    if len(value) != 4 * ((size + 2) // 3):
        raise ValueError("invalid key or signature length")
    encoded = value.encode("ascii") if isinstance(value, str) else value
    raw = base64.b64decode(encoded, validate=True)
    if len(raw) != size or base64.b64encode(raw) != encoded:
        raise ValueError("invalid key or signature")
    return raw


def read_json(path: Path) -> Any:
    """Read a strict JSON document with unique object keys."""
    return json.loads(read_record(path).decode("utf-8"), object_pairs_hook=unique_object)


def verified_build(config: OperatorConfig, public: bytes, now: int) -> tuple[dict[str, Any], str]:
    """Authenticate the build envelope, validate its exact contents and derive its ID."""
    envelope = fields(read_json(config.path("attestation")), "payload signature")
    payload = fields(envelope["payload"], "format expires_at builder source_revision interpreter "
                     "package_sha256 dependencies_sha256 lock_sha256 components")
    if payload["format"] != BUILD_FORMAT or unix(payload["expires_at"]) <= now:
        raise ValueError("unsupported or expired worker build")
    canonical = rfc8785.dumps(payload)
    Ed25519PublicKey.from_public_bytes(public).verify(decode(envelope["signature"], 64), canonical)
    observed = build_payload(config, payload["expires_at"], payload["source_revision"], payload["builder"])
    if observed != payload:
        raise ValueError("installed worker does not match the signed build")
    if payload["expires_at"] <= int(time.time()):
        raise ValueError("worker build expired during verification")
    return payload, sha256(canonical)


def review_payload(config: OperatorConfig, build: dict[str, Any], build_id: str,
                   scan_path: Path, expires: int, now: int) -> dict[str, Any]:
    """Create an offline review from a matching scan and trusted revocation state."""
    revocations = fields(yaml.load(read_record(config.path("revocations")), Loader=StrictYaml),
                         "revoked_builds")["revoked_builds"]
    if not isinstance(revocations, list):
        raise ValueError("invalid worker revocation list")
    revoked = {match(value, DIGEST, "revocation digest") for value in revocations}
    if len(revoked) != len(revocations) or build_id in revoked:
        raise ValueError("duplicate revocation or revoked worker build")

    scan = fields(read_json(scan_path), "build_sha256 scanner scanned_at critical high")
    scanner = match(scan["scanner"], IDENTITY, "scanner identity")
    scanned = unix(scan["scanned_at"])
    if scan["build_sha256"] != build_id or scanner == build["builder"]:
        raise ValueError("scan needs the selected build and an independent scanner")
    if any(type(scan[level]) is not int or scan[level] != 0 for level in ("critical", "high")):
        raise ValueError("scan must report zero critical and high findings")
    if not scanned <= now < unix(expires) <= min(build["expires_at"], scanned + REVIEW_MAX_AGE_SECONDS):
        raise ValueError("scan or review time is outside its permitted interval")
    return {"format": REVIEW_FORMAT, **scan, "expires_at": expires, "tier": "offline",
            "entries": ["contextplay.worker", "contextplay.runtime.worker"]}


def read_key() -> Ed25519PrivateKey:
    """Read a single raw Base64 seed from stdin without exposing it in errors."""
    seed = sys.stdin.buffer.read(129)
    if len(seed) > 128:
        raise ValueError("invalid signing seed length")
    return Ed25519PrivateKey.from_private_bytes(decode(seed.strip(), 32))


def write_signature(payload: dict[str, Any], key: Ed25519PrivateKey) -> None:
    """Emit the canonical payload and its detached Ed25519 signature as a JSON envelope."""
    signature = base64.b64encode(key.sign(rfc8785.dumps(payload))).decode("ascii")
    envelope = rfc8785.dumps({"payload": payload, "signature": signature}) + b"\n"
    if len(envelope) > RECORD_LIMIT:
        raise ValueError("signed record exceeds 1 MiB")
    if payload["expires_at"] <= int(time.time()):
        raise ValueError("signed record expired before publication")
    sys.stdout.buffer.write(envelope)
    sys.stdout.buffer.flush()


def main() -> None:
    """Run the requested operator command."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("build", help="sign a staged worker installation")
    review = commands.add_parser("review", help="sign an independent offline review")
    digest = commands.add_parser("digest", help="print the verified build ID")
    for command in (build, review, digest):
        command.add_argument("--config", type=Path, required=True)
    for command in (build, review):
        command.add_argument("--expires-at", type=int, required=True, help="Unix seconds")
    build.add_argument("--source-revision", required=True)
    build.add_argument("--builder", required=True)
    review.add_argument("--scan", type=Path, required=True)
    args = parser.parse_args()
    try:
        config = OperatorConfig(args.config)
        now = int(time.time())
        if args.command == "build":
            if unix(args.expires_at) <= now:
                raise ValueError("worker build expiry must be in the future")
            payload = build_payload(config, args.expires_at, args.source_revision, args.builder)
            write_signature(payload, read_key())
            return
        build_public, review_public = config.public_keys()
        payload, build_id = verified_build(config, build_public, now)
        if args.command == "digest":
            sys.stdout.write(build_id + "\n")
            return
        review = review_payload(config, payload, build_id, args.scan, args.expires_at, now)
        key = read_key()
        if key.public_key().public_bytes_raw() != review_public:
            raise ValueError("review seed does not match the independent review key")
        write_signature(review, key)
    except (ValueError, OSError, InvalidSignature, RecursionError, yaml.YAMLError,
            rfc8785.CanonicalizationError) as error:
        parser.exit(1, f"worker supply: {str(error) or 'invalid signature'}\n")


if __name__ == "__main__":
    main()

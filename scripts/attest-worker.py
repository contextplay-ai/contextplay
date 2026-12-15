"""Sign an installed ContextPlay worker with an independent Ed25519 build key."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import sys
from pathlib import Path

import rfc8785
import yaml
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


def fingerprint(path: Path) -> str:
    """Hash an installed file without relying on its absolute build path."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build(config: Path, expires: int) -> dict[str, object]:
    """Read the operator's selected interpreter and source package."""
    worker = yaml.safe_load(config.read_bytes())["worker"]
    package = config.parent / worker["pythonpath"] / "contextplay"
    files: dict[str, str] = {}
    if package.is_symlink():
        raise ValueError("sign a physical package directory")
    for path in package.rglob("*"):
        relative = path.relative_to(package)
        if path.is_symlink():
            raise ValueError("package contains a symlink")
        if path.is_file() and "__pycache__" not in relative.parts:
            files[relative.as_posix()] = fingerprint(path)
    if "runtime/worker.py" not in files:
        raise ValueError("missing worker package")
    return {"format": "contextplay-worker-v1", "expires_at": expires, "files": files,
            "interpreter": fingerprint(config.parent / worker["executable"])}


def main() -> None:
    """Read one Base64 private seed on stdin and emit only the signed envelope."""
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--config", type=Path, default=Path("config.yaml"))
    cli.add_argument("--expires-at", type=int, required=True, help="Unix seconds")
    args = cli.parse_args()
    payload = build(args.config.resolve(), args.expires_at)
    seed = base64.b64decode(sys.stdin.buffer.readline().strip(), validate=True)
    signature = Ed25519PrivateKey.from_private_bytes(seed).sign(rfc8785.dumps(payload))
    json.dump({"payload": payload, "signature": base64.b64encode(signature).decode("ascii")}, sys.stdout)


if __name__ == "__main__":
    main()

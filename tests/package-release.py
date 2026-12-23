"""Verify a disposable signed installation and reject mismatched distributions."""

from __future__ import annotations

import base64
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import time
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[1]
TOOL = [sys.executable, "-I", str(ROOT / "scripts/package_release.py")]
DOMAIN = b"ContextPlay\0offline-release\0v1\0"


def _encode(data: Any) -> bytes:
    return json.dumps(data, separators=(",", ":"), sort_keys=True).encode("ascii")


def main() -> None:
    """Check signatures, pins, freshness, filenames and the staged artifact bytes."""
    work = Path(sys.argv[1]).resolve()
    release, stage = work / "signed", work / "verified"
    key = Ed25519PrivateKey.generate()
    seed = base64.b64encode(key.private_bytes_raw())
    result = subprocess.run([*TOOL, "build", "--profile", "debug", "--bin-dir", "target/debug",
                             "--sdk-dir", str(work), "--output", str(release),
                             "--expires-at", str(int(time.time()) + 3600)],
                            cwd=ROOT, input=seed, check=True, capture_output=True, timeout=30)
    pins = json.loads(result.stdout)
    assert seed not in result.stdout + result.stderr
    manifest = release / "release.json"
    raw = manifest.read_bytes()
    assert pins["sha256"] == sha256(raw).hexdigest()
    assert pins["public_key"] == base64.b64encode(key.public_key().public_bytes_raw()).decode()

    def verify(*, ok: bool = False, public: str = pins["public_key"],
               digest: str = pins["sha256"], profile: str = "debug") -> None:
        check = subprocess.run([*TOOL, "verify", "--release", str(release), "--key-env", "BUILD_PUBLIC",
                                "--sha256", digest, "--profile", profile, "--stage", str(stage)],
                               env={**os.environ, "BUILD_PUBLIC": public}, capture_output=True, timeout=30)
        assert (check.returncode == 0) == ok, check.stderr
        if ok:
            assert json.loads(check.stdout)["verified"] == digest
        else:
            assert not check.stdout and b"rejected" in check.stderr

    verify(public=base64.b64encode(os.urandom(32)).decode())
    verify(digest="0" * 64)
    verify(profile="release")
    claims = json.loads(raw)["claims"]
    # Ed25519 is deterministic: signing unchanged claims here must reproduce the accepted manifest.
    assert _encode({"claims": claims, "signature": base64.b64encode(key.sign(DOMAIN + _encode(claims))).decode()}) == raw
    for change in ("expired", "target", "protocol", "swap", "path", "signature"):
        modified = json.loads(raw)["claims"]
        if change == "expired":
            modified.update(issued_at=1, expires_at=2)
        elif change == "target":
            modified["target"] = "other"
        elif change == "protocol":
            modified["artifacts"]["service"]["protocols"] = ["CP02"]
        elif change == "swap":
            specs = modified["artifacts"]
            specs["planner"], specs["service"] = specs["service"], specs["planner"]
        elif change == "path":
            modified["artifacts"]["node"]["file"] = "../package.tgz"
        signature = key.sign(DOMAIN + _encode(modified)) if change != "signature" else os.urandom(64)
        changed = _encode({"claims": modified, "signature": base64.b64encode(signature).decode()})
        manifest.chmod(0o600)
        manifest.write_bytes(changed)
        verify(digest=sha256(changed).hexdigest())
        assert not stage.exists()
    manifest.write_bytes(raw)
    for spec in claims["artifacts"].values():
        path = release / spec["file"]
        original = path.read_bytes()
        path.chmod(0o600)
        path.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
        verify()
        path.write_bytes(original)
    outside = work / "outside"
    path = release / "contextplay-sidecar"
    path.rename(outside)
    path.symlink_to(outside)
    verify()
    path.unlink()
    outside.rename(path)
    extra = release / "unexpected"
    extra.touch()
    verify()
    extra.unlink()
    assert not stage.exists()
    verify(ok=True)
    verify()  # Never overwrite a previously verified installation.
    assert (stage.stat().st_mode & 0o777) == 0o700
    with tarfile.open(stage / claims["artifacts"]["node"]["file"], "r:gz") as archive:
        names = set(archive.getnames())
        metadata = {"package/package.json", "package/LICENSE", "package/NOTICE", "package/README.md"}
        assert metadata | {"package/dist/index.js", "package/dist/index.d.ts"} <= names
        assert all(name.startswith("package/dist/") for name in names - metadata)
    for spec in claims["artifacts"].values():
        item = stage / spec["file"]
        assert sha256(item.read_bytes()).hexdigest() == spec["sha256"]
        assert item.stat().st_mode & 0o777 == (0o500 if spec["runtime"] == "native" else 0o400)
    inventory = json.loads((stage / "dependencies.json").read_bytes())
    assert {p["ecosystem"] for p in inventory["components"]} == {"cargo", "python", "npm"}
    for section in ("locks", "sources"):
        for name, digest in inventory[section].items():
            assert sha256((ROOT / name).read_bytes()).hexdigest() == digest
    logging.info("Signed package checks passed with disposable keys and a verified staging directory")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main()

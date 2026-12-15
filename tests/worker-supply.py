"""Exercise the offline worker build and scanner-review signing protocol."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import rfc8785
import yaml
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/worker_supply.py"


def digest(data: bytes) -> str:
    """Return the protocol's lowercase SHA-256."""
    return hashlib.sha256(data).hexdigest()


def verified(output: bytes, key: Ed25519PrivateKey) -> dict[str, Any]:
    """Verify that stdout holds the claimed canonical signed envelope."""
    result = json.loads(output)
    assert set(result) == {"payload", "signature"}
    key.public_key().verify(base64.b64decode(result["signature"]), rfc8785.dumps(result["payload"]))
    return result["payload"]


def exercise(work: Path) -> None:
    """Sign only disposable synthetic artifacts and reject ambiguous operator inputs."""
    sdk = work / "sdk/contextplay"
    (sdk / "runtime").mkdir(parents=True)
    (sdk / "__pycache__").mkdir()
    (sdk / "__pycache__/ignored").write_bytes(b"cache")
    (sdk / "__init__.py").write_bytes(b"root")
    (sdk / "worker.py").write_bytes(b"slide")
    (sdk / "runtime/worker.py").write_bytes(b"registered")
    interpreter = work / "python"
    interpreter.write_bytes(b"synthetic operator test, never execute")
    site = work / "site"
    site.mkdir()
    editable = site / "2editable-0.1.dist-info"
    dependency = site / "1dependency-2.dist-info"
    editable.mkdir()
    dependency.mkdir()
    contextplay = b"Name: ContextPlay\nVersion: 0.1\n\n"
    installed = b"Name: z_example\nVersion: 2\n\n"
    (editable / "METADATA").write_bytes(contextplay)
    (dependency / "METADATA").write_bytes(installed)
    (site / "_editable_contextplay.pth").write_bytes(b"editable")
    lock = (b'[[package]]\nname = "contextplay"\nversion = "0.1"\nsource = {editable = "."}\n'
            b'[[package]]\nname = "z-example"\nversion = "2"\n')
    (work / "uv.lock").write_bytes(lock)
    revocations = work / "revocations.yaml"
    revocations.write_text("revoked_builds: []\n")
    config = work / "operator.yaml"
    config.write_text(yaml.safe_dump({"worker": {
        "executable": "python", "pythonpath": "sdk", "attestation": "build.json",
        "verify_key_env": "TEST_WORKER_BUILD_KEY", "admission": {
            "site_packages": "site", "lockfile": "uv.lock", "review": "review.json",
            "review_key_env": "TEST_WORKER_REVIEW_KEY", "revocations": "revocations.yaml",
        },
    }}))
    builder, reviewer = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    build_public = base64.b64encode(builder.public_key().public_bytes_raw()).decode()
    review_public = base64.b64encode(reviewer.public_key().public_bytes_raw()).decode()
    env = {**os.environ, "TEST_WORKER_BUILD_KEY": build_public, "TEST_WORKER_REVIEW_KEY": review_public}
    now = int(time.time())
    source = "a" * 64
    expires = now + 300
    build_args = ["--expires-at", str(expires), "--source-revision", source, "--builder", "ci_build"]

    def call(command: str, args: list[str], key: Ed25519PrivateKey | None = None,
             error: str | None = None) -> bytes:
        result = subprocess.run([sys.executable, SCRIPT, command, "--config", config, *args],
                                env=env, input=base64.b64encode(key.private_bytes_raw()) if key else b"",
                                capture_output=True, timeout=15)
        if error is not None:
            assert result.returncode != 0 and not result.stdout, result
            assert error in result.stderr.decode(), result.stderr
        else:
            assert result.returncode == 0, result.stderr
        return result.stdout

    signed = call("build", build_args, builder)
    payload = verified(signed, builder)
    assert payload == {
        "format": "contextplay-worker-v2", "expires_at": expires, "builder": "ci_build",
        "source_revision": source, "interpreter": digest(interpreter.read_bytes()),
        "package_sha256": digest(rfc8785.dumps({
            "__init__.py": digest(b"root"), "worker.py": digest(b"slide"), "runtime/worker.py": digest(b"registered"),
        })),
        "dependencies_sha256": digest(rfc8785.dumps({
            f"{editable.name}/METADATA": digest(contextplay), f"{dependency.name}/METADATA": digest(installed),
            "_editable_contextplay.pth": digest(b"editable"),
        })),
        "lock_sha256": digest(lock),
        "components": [
            {"name": "ContextPlay", "version": "0.1", "metadata_sha256": digest(contextplay)},
            {"name": "z_example", "version": "2", "metadata_sha256": digest(installed)},
        ],
    }
    (work / "build.json").write_bytes(signed)
    build_id = digest(rfc8785.dumps(payload))
    assert call("digest", []).decode().strip() == build_id
    forged = json.loads(signed)
    forged["payload"]["expires_at"] += 1
    (work / "build.json").write_text(json.dumps(forged))
    call("digest", [], error="invalid signature")
    (work / "build.json").write_bytes(signed)
    scan_path = work / "scan.json"
    scan = {"build_sha256": build_id, "scanner": "audit", "scanned_at": now, "critical": 0, "high": 0}
    review_expires = now + 60
    review_args = ["--expires-at", str(review_expires), "--scan", str(scan_path)]
    scan_path.write_text(json.dumps(scan))
    assert verified(call("review", review_args, reviewer), reviewer) == {
        "format": "contextplay-worker-review-v1", **scan, "expires_at": review_expires,
        "tier": "offline", "entries": ["contextplay.worker", "contextplay.runtime.worker"],
    }
    call("review", review_args, builder, "does not match")
    env["TEST_WORKER_REVIEW_KEY"] = build_public
    call("review", review_args, reviewer, "independent verification keys")
    env["TEST_WORKER_REVIEW_KEY"] = review_public
    call("review", ["--expires-at", str(expires + 1), "--scan", str(scan_path)], reviewer, "time")
    for change, error in [
        ({"scanner": "ci_build"}, "independent scanner"),
        ({"scanned_at": now + 500}, "time"),
        ({"scanned_at": now - 7 * 24 * 60 * 60}, "time"),
        ({"build_sha256": "b" * 64}, "selected build"),
        ({"high": 1}, "zero critical and high"),
        ({"critical": False}, "zero critical and high"),
        ({"extra": 0}, "missing fields"),
    ]:
        scan_path.write_text(json.dumps({**scan, **change}))
        call("review", review_args, reviewer, error)
    scan_path.write_text(json.dumps(scan)[:-1] + ', "high": 0}')
    call("review", review_args, reviewer, "duplicate key")
    scan_path.write_text(json.dumps(scan))
    revocations.write_text(f"revoked_builds: ['{build_id}']\n")
    call("review", review_args, reviewer, "revoked worker build")
    revocations.write_text("revoked_builds: []\n")
    rogue = site / "rogue.py"
    rogue.write_bytes(b"new file")
    call("review", review_args, reviewer, "does not match the signed build")
    rogue.unlink()
    rogue.symlink_to(interpreter)
    call("build", build_args, builder, "symlink or nonregular")
    rogue.unlink()
    rogue = site / "duplicate.dist-info"
    rogue.mkdir()
    (rogue / "METADATA").write_bytes(contextplay)
    call("build", build_args, builder, "duplicate installed distribution")
    (rogue / "METADATA").write_bytes(b"Name: unlocked\nVersion: 1\n")
    call("build", build_args, builder, "missing from uv.lock")
    (rogue / "METADATA").write_bytes(b"Name: unlocked\nVersion: " + b"1" * 129 + b"\n")
    call("build", build_args, builder, "invalid distribution version")
    (rogue / "METADATA").write_bytes(b"Name: " + b"X" * 65 + b"\nVersion: 1\n")
    call("build", build_args, builder, "invalid distribution name")
    (rogue / "METADATA").write_bytes(b"Name: unlocked\nname: Duplicate\nVersion: 1\n")
    call("build", build_args, builder, "duplicate distribution metadata header")
    (rogue / "METADATA").write_bytes(b"X" * ((1 << 20) + 1))
    call("build", build_args, builder, "record exceeds 1 MiB")
    (sdk / "__init__.py").unlink()
    call("build", build_args, builder, "missing worker entry module")
    call("build", ["--expires-at", "1", "--source-revision", source, "--builder", "ci_build"],
         builder, "expiry must be in the future")


def main() -> None:
    """Run the operator protocol tests in a temporary directory."""
    with tempfile.TemporaryDirectory() as directory:
        exercise(Path(directory))
    sys.stdout.write("Worker supply operator protocol verified with disposable artifacts.\n")


if __name__ == "__main__":
    main()

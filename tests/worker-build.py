"""Verify worker attestation with ephemeral keys against a temporary package copy."""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import yaml
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


def main() -> None:
    """Execute valid, stale, forged and missing-code paths using the built CLI."""
    root = Path(__file__).resolve().parents[1]
    cli = root / "target/debug/contextplay"
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        package = work / "sdk/contextplay"
        shutil.copytree(root / "sdk/python/contextplay", package, ignore=shutil.ignore_patterns("__pycache__"))
        settings = yaml.safe_load((root / "config.yaml").read_bytes())
        settings["worker"].update(pythonpath="sdk", executable=sys.executable,
                                  attestation="build.json", verify_key_env="TEST_WORKER_KEY")
        settings["platform"]["workflows"] = {"research": str(root / "workflows/research.yaml")}
        cfg = work / "config.yaml"
        cfg.write_text(yaml.safe_dump(settings))
        key = Ed25519PrivateKey.generate()
        environment = {"PATH": os.environ["PATH"], "TEST_WORKER_KEY":
                       base64.b64encode(key.public_key().public_bytes_raw()).decode()}

        def sign(expires: int) -> None:
            """Use the release-side command to sign a disposable test package."""
            signed = subprocess.check_output([sys.executable, root / "scripts/attest-worker.py",
                "--config", cfg, "--expires-at", str(expires)], input=base64.b64encode(key.private_bytes_raw()))
            (work / "build.json").write_bytes(signed)

        def verify(trusted: bool) -> None:
            """Require the build check to precede any model work."""
            process = subprocess.run([cli, "--config", cfg, "replay", "--mode", "workflow"],
                                     cwd=work, env=environment, text=True, capture_output=True, timeout=30)
            if trusted:
                assert process.returncode == 0, process.stderr
                assert json.loads(process.stdout)["candidate"]["counts"]["model"] > 0
            else:
                assert process.returncode != 0 and "WORKER_UNTRUSTED" in process.stderr, process.stderr

        verify(False)
        sign(1)
        verify(False)
        sign(int(time.time()) + 1200)
        verify(True)
        rogue = work / "build.json"
        backup = rogue.read_bytes()
        forged = json.loads(backup)
        forged["payload"]["expires_at"] += 100
        rogue.write_text(json.dumps(forged))
        verify(False)
        rogue.write_bytes(backup)
        (package / "runtime/assembly.py").write_text("# unexpected change")
        verify(False)


if __name__ == "__main__":
    main()

"""Verify the installed image's worker files and interpreter before any serving."""

import base64
import importlib.util
import json
import os
from pathlib import Path
import time

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
import rfc8785


def main() -> None:
    """Reject an expired or untrusted worker installation."""
    path = Path("/opt/contextplay/attest-worker.py")
    spec = importlib.util.spec_from_file_location("attest_worker", path)
    assert spec is not None and spec.loader is not None
    attestor = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(attestor)

    seal = json.loads(Path("/run/seals/worker.json").read_bytes())
    public = base64.b64decode(os.environ["CONTEXTPLAY_WORKER_PUBLIC_KEY"], validate=True)
    signature = base64.b64decode(seal["signature"], validate=True)
    payload = seal["payload"]
    Ed25519PublicKey.from_public_bytes(public).verify(signature, rfc8785.dumps(payload))
    expires = payload["expires_at"]
    if type(expires) is not int or expires <= time.time():
        raise ValueError("Worker attestation has expired")
    if attestor.build(path.with_name("config.yaml"), expires) != payload:
        raise ValueError("Worker attestation does not match the installation")


if __name__ == "__main__":
    main()

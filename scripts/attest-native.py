"""Sign a native application and installed SDK using a Base64 Ed25519 seed on stdin."""

import argparse
import base64
import json
import sys
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from contextplay.integrations.fork_build import sign_build


def main() -> None:
    """Emit a deployment receipt without distributing the signing key."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--expires-at", type=int, required=True, help="Unix seconds")
    args = parser.parse_args()
    key = Ed25519PrivateKey.from_private_bytes(base64.b64decode(sys.stdin.buffer.readline().strip(), validate=True))
    json.dump(sign_build(args.config, args.expires_at, key), sys.stdout)


if __name__ == "__main__":
    main()

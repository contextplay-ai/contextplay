"""Print the Base64 public key for a private build seed supplied on stdin."""

import base64
import sys

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


def main() -> None:
    """Derive the public key without persisting the seed."""
    seed = base64.b64decode(sys.stdin.buffer.readline().strip(), validate=True)
    public = Ed25519PrivateKey.from_private_bytes(seed).public_key().public_bytes_raw()
    sys.stdout.write(base64.b64encode(public).decode("ascii") + "\n")


if __name__ == "__main__":
    main()

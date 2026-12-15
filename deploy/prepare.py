"""Create an external, owner-private state directory for a new synthetic pilot."""

from __future__ import annotations

import argparse
import base64
import os
from pathlib import Path
import secrets
import shutil


def initialize(path: Path) -> None:
    """Generate distinct runtime credentials and refuse to overwrite existing state."""
    if not path.is_absolute():
        raise ValueError("State must be an absolute path")
    os.umask(0o077)
    path.mkdir(mode=0o700)
    try:
        secret_dir = path / "secrets"
        secret_dir.mkdir(mode=0o700)
        (path / "seals").mkdir(mode=0o700)
        (path / "backups").mkdir(mode=0o700)
        for name in (
            "app_password", "admin_password", "CONTEXTPLAY_AUTHOR_TOKEN",
            "CONTEXTPLAY_REVIEWER_TOKEN", "CONTEXTPLAY_PUBLISHER_TOKEN",
            "CONTEXTPLAY_OPERATOR_TOKEN", "CONTEXTPLAY_RUNTIME_TOKEN",
        ):
            secret_file(secret_dir / name, secrets.token_hex(32))
        for name in ("CONTEXTPLAY_SIGNING_KEY", "CONTEXTPLAY_SANDBOX_KEY", "backup_key"):
            value = base64.b64encode(secrets.token_bytes(32)).decode("ascii")
            secret_file(secret_dir / name, value)
    except OSError:
        shutil.rmtree(path)
        raise


def secret_file(path: Path, value: str) -> None:
    """Write a value whose parent directory is private and mountable across container UIDs."""
    with path.open("x", encoding="ascii") as destination:
        destination.write(value + "\n")
    path.chmod(0o444)


def main() -> None:
    """Initialize only a newly created directory chosen by the operator."""
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("state", type=Path)
    args = cli.parse_args()
    try:
        initialize(args.state)
    except (ValueError, OSError) as exc:
        cli.error(str(exc))


if __name__ == "__main__":
    main()

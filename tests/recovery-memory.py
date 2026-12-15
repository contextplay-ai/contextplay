"""Interrupt a synthetic restore after decrypting an affected team snapshot."""

from __future__ import annotations

import base64
from contextlib import closing
from hashlib import sha256
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch
from uuid import uuid4

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import team_recovery as recovery  # noqa: E402

SCOPE = '["sandbox","studio"]'
SENTINEL = "synthetic-removed-private-content"
KEY = "TEST_RECOVERY_DATA_KEY"


def interrupt(db: sqlite3.Connection, project: str, records: list[list[Any]]) -> None:
    """Exit without cleanup after demonstrating the decrypted row is queryable."""
    assert project == "studio" and records[0][1] == "removed"
    assert db.execute("SELECT value FROM platform_objects").fetchone() == (SENTINEL,)
    assert db.execute("PRAGMA database_list").fetchone()[2] == ""
    os._exit(75)


def restore(root: Path, identity: str) -> str:
    """Apply an independent tombstone to the encrypted fixture."""
    result = recovery.stage_snapshots(
        root, root / "target", {"projects": [[SCOPE, identity]]},
        {"tombstones": [[SCOPE, "removed", "eraser", "a" * 64, 100]]},
        root / "team.yaml", {identity: sha256((root / identity).read_bytes()).hexdigest()},
    )
    return result[SCOPE]


def exercise(root: Path) -> None:
    """Verify crash residue, successful retry and erasure of legacy receipt content."""
    secret = os.urandom(32)
    key = base64.b64encode(secret).decode("ascii")
    identity = str(uuid4())
    (root / "target").mkdir(mode=0o700)
    (root / "team.yaml").write_text(f"tenants:\n  - name: sandbox\n    key_env: {KEY}\n")
    image = recovery.scrub_snapshot(None, "studio", [])
    with closing(sqlite3.connect(":memory:")) as db:
        db.deserialize(image)
        db.execute("INSERT INTO platform_objects VALUES ('studio','removed','data','test',?)", (SENTINEL,))
        db.execute("INSERT INTO platform_receipts VALUES ('studio','author','retry','digest',?,NULL)", (SENTINEL,))
        db.commit()
        image = db.serialize()
    # The team registry checkpoints WAL before sealing a self-contained image.
    image = image[:18] + b"\x02\x02" + image[20:]
    nonce = os.urandom(12)
    cipher = AESGCM(secret)
    (root / identity).write_bytes(nonce + cipher.encrypt(nonce, image, f"{SCOPE}:{identity}".encode()))
    child = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), str(root), identity],
        env={**os.environ, KEY: key, "TMPDIR": str(root)}, timeout=15, check=False,
    )
    assert child.returncode == 75
    assert not list((root / "target").iterdir())
    for file in root.rglob("*"):
        if file.is_file():
            assert SENTINEL.encode() not in file.read_bytes()
    with patch.dict(os.environ, {KEY: key}):
        replacement = restore(root, identity)
    contents = (root / "target" / replacement).read_bytes()
    clean = cipher.decrypt(contents[:12], contents[12:], f"{SCOPE}:{replacement}".encode())
    assert SENTINEL.encode() not in clean
    with closing(sqlite3.connect(":memory:")) as db:
        db.deserialize(clean)
        assert db.execute("SELECT resource FROM platform_objects").fetchall() == [("tombstones",)]
        assert db.execute("SELECT response FROM platform_receipts").fetchone() == ("null",)


if __name__ == "__main__":
    if len(sys.argv) == 3:
        with patch.object(recovery, "_reconcile", interrupt):
            restore(Path(sys.argv[1]), sys.argv[2])
    else:
        with TemporaryDirectory() as work:
            exercise(Path(work))
        print("Recovery interruption and memory-only SQLite erasure passed")

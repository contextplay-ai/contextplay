"""Regression tests for offline governance checkpoint verification."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import rfc8785
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/verify_governance.py"
SCOPE = {"tenant": "sandbox", "project": "studio", "workflow": "research"}
DOMAIN = b"ContextPlay\0governance\0v1\0"


def chain(length: int, label: str = "initial") -> list[dict[str, Any]]:
    """Create a complete synthetic chain in response order."""
    items: list[dict[str, Any]] = []
    for index in range(length):
        entry = {
            "id": str(index + 1),
            "ordinal": index + 1,
            "parent": items[-1]["digest"] if items else None,
            "project": SCOPE["project"],
            "workflow": SCOPE["workflow"],
            "decision": f"{label}-{index}",
        }
        items.append({**entry, "digest": hashlib.sha256(rfc8785.dumps(entry)).hexdigest()})
    return items[::-1]


def signed(key: Ed25519PrivateKey, payload: dict[str, Any]) -> dict[str, Any]:
    """Sign a versioned checkpoint."""
    signature = key.sign(DOMAIN + rfc8785.dumps(payload))
    return {"payload": payload, "signature": base64.b64encode(signature).decode("ascii")}


def response(
    items: list[dict[str, Any]], key: Ed25519PrivateKey, issued_at: int = 1
) -> dict[str, Any]:
    """Create a checkpoint over a synthetic response."""
    payload = {
        "format": "contextplay-governance-checkpoint-v1",
        **SCOPE,
        "issued_at": issued_at,
        "count": len(items),
        "head": items[0]["digest"] if items else None,
    }
    return {"items": items, "checkpoint": signed(key, payload)}


def main() -> None:
    """Verify valid responses and reject omissions, changes and rollback."""
    key = Ed25519PrivateKey.generate()
    public = base64.b64encode(key.public_key().public_bytes_raw()).decode("ascii")
    other = Ed25519PrivateKey.generate()
    old = response(chain(1), key)
    empty = response([], key)
    latest = response(chain(2), key, issued_at=2)

    with tempfile.TemporaryDirectory(prefix="verify-governance-") as temp:
        current_path = Path(temp, "response.json")
        previous_path = Path(temp, "previous.json")

        def check(
            current: dict[str, Any] | str,
            *,
            expected: str | None = None,
            previous: dict[str, Any] | str | None = None,
        ) -> None:
            current_path.write_text(current if isinstance(current, str) else json.dumps(current))
            env = {**os.environ, "CHECKPOINT_PUBLIC_KEY": public}
            args = [
                sys.executable, str(SCRIPT), str(current_path), "--tenant", SCOPE["tenant"],
                "--project", SCOPE["project"], "--workflow", SCOPE["workflow"],
                "--key-env", "CHECKPOINT_PUBLIC_KEY",
            ]
            if previous is not None:
                previous_path.write_text(previous if isinstance(previous, str) else json.dumps(previous))
                args.extend(("--previous", str(previous_path)))
            completed = subprocess.run(args, env=env, capture_output=True, text=True, check=False)
            if expected is None:
                assert completed.returncode == 0, completed.stderr
                assert json.loads(completed.stdout) == current["checkpoint"]
            else:
                assert completed.returncode != 0, completed.stdout
                assert not completed.stdout
                assert expected in completed.stderr, completed.stderr

        check(empty)
        check(latest)
        check(latest, previous=empty["checkpoint"])
        check(latest, previous=old["checkpoint"])
        check(latest, previous=latest["checkpoint"])
        check(old, expected="regresses", previous=latest["checkpoint"])
        check(latest, expected="regresses", previous=response(chain(1), key, 3)["checkpoint"])
        check(latest, expected="prior checkpoint", previous=response(chain(1, "fork"), key)["checkpoint"])
        check(latest, expected="trusted key", previous=response(chain(1), other)["checkpoint"])
        check(latest, expected="signed object", previous="null")
        check(response(chain(2), other), expected="trusted key")
        check({**latest, "items": latest["items"][1:]}, expected="count")
        check({**latest, "items": latest["items"][::-1]}, expected="ordinal")
        check({**latest, "items": [{**latest["items"][0], "decision": "altered"}, latest["items"][1]]},
              expected="digest")
        check({**latest, "items": [{**latest["items"][0], "parent": None}, latest["items"][1]]},
              expected="prior digest")
        check(json.dumps(latest).replace('"ordinal": 2', '"ordinal": 2, "ordinal": 2'),
              expected="duplicate key")
        check(json.dumps(latest).replace('"issued_at": 2', '"issued_at": NaN'),
              expected="non-finite number")
        for field, value, expected in [
            ("tenant", "other", "scope"),
            ("project", "other", "scope"),
            ("workflow", "other", "scope"),
            ("count", True, "count"),
            ("issued_at", 0, "timestamp"),
            ("head", None, "head"),
            ("unexpected", "value", "missing or unexpected fields"),
        ]:
            payload = {**latest["checkpoint"]["payload"], field: value}
            check({**latest, "checkpoint": signed(key, payload)}, expected=expected)

    print("Governance checkpoint verification passed")


if __name__ == "__main__":
    main()

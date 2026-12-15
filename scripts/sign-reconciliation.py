"""Sign manually verified provider evidence with an independent Ed25519 key on stdin."""

from __future__ import annotations

import argparse
import base64
import json
import sys
from pathlib import Path
from typing import Annotated, Any, Literal

import rfc8785
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import BaseModel, ConfigDict, Field

Opaque = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}$")]
Count = Annotated[int, Field(ge=0, lt=2**53)]


class Evidence(BaseModel):
    """One independently confirmed terminal outcome, without the prompt or response."""

    model_config = ConfigDict(extra="forbid", strict=True)
    tenant: Opaque
    project: Opaque
    workflow: Opaque
    campaign: Opaque
    intent: str = Field(pattern=r"^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$")
    evidence: Opaque
    outcome: Literal["completed", "absent"]
    input_tokens: Count
    output_tokens: Count


def _unique(items: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(items)
    if len(fields) != len(items):
        raise ValueError("duplicate field")
    return fields


def main() -> int:
    """Write one domain-separated, signed command. This tool has no access to the ledger."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evidence", type=Path)
    parser.add_argument("--confirm-final-absence", action="store_true",
                        help="Confirm all dispatchers stopped and provider execution is definitively excluded")
    args = parser.parse_args()
    try:
        with args.evidence.open("rb") as source:
            raw = source.read(16385)
        if len(raw) > 16384:
            raise ValueError("oversized evidence")
        item = Evidence.model_validate(json.loads(raw.decode(), object_pairs_hook=_unique))
        if (item.outcome == "absent") != args.confirm_final_absence:
            raise ValueError("absence attestation mismatch")
        if item.outcome == "absent" and (item.input_tokens or item.output_tokens):
            raise ValueError("absent requests have no usage")
        proof = {"format": "contextplay.dispatch-reconciliation.v1", **item.model_dump()}
        encoded = sys.stdin.buffer.readline(128).strip()
        seed = base64.b64decode(encoded, validate=True)
        if base64.b64encode(seed) != encoded:
            raise ValueError("invalid encoding")
        signature = Ed25519PrivateKey.from_private_bytes(seed).sign(rfc8785.dumps(proof))
    except (OSError, ValueError, RecursionError, TypeError):
        sys.stderr.write("Invalid evidence, absence confirmation or signing key. No proof issued.\n")
        return 2
    result = {"op": "reconcile", "proof": proof, "signature": base64.b64encode(signature).decode()}
    sys.stdout.buffer.write(rfc8785.dumps(result) + b"\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

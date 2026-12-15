"""Exercise opt-in compact acknowledgement verification without a network."""

from __future__ import annotations

import asyncio
from base64 import b64encode
from copy import deepcopy

import pytest
import rfc8785
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from contextplay.platform import PlatformAuthority, PlatformScope
from contextplay.runtime.spec import JsonObject
from contextplay.trust import SigningTrust

_DIGEST = "a" * 64
_ACK = b"ContextPlay\0distribution-ack\0v1\0"
_PLATFORM = b"ContextPlay\0platform\0v2\0"


def _sign(key: Ed25519PrivateKey, payload: JsonObject, domain: bytes) -> JsonObject:
    return {"payload": payload, "signature": b64encode(key.sign(domain + rfc8785.dumps(payload))).decode()}


def _response(key: Ed25519PrivateKey, named: bool, generation: int = 1) -> JsonObject:
    scope = {"tenant": "sandbox", "project": "studio", "workflow": "research", "actor": "runtime"}
    times = {"issued_at": 100, "expires_at": 130}
    pin = {"environment": "production", "pin_id": f"pin-{generation}", "generation": generation}
    signer = {"key_id": "pilot", "epoch": 1} if named else {}
    record = {**pin, **times, "workflow_digest": _DIGEST, "version": _DIGEST,
              "context": {"private": "synthetic context"}, "canary": False,
              "evidence": None, "policy_digest": _DIGEST, "worker_digest": _DIGEST}
    lease = {**scope, **times, **signer, "format": 2 if named else 1,
             "kind": "resolve", "record": record, "cohort_key": None}
    compact = {**scope, **times, **pin, **({"key_id": None, "epoch": None} | signer),
               "format": "contextplay-distribution-ack-v1"}
    return {"attestation": _sign(key, lease, _PLATFORM if named else b""),
            "acknowledgement": _sign(key, compact, _ACK),
            "other_unsigned_body": "must never be sent"}


@pytest.mark.parametrize("named", [False, True])
def test_acknowledgement_requires_live_installed_pin_and_matching_proof(named: bool) -> None:
    """Verify both signing formats, freshness and reporting failure isolation."""
    key = Ed25519PrivateKey.generate()
    public = b64encode(key.public_key().public_bytes_raw()).decode()
    trust = SigningTrust(1, {"pilot": public}) if named else public
    authority = PlatformAuthority(PlatformScope("sandbox", "studio", "research", "production", _DIGEST), trust)
    response = _response(key, named)
    proof = response["acknowledgement"]
    sent: list[JsonObject] = []

    async def send(body: JsonObject) -> None:
        sent.append(deepcopy(body))
        body["acknowledgement"] = None

    async def broken(body: JsonObject) -> None:
        assert body == {"acknowledgement": proof}
        raise RuntimeError("collector offline")

    async def exercise() -> None:
        authority.accept(response, now=101)
        with pytest.raises(ValueError, match="no verified"):
            await authority.acknowledge(proof, send, now=101)
        installed = authority.install(response, now=101)
        for malformed in [
            response,
            response["attestation"],
            _sign(key, {**proof["payload"], "actor": "peer"}, _ACK),
            _sign(key, {**proof["payload"], "generation": True}, _ACK),
            _sign(key, {**proof["payload"], "expires_at": 129}, _ACK),
            _sign(key, {**proof["payload"], "pin_id": "other"}, _ACK),
            _sign(Ed25519PrivateKey.generate(), proof["payload"], _ACK),
            _sign(key, proof["payload"], _PLATFORM),
        ]:
            with pytest.raises(ValueError, match="distribution acknowledgement"):
                await authority.acknowledge(malformed, send, now=101)
        with pytest.raises(ValueError, match="expired"):
            await authority.acknowledge(proof, send, now=130)
        expected = {"acknowledgement": proof}
        assert await authority.acknowledge(proof, now=101) == expected
        assert not sent
        assert await authority.acknowledge(proof, send, now=101) == expected
        assert sent == [expected]
        with pytest.raises(RuntimeError, match="collector offline"):
            await authority.acknowledge(proof, broken, now=101)
        assert authority.resolve(now=101) is installed

        newer = _response(key, named, generation=2)
        authority.install(newer, now=101)
        with pytest.raises(ValueError, match="distribution acknowledgement"):
            await authority.acknowledge(proof, send, now=101)
        if isinstance(trust, SigningTrust):
            trust.rotate(2, {})
            with pytest.raises(ValueError, match="retired signing key"):
                await authority.acknowledge(newer["acknowledgement"], send, now=101)
        assert sent == [expected]

    asyncio.run(exercise())

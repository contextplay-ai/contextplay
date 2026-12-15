"""Exercise the SDK against the private PostgreSQL signers in tests/key-rotation.mjs."""

from __future__ import annotations

import asyncio
import json
import sys
from copy import deepcopy

import pytest
from cryptography.exceptions import InvalidSignature

from contextplay import BINDING, Delivery, DeliveryPolicy, Lab, ManifestCache, Scope, SigningTrust
from contextplay.platform import PlatformAuthority, PlatformScope


class Probe:
    """Count attempts without making network requests."""

    calls = 0

    def generate(self) -> None:
        """Record a synthetic synchronous dispatch."""
        self.calls += 1

    async def agenerate(self) -> None:
        """Record a synthetic asynchronous dispatch."""
        self.calls += 1


def main() -> None:
    """Verify trust transitions, denial during capture and retained revocations."""
    data = json.load(sys.stdin)
    a, b, workflow = data["a"], data["b"], data["workflow"]
    trust = SigningTrust(1, {"alpha": a["key"]})
    cache = ManifestCache(Scope("sandbox", "studio"), trust)
    scope = PlatformScope("sandbox", "studio", "research", "production",
                          workflow["discovery"]["workflow_digest"], "group-1")
    authority = PlatformAuthority(scope, trust)
    cache.refresh(a["manifest"])
    authority.install(a["pin"])
    for subject, claims in ((cache, a["manifest"]["payload"]), (authority, a["pin"]["attestation"]["payload"])):
        for stamp in (float("nan"), claims["issued_at"] - 1, claims["expires_at"]):
            with pytest.raises(ValueError):
                subject.resolve(now=stamp)
    with pytest.raises(ValueError):
        cache.refresh(b["manifest"])
    with pytest.raises(ValueError):
        ManifestCache(Scope("sandbox", "studio"), a["key"]).refresh(a["manifest"])
    keys = {"alpha": a["key"], "beta": b["key"]}
    trust.rotate(2, keys)
    keys.clear()
    advancing = ManifestCache(Scope("sandbox", "studio"), trust)
    advancing_platform = PlatformAuthority(scope, trust)
    advancing.refresh(a["manifest"])
    advancing_platform.install(a["pin"])
    assert advancing.refresh(b["manifest"]).model_dump()["key_id"] == "beta"
    assert advancing_platform.install(b["pin"]).export()["payload"]["key_id"] == "beta"
    with pytest.raises(ValueError, match="regressed"):
        advancing.refresh(a["manifest"])
    with pytest.raises(ValueError, match="regressed"):
        advancing_platform.install(a["pin"])
    forged = deepcopy(a["manifest"])
    forged["payload"]["key_id"] = "beta"
    with pytest.raises(InvalidSignature):
        cache.refresh(forged)
    with pytest.raises(ValueError):
        trust.rotate(3, {"alpha": b["key"]})
    with pytest.raises(ValueError):
        trust.rotate(2, {})

    def retire_on_preflight(events: list[dict]) -> None:
        if events[0]["invocation"]["status"] == "incomplete":
            trust.rotate(3, {"beta": b["key"]})

    delivery = Delivery(retire_on_preflight, policy=DeliveryPolicy(required=True))
    lab = Lab(delivery, cache=cache)
    provider = Probe()
    try:
        with lab.run() as run, authority.run() as platform:
            run.render(BINDING, topic="Risk", audience="Team")
            platform.render(workflow["manifest"], "research", "gather", entry={"query": "storage"})
            with pytest.raises(ValueError, match="retired"):
                asyncio.run(lab.wrap(provider).agenerate())
            with pytest.raises(ValueError, match="retired"):
                lab.wrap(provider).generate()
            assert provider.calls == 0
            with pytest.raises(ValueError, match="retired"), lab.run():
                pytest.fail("entered nested slide run")
            with pytest.raises(ValueError, match="retired"):
                run.render(BINDING, topic="Risk", audience="Team")
            with pytest.raises(ValueError, match="retired"), authority.run():
                pytest.fail("entered nested platform run")
            with pytest.raises(ValueError, match="retired"):
                platform.render(workflow["manifest"], "research", "gather", entry={"query": "storage"})
    finally:
        delivery.close()
    for resolve in (cache.resolve, authority.resolve):
        with pytest.raises(ValueError, match="retired"):
            resolve()
    for alias in ("renamed", "alpha"):
        with pytest.raises(ValueError):
            trust.rotate(4, {alias: a["key"]})
    assert cache.refresh(b["manifest"]).model_dump()["key_id"] == "beta"

    async def notices(cursor: str) -> object:
        assert cursor == "0"
        return data["beforeRevocation"]

    async def renew() -> object:
        return b["pin"]

    pin = asyncio.run(authority.sync_invalidations(notices, renew))
    assert pin and pin.export()["payload"]["key_id"] == "beta"
    slides = asyncio.run(ManifestCache.from_snapshot(
        Scope("sandbox", "studio"), trust, data["slidePath"], data["key"], data["slideReceipt"]
    ))
    assert slides.resolve() == cache.resolve()
    with pytest.raises(ValueError):
        asyncio.run(ManifestCache.from_snapshot(
            Scope("sandbox", "studio", "staging"), trust, data["slidePath"], data["key"], data["slideReceipt"]
        ))
    async def after_revocation(cursor: str) -> object:
        assert cursor == "0"
        return data["notices"]

    with pytest.raises(ValueError, match="fresh lease"):
        asyncio.run(PlatformAuthority.from_snapshot(
            scope, trust, data["nodePath"], data["key"], data["receipt"], after_revocation
        ))
    restored = asyncio.run(PlatformAuthority.from_snapshot(
        scope, trust, data["nodePath"], data["key"], data["receipt"], notices
    ))
    assert restored.resolve().export() == pin.export()
    receipt = asyncio.run(restored.save_snapshot(data["pyPath"], data["key"]))
    restored.observe_revocation(data["revocation"])
    with pytest.raises(ValueError, match="revoked"):
        asyncio.run(restored.save_snapshot(data["pyPath"], data["key"]))
    with pytest.raises(ValueError):
        authority.accept(a["pin"])
    with pytest.raises(ValueError):
        cache.refresh(a["manifest"])
    for notice in (data["notices"]["items"][0], data["revocation"]):
        authority.observe_revocation(notice)
    trust.rotate(4, {"beta": b["key"]})
    with pytest.raises(ValueError, match="revoked"):
        authority.install(b["pin"])
    with pytest.raises(ValueError, match="trust"):
        asyncio.run(PlatformAuthority.from_snapshot(scope, trust, data["nodePath"], data["key"], data["receipt"], notices))
    sys.stdout.write(receipt)
    trust.rotate(5, {})
    with pytest.raises(ValueError, match="retired"):
        cache.resolve()


if __name__ == "__main__":
    main()

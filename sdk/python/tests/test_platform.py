"""Test generic signature scopes, lease continuity and offline SDK rendering."""

from __future__ import annotations

import asyncio
import time
from base64 import b64encode
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
import rfc8785
import yaml
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from contextplay.platform import PlatformAuthority, PlatformScope, verify_platform_attestation
from contextplay.render import digest
from contextplay.runtime.worker import dispatch

MANIFEST: dict[str, Any] = yaml.safe_load(
    (Path(__file__).resolve().parents[3] / "workflows/research.yaml").read_text(encoding="utf8"),
)
COHORT = "group-1"
FAKE = "a" * 64


class Issuer:
    """Synthetic signer with the same claims and canonical encoding as the team route."""

    def __init__(self) -> None:
        self.private = Ed25519PrivateKey.generate()
        self.public = b64encode(self.private.public_key().public_bytes_raw()).decode()
        self.scope = PlatformScope("sandbox","studio","research","production",digest(MANIFEST),COHORT)

    def sign(
        self, kind: str, record: dict[str, Any], *, now: int = 100, actor: str = "author",
        cohort: str | None = COHORT,
    ) -> dict[str, Any]:
        claims = {"format":1,"tenant":self.scope.tenant,"project":self.scope.project,
                  "workflow":self.scope.workflow,"kind":kind,"actor":actor,"issued_at":now,
                  "expires_at":now+30,"record":record,"cohort_key":cohort}
        signature = b64encode(self.private.sign(rfc8785.dumps(claims))).decode()
        return {"attestation":{"payload":claims,"signature":signature}}

    def lease(self,generation: int, *, now: int = 100, **replace: Any) -> dict[str, Any]:
        record = {"environment":"production","generation":generation,"workflow_digest":self.scope.workflow_digest,
                  "version":str(generation)*64,"context":{},"canary":False,"policy_digest":FAKE,
                  "worker_digest":FAKE,"evidence":None,"issued_at":now,"expires_at":now+30,
                  "pin_id":f"lease-{generation}"}
        return self.sign("resolve",{**record,**replace},now=now)

    def revoke(self, version: str) -> dict[str, Any]:
        record = {"environment":"production","workflow_digest":self.scope.workflow_digest,"generation":2,
                  "actor":"publisher","version":version,"state":{"id":"production","generation":2}}
        return self.sign("revoke",record,actor="publisher",cohort=None)


def test_platform_local_render_matches_registered_worker() -> None:
    """A pinned request matches the registered worker, including retrieval provenance."""
    issuer = Issuer()
    authority = PlatformAuthority(issuer.scope,issuer.public)
    chosen = authority.install(issuer.lease(0),now=105)
    chosen.context["unexpected"] = True
    assert chosen.context == {}
    with authority.run(now=105) as managed:
        request = managed.render(MANIFEST,"research","gather",entry={"query":"battery storage"},now=105)
        result = asyncio.run(dispatch({
            "op":"execute","workflow":MANIFEST,"scope":"prompt","target":"research",
            "call":"gather","input":{"query":"battery storage"},
        }))
        call = result["result"]["calls"][0]
        assert request.transport == call["transport"]
        assert request.normalized == call["request"]
        assert request.provenance == call["provenance"]
        incompatible = {**MANIFEST,"output_agent":"writing"}
        with pytest.raises(ValueError,match="manifest"):
            managed.render(incompatible,"research","gather",entry={"query":"topic"},now=105)
        with pytest.raises(ValueError,match="schema"):
            managed.render(MANIFEST,"research","gather",entry={"query":42},now=105)


def test_nested_pins_scopes_tampering_and_revocation() -> None:
    """Cryptographic and local state checks remain active after a process hand-off."""
    issuer = Issuer()
    authority = PlatformAuthority(issuer.scope,issuer.public)
    peer = PlatformAuthority(issuer.scope,issuer.public)
    original = authority.install(issuer.lease(0),now=101)
    for field,replacement in [
        ("tenant","another"),("project","another"),("workflow","another"),("cohort_key","another"),
    ]:
        malicious = original.export()
        malicious["payload"][field] = replacement
        with pytest.raises(ValueError,match="signature"):
            authority.install(malicious,now=101)
    original_record = original.export()["payload"]["record"]
    wrong_env = issuer.sign("resolve",{**original_record,"environment":"staging"})
    with pytest.raises(ValueError,match="cohort mismatch"):
        authority.install(wrong_env,now=101)
    wrong_cohort = issuer.sign("resolve",original_record,cohort=None)
    with pytest.raises(ValueError,match="cohort mismatch"):
        authority.install(wrong_cohort,now=101)

    with authority.run(now=101) as parent:
        authority.install(issuer.lease(1),now=101)
        with authority.run(now=101) as nested:
            assert parent.pin == nested.pin == original
        with pytest.raises(ValueError,match="nested"):
            with authority.run(authority.resolve(now=101).export(),now=101):
                pass
        with peer.run(original.export(),now=101) as forwarded:
            assert forwarded.pin.version == original.version
            peer.observe_revocation(issuer.revoke(original.version),now=101)
            with pytest.raises(ValueError,match="revoked"):
                forwarded.render(MANIFEST,"research","gather",entry={"query":"battery storage"},now=101)

    assert authority.resolve(now=101).generation == 1
    with pytest.raises(ValueError,match="regressed"):
        authority.install(issuer.lease(0),now=101)
    with pytest.raises(ValueError,match="reused"):
        authority.install(issuer.lease(1,version=FAKE),now=101)
    with pytest.raises(ValueError,match="expired"):
        authority.resolve(now=130)


def test_attested_review_and_evidence() -> None:
    """Verify only signed evidence claims in the expected workflow build."""
    issuer = Issuer()
    record = {"workflow_digest":issuer.scope.workflow_digest,"candidate":FAKE,"baseline":FAKE,
              "dataset":FAKE,"holdout":FAKE,"worker_digest":FAKE,"policy_digest":FAKE,"expires_at":135}
    artifact = {"digest":digest(record),"claim":record}
    signed = issuer.sign("experiments",artifact,cohort=None)
    assert verify_platform_attestation(signed,issuer.scope,issuer.public,kinds=("experiments",),now=101)["record"] == artifact
    altered = deepcopy(artifact)
    altered["claim"]["candidate"] = "b" * 64
    with pytest.raises(ValueError,match="evidence"):
        verify_platform_attestation(issuer.sign("experiments",altered),issuer.scope,issuer.public,kinds=("experiments",),now=101)
    review = {"environment":"production","workflow_digest":issuer.scope.workflow_digest,"decision":"approve",
              "version":FAKE,"evidence":artifact["digest"],"policy_digest":FAKE,"worker_digest":FAKE,
              "reviewer":"reviewer","expected_generation":1,"expires_at":135}
    signed_review = issuer.sign("reviews",review,actor="reviewer",cohort=None)
    assert verify_platform_attestation(signed_review,issuer.scope,issuer.public,kinds=("reviews",),now=101)["record"] == review
    with pytest.raises(ValueError,match="kind"):
        verify_platform_attestation(signed_review,issuer.scope,issuer.public,now=101)


def test_async_refresh_is_shared_without_changing_a_pinned_run() -> None:
    """Refresh is coalesced and resolution reads memory only."""
    issuer = Issuer()
    authority = PlatformAuthority(issuer.scope,issuer.public)
    stamp = int(time.time())

    async def exercise() -> None:
        calls = 0

        async def fetch() -> object:
            nonlocal calls
            calls += 1
            await asyncio.sleep(0)
            return issuer.lease(0,now=stamp)

        first, second = await asyncio.gather(authority.refresh_from(fetch),authority.refresh_from(fetch))
        assert calls == 1 and first == second
        assert authority.resolve() == first

    asyncio.run(exercise())


def test_authenticated_invalidation_pages_refresh_and_erase_pins() -> None:
    """Consume a signed revocation and drive a one-way canary demotion off inference."""
    issuer = Issuer()
    authority = PlatformAuthority(issuer.scope,issuer.public)
    clock = int(time.time())
    old = issuer.lease(1,now=clock-2,canary=True)
    stable = issuer.lease(1,now=clock,version="b"*64,pin_id="fresh-stable")
    cached = authority.install(old)
    review = {"workflow":"research","environment":"staging","generation":4,
              "cursor":"9007199254740993","kind":"reviews"}
    erase = {"workflow":"research","environment":None,"generation":None,
             "cursor":"9007199254740995","kind":"erase"}

    async def fail(*_args: object) -> object:
        raise OSError("registry offline")

    async def exercise() -> None:
        with pytest.raises(OSError,match="offline"):
            await authority.sync_invalidations(fail,fail)
        assert authority.resolve() == cached

        page_calls = 0

        async def two_pages(cursor: str) -> object:
            nonlocal page_calls
            page_calls += 1
            await asyncio.sleep(0)
            if cursor == "0":
                return {"items":[review],"next_cursor":review["cursor"],"more":True}
            return {"items":[],"next_cursor":cursor,"more":False}

        async def stale() -> object:
            return old

        async def fresh() -> object:
            return stable

        old_results = await asyncio.gather(
            authority.sync_invalidations(two_pages,stale),authority.sync_invalidations(two_pages,stale),
            return_exceptions=True,
        )
        assert all(isinstance(value,ValueError) and "reused" in str(value) for value in old_results)
        assert page_calls == 2
        assert authority.invalidation_cursor == review["cursor"]
        with pytest.raises(ValueError,match="requires authenticated revalidation"):
            authority.resolve()
        with pytest.raises(ValueError,match="requires authenticated revalidation"):
            authority.install(stable)
        assert (await authority.sync_invalidations(two_pages,fresh)).version == "b"*64

        revocation = issuer.sign("revoke",{
            "environment":"production","workflow_digest":issuer.scope.workflow_digest,"generation":2,
            "actor":"publisher","version":"b"*64,"state":{"id":"production","generation":2},
        },now=clock,actor="publisher",cohort=None)
        notice = {"workflow":"research","kind":"revoke","environment":"production","generation":2,
                  "cursor":"9007199254740994",**revocation}

        async def revoke_page(_cursor: str) -> object:
            return {"items":[notice],"next_cursor":notice["cursor"],"more":False}

        with authority.run() as pinned:
            previous = notice["attestation"]["payload"]["record"]["version"]
            notice["attestation"]["payload"]["record"]["version"] = "c"*64
            with pytest.raises(ValueError,match="signature"):
                await authority.sync_invalidations(revoke_page,fail)
            assert authority.invalidation_cursor == review["cursor"]
            notice["attestation"]["payload"]["record"]["version"] = previous
            with pytest.raises(OSError):
                await authority.sync_invalidations(revoke_page,fail)
            with pytest.raises(ValueError,match="revoked"):
                pinned.render(MANIFEST,"research","gather",entry={"query":"battery storage"})

        async def erase_page(_cursor: str) -> object:
            return {"items":[erase],"next_cursor":erase["cursor"],"more":False}

        assert await authority.sync_invalidations(erase_page,fail) is None
        with pytest.raises(ValueError,match="erased"):
            authority.accept(old)

    asyncio.run(exercise())


def test_watcher_stops_after_signal_and_keeps_available_lease() -> None:
    """A transport error is surfaced without discarding a still-active lease."""
    issuer = Issuer()
    authority = PlatformAuthority(issuer.scope,issuer.public)
    pinned = authority.install(issuer.lease(0,now=int(time.time())))

    async def exercise() -> None:
        stop = asyncio.Event()
        errors = []

        async def fail(*_args: object) -> object:
            raise OSError("registry offline")

        def notify(error: Exception) -> None:
            errors.append(str(error))
            stop.set()

        await authority.watch(fail,fail,stop=stop,on_error=notify)
        assert errors == ["registry offline"]
        assert authority.resolve() == pinned
        with pytest.raises(ValueError, match="renew_within"):
            await asyncio.wait_for(
                authority.watch(fail,fail,stop=asyncio.Event(),renew_within=-1),timeout=5)

    asyncio.run(exercise())


@pytest.mark.parametrize(("environment","is_canary"), [("staging",False),("production",True)])
def test_review_notice_fences_same_generation_during_concurrent_refresh(
    environment: str, is_canary: bool,
) -> None:
    """A review notice blocks new resolutions even when a stale refresh is already in flight."""
    from dataclasses import replace

    issuer = Issuer()
    scope = replace(issuer.scope,environment=environment)
    authority = PlatformAuthority(scope,issuer.public)
    now = int(time.time())
    old = issuer.lease(1,now=now-1,environment=environment,canary=is_canary)
    cached = authority.install(old)

    async def exercise() -> None:
        started = asyncio.Event()
        continue_refresh = asyncio.Event()

        async def delayed() -> object:
            started.set()
            await continue_refresh.wait()
            return old

        pending = asyncio.create_task(authority.refresh_from(delayed))
        await started.wait()

        async def notices(cursor: str) -> object:
            if cursor == "0":
                item = {"workflow":"research","environment":environment,"generation":1,"kind":"reviews","cursor":"1"}
                return {"items":[item],"next_cursor":"1","more":False}
            return {"items":[],"next_cursor":cursor,"more":False}

        async def unavailable() -> object:
            raise OSError("authority unavailable after same-generation review")

        with authority.run() as ongoing:
            with pytest.raises(OSError,match="authority unavailable"):
                await authority.sync_invalidations(notices,unavailable)
            with pytest.raises(ValueError,match="requires authenticated revalidation"):
                authority.resolve()
            assert ongoing.pin == cached

        continue_refresh.set()
        with pytest.raises(ValueError,match="requires authenticated revalidation"):
            await pending

        async def stale() -> object:
            return old

        with pytest.raises(ValueError,match="older or reused release lease"):
            await authority.sync_invalidations(notices,stale)
        with pytest.raises(ValueError,match="requires authenticated revalidation"):
            authority.resolve()

        async def renewed() -> object:
            return issuer.lease(1,now=now,environment=environment,canary=False,pin_id="fresh-after-review")

        verified = await authority.sync_invalidations(notices,renewed)
        assert verified is not None and verified.generation == 1
        assert verified.export()["payload"]["record"]["pin_id"] == "fresh-after-review"

    asyncio.run(exercise())

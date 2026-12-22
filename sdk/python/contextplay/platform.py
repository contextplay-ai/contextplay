"""Verify generic ContextPlay releases and render pinned requests on the application path."""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
from base64 import b64decode, b64encode
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from threading import RLock
from typing import Any

import rfc8785
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .trust import SigningTrust
from .render import digest
from .runtime.assembly import Request, build_request
from .runtime.runner import effective_contexts
from .runtime.spec import JsonObject, RunInput, Workflow, require_schema

DIGEST = re.compile(r"^[a-f0-9]{64}$")
CURSOR = re.compile(r"^(0|[1-9][0-9]{0,18})$")
MAX_IJSON_INT = 2**53 - 1
_ACK_DOMAIN = b"ContextPlay\0distribution-ack\0v1\0"
CLAIMS = {
    "format", "tenant", "project", "workflow", "kind", "actor", "issued_at",
    "expires_at", "record", "cohort_key",
}


@dataclass(frozen=True, slots=True)
class PlatformScope:
    """Identity of one environment and cohort pinned to a workflow build."""

    tenant: str
    project: str
    workflow: str
    environment: str
    workflow_digest: str
    cohort_key: str | None = None

    def __post_init__(self) -> None:
        if not all(isinstance(part, str) and part for part in (
            self.tenant, self.project, self.workflow, self.environment,
        )) or not _hash(self.workflow_digest):
            raise ValueError("invalid platform scope")
        if self.cohort_key is not None and (
            not isinstance(self.cohort_key, str)
            or not self.cohort_key.strip()
            or len(self.cohort_key.encode("utf-8")) > 256
        ):
            raise ValueError("invalid platform cohort")


def _hash(value: Any) -> bool:
    return isinstance(value, str) and DIGEST.fullmatch(value) is not None


def _uint(value: Any) -> bool:
    return type(value) is int and 0 <= value <= MAX_IJSON_INT


def _time(now: float | None) -> float:
    return time.time() if now is None else now


def _base64(value: Any) -> bytes:
    if not isinstance(value,str):
        raise ValueError("invalid standard base64")
    decoded = b64decode(value,validate=True)
    if b64encode(decoded).decode("ascii") != value:
        raise ValueError("noncanonical standard base64")
    return decoded


def _key(trusted_key: str | Ed25519PublicKey) -> Ed25519PublicKey:
    return trusted_key if isinstance(trusted_key, Ed25519PublicKey) else Ed25519PublicKey.from_public_bytes(_base64(trusted_key))


def _envelope(value: object) -> JsonObject:
    if not isinstance(value, dict):
        raise ValueError("attestation envelope is required")
    candidate = value.get("attestation", value)
    if not isinstance(candidate, dict) or set(candidate) != {"payload", "signature"}:
        raise ValueError("invalid attestation envelope")
    return candidate


def verify_platform_attestation(
    value: object,
    scope: PlatformScope,
    trusted_key: str | Ed25519PublicKey | SigningTrust,
    *,
    kinds: tuple[str, ...] = ("resolve",),
    now: float | None = None,
) -> JsonObject:
    """Return verified signed claims for a team response or standalone attestation."""
    envelope = _envelope(value)
    payload = envelope["payload"]
    named = isinstance(trusted_key, SigningTrust)
    if not isinstance(payload, dict) or set(payload) != (CLAIMS | {"key_id", "epoch"} if named else CLAIMS):
        raise ValueError("invalid attestation claims")
    verified_bytes = rfc8785.dumps(payload)
    try:
        signature = _base64(envelope["signature"])
        if isinstance(trusted_key, SigningTrust):
            snapshot = json.loads(verified_bytes)
            trusted_key.verify(snapshot["key_id"], snapshot["epoch"], "platform", verified_bytes, signature)
        else:
            _key(trusted_key).verify(signature, verified_bytes)
    except (InvalidSignature, TypeError, ValueError) as error:
        raise ValueError("invalid attestation signature") from error
    payload = json.loads(verified_bytes)
    if (type(payload["format"]) is not int or payload["format"] != (2 if named else 1)
        or payload["tenant"] != scope.tenant or payload["project"] != scope.project
        or payload["workflow"] != scope.workflow or payload["kind"] not in kinds
        or not isinstance(payload["actor"], str) or not payload["actor"].strip()):
        raise ValueError("attestation scope or kind mismatch")
    stamp = _time(now)
    if (not _uint(payload["issued_at"]) or not _uint(payload["expires_at"])
        or not payload["issued_at"] <= stamp < payload["expires_at"]):
        raise ValueError("attestation lease is inactive")
    record = payload["record"]
    if not isinstance(record, dict):
        raise ValueError("invalid signed record")
    kind = payload["kind"]
    if kind == "resolve":
        if (record.get("environment") != scope.environment
            or record.get("workflow_digest") != scope.workflow_digest
            or payload["cohort_key"] != scope.cohort_key):
            raise ValueError("pin workflow, environment, or cohort mismatch")
        if (not _uint(record.get("generation")) or not _hash(record.get("version"))
            or not isinstance(record.get("context"), dict) or type(record.get("canary")) is not bool
            or "evidence" not in record or record["evidence"] is not None and not _hash(record["evidence"])
            or (record["canary"] and scope.cohort_key is None)
            or not isinstance(record.get("pin_id"), str) or not record["pin_id"]
            or not _hash(record.get("policy_digest")) or not _hash(record.get("worker_digest"))
            or not _uint(record.get("issued_at")) or not _uint(record.get("expires_at"))
            or record["issued_at"] > payload["issued_at"]
            or payload["expires_at"] > record["expires_at"]):
            raise ValueError("invalid signed pin")
    elif kind in {"experiments", "optimize"}:
        claim = record.get("claim")
        if (not isinstance(claim, dict) or record.get("digest") != digest(claim)
            or claim.get("workflow_digest") != scope.workflow_digest
            or not all(_hash(claim.get(field)) for field in (
                "candidate","baseline","dataset","holdout","worker_digest","policy_digest",
            ))
            or not _uint(claim.get("expires_at")) or payload["expires_at"] > claim["expires_at"]):
            raise ValueError("invalid signed evaluation evidence")
    elif kind == "reviews":
        if (record.get("environment") != scope.environment
            or record.get("workflow_digest") != scope.workflow_digest
            or record.get("reviewer") != payload["actor"]
            or record.get("decision") not in {"approve", "reject"}
            or not _uint(record.get("expected_generation"))
            or record["decision"] == "approve" and (
                not _hash(record.get("version")) or not _hash(record.get("evidence"))
                or not _hash(record.get("policy_digest")) or not _hash(record.get("worker_digest"))
                or not _uint(record.get("expires_at")) or payload["expires_at"] > record["expires_at"]
            )):
            raise ValueError("invalid signed review")
    elif kind == "revoke":
        state = record.get("state")
        if (record.get("environment") != scope.environment
            or record.get("workflow_digest") != scope.workflow_digest
            or not _hash(record.get("version")) or not _uint(record.get("generation"))
            or record.get("actor") != payload["actor"]
            or not isinstance(state, dict) or state.get("generation") != record["generation"]
            or state.get("id") != scope.environment):
            raise ValueError("invalid signed revocation")
    else:
        raise ValueError("unsupported attestation kind")
    return payload


@dataclass(frozen=True, slots=True)
class PlatformPin:
    """Immutable, portable team-signed selection for one run."""

    _document: bytes
    _version: str
    _generation: int
    _expires_at: int

    @property
    def version(self) -> str:
        """Return the selected immutable context version."""
        return self._version

    @property
    def generation(self) -> int:
        """Return the release generation selected at the start of the run."""
        return self._generation

    def export(self) -> JsonObject:
        """Return the original verified envelope for an authenticated IPC boundary."""
        return json.loads(self._document)

    @property
    def context(self) -> JsonObject:
        """Return a detached copy of the selected context overrides."""
        return self.export()["payload"]["record"]["context"]


class PlatformAuthority:
    """Cache team leases and apply signed revocations without inference-path network I/O."""

    def __init__(self, scope: PlatformScope, trusted_key: str | SigningTrust) -> None:
        self.scope = scope
        self._key = trusted_key if isinstance(trusted_key, SigningTrust) else _key(trusted_key)
        self._lock = RLock()
        self._pin: PlatformPin | None = None
        self._revoked: set[str] = set()
        self._minimum_generation = 0
        self._pending: asyncio.Task[PlatformPin] | None = None
        self._monitor: asyncio.Task[PlatformPin | None] | None = None
        self._cursor = "0"
        self._recheck_review = False
        self._erased = False
        self._active: ContextVar[PlatformPin | None] = ContextVar("contextplay_platform_pin", default=None)

    def _active_signer(self, pin: PlatformPin) -> bool:
        return not isinstance(self._key, SigningTrust) or self._key.active(pin.export()["payload"]["key_id"])

    def _check(self, pin: PlatformPin, now: float | None) -> None:
        if self._erased:
            raise ValueError("the workflow was erased")
        if not self._active_signer(pin):
            raise ValueError("retired signing key")
        if pin.version in self._revoked:
            raise ValueError("the pinned version is revoked")
        stamp = _time(now)
        if not math.isfinite(stamp) or pin._expires_at <= stamp:
            raise ValueError("the pin lease expired or clock is invalid")
        if stamp < pin.export()["payload"]["issued_at"]:
            raise ValueError("pin issued in the future")

    def accept(self, value: object, *, now: float | None = None) -> PlatformPin:
        """Verify an existing cross-process run pin without changing the current cache."""
        envelope = dict(_envelope(value))
        payload = verify_platform_attestation(envelope, self.scope, self._key, now=now)
        record = payload["record"]
        pin = PlatformPin(rfc8785.dumps({"payload": payload, "signature": envelope["signature"]}),
                          record["version"], record["generation"], payload["expires_at"])
        with self._lock:
            self._check(pin, now)
        return pin

    def install(self, value: object, *, now: float | None = None) -> PlatformPin:
        """Install a lease for new runs while rejecting a stale or conflicting generation."""
        return self._install(value,now=now)

    def _install(self, value: object, *, now: float | None = None, authoritative: bool = False) -> PlatformPin:
        pin = self.accept(value, now=now)
        with self._lock:
            self._check(pin, now)
            if pin.generation < self._minimum_generation:
                raise ValueError("release generation precedes an invalidation")
            if self._recheck_review and not authoritative:
                raise ValueError("the cached release requires authenticated revalidation")
            previous = self._pin
            if previous is not None:
                old = previous.export()["payload"]
                new = pin.export()["payload"]
                if old.get("epoch", 0) > new.get("epoch", 0):
                    raise ValueError("signing epoch regressed")
                before = old["record"]
                after = pin.export()["payload"]["record"]
                stable = ("version", "workflow_digest", "context", "canary", "evidence",
                          "policy_digest", "worker_digest")
                same = pin.generation == previous.generation
                fresh_recheck = authoritative and self._recheck_review
                if same and fresh_recheck and (
                    after["issued_at"] < before["issued_at"] or after["pin_id"] == before["pin_id"]
                ):
                    raise ValueError("revalidation returned an older or reused release lease")
                demotion = fresh_recheck and before["canary"] is True and after["canary"] is False and all(
                    before[key] == after[key] for key in ("workflow_digest","policy_digest","worker_digest")
                )
                if pin.generation < previous.generation or (
                    same and any(before[key] != after[key] for key in stable) and not demotion
                ):
                    raise ValueError("release generation regressed or was reused")
                if (same and previous._expires_at > pin._expires_at and not fresh_recheck
                        and old.get("key_id") == new.get("key_id") and old.get("epoch") == new.get("epoch")):
                    return previous
            self._pin = pin
            if authoritative:
                self._recheck_review = False
            return pin

    async def refresh_from(self, fetch: Callable[[], Awaitable[object]]) -> PlatformPin:
        """Run one asynchronous refresh for concurrent callers, outside model inference."""
        async def refresh() -> PlatformPin:
            return self.install(await fetch())

        with self._lock:
            if self._pending is None or self._pending.done():
                self._pending = asyncio.create_task(refresh())
            pending = self._pending
        return await asyncio.shield(pending)

    def observe_revocation(self, value: object, *, now: float | None = None) -> str:
        """Install a signed version revocation for this environment and workflow build."""
        payload = verify_platform_attestation(value,self.scope,self._key,kinds=("revoke",),now=now)
        version = payload["record"]["version"]
        with self._lock:
            self._revoked.add(version)
            self._minimum_generation = max(self._minimum_generation,payload["record"]["generation"])
        return version

    def resolve(self, *, now: float | None = None) -> PlatformPin:
        """Resolve a valid cached lease without network access."""
        with self._lock:
            if self._erased:
                raise ValueError("the workflow was erased")
            if self._pin is None:
                raise ValueError("no verified release lease is cached")
            self._check(self._pin, now)
            if self._pin.generation < self._minimum_generation:
                raise ValueError("release generation precedes an invalidation")
            if self._recheck_review:
                raise ValueError("the cached release requires authenticated revalidation")
            return self._pin

    async def acknowledge(
        self,
        proof: object,
        send: Callable[[JsonObject], Awaitable[object]] | None = None,
        *,
        now: float | None = None,
    ) -> JsonObject:
        """Verify an optional delivery proof for the current installed lease.

        Return the compact acknowledgement and, if supplied, await the caller's
        transport with that body. Verification or transport errors leave the
        cached release and its serving authority unchanged.
        """
        with self._lock:
            installed = self.resolve(now=now)
            claims = installed.export()["payload"]
            record = claims["record"]
            if not isinstance(proof, dict) or set(proof) != {"payload", "signature"}:
                raise ValueError("invalid distribution acknowledgement envelope")
            expected = {
                "format": "contextplay-distribution-ack-v1",
                **{field: claims[field] for field in (
                    "tenant", "project", "workflow", "actor", "issued_at", "expires_at",
                )},
                **{field: record[field] for field in ("environment", "generation", "pin_id")},
                "key_id": claims.get("key_id"), "epoch": claims.get("epoch"),
            }
            message = rfc8785.dumps(expected)
            try:
                if rfc8785.dumps(proof["payload"]) != message:
                    raise ValueError("distribution acknowledgement does not match current pin")
                encoded = proof["signature"]
                signature = _base64(encoded)
                if isinstance(self._key, SigningTrust):
                    self._key.verify(expected["key_id"], expected["epoch"], "distribution-ack", message, signature)
                else:
                    self._key.verify(signature, _ACK_DOMAIN + message)
            except (InvalidSignature, TypeError, ValueError) as error:
                raise ValueError("invalid distribution acknowledgement proof") from error
            if self.resolve(now=now) is not installed:
                raise ValueError("installed pin changed before acknowledgement")
            body = {"acknowledgement": {"payload": expected, "signature": encoded}}
        if send is not None:
            await send(json.loads(rfc8785.dumps(body)))
        return body

    def _snapshot(self) -> JsonObject:
        with self._lock:
            if not isinstance(self._key, SigningTrust):
                raise ValueError("named signing trust required for snapshots")
            return {"kind": "platform-lease-v1", "trust": self._key.fingerprint(),
                    "pin": self.resolve().export(), "cursor": self._cursor,
                    "revoked": sorted(self._revoked)}

    async def save_snapshot(self, path: str, key: str) -> str:
        """Save a usable v2 lease off-path. Retain the returned digest in independent storage."""
        from .snapshot import write_snapshot

        value = self._snapshot()
        receipt = await write_snapshot(path, key, value)
        if self._snapshot() != value:
            raise ValueError("release state changed while writing snapshot")
        return receipt

    @classmethod
    async def from_snapshot(cls, scope: PlatformScope, trust: SigningTrust,
                            path: str, key: str, expected_digest: str,
                            fetch_notices: Callable[[str], Awaitable[object]]) -> PlatformAuthority:
        """Reverify the encrypted checkpoint against independently supplied scope and trust."""
        from .snapshot import read_snapshot

        value = await read_snapshot(path, key, expected_digest)
        cursor = value.get("cursor")
        revoked = value.get("revoked")
        if (set(value) != {"kind", "trust", "pin", "cursor", "revoked"}
                or value["kind"] != "platform-lease-v1" or value["trust"] != trust.fingerprint()
                or not isinstance(cursor, str) or not CURSOR.fullmatch(cursor) or int(cursor) >= 2**63
                or not isinstance(revoked, list) or not all(_hash(item) for item in revoked)):
            raise ValueError("invalid release snapshot or changed signing trust")
        authority = cls(scope, trust)
        authority._cursor = cursor
        authority._revoked.update(revoked)
        authority.install(value["pin"])

        async def reject_stale() -> object:
            raise ValueError("release snapshot requires a fresh lease")

        await authority.sync_invalidations(fetch_notices, reject_stale, renew_within=0)
        authority.resolve()
        if value["trust"] != trust.fingerprint():
            raise ValueError("signing trust changed during restore")
        return authority

    @property
    def invalidation_cursor(self) -> str:
        """Return the last fully processed team's cursor as an opaque string."""
        with self._lock:
            return self._cursor

    def _consume_page(self, value: object, previous: str) -> bool:
        if (not isinstance(value,dict) or not isinstance(value.get("items"),list)
            or len(value["items"])>100 or type(value.get("more")) is not bool):
            raise ValueError("invalid invalidation page")
        events = []
        last = previous
        for item in value["items"]:
            if not isinstance(item,dict) or item.get("workflow") != self.scope.workflow:
                raise ValueError("invalid invalidation workflow")
            cursor = item.get("cursor")
            if not isinstance(cursor,str) or not CURSOR.fullmatch(cursor) or not int(last)<int(cursor)<=2**63-1:
                raise ValueError("invalidation cursor is not monotonically ordered")
            last = cursor
            environment, kind, generation = (item.get("environment"),item.get("kind"),item.get("generation"))
            if kind == "erase":
                if environment is not None or generation is not None:
                    raise ValueError("invalid erasure notice")
            elif kind not in ("revoke","reviews","transitions","telemetry") or not isinstance(environment,str) or not environment or not _uint(generation):
                raise ValueError("invalid workflow invalidation")
            revocation = None
            if kind == "revoke":
                signed = verify_platform_attestation(
                    item,replace(self.scope,environment=environment),self._key,kinds=("revoke",),
                )
                if signed["record"]["generation"] != generation:
                    raise ValueError("notice and signed generation differ")
                if environment == self.scope.environment:
                    revocation = signed["record"]["version"]
            events.append((environment,kind,generation,revocation))
        if value.get("next_cursor")!=last or (value["more"] and not events):
            raise ValueError("invalidation page did not advance correctly")
        with self._lock:
            for environment, kind, generation, revoked in events:
                if kind == "erase":
                    self._erased = True
                    self._pin = None
                elif revoked is not None:
                    self._revoked.add(revoked)
                    self._minimum_generation = max(self._minimum_generation,generation)
                elif kind in ("transitions","telemetry") and environment == self.scope.environment:
                    self._minimum_generation = max(self._minimum_generation,generation)
                else:
                    current = self._pin
                    can_affect_canary = current is None or current.export()["payload"]["record"]["canary"]
                    same_environment_review = (
                        kind == "reviews" and environment == self.scope.environment
                        and (current is None or generation >= current.generation)
                    )
                    if (
                        environment == "staging" and can_affect_canary
                        or same_environment_review and (can_affect_canary or self.scope.environment == "staging")
                    ):
                        self._recheck_review = True
            self._cursor = last
        return value["more"]

    async def sync_invalidations(
        self,
        fetch_notices: Callable[[str], Awaitable[object]],
        fetch_pin: Callable[[], Awaitable[object]],
        *,
        renew_within: float = 30.0,
    ) -> PlatformPin | None:
        """Poll authenticated notices and renew the local lease only when necessary."""
        if not math.isfinite(renew_within) or renew_within < 0:
            raise ValueError("renew_within must be nonnegative")

        async def synchronize() -> PlatformPin | None:
            with self._lock:
                if self._erased:
                    return None
            for _ in range(10):
                cursor = self.invalidation_cursor
                more = self._consume_page(await fetch_notices(cursor),cursor)
                with self._lock:
                    if self._erased:
                        return None
                if not more:
                    break
            else:
                raise ValueError("invalidation backlog remains after ten pages")
            with self._lock:
                if self._erased:
                    return None
                pin = self._pin
                renewal = (pin is None or not self._active_signer(pin) or pin.version in self._revoked
                    or pin.generation < self._minimum_generation or self._recheck_review
                    or pin._expires_at - _time(None) <= renew_within)
            if renewal:
                return self._install(await fetch_pin(),authoritative=True)
            return self.resolve()

        with self._lock:
            if self._monitor is None or self._monitor.done():
                self._monitor = asyncio.create_task(synchronize())
            monitor = self._monitor
        return await asyncio.shield(monitor)

    async def watch(
        self,
        fetch_notices: Callable[[str], Awaitable[object]],
        fetch_pin: Callable[[], Awaitable[object]],
        *,
        stop: asyncio.Event,
        interval_seconds: float = 5.0,
        renew_within: float = 30.0,
        on_error: Callable[[Exception], None] | None = None,
    ) -> None:
        """Run an opt-in background loop until the stop event or workflow erasure."""
        if not math.isfinite(interval_seconds) or interval_seconds <= 0:
            raise ValueError("interval_seconds must be positive")
        if not math.isfinite(renew_within) or renew_within < 0:
            raise ValueError("renew_within must be nonnegative")
        while not stop.is_set():
            try:
                if await self.sync_invalidations(fetch_notices,fetch_pin,renew_within=renew_within) is None:
                    return
            except Exception as error:
                if on_error is not None:
                    on_error(error)
            try:
                await asyncio.wait_for(stop.wait(),timeout=interval_seconds)
            except TimeoutError:
                continue

    @contextmanager
    def run(self, envelope: object | None = None, *, now: float | None = None) -> Iterator[PlatformRun]:
        """Use one local or forwarded pin across nested calls and asynchronous tasks."""
        parent = self._active.get()
        if parent is None:
            pinned = self.resolve(now=now) if envelope is None else self.accept(envelope,now=now)
        else:
            pinned = parent
            if envelope is not None and self.accept(envelope,now=now) != pinned:
                raise ValueError("nested run pin differs from its parent")
        with self._lock:
            self._check(pinned,now)
        token = self._active.set(pinned)
        try:
            yield PlatformRun(self,pinned)
        finally:
            self._active.reset(token)


@dataclass(frozen=True, slots=True)
class PlatformRun:
    """A run's application-owned inference context backed by an immutable team lease."""

    _authority: PlatformAuthority
    pin: PlatformPin

    def render(
        self,
        manifest: JsonObject,
        agent: str,
        call: str,
        *,
        entry: JsonObject,
        upstream: JsonObject | None = None,
        internal: JsonObject | None = None,
        now: float | None = None,
    ) -> Request:
        """Render and validate a registered request using local application inputs only."""
        with self._authority._lock:
            self._authority._check(self.pin,now)
        if digest(manifest) != self._authority.scope.workflow_digest:
            raise ValueError("workflow manifest does not match the pin")
        # Take a detached boundary snapshot before any request assembly.
        manifest, entry, upstream, internal = json.loads(rfc8785.dumps([
            manifest,entry,{} if upstream is None else upstream,{} if internal is None else internal,
        ]))
        if not isinstance(entry,dict):
            raise ValueError("entry must be an object")
        workflow = Workflow.model_validate(manifest)
        if workflow.id != self._authority.scope.workflow:
            raise ValueError("workflow identity does not match the pin")
        target = workflow.agent_map().get(agent)
        if target is None:
            raise ValueError("unknown agent")
        require_schema(workflow.entry_schema,entry,"ENTRY_SCHEMA")
        if not isinstance(upstream,dict) or set(upstream) - set(target.depends_on):
            raise ValueError("unregistered upstream input")
        position = next((index for index,item in enumerate(target.calls) if item.id==call),None)
        if position is None:
            raise ValueError("unknown call")
        permitted_internal = {item.id for item in target.calls[:position+1]}
        if not isinstance(internal,dict) or set(internal)-permitted_internal:
            raise ValueError("unregistered internal input")
        context_tree = RunInput(context=self.pin.context)
        selected, context = effective_contexts(workflow,context_tree)[agent][position]
        definitions = workflow.agent_map()
        for name,output in upstream.items():
            require_schema(definitions[name].output_schema,output,"UPSTREAM_SCHEMA")
        sources = {
            "entry":entry,"upstream":{**upstream,**context.upstream},"internal":internal,
            "upstream_origins":{**dict.fromkeys(upstream,"graph_output"),
                                **dict.fromkeys(context.upstream,"explicit_substitution")},
        }
        return build_request(selected,context,workflow.models[context.model.id],sources)

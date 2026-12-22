"""Explicit, local capture and scoped replay for OpenAI-shaped native requests."""

from __future__ import annotations

import asyncio
import hmac
import json
import secrets
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Iterator
from copy import deepcopy
from threading import Lock
from time import time
from typing import Annotated, Any, Literal
from uuid import uuid4

import rfc8785
from pydantic import BaseModel, ConfigDict, Field

from .capture import _safe
from .integrations.core import label
from .render import digest
from .runtime.spec import RuntimeError as SchemaError, require_schema, schema_validator

Label = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}$")]
Hash = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Operation = Literal["capture", "inspect", "replay", "approve"]
Status = Literal["complete", "error", "interrupted"]
Fidelity = Literal["complete", "incomplete", "opaque"]
Json = dict[str, Any]
EXTERNAL_KEYS = {
    "conversation", "previous_response_id", "file_id", "image_url", "video_url", "audio_url",
    "file_url", "vector_store_ids", "remote_server_url", "mcp_server_url", "url", "uri",
}
ROLES = {"system", "developer", "user", "assistant", "tool", "function"}


class ReplayDenied(ValueError):
    """A replay or capture operation violated the explicit local policy."""


class Record(BaseModel):
    """Base for strict capture, permission, and replay records."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, allow_inf_nan=False)


class Source(Record):
    """Approved version and identity of one actually consumed source value."""

    id: Label
    version: Label
    value_digest: Hash
    expires_at: int = Field(gt=0, le=2**53 - 1)
    occurrence: int = Field(default=1, ge=1, le=128)
    rank: int | None = Field(default=None, ge=1, le=256)


class CaptureIntent(Record):
    """Explicit per-call permissioned capture request at the client boundary."""

    invocation_id: Label
    attempt: int = Field(default=1, ge=1, le=128)
    sources: list[Source] = Field(default_factory=list, max_length=128)
    editable: list[str] = Field(default_factory=list, max_length=32)
    evidence_complete: bool = False
    retain_seconds: int = Field(default=300, ge=1, le=86400)


class Claims(Record):
    """Provider, run, subject, and source scopes of a vault permission."""

    subject: Label
    provider: Label
    run_id: Label
    operations: list[Operation] = Field(min_length=1, max_length=4)
    sources: list[Label] = Field(default_factory=list, max_length=128)
    expires_at: int = Field(gt=0, le=2**53 - 1)


class Grant(Record):
    """A tamper-evident in-process access grant minted by the local operator."""

    claims: Claims
    seal: Hash


class Snapshot(Record):
    """One observed invocation with separate input and outcome fidelity."""

    format: Literal[1] = 1
    id: str
    issuer: str
    provider: Label
    run_id: Label
    invocation_id: Label
    attempt: int
    capture_status: Literal["captured"]
    outcome_status: Status
    fidelity: Fidelity
    boundary: Literal["client_request"] = "client_request"
    evidence_complete: bool
    blockers: list[str]
    expires_at: int
    sources: list[Source]
    slots: dict[str, str]
    requested_model: str | None = None
    observed_model: str | None = None
    request_digest: str | None = None
    native: Json | None = None
    normalized: Json | None = None


class Substitute(Record):
    """Replace one approved existing JSON pointer and bind its original digest."""

    pointer: str = Field(min_length=2, max_length=256)
    expected_digest: Hash
    value: Any


class Approval(Record):
    """Explicit approval of one transformed plan by a different grant subject."""

    capture_id: str
    plan_digest: Hash
    approver: Label
    expires_at: int
    seal: Hash


class Plan(Record):
    """A local replay preview with the exact candidate sent if authorized."""

    capture_id: str
    fidelity: Literal["complete", "transformed"]
    native: Json
    normalized: Json
    substitutions: list[Substitute]
    digest: Hash


class Provider(Record):
    """Explicitly installed synthetic replay port and hosted-tool policy."""

    name: Label
    invoke: Callable[..., Any]
    inert_function_tools: bool = False


def safe_copy(value: Any) -> Any:
    """Validate and detach bounded JSON without permissive object serialization."""
    try:
        detached = _safe(value)
        rfc8785.dumps(detached)
        return detached
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise ReplayDenied("payload is opaque, sensitive, or outside capture limits") from None


def normalize(request: Json) -> Json:
    """Preserve ordered messages, parts, call identities and native extensions."""
    output: Json = {}
    if "model" not in request or not isinstance(request["model"], str):
        raise ReplayDenied("requested model is incomplete")
    messages = request.get("messages")
    if not isinstance(messages, list) or not messages:
        raise ReplayDenied("ordered chat messages are incomplete")
    normalized = []
    tool_calls: set[str] = set()
    completed_tools: set[str] = set()
    for message in messages:
        if not isinstance(message, dict) or message.get("role") not in ROLES:
            raise ReplayDenied("unsupported chat message role")
        item = {key: value for key, value in message.items() if key != "content"}
        if "tool_calls" in message and message["tool_calls"] is not None:
            calls = message["tool_calls"]
            if message["role"] != "assistant" or not isinstance(calls, list):
                raise ReplayDenied("tool call history is incomplete")
            for call in calls:
                identity = call.get("id") if isinstance(call, dict) else None
                if not isinstance(identity, str) or not identity or identity in tool_calls:
                    raise ReplayDenied("tool call history is ambiguous")
                tool_calls.add(identity)
        if message["role"] == "tool":
            identity = message.get("tool_call_id")
            if not isinstance(identity, str) or identity not in tool_calls or identity in completed_tools:
                raise ReplayDenied("tool response lacks a unique preceding call")
            completed_tools.add(identity)
        if "content" in message:
            value = message["content"]
            if isinstance(value, str):
                item["parts"] = [{"type": "text", "text": value}]
            elif value is None:
                item["parts"] = None
            elif isinstance(value, list) and all(
                isinstance(part, dict) and isinstance(part.get("type"), str) for part in value
            ):
                item["parts"] = value
            else:
                raise ReplayDenied("unsupported ordered message part")
        elif not message.get("tool_calls"):
            raise ReplayDenied("message content is incomplete")
        normalized.append(item)
    fields = {"model", "messages", "tools", "tool_choice", "response_format", "format"}
    for name in fields - {"messages"}:
        if name in request:
            output[name] = request[name]
    output["messages"] = normalized
    output["extensions"] = {name: value for name, value in request.items() if name not in fields}
    return output


def missing_external(request: Json) -> bool:
    """Identify opaque provider-side state and external references."""
    pending: list[Any] = [request]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            for key, value in item.items():
                if key in EXTERNAL_KEYS and value is not None and value != []:
                    return True
                pending.append(value)
        elif isinstance(item, list):
            pending.extend(item)
    return False


def pointer_access(document: Json, pointer: str) -> tuple[dict | list, str | int]:
    """Return the exact existing JSON owner and slot without allowing insertion."""
    if not pointer.startswith("/") or len(pointer) > 256:
        raise ReplayDenied("unsupported editable pointer")
    location: Any = document
    path = pointer[1:].split("/")
    key: str | int
    for index, segment in enumerate(path):
        key = segment.replace("~1", "/").replace("~0", "~")
        if isinstance(location, list):
            if not key or not key.isascii() or not key.isdigit() or (key.startswith("0") and len(key) > 1):
                raise ReplayDenied("array pointer is not canonical")
            key = int(key)
            if key >= len(location):
                raise ReplayDenied("editable pointer has no value")
        elif not isinstance(location, dict) or key not in location:
            raise ReplayDenied("editable pointer has no value")
        if index == len(path) - 1:
            return location, key
        location = location[key]
    raise ReplayDenied("unsupported editable pointer")


class Vault:
    """Store trusted captures locally and require scoped replay and transformation grants."""

    def __init__(
        self, *, key: bytes | None = None, capacity: int = 128,
        max_bytes: int = 8 * 1024 * 1024, clock: Callable[[], float] = time,
    ) -> None:
        if not 1 <= capacity <= 4096 or not 65536 <= max_bytes <= 64 * 1024 * 1024:
            raise ValueError("invalid capture vault limits")
        if key is not None and len(key) < 32:
            raise ValueError("capture signing key must have at least 32 bytes")
        self._key = key or secrets.token_bytes(32)
        self._issuer = str(uuid4())
        self._clock = clock
        self._capacity = capacity
        self._max_bytes = max_bytes
        self._bytes = 0
        self._active: set[str] = set()
        self._provider_ports: dict[str, Provider] = {}
        self._revoked: set[tuple[str, str | None]] = set()
        self._records: OrderedDict[str, tuple[bytes, str]] = OrderedDict()
        self._lock = Lock()

    def _now(self) -> int:
        return int(self._clock())

    def _seal(self, purpose: str, body: Any) -> str:
        return hmac.digest(self._key, rfc8785.dumps([self._issuer, purpose, body]), "sha256").hex()

    def authorize(
        self, subject: str, provider: str, run_id: str, operations: list[Operation], *,
        source_ids: list[str] | None = None, ttl_seconds: int = 300,
    ) -> Grant:
        """Issue a local operator grant for exactly one provider and one run."""
        if not 1 <= ttl_seconds <= 86400:
            raise ValueError("invalid capture grant lifetime")
        claims = Claims(subject=subject, provider=provider, run_id=run_id, operations=operations,
                        sources=source_ids or [], expires_at=self._now() + ttl_seconds)
        return Grant(claims=claims, seal=self._seal("grant", claims.model_dump()))

    def _check(self, grant: Grant, operation: Operation, provider: str, run_id: str) -> None:
        claims = grant.claims
        if (
            not hmac.compare_digest(grant.seal, self._seal("grant", claims.model_dump()))
            or claims.expires_at <= self._now() or operation not in claims.operations
            or claims.provider != provider or claims.run_id != run_id
        ):
            raise ReplayDenied("required permission is missing, expired, or out of scope")

    def install(self, provider: Provider) -> None:
        """Pin one trusted replay callable to its provider identity for this vault."""
        with self._lock:
            if provider.name in self._provider_ports:
                raise ReplayDenied("replay provider identity is already pinned")
            self._provider_ports[provider.name] = provider

    def revoke_source(self, source_id: str, version: str | None = None) -> None:
        """Revoke future recovery of one source version or all versions."""
        with self._lock:
            self._revoked.add((source_id, version))

    def _accessible_source(self, source: Source) -> bool:
        return (source.expires_at > self._now() and (source.id, source.version) not in self._revoked
                and (source.id, None) not in self._revoked)

    def _source_access(self, grant: Grant, sources: list[Source]) -> None:
        with self._lock:
            if any(source.id not in grant.claims.sources or not self._accessible_source(source) for source in sources):
                raise ReplayDenied("consumed sources are unavailable, expired, or unauthorized")

    def wrap(self, client: Any, grant: Grant) -> CapturedClient:
        """Scope capture to an existing application's explicitly approved client."""
        self._check(grant, "capture", grant.claims.provider, grant.claims.run_id)
        return CapturedClient(self, client, grant)

    def _begin(self, request: Json, intent: CaptureIntent, grant: Grant) -> Snapshot:
        self._check(grant, "capture", grant.claims.provider, grant.claims.run_id)
        self._source_access(grant, intent.sources)
        identities = {(source.id, source.version, source.occurrence) for source in intent.sources}
        if len(identities) != len(intent.sources) or len(set(intent.editable)) != len(intent.editable):
            raise ReplayDenied("capture inputs contain ambiguous source or slot identities")
        blockers: list[str] = []
        native = normalized = None
        slots = {}
        fidelity: Fidelity = "complete"
        try:
            native = safe_copy(request)
            normalized = normalize(native)
            if missing_external(native):
                raise ReplayDenied("external or provider-managed context was not observed")
            for path in intent.editable:
                owner, key = pointer_access(native, path)
                slots[path] = digest(owner[key])
        except ReplayDenied as error:
            fidelity = "opaque" if native is None else "incomplete"
            blockers.append(str(error))
            native = normalized = None
            slots = {}
        identifier = digest([grant.claims.provider, grant.claims.run_id, intent.invocation_id, intent.attempt])
        observation = Snapshot(
            id=identifier, issuer=self._issuer, provider=grant.claims.provider, run_id=grant.claims.run_id,
            invocation_id=intent.invocation_id, attempt=intent.attempt, capture_status="captured",
            outcome_status="error", expires_at=self._now() + intent.retain_seconds,
            fidelity=fidelity, evidence_complete=intent.evidence_complete and fidelity == "complete",
            blockers=blockers, sources=intent.sources, slots=slots,
            requested_model=label(request.get("model")),
            request_digest=digest(native) if native is not None else None, native=native, normalized=normalized,
        )
        with self._lock:
            if identifier in self._active or identifier in self._records:
                raise ReplayDenied("duplicate logical invocation and attempt")
            if len(self._active) >= self._capacity:
                raise ReplayDenied("capture vault has no active observation capacity")
            self._active.add(identifier)
        return observation

    def _store(self, observation: Snapshot, status: Status, observed: bool, response: Any = None) -> None:
        report = observation.model_dump()
        report["outcome_status"] = status
        if type(response) is dict:
            report["observed_model"] = label(response.get("model"))
        if not observed:
            report.update(fidelity="incomplete", evidence_complete=False, native=None, normalized=None,
                          slots={}, request_digest=None,
                          blockers=[*report["blockers"], "provider execution boundary could not be confirmed"])
        raw = rfc8785.dumps(report)
        seal = self._seal("snapshot", report)
        with self._lock:
            while self._records and (len(self._records) >= self._capacity or self._bytes + len(raw) > self._max_bytes):
                _, oldest = self._records.popitem(last=False)
                self._bytes -= len(oldest[0])
            if len(raw) <= self._max_bytes:
                self._records[observation.id] = (raw, seal)
                self._bytes += len(raw)
            self._active.discard(observation.id)

    def _read(self, capture_id: str, grant: Grant, operation: Operation) -> Snapshot:
        self._check(grant, operation, grant.claims.provider, grant.claims.run_id)
        with self._lock:
            pair = self._records.get(capture_id)
        if pair is None:
            raise ReplayDenied("capture is unavailable")
        raw, seal = pair
        record = Snapshot.model_validate_json(raw)
        self._check(grant, operation, record.provider, record.run_id)
        if record.issuer != self._issuer or not hmac.compare_digest(seal, self._seal("snapshot", record.model_dump())):
            raise ReplayDenied("capture could not be verified")
        return record

    def capture_id(self, grant: Grant, invocation_id: str, attempt: int = 1) -> str:
        """Compute a stable lookup ID without inferring from content or timestamps."""
        return digest([grant.claims.provider, grant.claims.run_id, invocation_id, attempt])

    def inspect(self, capture_id: str, grant: Grant) -> Json:
        """Inspect metadata even for captures with unavailable or expired inputs."""
        record = self._read(capture_id, grant, "inspect")
        summary = record.model_dump(exclude={"native", "normalized"})
        available = False
        try:
            self._source_access(grant, record.sources)
            available = record.fidelity == "complete" and record.expires_at > self._now()
        except ReplayDenied:
            pass
        summary["request_available"] = available
        summary["sources"] = [source for source in summary["sources"] if source["id"] in grant.claims.sources]
        return summary

    def purge_expired(self) -> int:
        """Remove expired recoverable bodies from the local in-memory store."""
        count = 0
        with self._lock:
            for identifier, (raw, _) in list(self._records.items()):
                record = Snapshot.model_validate_json(raw)
                if record.native is None or (record.expires_at > self._now()
                                             and all(self._accessible_source(source) for source in record.sources)):
                    continue
                metadata = record.model_dump()
                metadata.update(native=None, normalized=None, fidelity="incomplete", evidence_complete=False,
                                slots={}, blockers=[*record.blockers, "captured inputs expired"])
                updated = rfc8785.dumps(metadata)
                self._records[identifier] = (updated, self._seal("snapshot", metadata))
                self._bytes += len(updated) - len(raw)
                count += 1
        return count

    def prepare(self, capture_id: str, grant: Grant, substitutions: list[Substitute] | None = None) -> Plan:
        """Verify trusted input and construct an exact or explicitly transformed request."""
        record = self._read(capture_id, grant, "replay")
        self._source_access(grant, record.sources)
        if (record.fidelity != "complete" or record.native is None or record.expires_at <= self._now()
            or record.request_digest != digest(record.native)):
            raise ReplayDenied("replay requires a trusted, complete and unexpired request")
        changes = substitutions or []
        if len(changes) > 32:
            raise ReplayDenied("too many substitutions")
        candidate = deepcopy(record.native)
        pointers: set[str] = set()
        for change in changes:
            if any(change.pointer == prior or change.pointer.startswith(prior + "/")
                   or prior.startswith(change.pointer + "/") for prior in pointers):
                raise ReplayDenied("substitution slots overlap")
            pointers.add(change.pointer)
            if record.slots.get(change.pointer) != change.expected_digest:
                raise ReplayDenied("substitution slot is unapproved or stale")
            owner, key = pointer_access(candidate, change.pointer)
            if digest(owner[key]) != change.expected_digest:
                raise ReplayDenied("substitution original value changed")
            owner[key] = safe_copy(change.value)
        candidate = safe_copy(candidate)
        if missing_external(candidate):
            raise ReplayDenied("transformed request contains unverified external state")
        normalized = normalize(candidate)
        plan_digest = digest([capture_id, candidate, [change.model_dump() for change in changes]])
        return Plan(capture_id=capture_id, fidelity="transformed" if changes else "complete",
                    native=candidate, normalized=normalized, substitutions=changes, digest=plan_digest)

    def approve(self, plan: Plan, grant: Grant, *, ttl_seconds: int = 60) -> Approval:
        """Issue a separate authorization for the exact transformed candidate digest."""
        if not 1 <= ttl_seconds <= 300:
            raise ValueError("invalid approval lifetime")
        record = self._read(plan.capture_id, grant, "approve")
        self._source_access(grant, record.sources)
        if (plan.fidelity != "transformed" or not plan.substitutions or record.fidelity != "complete"
            or record.expires_at <= self._now()):
            raise ReplayDenied("approval requires an available, transformed plan")
        calculated = digest([plan.capture_id, plan.native, [change.model_dump() for change in plan.substitutions]])
        if plan.digest != calculated:
            raise ReplayDenied("transformed plan digest changed")
        fields = {"capture_id": plan.capture_id, "plan_digest": plan.digest, "approver": grant.claims.subject,
                  "expires_at": min(self._now() + ttl_seconds, grant.claims.expires_at, record.expires_at)}
        return Approval(**fields, seal=self._seal("approval", fields))

    def _verify(self, plan: Plan, grant: Grant, provider: Provider, approval: Approval | None) -> Plan:
        verified = self.prepare(plan.capture_id, grant, plan.substitutions)
        if (plan != verified or provider.name != grant.claims.provider
            or self._provider_ports.get(provider.name) is not provider):
            raise ReplayDenied("replay plan or provider identity was modified")
        if verified.fidelity == "transformed":
            if (approval is None or approval.expires_at <= self._now() or approval.capture_id != plan.capture_id
                or approval.plan_digest != plan.digest or approval.approver == grant.claims.subject
                or not hmac.compare_digest(approval.seal, self._seal("approval", approval.model_dump(exclude={"seal"})))):
                raise ReplayDenied("transformed replay requires a separate matching approval")
        return verified

    def execute(self, plan: Plan, grant: Grant, provider: Provider, *, approval: Approval | None = None) -> Json:
        """Rebuild, recheck and send exactly one request to an explicitly provided fixture."""
        verified = self._verify(plan, grant, provider, approval)
        if verified.native.get("stream") is True:
            raise ReplayDenied("streaming replay requires the stream execution boundary")
        if "functions" in verified.native:
            raise ReplayDenied("legacy function declarations have no inert replay policy")
        tools = verified.native.get("tools", [])
        definitions = function_tools(tools, provider.inert_function_tools)
        schema = _structured_contract(verified.native)
        response = provider.invoke(**deepcopy(verified.native))
        outcomes = stage_proposals(response, definitions)
        if outcomes and verified.native.get("tool_choice") == "none":
            raise ReplayDenied("provider proposed an explicitly disabled tool")
        if schema is not None:
            _check_structured_response(schema, response, outcomes)
        return {"status": "complete", "request_digest": digest(verified.native),
                "fidelity": verified.fidelity, "response": response, "effects": outcomes}


    def execute_stream(
        self, plan: Plan, grant: Grant, provider: Provider, *, approval: Approval | None = None,
    ) -> Iterator[Any]:
        """Replay a complete text-stream input through an explicitly provided stream port."""
        verified = self._verify(plan, grant, provider, approval)
        if (verified.native.get("stream") is not True or verified.native.get("tools")
            or any(key in verified.native for key in ("functions", "response_format", "format"))):
            raise ReplayDenied("stream replay supports complete text streams without tools or structured outputs")
        result = provider.invoke(**deepcopy(verified.native))
        if not isinstance(result, Iterator):
            raise ReplayDenied("stream port did not return a native stream")
        yield from result


def unique_keys(pairs: list[tuple[str, Any]]) -> Json:
    """Reject duplicate object keys in provider-generated JSON outputs."""
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate JSON object key")
    return value


def function_tools(tools: Any, inert: bool) -> dict[str, Json]:
    """Reject hosted tools and verify portable argument schemas before model work."""
    if not isinstance(tools, list):
        raise ReplayDenied("tool declarations are unavailable")
    definitions = {}
    for tool in tools:
        if not inert or not isinstance(tool, dict) or tool.get("type") != "function":
            raise ReplayDenied("provider does not attest inert function proposals")
        function = tool.get("function")
        if (not isinstance(function, dict) or not isinstance(function.get("name"), str)
            or function["name"] in definitions or not isinstance(function.get("parameters"), dict)):
            raise ReplayDenied("invalid inert tool declaration")
        definitions[function["name"]] = function["parameters"]
    for schema in definitions.values():
        try:
            schema_validator(schema)
        except ValueError:
            raise ReplayDenied("tool parameters use an invalid or external schema") from None
    return definitions


def stage_proposals(response: Any, definitions: dict[str, Json]) -> list[Json]:
    """Validate function proposals as data and produce staged effects without execution."""
    if not isinstance(response, dict):
        if definitions:
            raise ReplayDenied("provider response does not expose inert tool proposals")
        return []
    proposals = response.get("tool_calls", [])
    if "choices" in response:
        proposals = []
        choices = response["choices"]
        if not isinstance(choices, list) or len(choices) > 16:
            raise ReplayDenied("provider returned invalid choices")
        for choice in choices:
            message = choice.get("message") if isinstance(choice, dict) else None
            calls = message.get("tool_calls") if isinstance(message, dict) else None
            if calls is not None:
                if not isinstance(calls, list) or len(calls) > 32:
                    raise ReplayDenied("provider returned invalid tool calls")
                proposals.extend(calls)
    if not isinstance(proposals, list) or len(proposals) > 32:
        raise ReplayDenied("provider returned unsupported tool proposals")
    staged = []
    identities = set()
    for item in proposals:
        if not isinstance(item, dict) or not isinstance(item.get("function"), dict):
            raise ReplayDenied("provider returned an invalid tool proposal")
        function = item["function"]
        name = function.get("name")
        arguments = function.get("arguments")
        identity = item.get("id")
        if not isinstance(identity, str) or identity in identities or not isinstance(name, str) or name not in definitions:
            raise ReplayDenied("provider returned an unbound or ambiguous tool proposal")
        identities.add(identity)
        if isinstance(arguments, str):
            if len(arguments.encode()) > 65536:
                raise ReplayDenied("proposed tool arguments exceed capture limits")
            try:
                arguments = json.loads(arguments, object_pairs_hook=unique_keys)
            except ValueError:
                raise ReplayDenied("provider returned invalid tool arguments") from None
        arguments = safe_copy(arguments)
        try:
            require_schema(definitions[name], arguments, "TOOL_ARGUMENTS")
        except SchemaError:
            raise ReplayDenied("proposed arguments violate the registered schema") from None
        staged.append({"id": identity, "name": name, "arguments": arguments, "status": "staged"})
    return staged


def _structured_contract(request: Json) -> Json | None:
    format = request.get("response_format", request.get("format"))
    if format is None or format == {"type": "text"}:
        return None
    if format == "json" or format == {"type": "json_object"}:
        return {"type": "object"}
    if not isinstance(format, dict):
        raise ReplayDenied("structured output format is unsupported")
    container = format.get("json_schema")
    schema = container.get("schema") if isinstance(container, dict) else format
    if not isinstance(schema, dict) or (format.get("type") == "json_schema" and not isinstance(container, dict)):
        raise ReplayDenied("structured output schema is incomplete")
    try:
        schema_validator(schema)
    except ValueError:
        raise ReplayDenied("structured output schema is invalid or external") from None
    return schema


def _check_structured_response(schema: Json, response: Any, effects: list[Json]) -> None:
    if isinstance(response, dict):
        choices = response.get("choices", [])
        if choices and isinstance(choices, list) and isinstance(choices[0], dict):
            message = choices[0].get("message", {})
            content = message.get("content") if isinstance(message, dict) else None
        else:
            content = response.get("content", None if effects else response)
    else:
        content = response
    if effects and (content is None or content == ""):
        return
    try:
        value = json.loads(content, object_pairs_hook=unique_keys) if isinstance(content, str) else content
        require_schema(schema, value, "OUTPUT_SCHEMA")
    except (ValueError, TypeError):
        raise ReplayDenied("provider response violates the structured output contract") from None


class CapturedClient:
    """Capture one explicitly identified native call or stream in the local vault."""

    def __init__(self, vault: Vault, client: Any, grant: Grant) -> None:
        self._vault = vault
        self._client = client
        self._grant = grant

    def generate(self, *, capture: CaptureIntent, **request: Any) -> Any:
        """Return the original native result after recording its observed request semantics."""
        record = self._vault._begin(request, capture, self._grant)
        status: Status = "error"
        response = None
        try:
            response = self._client.generate(**request)
            status = "complete"
            return response
        finally:
            self._vault._store(record, status, status == "complete", response)

    async def agenerate(self, *, capture: CaptureIntent, **request: Any) -> Any:
        """Associate native async calls and explicit retry attempts without inferring identity."""
        record = self._vault._begin(request, capture, self._grant)
        status: Status = "error"
        response = None
        try:
            response = await self._client.agenerate(**request)
            status = "complete"
            return response
        except asyncio.CancelledError:
            status = "interrupted"
            raise
        finally:
            self._vault._store(record, status, status == "complete", response)

    def stream(self, *, capture: CaptureIntent, **request: Any) -> Iterator[Any]:
        """Preserve stream chunks while recording input completeness separately."""
        record = self._vault._begin(request, capture, self._grant)
        status: Status = "error"
        observed = False
        stream = None
        try:
            stream = self._client.stream(**request)
            for chunk in stream:
                observed = True
                yield chunk
            status = "complete"
        except GeneratorExit:
            status = "interrupted"
            raise
        finally:
            try:
                if stream is not None and status != "complete" and hasattr(stream, "close"):
                    stream.close()
            finally:
                self._vault._store(record, status, observed or status == "complete")

    async def astream(self, *, capture: CaptureIntent, **request: Any) -> AsyncIterator[Any]:
        """Pass through native async chunks and record an interrupted outcome on closure."""
        record = self._vault._begin(request, capture, self._grant)
        observed = False
        status: Status = "error"
        stream = None
        try:
            stream = self._client.astream(**request)
            async for chunk in stream:
                observed = True
                yield chunk
            status = "complete"
        except (GeneratorExit, asyncio.CancelledError):
            status = "interrupted"
            raise
        finally:
            try:
                if stream is not None and status != "complete" and hasattr(stream, "aclose"):
                    await stream.aclose()
            finally:
                self._vault._store(record, status, observed or status == "complete")

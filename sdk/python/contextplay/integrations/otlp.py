"""Import bounded OTLP/HTTP JSON traces as metadata with explicit relationships."""

from __future__ import annotations

import re
from typing import Any

from ..render import digest
from .core import label

HEX_TRACE = re.compile(r"[0-9a-fA-F]{32}\Z")
HEX_SPAN = re.compile(r"[0-9a-fA-F]{16}\Z")


def import_traces(document: dict[str, Any], *, limit: int = 256) -> list[dict[str, Any]]:
    """Translate OTLP spans while retaining distinct identities and incomplete observations."""
    if not 1 <= limit <= 1024:
        raise ValueError("invalid OTLP import limit")
    result = []
    seen = {}
    for resource in document.get("resourceSpans", []):
        for scope in resource.get("scopeSpans", []):
            for span in scope.get("spans", []):
                event = _span(span)
                if len(result) >= limit:
                    raise ValueError("OTLP span count exceeds import limit")
                if event is None:
                    continue
                identity = event["id"]
                if identity in seen:
                    if seen[identity] != event:
                        raise ValueError("conflicting OTLP span identity")
                    continue
                seen[identity] = event
                result.append(event)
    return result


def _span(span: dict[str, Any]) -> dict[str, Any] | None:
    trace = span.get("traceId")
    identifier = span.get("spanId")
    if not isinstance(trace, str) or not HEX_TRACE.fullmatch(trace) or int(trace, 16) == 0:
        return None
    if not isinstance(identifier, str) or not HEX_SPAN.fullmatch(identifier) or int(identifier, 16) == 0:
        return None
    trace = trace.lower()
    identifier = identifier.lower()
    parent = span.get("parentSpanId")
    identity = digest(["otlp", trace, identifier])
    event = {
        "format": 1, "id": identity, "run_id": trace, "invocation_id": identifier,
        "attempt": 0, "framework": "opentelemetry", "kind": "task", "boundary": "trace_import",
        "fidelity": "metadata", "path": [label(span.get("name")) or "span"], "status": "unknown",
    }
    if isinstance(parent, str) and HEX_SPAN.fullmatch(parent) and int(parent, 16) != 0:
        event["parent_id"] = parent.lower()

    attribute_keys = {"gen_ai.request.model": "requested_model", "gen_ai.response.model": "observed_model",
                      "gen_ai.provider.name": "source", "gen_ai.system": "source"}
    for attribute in span.get("attributes", []):
        key = attribute_keys.get(attribute.get("key"))
        value = label(attribute.get("value", {}).get("stringValue"))
        if key and value:
            event[key] = value
    if event.get("requested_model") or event.get("observed_model"):
        event["kind"] = "model"
    code = span.get("status", {}).get("code")
    if code in (1, "STATUS_CODE_OK"):
        event["status"] = "complete"
    if code in (2, "STATUS_CODE_ERROR"):
        event["status"] = "error"
    return event

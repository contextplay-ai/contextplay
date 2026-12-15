"""Construct ordered model requests and explain their individual inputs."""

from __future__ import annotations

import re
from base64 import b64decode, b64encode
from binascii import Error as Base64Error
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from hashlib import sha256
from typing import Any

import rfc8785

from ..render import digest
from .render_unicode import SPACE, word, words
from .spec import Call, Context, JsonObject, Model, RuntimeError

TEMPLATE = re.compile(r"\{\{([^{}]*)\}\}")
MAX_EXPANSION = 4 * 1024 * 1024
MAX_PARTS = 32768
MEDIA_SIGNATURES = {"image/png": b"\x89PNG\r\n\x1a\n", "application/pdf": b"%PDF-"}
UNSUPPORTED_MEDIA = {"image", "image_url", "input_image", "file", "input_file", "audio", "input_audio", "video", "video_url"}


def _require_size(size: int) -> None:
    if size > MAX_EXPANSION:
        raise RuntimeError("CONTEXT_LIMIT", "rendered context exceeds the expansion limit")


def canonical_text(value: Any) -> str:
    """Represent a JSON value deterministically when inserting it into text."""
    return value if isinstance(value, str) else rfc8785.dumps(value).decode("utf-8")


def template(value: Any, sources: JsonObject, reads: list[JsonObject]) -> Any:
    """Resolve literal dotted lookups without evaluating code or recursing into inputs."""
    expanded = 0

    def charge(size: int) -> None:
        nonlocal expanded
        expanded += size
        _require_size(expanded)

    def resolve(pointer: str) -> Any:
        item: Any = sources
        for segment in pointer.split("."):
            if not isinstance(item, dict) or segment not in item:
                raise RuntimeError("SOURCE_MISSING", f"template source '{pointer}' is unavailable")
            item = item[segment]
        parts = pointer.split(".")
        origin = sources.get("upstream_origins", {}).get(parts[1]) if (
            len(parts) > 1 and parts[0] == "upstream"
        ) else None
        reads.append({
            "source": pointer, "digest": digest(item),
            "origin": origin or parts[0], "substituted": origin == "explicit_substitution",
        })
        return item

    def walk(item: Any) -> Any:
        if isinstance(item, list):
            return [walk(child) for child in item]
        if isinstance(item, dict):
            keys = sorted(item, key=lambda key: key.encode("utf-16-be"))
            return {key: walk(item[key]) for key in keys}
        if not isinstance(item, str):
            return item
        slots = []
        for match in TEMPLATE.finditer(item):
            pointer = match[1].strip(SPACE)
            if all(segment and segment[0].isascii() and segment[0].isalpha()
                   and all(character == "-" or word(character) for character in segment[1:])
                   for segment in pointer.split(".")):
                slots.append((match.start(), match.end(), pointer))
        if len(slots) == 1 and slots[0][:2] == (0, len(item)):
            result = resolve(slots[0][2])
            charge(len(canonical_text(result).encode("utf-8")))
            return result
        literals = []
        cursor = 0
        for start, end, _ in slots:
            literals.append(item[cursor:start])
            cursor = end
        literals.append(item[cursor:])
        remainder = "".join(literals)
        if "{{" in remainder or "}}" in remainder:
            raise RuntimeError("INVALID_TEMPLATE", "malformed template expression")
        charge(len(remainder.encode("utf-8")))

        result = []
        for literal, (_, _, pointer) in zip(literals, slots):
            rendered = canonical_text(resolve(pointer))
            charge(len(rendered.encode("utf-8")))
            result.extend((literal, rendered))
        return "".join(result) + literals[-1]

    return walk(value)


def _history_error() -> RuntimeError:
    return RuntimeError("INVALID_HISTORY", "history messages and tool responses must be well formed and paired")


def _history_groups(context: Context, sources: JsonObject, reads: list[JsonObject]) -> Iterator[MessageGroup]:
    seen: set[str] = set()
    waiting: set[str] = set()
    key = ""
    messages: list[JsonObject] = []
    turns: list[tuple[str, list[JsonObject]]] = []
    for index, history in enumerate(context.history):
        item = history.model_dump(exclude_none=True)
        role = history.role
        calls = history.tool_calls
        if (calls is not None and role != "assistant") or (history.tool_call_id is not None and role != "tool"):
            raise _history_error()
        if role == "tool":
            if history.tool_call_id not in waiting:
                raise _history_error()
            waiting.remove(history.tool_call_id)
        else:
            if waiting:
                raise _history_error()
            key = str(index)
            for call in calls or []:
                call_id = call.get("id")
                if not isinstance(call_id, str) or not call_id.strip(SPACE) or call_id in seen:
                    raise _history_error()
                seen.add(call_id)
                waiting.add(call_id)
        messages.append(item)
        if not waiting:
            turns.append((key, messages))
            messages = []
    if waiting:
        raise _history_error()
    for key, messages in turns:
        expanded = 1
        for item in messages:
            item["content"] = template(item["content"], sources, reads)
            expanded += 1 + len(rfc8785.dumps(item))
            _require_size(expanded)
        yield MessageGroup("history", key, messages, {})


def _media(part: JsonObject) -> None:
    error = RuntimeError("INVALID_MEDIA", "fixture media must match its bounded verified descriptor")
    kind, encoded, revision, checksum = (part.get(key) for key in ("media_type", "data", "revision", "sha256"))
    if (set(part) != {"type", "media_type", "data", "sha256", "revision", "transform"}
        or not isinstance(kind, str) or kind not in MEDIA_SIGNATURES
        or not isinstance(encoded, str) or not 1 <= len(encoded) <= 43692
        or not isinstance(revision, str) or not revision.strip(SPACE) or len(revision) > 128
        or not isinstance(checksum, str) or not re.fullmatch(r"[0-9a-f]{64}", checksum)
        or part.get("transform") != "identity"):
        raise error
    try:
        binary = b64decode(encoded, validate=True)
    except (Base64Error, ValueError):
        raise error from None
    if (not 1 <= len(binary) <= 32768 or b64encode(binary).decode("ascii") != encoded
        or not binary.startswith(MEDIA_SIGNATURES[kind]) or sha256(binary).hexdigest() != checksum):
        raise error


def _content_parts(content: Any, provider: Model) -> list[Any]:
    if isinstance(content, str):
        return [content]
    if not isinstance(content, list) or not content or any(not isinstance(part, dict) for part in content):
        raise _history_error()
    for part in content:
        kind = part.get("type")
        if kind == "text" and not isinstance(part.get("text"), str):
            raise _history_error()
        if kind == "fixture_media":
            _media(part)
        if isinstance(kind, str) and kind in UNSUPPORTED_MEDIA:
            raise RuntimeError("PROVIDER_UNSUPPORTED", "native media is outside the registered fixture boundary")
    if provider.provider == "ollama":
        raise RuntimeError("PROVIDER_UNSUPPORTED", "Ollama transport requires text messages")
    return content


@dataclass(frozen=True)
class MessageGroup:
    """Atomic message group used for ordered rendering and truncation."""

    dimension: str
    key: str
    messages: list[JsonObject]
    source: JsonObject


@dataclass(frozen=True)
class Request:
    """A complete message request, provider payload and reconstruction evidence."""

    normalized: JsonObject
    transport: JsonObject
    provenance: JsonObject
    sources: JsonObject
    estimated_tokens: int


def build_request(
    call: Call, context: Context, provider: Model, sources: JsonObject,
) -> Request:
    """Build a fresh request from declared context and versioned candidate values."""
    reads: list[JsonObject] = []
    groups: list[MessageGroup] = []
    expanded = 0
    part_count = 0

    def add(group: MessageGroup) -> None:
        nonlocal expanded, part_count
        for item in group.messages:
            part_count += len(_content_parts(item["content"], provider))
        if part_count > MAX_PARTS:
            raise RuntimeError("CONTEXT_LIMIT", "rendered context contains too many content items")
        expanded += len(rfc8785.dumps(group.messages))
        _require_size(expanded)
        groups.append(group)

    def message(dimension: str, key: str, role: str, value: Any, **source: Any) -> None:
        rendered = canonical_text(template(value, sources, reads))
        add(MessageGroup(dimension, key, [{"role": role, "content": rendered}], source))

    if context.system_prompt:
        message("system_prompt", "system", "system", context.system_prompt)
    for index, example in enumerate(context.few_shot):
        messages = [
            {"role": role, "content": canonical_text(template(value, sources, reads))}
            for role, value in [("user", example.user), ("assistant", example.assistant)]
        ]
        add(MessageGroup("few_shot", str(index), messages, {}))

    retrieval_query = canonical_text(template(context.rag.query, sources, reads))
    query_words = set(words(retrieval_query))
    scored = [
        (len(query_words.intersection(words(chunk.text))), chunk)
        for chunk in context.rag.chunks
    ]
    scored.sort(key=lambda item: (-item[0], item[1].id))
    ranked = []
    for rank, (score, chunk) in enumerate(scored, 1):
        source = {"document": chunk.document, "version": chunk.version, "rank": rank,
                  "score": score, "digest": digest(chunk.text)}
        selected = rank <= context.rag.top_k and score >= context.rag.min_score
        ranked.append({"id": chunk.id, "selected": selected, **source})
        if selected:
            add(MessageGroup(
                "rag", chunk.id,
                [{"role": "user", "content": f"Retrieved evidence ({chunk.document}/{chunk.id}): {chunk.text}"}],
                source,
            ))

    for memory in context.memory:
        add(MessageGroup(
            "memory", memory.key, [{"role": "user", "content": f"Memory ({memory.key}): {memory.text}"}],
            {"version": memory.version, "digest": digest(memory.text)},
        ))
    for group in _history_groups(context, sources, reads):
        add(group)
    message("user_prompt", "user", "user", context.user_prompt)
    original_groups = groups.copy()

    tools = [{"type": "function", "function": tool.model_dump()} for tool in context.tools]
    selection = context.model
    normalized = {
        "model": selection.model_dump(), "provider": provider.provider, "requested_model": provider.name,
        "tools": tools, "tool_choice": call.tool_choice, "output_schema": context.output_schema,
    }
    transport = {
        "model": provider.name, "stream": False,
        "options": {
            "temperature": selection.temperature, "top_p": selection.top_p, "seed": selection.seed,
            "num_predict": selection.max_output_tokens, "num_ctx": context.context_window.max_tokens,
        },
    }
    if tools and call.tool_choice == "auto":
        transport["tools"] = tools
    if context.output_schema is not None:
        transport["format"] = context.output_schema
    dropped: list[JsonObject] = []
    drop_order = iter(context.context_window.drop_order)
    selected_dimension = next(drop_order, None)
    while True:
        messages = [message for group in groups for message in group.messages]
        normalized["messages"] = messages
        transport["messages"] = messages
        # Count UTF-8 bytes of the complete request as a conservative, reproducible proxy.
        estimated = len(rfc8785.dumps(transport))
        if estimated + selection.max_output_tokens <= context.context_window.max_tokens:
            break
        if context.context_window.truncate == "reject" or selected_dimension is None:
            raise RuntimeError("CONTEXT_LIMIT", "required request material exceeds the configured context window")
        candidates = [group for group in groups if group.dimension == selected_dimension]
        if not candidates:
            selected_dimension = next(drop_order, None)
            continue
        removed = candidates[-1] if selected_dimension == "rag" else candidates[0]
        groups.remove(removed)
        rendered_digest = digest(removed.messages)
        dropped.append({"dimension": removed.dimension, "key": removed.key, "digest": rendered_digest,
                        "rendered_digest": rendered_digest, "reason": "context_window", **removed.source})

    cursor = 0
    retained = []
    positions = {}
    for group in groups:
        rendered_digest = digest(group.messages)
        next_cursor = cursor + len(group.messages)
        retained.append({
            "dimension": group.dimension, "key": group.key, "messages": list(range(cursor, next_cursor)),
            "digest": rendered_digest, "rendered_digest": rendered_digest, **group.source,
        })
        positions[group.dimension, group.key] = cursor
        cursor = next_cursor
    dimensions = {key: digest(value) for key, value in context.model_dump().items()}
    parts = []
    for group in original_groups:
        position = positions.get((group.dimension, group.key))
        selected = position is not None
        for offset, item in enumerate(group.messages):
            content = item["content"]
            for index, part in enumerate([content] if isinstance(content, str) else content):
                media = isinstance(part, dict) and part.get("type") == "fixture_media"
                parts.append({
                    "dimension": group.dimension, "key": group.key, "message": position + offset if selected else None,
                    "offset": offset, "role": item["role"], "part": index,
                    "revision": part["revision"] if media else dimensions[group.dimension], "digest": digest(part),
                    "estimated_tokens": len(rfc8785.dumps(part)), "selected": selected,
                    "reason": "included" if selected else "context_window",
                    "transform": part["transform"] if media else "registered-v1",
                })
    counts = Counter(group.dimension for group in groups)
    provenance = {
        "boundary": "offline_model" if provider.provider == "offline" else "ollama_chat",
        "fidelity": "complete", "evidence": "bounded_registered_inputs",
        "request_digest": digest(transport), "reads": reads, "retained": retained, "parts": parts,
        "dropped": dropped, "upstream": sources.get("upstream_origins", {}), "retrieval": {"query": retrieval_query, "candidates": ranked},
        "token_budget": {"estimator": "canonical_utf8_bytes", "estimated_input": estimated,
                         "reserved_output": selection.max_output_tokens,
                         "limit": context.context_window.max_tokens},
        "dimensions": dimensions,
    }
    derived = {
        **sources,
        "context": {
            "messages": messages, "request_digest": provenance["request_digest"],
            "system_prompt": next((m["content"] for m in messages if m["role"] == "system"), ""),
            "user_prompt": messages[-1]["content"], "model": provider.name, "style": provider.style,
            "temperature": selection.temperature, "seed": selection.seed,
            "retrieved": [message["content"] for group in groups if group.dimension == "rag" for message in group.messages],
            "memory": [message["content"] for group in groups if group.dimension == "memory" for message in group.messages],
            "counts": dict(counts),
        },
    }
    return Request(normalized, transport, provenance, derived, estimated)

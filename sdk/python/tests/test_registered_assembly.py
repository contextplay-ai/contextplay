"""Registered assembly validates complete pre-trim context and records each part."""

from base64 import b64encode
from hashlib import sha256
from typing import Any

import pytest

from contextplay.render import digest
from contextplay.runtime.assembly import Request, build_request
from contextplay.runtime.spec import Call, Model, RuntimeError


def assemble(history: list[dict[str, Any]], *, model: str = "offline", limit: int = 16384,
             entry: dict[str, Any] | None = None, **context: Any) -> Request:
    """Render one resolved call vocabulary with the provider appropriate to the case."""
    call = Call.model_validate({"id": "call", "offline_output": "", "context": {
        "history": history, "model": {"id": "local"}, "user_prompt": "Question",
        "context_window": {"max_tokens": limit},
        **context,
    }})
    provider = Model(provider=model, name="local:1")
    return build_request(call, call.context, provider, {
        "entry": entry or {}, "upstream": {}, "internal": {}, "upstream_origins": {},
    })


def test_assembly_validates_and_drops_tool_turn_as_one_group() -> None:
    """Retain or drop the assistant and both out-of-order replies together."""
    history = [
        {"role": "assistant", "content": "Requested tools", "tool_calls": [{"id": "a"}, {"id": "b"}]},
        {"role": "tool", "content": "First reply", "tool_call_id": "b"},
        {"role": "tool", "content": "Second reply", "tool_call_id": "a"},
    ]
    request = assemble(history)
    retained = request.provenance["retained"][0]
    assert retained["messages"] == [0, 1, 2]
    assert retained["rendered_digest"] == digest(history)
    assert [item["offset"] for item in request.provenance["parts"]] == [0, 1, 2, 0]
    trimmed = assemble(history, limit=325)
    assert trimmed.provenance["dropped"][0]["rendered_digest"] == retained["rendered_digest"]
    assert [item["message"] for item in trimmed.provenance["parts"]] == [None, None, None, 0]
    for invalid in (history[:2], history * 2, [history[0], {"role": "user", "content": "Interleaved"}, *history[1:]]):
        with pytest.raises(RuntimeError, match="paired") as failure:
            assemble(invalid, limit=325)
        assert failure.value.code == "INVALID_HISTORY"


def test_assembly_fixture_media_limits_and_utf16_reads() -> None:
    """Record verified fixture metadata and preserve UTF-16 order of nested reads."""
    binary = b"%PDF-1.7\nfixture"
    media = {"type": "fixture_media", "media_type": "application/pdf", "revision": "fixture-v1",
             "transform": "identity", "data": b64encode(binary).decode(), "sha256": sha256(binary).hexdigest()}
    history = [{"role": "user", "content": [media, {"\ue000": "{{ entry.second }}", "\U00010000": "{{ entry.first }}"}]}]
    result = assemble(history, entry={"first": 1, "second": 2})
    item = result.provenance["parts"][0]
    assert (item["revision"], item["transform"], item["digest"]) == ("fixture-v1", "identity", digest(media))
    assert [read["source"] for read in result.provenance["reads"]] == ["entry.first", "entry.second"]
    for content, model, code in [
        ([{**media, "sha256": "0" * 64}], "offline", "INVALID_MEDIA"),
        ([media], "ollama", "PROVIDER_UNSUPPORTED"),
        ([{"type": "image_url", "url": "https://example.invalid/img"}], "offline", "PROVIDER_UNSUPPORTED"),
        ([], "offline", "INVALID_HISTORY"),
    ]:
        with pytest.raises(RuntimeError) as failure:
            assemble([{"role": "user", "content": content}], model=model, limit=325)
        assert failure.value.code == code


def test_assembly_unicode16_and_expansion_cap() -> None:
    """Use fixed word semantics and reject oversized substitutions before dropping them."""
    text = "\u1c8a ﬃ"
    result = assemble([], rag={"query": "\u1c89 FFI", "top_k": 1, "min_score": 2,
                               "chunks": [{"id": "one", "document": "doc", "version": "v1", "text": text}]})
    assert result.provenance["retrieval"]["candidates"][0]["score"] == 2
    with pytest.raises(RuntimeError) as failure:
        assemble([{"role": "user", "content": "{{ entry.text }}" * 64}], entry={"text": "x" * 80000})
    assert failure.value.code == "CONTEXT_LIMIT"

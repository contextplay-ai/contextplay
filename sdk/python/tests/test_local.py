"""Local Ollama profile tests using a stub numeric loopback service."""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from contextplay.local import Profile, ProviderTimeout, run

EXAMPLE = Path(__file__).parents[2] / "ollama.yaml"


@pytest.fixture
def local_service() -> Any:
    """Expose the registered chat route and retain requests for boundary assertions."""
    calls: list[dict[str, Any]] = []
    mode = {"redirect": False, "lose_topic": False, "stall_title": False}

    class Stub(BaseHTTPRequestHandler):
        def log_message(self, _format: str, *_args: Any) -> None:
            """Keep stub access logs out of the test output."""

        def do_POST(self) -> None:
            """Simulate Ollama's complete reply or an HTTP redirect."""
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append({"route": self.path, **request})
            if mode["redirect"]:
                self.send_response(307)
                self.send_header("Location", "/should-not-follow")
                self.end_headers()
                return
            outline = "first colon" in request["messages"][0]["content"]
            if mode["stall_title"] and not outline:
                self.connection.settimeout(5)
                self.connection.recv(1)  # Wait for deadline-driven client disconnect.
                return
            response = "Keyboard shortcuts" if outline else "Keyboard shortcuts for beginners"
            if mode["lose_topic"] and not outline:
                response = "Quick tips for beginners"
            body = json.dumps({"done": True, "done_reason": "stop", "message": {"content": response}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Stub) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/api/chat", calls, mode
        finally:
            server.shutdown()
            worker.join()


def test_local_preview_and_real_request_boundary(local_service: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Preview is network-free, while a paired workflow sends four bounded native calls."""
    endpoint, calls, mode = local_service
    values = yaml.safe_load(EXAMPLE.read_text())
    profile = Profile.model_validate({**values, "endpoint": endpoint})
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    preview = run(profile, "prompt", instruction="Make a title.", dry_run=True)
    assert preview["status"] == "preview" and preview["model_calls"] == 0
    assert not calls
    assert preview["preview_request"]["messages"][0]["content"] == "Make a title."
    report = run(profile, "workflow", compare=True)
    assert report["model_calls"] == len(calls) == 4
    assert all(call["route"] == "/api/chat" and "tools" not in call for call in calls)
    assert all(call["options"]["num_predict"] == profile.max_output_tokens and not call["stream"] for call in calls)
    assert report["candidate"]["result"]["layout"] == "single line"
    assert report["baseline"]["result"]["title"] == "Keyboard shortcuts for beginners"
    assert calls[1]["messages"][1:] == calls[3]["messages"][1:]
    assert report["candidate"]["checks"] == {"topic_retained": True, "audience_retained": True, "fits_layout": True}
    mode["lose_topic"] = True
    title = run(profile, "prompt")
    assert title["candidate"]["checks"] == {"topic_retained": False, "audience_retained": True, "fits_layout": True}


def test_local_rejects_budgets_hosts_and_redirects(local_service: Any) -> None:
    """Reject over-budget plans and never follow a provider redirect."""
    endpoint, calls, mode = local_service
    values = yaml.safe_load(EXAMPLE.read_text())
    for bad in ("http://example.invalid:11434/api/chat", "http://127.0.0.1.example.invalid:11434/api/chat"):
        with pytest.raises(ValidationError):
            Profile.model_validate({**values, "endpoint": bad})
    profile = Profile.model_validate({**values, "endpoint": endpoint, "max_calls": 1})
    with pytest.raises(ValueError, match="inference budget"):
        run(profile, "workflow")
    assert not calls
    mode["redirect"] = True
    with pytest.raises(ValueError, match="HTTP 307"):
        run(profile, "prompt")
    assert [request["route"] for request in calls] == ["/api/chat"]


@pytest.mark.parametrize(("scope", "expected"), [("prompt", 1), ("workflow", 2)])
def test_slide_timeout_stops_before_layout_and_never_retries(
    local_service: Any, scope: str, expected: int,
) -> None:
    """A timed-out title is uncertain in both scopes and a new run starts clean."""
    endpoint, calls, mode = local_service
    profile = Profile.model_validate({
        **yaml.safe_load(EXAMPLE.read_text()), "endpoint": endpoint, "timeout_seconds": 1,
    })
    preview = run(profile, scope, dry_run=True)
    mode["stall_title"] = True
    with pytest.raises(ProviderTimeout) as failure:
        run(profile, scope)
    assert failure.value.step == "title"
    assert failure.value.attempts == expected == len(calls)
    assert calls[-1]["messages"][0]["content"] == profile.draft_instruction
    mode["stall_title"] = False
    recovered = run(profile, scope)
    assert recovered["release"] == preview["release"]
    assert recovered["effective"] == preview["effective"]
    assert recovered["model_calls"] == expected and len(calls) == expected * 2
    assert "baseline" not in recovered
    assert all("tools" not in call for call in calls)

"""Opt-in real HTTP transport tests with a disposable numeric loopback server."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from base64 import b64encode
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import Any

import pytest
import rfc8785
import yaml
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from contextplay.render import digest
from contextplay.runtime.metering import HOST_ENV, KEY_ENV, Metering
from contextplay.runtime.worker import dispatch

ROOT = Path(__file__).resolve().parents[3]

@pytest.fixture
def ollama_stub() -> Iterator[tuple[str, list[dict[str, Any]], dict[str, bool]]]:
    """Run a local chat endpoint and retain observed native request bodies."""
    observed: list[dict[str, Any]] = []
    controls = {"redirect": False, "match_model": False}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, _pattern: str, *_args: Any) -> None:
            return

        def do_POST(self) -> None:
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            payload = json.loads(raw)
            observed.append({"path": self.path, "payload": payload})
            if intent := self.headers.get("X-ContextPlay-Intent"):
                observed[-1].update(intent=intent, raw=raw, content_type=self.headers.get("Content-Type"))
            if controls["redirect"]:
                self.send_response(307)
                self.send_header("Location", "/blocked")
                self.end_headers()
                return
            response = json.dumps({
                "model": payload["model"] if controls["match_model"] else "measured-local:1",
                "done": True, "done_reason": "stop",
                "message": {"role": "assistant", "content": '{"summary":"loopback reply"}'},
                "prompt_eval_count": 97, "eval_count": 8,
            }).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/api/chat", observed, controls
        finally:
            server.shutdown()
            thread.join()


def local_job() -> dict[str, Any]:
    """Build a registered prompt that selects a local model."""
    return {
        "op": "execute", "scope": "prompt", "target": "brief",
        "workflow": {
            "id": "local_demo", "entry_schema": {"type": "object"}, "output_agent": "brief",
            "models": {"local": {"provider": "ollama", "name": "local-demo:1"}},
            "agents": [{"id": "brief", "calls": [{
                "id": "summarize", "offline_output": "",
                "context": {
                    "user_prompt": "Summarize the synthetic input.",
                    "model": {"id": "local", "temperature": 0.7, "max_output_tokens": 64},
                    "output_schema": {"type": "object", "required": ["summary"]},
                },
            }]}],
        },
    }


@pytest.mark.asyncio
async def test_local_provider_requires_operator_and_captures_native_payload(
    ollama_stub: tuple[str, list[dict[str, Any]], dict[str, bool]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Send a real HTTP request only when enabled and compare its exact JSON body."""
    endpoint, observed, controls = ollama_stub
    monkeypatch.setenv("CONTEXTPLAY_OLLAMA_ENDPOINT", endpoint)
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    job = local_job()
    disabled = await dispatch(job)
    assert disabled["code"] == "PROVIDER_DISABLED" and not observed
    activated = await dispatch({**job, "allow_ollama": True})
    assert activated["ok"], activated
    report = activated["result"]
    call = report["calls"][0]
    assert observed == [{"path": "/api/chat", "payload": call["transport"]}]
    assert call["request"]["requested_model"] == "local-demo:1"
    assert call["response"]["observed_model"] == "measured-local:1"
    assert report["metrics"]["tokens"] == 105

    controls["redirect"] = True
    blocked = await dispatch({**job, "allow_ollama": True})
    assert blocked["code"] == "PROVIDER_ERROR"
    assert [item["path"] for item in observed] == ["/api/chat", "/api/chat"]

    monkeypatch.setenv("CONTEXTPLAY_OLLAMA_ENDPOINT", "http://example.invalid:11434/api/chat")
    remote = await dispatch({**job, "allow_ollama": True})
    assert remote["code"] == "PROVIDER_URL"


@pytest.mark.asyncio
async def test_registered_dispatch_fails_closed_without_paired_host_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    """Neither a caller marker nor the operator key alone authorizes an unguarded send."""
    job = {**local_job(), "op": "batch", "allow_ollama": True,
           "runs": [{"scope": "prompt", "target": "brief", "allow_ollama": True}]}
    required = await dispatch({**job, "dispatch_required": True})
    assert required["code"] == "POLICY_DENIED"
    monkeypatch.setenv(KEY_ENV, "unused")
    missing = await dispatch(job)
    assert missing["code"] == "POLICY_DENIED"
    monkeypatch.setenv(HOST_ENV, "{}")
    unexpected = await dispatch(job)
    assert unexpected["code"] == "POLICY_DENIED"


@pytest.mark.asyncio
@pytest.mark.parametrize("valid_model", [True, False])
async def test_registered_dispatch_binds_http_and_blocks_remaining_arms_on_uncertainty(
    ollama_stub: tuple[str, list[dict[str, Any]], dict[str, bool]],
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, valid_model: bool,
) -> None:
    """Account canonical loopback HTTP through the Rust ledger and enforce batch fencing."""
    configured = os.environ.get("CONTEXTPLAY_DISPATCH_EXECUTABLE")
    executable = Path(configured or ROOT / "target/debug/contextplay-dispatch").resolve()
    if not executable.is_file() and configured is None:
        pytest.skip("build contextplay-dispatch to run the registered budget checks")
    assert executable.is_file()
    endpoint, observed, controls = ollama_stub
    controls["match_model"] = valid_model
    key = Ed25519PrivateKey.generate().public_key().public_bytes_raw()
    monkeypatch.setenv(KEY_ENV, b64encode(key).decode())
    monkeypatch.setenv("CONTEXTPLAY_OLLAMA_ENDPOINT", endpoint)
    policy = tmp_path / "campaign.yaml"
    policy.write_text(yaml.safe_dump({
        "database": "campaign.sqlite", "tenant": "tenant", "project": "project", "workflow": "local_demo",
        "campaign": "registered", "provider": "ollama-loopback", "model": "local-demo:1", "endpoint": endpoint,
        "max_calls": 3, "max_tokens": 100_000, "max_units": 100_000, "input_units_per_token": 1,
        "output_units_per_token": 1, "lease_seconds": 10, "reconcile_key_env": KEY_ENV,
    }))
    policy.chmod(0o600)

    def ledger(request: dict[str, Any]) -> dict[str, Any]:
        reply = subprocess.run(
            [str(executable), "--config", str(policy)], input=json.dumps(request),
            capture_output=True, text=True, timeout=5,
        )
        return json.loads(reply.stdout)

    assert ledger({"op": "init"})["ok"]
    with executable.open("rb") as contents:
        executable_hash = hashlib.file_digest(contents, "sha256").hexdigest()
    host = {
        "parent_pid": os.getppid(),
        "executable": str(executable), "executable_sha256": executable_hash,
        "config": str(policy), "config_sha256": hashlib.sha256(policy.read_bytes()).hexdigest(),
        "arms": [{"run_id": "worker", "run_digest": "a" * 64, "pair": "b" * 64, "arm": arm}
                 for arm in ("baseline", "candidate")],
    }
    arm = {"scope": "prompt", "target": "brief", "allow_ollama": True}
    job = {**local_job(), "op": "batch", "allow_ollama": True, "dispatch_required": True, "batch_evidence": True}
    monkeypatch.setenv(HOST_ENV, json.dumps(host))
    preview = await dispatch({**job, "runs": [{**arm, "probe": True}] * 2})
    assert all(item["ok"] for item in preview["result"]["results"]) and not observed

    result = await dispatch({**job, "runs": [arm, arm]})
    assert result["ok"], result
    results = result["result"]["results"]
    attempts = ledger({"op": "status", "run_id": "worker"})["attempts"]
    if valid_model:
        assert len(observed) == 2 and all(item["ok"] for item in results), results
        assert {attempt["state"] for attempt in attempts} == {"completed"}
    else:
        assert [item["code"] for item in results] == ["DISPATCH_UNCERTAIN", "DISPATCH_BLOCKED"], results
        assert len(observed) == 1 and attempts[0]["state"] == "uncertain"
    for item in observed:
        assert item["raw"] == rfc8785.dumps(item["payload"]) and item["content_type"] == "application/json"
        attempt = next(row for row in attempts if row["intent"] == item["intent"])
        assert attempt["step"] == digest(["b" * 64, "brief", "summarize"])

    original_policy = policy.read_text()
    changed_policy = original_policy + "\n# policy file changed\n"
    policy.write_text(changed_policy)
    denied = await dispatch({**job, "runs": [arm, arm]})
    assert [item["code"] for item in denied["result"]["results"]] == ["POLICY_DENIED", "DISPATCH_BLOCKED"]
    assert len(observed) == (2 if valid_model else 1)

    policy.write_text(original_policy)
    host["arms"] = [{**identity, "run_id": "changed"} for identity in host["arms"]]
    monkeypatch.setenv(HOST_ENV, json.dumps(host))
    reserve = Metering._reserve

    def change_after_reserve(self: Metering, *arguments: Any) -> Any:
        result = reserve(self, *arguments)
        policy.write_text(changed_policy)
        return result

    monkeypatch.setattr(Metering, "_reserve", change_after_reserve)
    denied = await dispatch({**job, "runs": [arm, arm]})
    assert [item["code"] for item in denied["result"]["results"]] == ["POLICY_DENIED", "DISPATCH_BLOCKED"]
    assert len(observed) == (2 if valid_model else 1)

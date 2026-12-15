"""Durable dispatch at the real HTTP boundary of the loopback slide host."""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
from base64 import b64encode
from dataclasses import dataclass
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from time import monotonic
from typing import Any, Iterator

import pytest
import rfc8785
import yaml
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[3]
KEY_ENV = "CONTEXTPLAY_TEST_DISPATCH_KEY"


@dataclass
class Campaign:
    """Local experiment process, ledger command and synthetic provider state."""

    profile: Path
    policy: Path
    executable: Path
    key: Ed25519PrivateKey
    calls: list[dict[str, Any]]
    mode: dict[str, str]
    reached: Event
    release: Event
    discarded: Event

    def ledger(self, **request: Any) -> dict[str, Any]:
        """Issue a ledger request with the operator environment."""
        command = subprocess.run(
            [str(self.executable), "--config", str(self.policy)],
            input=json.dumps(request), capture_output=True, text=True, timeout=10,
        )
        return json.loads(command.stdout)

    def launch(self, *arguments: str, enable_sigint: bool = False) -> subprocess.Popen[str]:
        """Start an independent SDK host using the operator profile."""
        entry = ["-m", "contextplay.local"]
        if enable_sigint:
            # Background test launchers can pass SIG_IGN through exec. Arm the test child explicitly.
            entry = ["-c", "\n".join([
                "import runpy, signal",
                "signal.signal(signal.SIGINT, signal.default_int_handler)",
                'runpy.run_module("contextplay.local", run_name="__main__", alter_sys=True)',
            ])]
        return subprocess.Popen(
            [sys.executable, *entry, "--config", str(self.profile), *arguments],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )

    def reconcile_absent(self, intent: str) -> dict[str, Any]:
        """Attest that this controlled stub discarded the request without usage."""
        proof = {
            "format": "contextplay.dispatch-reconciliation.v1", "tenant": "tenant", "project": "project",
            "workflow": "slides", "campaign": "local", "intent": intent, "evidence": "fixture-discard-confirmed",
            "outcome": "absent", "input_tokens": 0, "output_tokens": 0,
        }
        signature = b64encode(self.key.sign(rfc8785.dumps(proof))).decode()
        return self.ledger(op="reconcile", proof=proof, signature=signature)


@pytest.fixture
def campaign(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Campaign]:
    """Provision an isolated ledger and numeric loopback Ollama stub."""
    configured = os.environ.get("CONTEXTPLAY_DISPATCH_EXECUTABLE")
    executable = Path(configured or ROOT / "target/debug/contextplay-dispatch").resolve()
    if not executable.is_file() and configured is None:
        pytest.skip("build contextplay-dispatch to run the live ledger integration checks")
    assert executable.is_file()
    calls: list[dict[str, Any]] = []
    mode = {"reply": "complete"}
    reached, release, discarded = Event(), Event(), Event()

    class Stub(BaseHTTPRequestHandler):
        def log_message(self, _format: str, *_args: Any) -> None:
            """Keep transport access logs out of the test output."""

        def do_POST(self) -> None:
            """Provide complete usages, malformed reports and controlled dispatch stalls."""
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            request = json.loads(raw)
            calls.append({"intent": self.headers.get("X-ContextPlay-Intent"), "raw": raw, "request": request,
                          "content_type": self.headers.get("Content-Type")})
            reached.set()
            reply = mode["reply"]
            if reply in {"stall", "settle_after_expiry"}:
                if not release.wait(10) or reply == "stall":
                    discarded.set()
                    return
            if reply == "failure":
                self.send_error(503)
                return
            outline = "first colon" in request["messages"][0]["content"]
            text = "Keyboard shortcuts" if outline else "Keyboard shortcuts for beginners"
            data = {"model": request["model"], "done": True, "message": {"content": text},
                    "prompt_eval_count": 7, "eval_count": 5}
            if reply == "missing":
                data.pop("eval_count")
            if reply == "over":
                data["eval_count"] = 97
            if reply == "bool":
                data["eval_count"] = True
            if reply == "wrong_model":
                data["model"] = "another-local-model:1"
            if reply == "missing_model":
                data.pop("model")
            body = json.dumps(data).encode()
            if reply == "duplicate":
                body = body[:-1] + b', "eval_count": 99}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    key = Ed25519PrivateKey.generate()
    monkeypatch.setenv(KEY_ENV, b64encode(key.public_key().public_bytes_raw()).decode())
    with ThreadingHTTPServer(("127.0.0.1", 0), Stub) as server:
        endpoint = f"http://127.0.0.1:{server.server_port}/api/chat"
        profile, policy = tmp_path / "ollama.yaml", tmp_path / "campaign.yaml"
        profile_values = yaml.safe_load((ROOT / "sdk/ollama.yaml").read_text())
        profile.write_text(yaml.safe_dump({
            **profile_values, "endpoint": endpoint, "timeout_seconds": 2,
            "dispatch": {"executable": str(executable), "config": str(policy)},
        }))
        policy.write_text(yaml.safe_dump({
            "database": "campaign.sqlite", "tenant": "tenant", "project": "project", "workflow": "slides",
            "campaign": "local", "provider": "ollama-loopback", "model": "qwen2.5:0.5b", "endpoint": endpoint,
            "max_calls": 4, "max_tokens": 10_000, "max_units": 20_000, "input_units_per_token": 1,
            "output_units_per_token": 2, "lease_seconds": 30, "reconcile_key_env": KEY_ENV,
        }))
        policy.chmod(0o600)
        state = Campaign(profile, policy, executable, key, calls, mode, reached, release, discarded)
        assert state.ledger(op="init")["ok"]
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            yield state
        finally:
            release.set()
            server.shutdown()
            thread.join()


def report(process: subprocess.Popen[str]) -> dict[str, Any]:
    """Read the machine-readable result and reject transport or Python crashes."""
    stdout, stderr = process.communicate(timeout=10)
    assert process.returncode in {0, 2}, stderr
    return json.loads(stdout)


def test_live_dispatch_reserves_distinct_arms_and_refuses_changed_or_repeated_runs(campaign: Campaign) -> None:
    """One comparison accounts for both calls in each arm and exhausts campaign capacity."""
    assert report(campaign.launch("workflow", "--compare", "--dry-run"))["model_calls"] == 0
    assert not campaign.calls
    result = report(campaign.launch("workflow", "--compare", "--run-id", "pair"))
    assert result["status"] == "completed", result
    assert result["model_calls"] == len(campaign.calls) == 4
    assert result["candidate"]["result"]["layout"] == "single line"
    status = campaign.ledger(op="status", run_id="pair")
    assert {row["state"] for row in status["attempts"]} == {"completed"}
    assert {row["intent"] for row in status["attempts"]} == {call["intent"] for call in campaign.calls}
    request_digests = {row["intent"]: row["request_digest"] for row in status["attempts"]}
    for call in campaign.calls:
        assert call["content_type"] == "application/json"
        assert call["raw"] == rfc8785.dumps(call["request"])
        assert sha256(call["raw"]).hexdigest() == request_digests[call["intent"]]
    assert {(row["arm"], row["step"], row["visit"]) for row in status["attempts"]} == {
        (arm, step, 1) for arm in ("baseline", "candidate") for step in ("outline", "title")
    }
    assert report(campaign.launch("workflow", "--compare", "--run-id", "pair"))["code"] == "DISPATCH_BLOCKED"
    assert report(campaign.launch("workflow", "--run-id", "pair"))["code"] == "RUN_MISMATCH"
    assert report(campaign.launch("prompt", "--run-id", "another"))["code"] == "BUDGET_EXHAUSTED"
    assert len(campaign.calls) == 4


@pytest.mark.parametrize(("mode", "code"), [
    ("missing", "PROVIDER_USAGE_UNKNOWN"), ("bool", "PROVIDER_USAGE_UNKNOWN"),
    ("duplicate", "PROVIDER_OUTCOME_UNKNOWN"), ("failure", "PROVIDER_OUTCOME_UNKNOWN"),
    ("wrong_model", "PROVIDER_OUTCOME_UNKNOWN"), ("missing_model", "PROVIDER_OUTCOME_UNKNOWN"),
    ("stall", "PROVIDER_TIMEOUT"), ("over", "USAGE_MISMATCH"),
])
def test_live_dispatch_holds_unconfirmed_usage(campaign: Campaign, mode: str, code: str) -> None:
    """Never return an unaccounted reply or send a second inference for this visit."""
    campaign.mode["reply"] = mode
    result = report(campaign.launch("prompt", "--run-id", "held"))
    assert result["status"] == "uncertain" and result["code"] == code, result
    assert "candidate" not in result
    assert campaign.ledger(op="status", run_id="held")["attempts"][0]["state"] == "uncertain"
    assert report(campaign.launch("prompt", "--run-id", "held"))["code"] == "DISPATCH_BLOCKED"
    assert len(campaign.calls) == 1


def expire_pending(campaign: Campaign, run_id: str) -> None:
    """Move a dispatched fixture attempt to the current ledger clock boundary."""
    with sqlite3.connect(campaign.policy.with_name("campaign.sqlite")) as connection:
        result = connection.execute(
            "UPDATE attempts SET expires_at = unixepoch() "
            "WHERE run_id = ? AND state = 'pending'",
            (run_id,),
        )
        assert result.rowcount == 1


def test_live_dispatch_rejects_settlement_after_lease_expiry(campaign: Campaign) -> None:
    """A complete reply arriving after expiry cannot settle or reopen its operation."""
    campaign.mode["reply"] = "settle_after_expiry"
    with campaign.launch("prompt", "--run-id", "expired") as worker:
        try:
            assert campaign.reached.wait(5)
            expire_pending(campaign, "expired")
            campaign.release.set()
            result = report(worker)
        finally:
            if worker.poll() is None:
                worker.kill()
    assert result["status"] == "uncertain" and result["code"] == "STALE_FENCE", result
    assert "candidate" not in result
    ledger = campaign.ledger(op="status", run_id="expired")
    attempt, = ledger["attempts"]
    assert attempt["state"] == "uncertain" and ledger["totals"]["pending_units"] > 0
    assert report(campaign.launch("prompt", "--run-id", "expired"))["code"] == "DISPATCH_BLOCKED"
    assert len(campaign.calls) == 1
    assert campaign.reconcile_absent(attempt["intent"])["ok"]
    assert campaign.ledger(op="status", run_id="expired")["totals"]["pending_units"] == 0


def test_live_dispatch_survives_worker_kill_and_requires_signed_absence(campaign: Campaign) -> None:
    """Kill after the stub sees HTTP, fence concurrent retries and reconcile through the CLI."""
    campaign.mode["reply"] = "stall"
    worker = campaign.launch("prompt", "--run-id", "crash")
    try:
        assert campaign.reached.wait(5)
        worker.kill()
        worker.communicate(timeout=5)
        assert worker.returncode < 0
        contenders = [campaign.launch("prompt", "--run-id", "crash") for _ in range(2)]
        assert [report(contender)["code"] for contender in contenders] == ["DISPATCH_BLOCKED"] * 2
        assert len(campaign.calls) == 1

        campaign.release.set()
        assert campaign.discarded.wait(5)
        expire_pending(campaign, "crash")
        deadline = monotonic() + 6
        while monotonic() < deadline:
            attempt = campaign.ledger(op="status", run_id="crash")["attempts"][0]
            if attempt["state"] == "uncertain":
                break
            Event().wait(0.05)
        assert attempt["state"] == "uncertain" and "fence" not in attempt
        assert campaign.reconcile_absent(attempt["intent"])["ok"]
        assert report(campaign.launch("prompt", "--run-id", "crash", "--instruction", "Write another title."))[
            "code"
        ] == "RUN_MISMATCH"
        campaign.mode["reply"] = "complete"
        result = report(campaign.launch("prompt", "--run-id", "crash"))
        assert result["status"] == "completed" and result["model_calls"] == 1, result
        assert len(campaign.calls) == 2
        attempts = campaign.ledger(op="status", run_id="crash")["attempts"]
        assert len({row["intent"] for row in attempts}) == 2
    finally:
        if worker.poll() is None:
            worker.kill()
            worker.communicate(timeout=5)


def test_live_dispatch_holds_cancelled_attempt(campaign: Campaign) -> None:
    """A cooperative interrupt fences the submitted call and stops the run."""
    campaign.mode["reply"] = "stall"
    with campaign.launch("prompt", "--run-id", "cancel", enable_sigint=True) as worker:
        try:
            assert campaign.reached.wait(5)
            worker.send_signal(signal.SIGINT)
            result = report(worker)
            assert result["status"] == "uncertain" and result["code"] == "PROVIDER_CANCELLED", result
        finally:
            if worker.poll() is None:
                worker.kill()
    assert campaign.ledger(op="status", run_id="cancel")["attempts"][0]["state"] == "uncertain"
    assert len(campaign.calls) == 1

"""Test application recovery checks without Docker, network or ambient credentials."""

from __future__ import annotations

import base64
from copy import deepcopy
from email.message import Message
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch
from uuid import UUID

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import drill_api as drill
import prepare


BASE = "http://127.0.0.1:19342"
REVISION = "a" * 64
CANDIDATE = "b" * 64
TARGET = drill.TARGET
REQUEST = {"model": "offline", "messages": [
    {"role": "system", "content": drill.INSTRUCTION}, {"role": "user", "content": "Keyboard shortcuts"},
]}
TITLE = "Keyboard shortcuts"


def uid(number: int) -> str:
    """Generate a fixed UUID for each synthetic object."""
    return str(UUID(int=number))


def slides(scope: str, number: int) -> dict:
    """Generate the mock contents of one completed Slides job."""
    steps = ["title"] if scope == "prompt" else ["outline", "title"]
    run_id = uid(number + 2)
    calls = []
    for turn, step in enumerate(steps, start=1):
        targeted = step == "title"
        calls.append({
            "id": uid(number + 2 + turn), "step": step, "path": f"slides/{step}", "targeted": targeted,
            "visit": 1, "turn": turn, "attempt": 1, "status": "complete", "dispatch": "dispatched",
            "run_id": run_id, "parents": [calls[-1]["id"]] if calls else [],
            "release": CANDIDATE if targeted else REVISION, "pin": REVISION,
            "boundary": "local_provider", "fixture_policy": "synthetic-v1", "fidelity": "exact",
            "request": REQUEST, "request_hash": drill._digest(REQUEST), "response": TITLE,
        })
    arm = {
        "status": "success", "scope": scope, "visited": True, "visits": 1, "target_attempts": 1,
        "release": REVISION, "effective": CANDIDATE, "target": TARGET, "cost_usd": 0, "run_id": run_id,
        "counts": {"model": len(steps), "tool": 0, "write": 0, "fixture_read": 0}, "calls": calls,
        "trace": steps if scope == "prompt" else [*steps, "layout"],
        "result": TITLE if scope == "prompt" else {
            "title": TITLE, "characters": len(TITLE), "layout": "single line",
        },
    }
    return {"id": uid(number), "state": "complete", "attempt": 1, "result": {
        "id": uid(number + 1), "scope": scope, "status": "completed", "candidate": arm, "plan": {
            "scope": scope, "target": TARGET, "compare": False, "baseline_generation": 1,
            "revision": REVISION, "candidate_revision": CANDIDATE,
        },
    }}


def responses(signing_key: Ed25519PrivateKey) -> list[tuple[int, dict, dict]]:
    """Provide gateway responses in the order the two pilot operations use them."""
    release = {"channel": "production", "manifest": REVISION, "generation": 1}
    signature = signing_key.sign(drill.CHANNEL_DOMAIN + drill._canonical(["sandbox", "studio", release]))
    release_headers = {"ETag": '"generation-1"',
                       "X-ContextPlay-Signature": base64.b64encode(signature).decode("ascii")}
    unauthorized = (401, {"code": "UNAUTHORIZED"}, {})
    private = (404, {"code": "NOT_FOUND"}, {})
    forbidden = (403, {"code": "FORBIDDEN"}, {})
    index = (200, release, release_headers)
    refs = {"base": REVISION, "expected_digest": "a" * 64, "build_digest": "b" * 64,
            "typed_input_id": "title-input-" + "c" * 64, "entry_id": "slides-entry-" + "d" * 64}
    records = [unauthorized, index, (200, refs, {})]
    report_reads = []
    for scope, number in (("prompt", 10), ("workflow", 20)):
        plan = {"max_calls": 1 if scope == "prompt" else 2, "id": uid(number - 1), "digest": "c" * 64}
        job = slides(scope, number)
        records.extend([
            (200, plan, {}), (202, {"id": job["id"], "state": "queued"}, {}),
            (200, {"id": job["id"], "state": "completed"}, {}), private, forbidden, (200, job, {}),
        ])
        report_reads.extend([private, forbidden, (200, deepcopy(job), {})])
    plan = {"id": uid(30), "worker_digest": "d" * 64, "plan_digest": "e" * 64, "candidate": CANDIDATE,
            "scope": "workflow", "workflow": "research", "estimated_calls": 8, "allow_ollama": False}
    research_report = {"id": uid(32), "plan": plan["id"], "plan_digest": plan["plan_digest"],
                       "candidate_version": CANDIDATE, "status": "completed", "actual_calls": 8,
                       "call_count_complete": True, "baseline": None, "candidate": {
                           "status": "success", "counts": {"model": 8, "tool": 2, "fixture_read": 1, "write": 0},
                           "calls": [{"status": "complete"}] * 8,
                           "effects": [{"status": "staged", "kind": "tool_mutation", "arguments": {
                               "label": "battery storage",
                           }}],
                       }}
    research_job = {"id": uid(31), "state": "complete", "attempt": 1, "result": research_report}
    research_reads = [forbidden, (200, research_job, {}), (200, plan, {}), (200, research_report, {})]
    records.extend([
        (200, {"default_version": CANDIDATE}, {}), (200, plan, {}),
        (202, {"id": research_job["id"], "state": "queued"}, {}), (200, research_job, {}),
        *research_reads, index,
    ])
    return deepcopy(records) + deepcopy([unauthorized, index, *report_reads, *research_reads])


class DrillApiTests(unittest.TestCase):
    """Verify the two-scope and registered-job contracts, restore and failure handling."""

    def setUp(self) -> None:
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name) / "state"
        old_mask = drill.os.umask(0o077)
        try:
            prepare.initialize(self.state)
        finally:
            drill.os.umask(old_mask)
        key_file = self.state / "secrets" / "CONTEXTPLAY_SIGNING_KEY"
        self.signing_key = Ed25519PrivateKey.from_private_bytes(base64.b64decode(key_file.read_bytes()))

    def gateway(self, records: list[tuple[int, dict, dict]]) -> tuple[list, MagicMock]:
        """Replace HTTP with a client stub that records requests and rejects extras."""
        requests = []
        connection = MagicMock()

        def request(method: str, path: str, body: bytes | None, headers: dict) -> None:
            requests.append((method, path, body, headers))

        def response() -> MagicMock:
            status, body, headers = records.pop(0)
            result = MagicMock()
            result.__enter__.return_value = result
            result.status = status
            result.headers = Message()
            result.headers["content-type"] = "application/json"
            if requests[-1][3].get(drill.PROFILE_HEADER):
                result.headers[drill.PROFILE_HEADER] = drill.PROFILE
            for name, value in headers.items():
                result.headers[name] = value
            result.read.return_value = json.dumps(body).encode("utf-8")
            return result

        connection.request.side_effect = request
        connection.getresponse.side_effect = response
        return requests, connection

    def test_source_and_restore(self) -> None:
        """Send one capped edit per scope, then restore by reads alone."""
        records = responses(self.signing_key)
        requests, connection = self.gateway(records)
        with patch.object(drill, "HTTPConnection", return_value=connection) as connector:
            evidence = drill.exercise(BASE, self.state)
            source_end = len(requests)
            drill.verify_restored(BASE, self.state, evidence)
        self.assertFalse(records)
        self.assertEqual(connector.call_args.args, ("127.0.0.1", 19342))
        self.assertTrue(all(method == "GET" for method, *_ in requests[source_end:]))
        writes = [(path, json.loads(body), headers) for method, path, body, headers in requests if method == "POST"]
        self.assertEqual(len(writes), 6)
        first, second = writes[0][1], writes[2][1]
        self.assertEqual(first["edit"], second["edit"])
        self.assertEqual((first["scope"], first["max_calls"]), ("prompt", 1))
        self.assertEqual((second["scope"], second["max_calls"]), ("workflow", 2))
        self.assertTrue(all("Idempotency-Key" in headers for _, _, headers in writes))
        self.assertNotIn("Authorization", requests[0][3])
        encoded = json.dumps(evidence)
        for private in [drill.INSTRUCTION, TITLE, "battery storage", "arguments", "candidate\":"]:
            self.assertNotIn(private, encoded)
        for credential in self.state.joinpath("secrets").glob("CONTEXTPLAY_*_TOKEN"):
            self.assertNotIn(credential.read_text().strip(), encoded)

    def test_changed_restored_report_is_rejected(self) -> None:
        """A semantic change to the saved report fails even with the same job and release."""
        records = responses(self.signing_key)
        restored = next(body for status, body, _ in reversed(records) if body.get("id") == uid(20))
        restored["result"]["candidate"]["latency_ms"] = 0.123
        _, connection = self.gateway(records)
        with patch.object(drill, "HTTPConnection", return_value=connection):
            evidence = drill.exercise(BASE, self.state)
            with self.assertRaisesRegex(drill.DrillApiError, "Restored pilot job differs"):
                drill.verify_restored(BASE, self.state, evidence)

    def test_incomplete_call_fails_before_backup(self) -> None:
        """A completed job label cannot substitute for completed provider evidence."""
        records = responses(self.signing_key)
        report = next(body for status, body, _ in records if "result" in body)["result"]
        report["candidate"]["calls"][0]["status"] = "recorded"
        _, connection = self.gateway(records)
        with patch.object(drill, "HTTPConnection", return_value=connection):
            with self.assertRaisesRegex(drill.DrillApiError, "model call evidence"):
                drill.exercise(BASE, self.state)

    def test_changed_release_is_rejected(self) -> None:
        """Require the signed release index to agree across source and restore."""
        records = responses(self.signing_key)
        restored_index = [item for item in records if item[1].get("channel") == "production"][-1]
        restored_index[1]["generation"] = 2
        restored_index[2]["ETag"] = '"generation-2"'
        signature = self.signing_key.sign(
            drill.CHANNEL_DOMAIN + drill._canonical(["sandbox", "studio", restored_index[1]])
        )
        restored_index[2]["X-ContextPlay-Signature"] = base64.b64encode(signature).decode("ascii")
        _, connection = self.gateway(records)
        with patch.object(drill, "HTTPConnection", return_value=connection):
            evidence = drill.exercise(BASE, self.state)
            with self.assertRaisesRegex(drill.DrillApiError, "Restored pilot release differs"):
                drill.verify_restored(BASE, self.state, evidence)

    def test_release_signature_rejects_bit_flip_and_wrong_tenant(self) -> None:
        """Require a valid signature for the generated tenant, even when metadata matches."""
        for wrong_tenant in (False, True):
            with self.subTest(wrong_tenant=wrong_tenant):
                records = responses(self.signing_key)
                _, release, headers = records[1]
                if wrong_tenant:
                    signature = self.signing_key.sign(
                        drill.CHANNEL_DOMAIN + drill._canonical(["wrong-tenant", "studio", release])
                    )
                else:
                    signature = bytearray(base64.b64decode(headers["X-ContextPlay-Signature"]))
                    signature[0] ^= 1
                headers["X-ContextPlay-Signature"] = base64.b64encode(signature).decode("ascii")
                _, connection = self.gateway(records)
                with patch.object(drill, "HTTPConnection", return_value=connection):
                    with self.assertRaisesRegex(drill.DrillApiError, "Invalid pilot release signature"):
                        drill.exercise(BASE, self.state)

    def test_research_requires_staged_effect_evidence(self) -> None:
        """Reject a research report with an effect outside the staged sandbox."""
        records = responses(self.signing_key)
        job = next(body for _, body, _ in records if body.get("id") == uid(31) and "result" in body)
        job["result"]["candidate"]["effects"][0]["status"] = "committed"
        _, connection = self.gateway(records)
        with patch.object(drill, "HTTPConnection", return_value=connection):
            with self.assertRaisesRegex(drill.DrillApiError, "research tool effect"):
                drill.exercise(BASE, self.state)

    def test_unsafe_address_and_credential_are_rejected(self) -> None:
        """Reject all nonliteral or out-of-scope URLs and state-file symlinks before HTTP."""
        with patch.object(drill, "HTTPConnection") as connector:
            for address in ("http://localhost:19342", "http://127.0.0.1", "https://127.0.0.1:1",
                            "http://127.0.0.1:1/foo", "http://127.0.0.1:1@host.example",
                            "http://127.0.0.1:65536", "http://127.0.0.1:1?x=y"):
                with self.subTest(address=address):
                    with self.assertRaisesRegex(drill.DrillApiError, "127.0.0.1"):
                        drill.exercise(address, self.state)
            paths = self.state / "secrets"
            author = paths / "CONTEXTPLAY_AUTHOR_TOKEN"
            author.unlink()
            author.symlink_to(paths / "CONTEXTPLAY_OPERATOR_TOKEN")
            with self.assertRaisesRegex(drill.DrillApiError, "credential"):
                drill.exercise(BASE, self.state)
            connector.assert_not_called()

    def test_no_redirect_and_response_size_bound(self) -> None:
        """Fail without following another target or recording its content."""
        records = [(302, {"secret": "fixture leakage sentinel"}, {"Location": "https://example.com"})]
        requests, connection = self.gateway(records)
        with patch.object(drill, "HTTPConnection", return_value=connection):
            with self.assertRaisesRegex(drill.DrillApiError, "HTTP 302"):
                drill.exercise(BASE, self.state)
        self.assertEqual(len(requests), 1)
        records = responses(self.signing_key)
        records[0][1]["large"] = "x" * drill.RESPONSE_LIMIT
        _, connection = self.gateway(records)
        with patch.object(drill, "HTTPConnection", return_value=connection):
            with self.assertRaisesRegex(drill.DrillApiError, "size limit"):
                drill.exercise(BASE, self.state)
        connection.getresponse.return_value.read.assert_not_called()


if __name__ == "__main__":
    unittest.main()

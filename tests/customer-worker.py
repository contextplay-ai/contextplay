"""Check the customer worker with the real offline CLI and a fake control loop."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from typing import Any
import unittest
from unittest.mock import patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from customer_worker import (  # noqa: E402
    Catalog, CustomerError, Health, Lease, Rejected, Revoked,
    application_digest, current_catalog, digest, execute, file_digest, work, _outcome,
)

Document = dict[str, Any]


class WorkerTests(unittest.TestCase):
    """Exercise the local admission, replay and fenced completion behavior."""

    def setUp(self) -> None:
        """Create an owner-only catalog and a private scratch directory."""
        temp = tempfile.TemporaryDirectory(prefix="customer-unit-")
        self.addCleanup(temp.cleanup)
        directory = Path(temp.name).resolve()
        self.path = directory / "worker.yaml"
        self.scratch = directory / "scratch"
        self.scratch.mkdir(mode=0o700)
        cli, pythonpath = ROOT / "target/debug/contextplay", ROOT / "sdk/python"
        interpreter = Path(sys.executable)
        self.artifact = {"brief": "Keyboard shortcuts: Fixture", "audience": "beginners",
                         "instruction": "Write a short title."}
        self.config = {
            "client": {"url": "http://127.0.0.1:1", "tenant": "test", "project": "studio",
                       "region": "local", "actor": "worker", "signing_key_env": "UNUSED",
                       "control_public_key": "unused"},
            "inventory": {"application": application_digest(interpreter, pythonpath),
                          "cli": file_digest(cli), "framework": "contextplay-0.1.0",
                          "codec": "slides-v1", "cpu": 1, "memory_mb": 1024, "slots": 1},
            "local": {"cli": str(cli), "interpreter": str(interpreter), "pythonpath": str(pythonpath),
                      "scratch": str(self.scratch), "timeout_seconds": 15},
            "policy": {"allowed_scopes": ["prompt", "workflow"], "allow_compare": True,
                       "max_calls": 4, "expires_at": int(time.time()) + 120},
            "artifacts": [self.artifact],
        }
        self._write()
        self.catalog = Catalog.load(self.path)
        self.session = str(uuid.uuid4())

    def _write(self) -> None:
        temp = self.path.with_suffix(".new")
        with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
            json.dump(self.config, file)
        temp.replace(self.path)

    def _grant(self, scope: str = "prompt", compare: bool = False) -> Document:
        return {
            "audience": "worker", "session": self.session, "job_id": str(uuid.uuid4()),
            "attempt_id": str(uuid.uuid4()), "attempt": 1, "issued_at": int(time.time()),
            "expires_at": int(time.time()) + 30,
            "task": {**{key: val for key, val in self.config["inventory"].items() if key != "slots"},
                     "scope": scope, "compare": compare, "max_calls": 4,
                     "artifact": digest(self.artifact), "policy": digest(self.config["policy"]),
                     "policy_expires_at": self.config["policy"]["expires_at"]},
        }

    def test_real_cli(self) -> None:
        """Return only aggregate hashes from both offline scopes."""
        for scope, compare, calls in (("prompt", False, 1), ("workflow", True, 4)):
            with self.subTest(scope=scope):
                lease = Lease.parse(self._grant(scope, compare), self.session, "worker")
                result = execute(self.path, self.catalog, lease, Health(time.monotonic(), 15),
                                 threading.Event())
                self.assertEqual(result.keys(), {
                    "request_sha256", "response_sha256", "policy", "calls", "tools", "writes",
                })
                self.assertEqual((result["calls"], result["tools"], result["writes"]), (calls, 0, 0))
                output: object = "Keyboard shortcuts for beginners"
                if scope == "workflow":
                    output = {"title": output, "layout": "single line", "characters": 32}
                    original = {"title": "A practical introduction to keyboard shortcuts for beginners",
                                "layout": "wrap", "characters": 60}
                    outputs = [original, output]
                else:
                    outputs = [output]
                self.assertEqual(result["response_sha256"], digest(outputs))
                self.assertFalse(list(self.scratch.iterdir()))

    def test_current_policy_and_fence(self) -> None:
        """Deny wrong audience, withdrawn source, stale heartbeat and wrong pins."""
        grant = self._grant()
        with self.assertRaises(Rejected):
            Lease.parse(grant, self.session, "other-worker")
        lease = Lease.parse(grant, self.session, "worker")
        self.assertEqual(lease.authorize(self.catalog), self.artifact)
        grant["task"]["policy_expires_at"] += 1
        with self.assertRaises(Rejected):
            lease.authorize(self.catalog)
        grant["task"]["policy_expires_at"] -= 1
        grant["expires_at"] = grant["task"]["policy_expires_at"] + 1
        with self.assertRaises(Rejected):
            Lease.parse(grant, self.session, "worker").authorize(self.catalog)
        health = Health(time.monotonic() - 2, 1)
        with self.assertRaises(Revoked):
            health.renew(time.monotonic())
        self.assertEqual(current_catalog(self.path, self.catalog, lease)[1], self.artifact)
        self.config["artifacts"] = []
        self._write()
        with self.assertRaises(Rejected):
            current_catalog(self.path, self.catalog, lease)
        Catalog.load(self.path).verify_build()
        self.config["inventory"]["cli"] = "0" * 64
        self._write()
        with self.assertRaises(Rejected):
            Catalog.load(self.path).verify_build()
        Catalog.load(self.path)
        self.path.chmod(0o644)
        with self.assertRaises(Rejected):
            Catalog.load(self.path)

    def test_baseline_digest(self) -> None:
        """Bind each comparison arm into the outbound aggregate in execution order."""
        lease = Lease.parse(self._grant("prompt", True), self.session, "worker")
        plan_digest = "a" * 64
        def arm(instruction: str) -> Document:
            return {"trace": ["title"], "counts": {"model": 1, "fixture_read": 0, "tool": 0, "write": 0},
                    "calls": [{"request": {"model": "offline", "messages": [instruction]}}],
                    "result": instruction}

        report = {"scope": "prompt", "status": "completed", "baseline": arm("base"),
                  "candidate": arm("edit"), "plan": {
                      "provider": "offline", "scope": "prompt", "compare": True, "inferences": 2,
                      "max_attempts": 2, "blockers": [], "fixture_reads": 0, "tool_executions": 0,
                      "live_writes": 0, "plan_digest": plan_digest,
                  }}
        original = _outcome(report, lease, plan_digest)
        self.assertEqual(original["response_sha256"], digest(["base", "edit"]))
        self.assertEqual(original["request_sha256"], digest([
            [{"model": "offline", "messages": ["base"]}],
            [{"model": "offline", "messages": ["edit"]}],
        ]))
        report["baseline"] = arm("changed")
        changed = _outcome(report, lease, plan_digest)
        self.assertNotEqual(original["request_sha256"], changed["request_sha256"])
        self.assertNotEqual(original["response_sha256"], changed["response_sha256"])

    def test_shutdown_stops_local_work(self) -> None:
        """Stop the continuous scheduling loop and withdraw executing attempt state."""
        grant, session = self._grant(), self.session
        stopped = threading.Event()
        operations: list[str] = []

        class Control:
            """Offer one grant before shutdown."""

            def call(self, op: str, body: Document) -> Document:
                """Respond to enrollment, heartbeats and the first pull."""
                operations.append(op)
                if op == "enroll":
                    return {"session": session, "heartbeat_seconds": 3}
                if op == "pull":
                    return {"grant": grant}
                if op == "heartbeat":
                    return {"active": [grant["attempt_id"]]}
                raise AssertionError("unexpected publication during shutdown")

        def run_local(
            path: Path, baseline: Catalog, lease: Lease, health: Health, cancelled: threading.Event,
        ) -> Document:
            stopped.set()
            with self.assertRaises(Revoked):
                health.check()
            if not cancelled.wait(3):
                raise AssertionError("worker failed to cancel its running attempt")
            raise Revoked()

        with patch("customer_worker.execute", run_local):
            work(self.path, self.catalog, Control(), False, stopped)
        self.assertEqual(operations.count("pull"), 1)
        self.assertNotIn("complete", operations)

    def test_retry_and_revocation(self) -> None:
        """Retry a lost completion once and never publish after explicit revocation."""
        for revoked in (False, True):
            with self.subTest(revoked=revoked):
                self._control_case(revoked)

    def _control_case(self, revoked: bool) -> None:
        grant, session = self._grant(), self.session
        started = threading.Event()
        reports: list[Document] = []
        pulls: list[bool] = []
        revisions: list[int] = []

        class Control:
            """An in-memory control service with one lease."""

            def call(self, op: str, body: Document) -> Document:
                """Simulate a lost receipt or withdrawal followed by stale membership."""
                if op == "enroll":
                    return {"session": session, "heartbeat_seconds": 2}
                if op == "pull":
                    pulls.append(True)
                    return {"grant": grant}
                if op == "heartbeat":
                    if started.is_set():
                        revisions.append(1)
                    ids = [] if revoked and len(revisions) == 1 else [grant["attempt_id"]]
                    return {"active": ids}
                if op == "complete" and not revoked:
                    reports.append(body.copy())
                    if len(reports) == 1:
                        raise CustomerError("UNAVAILABLE")
                    return {"state": "completed"}
                raise AssertionError("unexpected publication")

        def run_local(
            path: Path, baseline: Catalog, lease: Lease, health: Health, cancelled: threading.Event,
        ) -> Document:
            started.set()
            if revoked:
                if not cancelled.wait(3):
                    raise AssertionError("worker did not receive explicit revocation")
                # Race a result that was already prepared against the withdrawn fence.
            return {"calls": 1}

        with patch("customer_worker.execute", run_local):
            work(self.path, self.catalog, Control(), True)
        self.assertEqual(len(pulls), 1)
        if revoked:
            self.assertEqual(reports, [])
        else:
            self.assertEqual(len(reports), 2)
            self.assertEqual(reports[0], reports[1])


if __name__ == "__main__":
    unittest.main(verbosity=2)

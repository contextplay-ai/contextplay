"""Offline negative tests for the Compose recovery drill evidence."""

from __future__ import annotations

from copy import deepcopy
import json
import unittest
from unittest.mock import patch

from drill import SUMMARY, capture_digest, check_fresh, local_engine


class DrillChecks(unittest.TestCase):
    """Reject ambiguous records, reused execution evidence and non-local hosts."""

    def test_capture_identity(self) -> None:
        """The run ID alone cannot establish capture continuity."""
        call = {**SUMMARY, "id": "synthetic"}
        original = capture_digest(json.dumps([call]).encode())
        for body in (["summary-drill"], [call, call], [{**call, "status": "unknown"}],
                     [{**call, "attempt": True}], [SUMMARY]):
            with self.assertRaises(ValueError):
                capture_digest(json.dumps(body).encode())
        self.assertNotEqual(original, capture_digest(json.dumps([{**call, "id": "other"}]).encode()))

    def test_fresh_execution(self) -> None:
        """A new queued job may not stand in for a fresh report on the original worker."""
        def record(prefix: str) -> dict:
            def row(name: str) -> dict[str, str]:
                return {"id": prefix + name, "report_id": prefix + name + "-report",
                        "candidate_revision": "short", "title_request_sha256": "digest"}

            return {"jobs": {scope: row(scope) for scope in ("prompt", "workflow")}, "release": "stable",
                    "research": {**row("research"), "worker_sha256": "worker", "version": "original"}}

        before, after = record("old"), record("new")
        check_fresh(before, after)
        for field in ("id", "report_id", "worker_sha256", "version"):
            edited = deepcopy(after)
            edited["research"][field] = before["research"][field] if field.endswith("id") else "changed"
            with self.assertRaises(RuntimeError):
                check_fresh(before, edited)
        for field in ("id", "report_id", "candidate_revision", "title_request_sha256"):
            edited = deepcopy(after)
            edited["jobs"]["prompt"][field] = before["jobs"]["prompt"][field] if field.endswith("id") else "other"
            with self.assertRaises(RuntimeError):
                check_fresh(before, edited)

    def test_remote_engine_refused(self) -> None:
        """Refuse remote Docker endpoints before building or provisioning."""
        with patch.dict("os.environ", {"DOCKER_HOST": "tcp://remote.invalid:2376"}, clear=True), patch(
            "drill.docker"
        ) as command, self.assertRaises(ValueError):
            local_engine()
        command.assert_not_called()
        with patch.dict("os.environ", {"DOCKER_CONTEXT": "external"}, clear=True), patch(
            "drill.docker", return_value="ssh://remote.invalid"
        ) as command, self.assertRaises(ValueError):
            local_engine()
        command.assert_called_once()


if __name__ == "__main__":
    unittest.main()

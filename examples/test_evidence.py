"""Reject incomplete museum evidence independently of the generated answer."""

from __future__ import annotations

from typing import Any
import unittest
from unittest.mock import patch

from contextplay.integrations.startup import UnsupportedCapability
from examples.check import verify_scope
from examples.shared import Events, Exhibit, MuseumModel, execute


class EvidenceTests(unittest.TestCase):
    """Check both startup refusals and observation loss after startup."""

    def test_missing_hook_blocks_before_baseline(self) -> None:
        """The same edit stays usable in isolation when a native workflow cannot start."""
        with patch("examples.startup._callable_ports", return_value=False), patch.object(
            MuseumModel, "generate", autospec=True
        ) as model:
            with self.assertRaises(UnsupportedCapability):
                execute("python", "team", compare=True)
            model.assert_not_called()
        with patch("examples.startup.check", side_effect=AssertionError), patch(
            "examples.shared.import_module", side_effect=AssertionError
        ):
            result = execute("crewai", "team", "prompt", compare=True)
        self.assertEqual(result["provider_evidence"], "complete")

    def test_provider_loss_preserves_answer(self) -> None:
        """An absent, duplicated, incomplete or unrelated terminal cannot prove a call."""
        original = Events.offer
        for mutation in (None, {"status": "unknown"}, {"request_digest": "wrong"}, {"attempt": True},
                         {"id": "duplicate"}, {"run_id": "other"}, {"invocation_id": "duplicate"}):
            def damaged(sink: Events, event: dict[str, Any]) -> bool:
                if event["kind"] == "provider":
                    if mutation is None:
                        return False
                    event = {**event, **mutation}
                return original(sink, event)

            with self.subTest(mutation=mutation), patch.object(Events, "offer", damaged):
                result = execute("python", "team", compare=True)
                self.assertEqual(result["provider_evidence"], "incomplete")
                self.assertEqual(result["arms"]["candidate"]["steps"], ["research", "answer"])

    def test_tool_and_provider_do_not_prove_agent_execution(self) -> None:
        """Each arm must supply its own expected framework events."""
        config = Exhibit(exhibit="Orbit", room="Hall B", opening="10:30", prefix="A ", draft="B ")
        result = execute("python", "team", compare=True, catalog=config)
        verify_scope(config, "python", "team", "workflow", result)
        del result["arms"]["baseline"]["observations"]["python/agent"]
        with self.assertRaises(AssertionError):
            verify_scope(config, "python", "team", "workflow", result)


if __name__ == "__main__":
    unittest.main()

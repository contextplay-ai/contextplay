"""Exercise startup admission without model calls or optional installations."""

from pathlib import Path
import unittest
from unittest.mock import patch

import yaml

from contextplay.integrations import startup as protocol
from contextplay.integrations.startup import UnsupportedCapability
from examples import startup
from examples.python import prompt
from examples.shared import Events, MuseumModel


class MuseumStartupTests(unittest.TestCase):
    """Keep startup read-only and its capability decisions independent."""

    def test_check_does_not_invoke_runner_or_model(self) -> None:
        """Read a real pinned adapter without launching either execution path."""

        def untouched(lesson: object) -> str:
            raise AssertionError("Startup must not execute the runner")

        with patch.object(prompt, "run", untouched), patch.object(MuseumModel, "generate", autospec=True) as generate:
            report = startup.check("python", "prompt")
        report.require("workflow", "observe")
        generate.assert_not_called()
        with self.assertRaises(UnsupportedCapability):
            report.require("call_replay")

    def test_bad_runner_signature_disables_only_workflow(self) -> None:
        """Reject an incompatible runner before attempting to call it."""

        def wrong_signature(lesson: object, dependency: object) -> str:
            raise AssertionError("Startup must not execute the runner")

        with patch.object(prompt, "run", wrong_signature):
            report = startup.check("python", "prompt")
        report.require("observe")
        with self.assertRaises(UnsupportedCapability) as error:
            report.require("workflow")
        self.assertEqual(error.exception.capability, "workflow")

    def test_missing_hook_disables_only_observe(self) -> None:
        """A missing sink or hook must not fabricate observed compatibility."""
        with patch("contextplay.integrations.Observer.emit", None):
            report = startup.check("python", "prompt")
        report.require("workflow")
        with self.assertRaises(UnsupportedCapability) as error:
            report.require("observe")
        self.assertEqual(error.exception.capability, "observe")

    def test_missing_sink_disables_observation(self) -> None:
        """A sink that cannot receive metadata does not pass the observation check."""
        with patch.object(Events, "offer", None):
            report = startup.check("python", "prompt")
        report.require("workflow")
        with self.assertRaises(UnsupportedCapability):
            report.require("observe")

    def test_incompatible_provider_port_disables_observation(self) -> None:
        """Require the synchronous model and messages call shape at startup."""

        def no_parameters() -> str:
            raise AssertionError("Startup must not execute the model")

        async def asynchronous(self: object, *, model: object, messages: object) -> str:
            raise AssertionError("Startup must not execute the model")

        for replacement in (no_parameters, asynchronous):
            with patch.object(MuseumModel, "generate", replacement):
                report = startup.check("python", "prompt")
            report.require("workflow")
            with self.assertRaises(UnsupportedCapability):
                report.require("observe")

    def test_unsupported_version_avoids_native_imports(self) -> None:
        """Refuse an unsupported package revision before resolving any symbols."""
        with patch.object(protocol, "version", return_value="999.0.0"), patch.object(startup, "_symbol") as symbol:
            report = startup.check("python", "prompt")
        symbol.assert_not_called()
        for capability in ("observe", "workflow"):
            with self.assertRaises(UnsupportedCapability):
                report.require(capability)

    def test_mismatched_fixture_identity_disables_admission(self) -> None:
        """Refuse to report compatibility for a different model or renderer revision."""
        for name in ("MODEL_ID", "RENDERER_REVISION"):
            with patch(f"examples.shared.{name}", "wrong-museum"), patch.object(startup, "_symbol") as symbol:
                report = startup.check("python", "prompt")
            symbol.assert_not_called()
            for capability in ("observe", "workflow"):
                with self.assertRaises(UnsupportedCapability):
                    report.require(capability)

    def test_descriptor_cannot_claim_another_execution_boundary(self) -> None:
        """Reject synthetic settings that differ from the actual museum adapter."""
        for key, value in (
            ("adapter", "langgraph"),
            ("package", "langgraph"),
            ("call_type", "embed"),
            ("mutable", True),
            ("recursion_guard", "explicit"),
            ("stream_mode", "pull"),
            ("retry_owner", "provider"),
        ):
            with self.subTest(key=key):
                config = yaml.safe_load(Path(startup.__file__).with_suffix(".yaml").read_text(encoding="utf-8"))
                target = config["tracks"]["python"] if key in {"adapter", "package"} else config
                target[key] = value
                with patch.object(startup.yaml, "safe_load", return_value=config), patch.object(
                    protocol, "version", return_value="0.1.0"
                ):
                    report = startup.check("python", "prompt")
                self.assertEqual(report.installed_version, target.get("version", "0.1.0"))
                for capability in ("observe", "workflow"):
                    with self.assertRaises(UnsupportedCapability):
                        report.require(capability)

    def test_unregistered_track_or_lesson_is_rejected(self) -> None:
        """Resolve paths only for names already registered in the fixture."""
        for track, lesson in (("../python", "prompt"), ("python", "../prompt")):
            with self.assertRaises(ValueError):
                startup.check(track, lesson)


if __name__ == "__main__":
    unittest.main()

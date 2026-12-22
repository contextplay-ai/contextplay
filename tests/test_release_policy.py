"""Check release-note classification and the offline artifact contract on both hosts."""

from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/ci"))
import changelog
import compatibility


class ReleaseTests(unittest.TestCase):
    """Exercise both success and refusal paths without contacting a remote service."""

    def test_release_note(self) -> None:
        """A shipped code change needs an added descriptive bullet."""
        changelog.check(["docs/guide.md", "sdk/python/tests/test_sdk.py", "Cargo.lock"], "")
        for path in ("src/replay.rs", "sdk/typescript/src/index.ts", "bindings/node/index.cjs", "config.yaml",
                     "workflows/research.yaml", "scripts/team-backup.py", "scripts/attest-worker.py"):
            for content in ("", "+++ b/CHANGELOG.md", "- New behavior", "+- fix"):
                with self.assertRaises(ValueError):
                    changelog.check([path], content)
            changelog.check([path], "+- Pin comparison inputs.")

    def test_catalog(self) -> None:
        """Bind both native targets and remote digests and reject unlisted content."""
        for system, arch, wheel, node in (("Linux", "x86_64", "linux_x86_64", "linux-x64"),
                                         ("Darwin", "arm64", "macosx_11_0_arm64", "darwin-arm64")):
            with (TemporaryDirectory() as directory, patch("platform.system", return_value=system),
                  patch("platform.machine", return_value=arch)):
                folder = Path(directory)
                native = folder / f"contextplay_plan_native-0.1.0-cp311-abi3-{wheel}.whl"
                for name in (f"contextplay-{system.lower()}-{arch}.tar.gz", "python-requirements.txt",
                             "contextplay-0.1.0-py3-none-any.whl", "contextplay-0.1.0.tgz",
                             native.name, f"contextplay-plan-native-0.1.0-{node}.tgz"):
                    (folder / name).write_text(name)
                clients = {}
                for name, runtime in (("contextplay-go.zip", "go"), ("contextplay-jvm.jar", "jvm")):
                    (folder / name).write_text(name)
                    clients[name] = dict(runtime=runtime, minimum_version="1", sha256=sha256(name.encode()).hexdigest())
                (folder / "client-compatibility.json").write_text(json.dumps({"artifacts": clients}))
                measured = compatibility.catalog(folder)
                self.assertEqual(len(measured["artifacts"]), 9)
                self.assertEqual(measured["artifacts"][native.name]["target"], measured["build_target"])
                args = ["compatibility.py", directory]
                with patch.object(sys, "argv", args):
                    compatibility.main()
                with patch.object(sys, "argv", [*args, "--check"]):
                    compatibility.main()
                    native.write_text("changed")
                    with self.assertRaises(ValueError):
                        compatibility.main()
                native.unlink()
                with self.assertRaises(ValueError):
                    compatibility.catalog(folder)
                native.write_text(native.name)
                (folder / ".env").write_text("extra")
                with self.assertRaises(ValueError):
                    compatibility.catalog(folder)
                (folder / ".env").unlink()
                (folder / "contextplay-go.zip").write_text("changed")
                with self.assertRaises(ValueError):
                    compatibility.catalog(folder)


if __name__ == "__main__":
    unittest.main()

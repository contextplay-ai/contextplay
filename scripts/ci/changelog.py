"""Check the PR's effective changes for a release note on shipped code."""

from __future__ import annotations

from pathlib import PurePosixPath
import re
import subprocess
import sys


def needs_note(paths: list[str]) -> bool:
    """Ignore tests, prose and automatic lock refreshes without a runtime change."""
    for name in paths:
        path = PurePosixPath(name)
        if "tests" in path.parts or "test" in path.parts or path.suffix in {".md", ".lock"}:
            continue
        if path.name == "package-lock.json":
            continue
        if name in {"config.yaml", "team.example.yaml", "pyproject.toml", "Cargo.toml"} or name.startswith(
            ("src/", "crates/", "contracts/", "bindings/", "sdk/", "web/dist/", "deploy/", "workflows/",
             "scripts/replay.", "scripts/observe.",
             # Copied into the service and backup images by deploy/Dockerfile.
             "scripts/attest-worker.py", "scripts/team-backup.py", "scripts/team_recovery.py",
             "scripts/team_continuity.py", "scripts/team_keys.py")
        ):
            return True
    return False


def check(paths: list[str], changes: str) -> None:
    """Require added prose under the release notes, including for a deletion or rename."""
    if needs_note(paths) and not any(
        line.startswith("+") and line[1:].strip().startswith("- ") and len(line[1:].split()) >= 4
        for line in changes.splitlines()
    ):
        raise ValueError("Describe the shipped change in a new bullet in CHANGELOG.md")


def main(base: str) -> None:
    """Read the synthetic merge commit against the PR base without network access."""
    if not re.fullmatch(r"[0-9a-f]{40}", base):
        raise ValueError("Expected the PR base commit")
    command = ["git", "diff", "--no-ext-diff", "--no-renames", "--no-textconv"]
    changed = subprocess.check_output([*command, "--name-only", "-z", base, "HEAD", "--"])
    paths = changed.decode("utf-8", "surrogateescape").rstrip("\0").split("\0")
    notes = subprocess.check_output([*command, "--unified=0", base, "HEAD", "--", "CHANGELOG.md"])
    check(paths, notes.decode("utf-8"))


if __name__ == "__main__":
    main(sys.argv[1])

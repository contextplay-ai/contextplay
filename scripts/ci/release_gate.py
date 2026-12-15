"""Validate an immutable GitHub release against source manifests and protection."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
import subprocess
import tomllib

ROOT = Path(__file__).resolve().parents[2]
REPOSITORY = "contextplay-ai/contextplay"
TAGS = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
NPM_NAMES = {"contextplay"}


def versions(root: Path, version: str) -> str:
    """Require the exact stable tag version across all public manifests."""
    for filename, table, name in (
        ("Cargo.toml", "package", "contextplay"),
        ("crates/contextplay-plan/Cargo.toml", "package", "contextplay-plan"),
        ("pyproject.toml", "project", "contextplay"),
    ):
        metadata = tomllib.loads((root / filename).read_text())[table]
        if (metadata["name"], metadata["version"]) != (name, version):
            raise ValueError(f"{filename} does not identify {name} {version}")
    npm = json.loads((root / "sdk/typescript/package.json").read_text())
    lock = json.loads((root / "sdk/typescript/package-lock.json").read_text())
    expected = (npm["name"], version)
    for metadata in (npm, lock, lock["packages"][""]):
        if (metadata["name"], metadata["version"]) != expected:
            raise ValueError("npm manifest and lock must agree with the tag")
    if (npm["name"] not in NPM_NAMES
            or npm["repository"]["url"] != f"git+https://github.com/{REPOSITORY}.git"
            or npm["publishConfig"] != {"access": "public", "registry": "https://registry.npmjs.org/"}):
        raise ValueError("Unexpected npm publication target")
    return npm["name"]


def event_version(event: dict, repo: str, ref: str, protected: str) -> str:
    """Reject fork releases, drafts, prereleases and unprotected or malformed tags."""
    release = event["release"]
    tag = release["tag_name"]
    if (repo != REPOSITORY or event["action"] != "published" or release["draft"]
            or release["prerelease"] or ref != f"refs/tags/{tag}" or protected != "true"
            or not TAGS.fullmatch(tag)):
        raise ValueError("Expected a published stable release on a protected ContextPlay tag")
    return tag[1:]


def git(*args: str) -> str:
    """Read Git identity without acquiring credentials."""
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()


def main() -> None:
    """Fail closed unless Git and the release event identify the same main commit."""
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    ref = os.environ["GITHUB_REF"]
    source = os.environ["GITHUB_SHA"]
    version = event_version(event, os.environ["GITHUB_REPOSITORY"], ref, os.environ["GITHUB_REF_PROTECTED"])
    if git("rev-parse", "HEAD") != source or git("rev-parse", ref + "^{commit}") != source:
        raise ValueError("Release tag and checkout must identify the event commit")
    git("merge-base", "--is-ancestor", source, "refs/remotes/origin/main")
    npm_name = versions(ROOT, version)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        output.write(f"version={version}\nnpm-name={npm_name}\n")


if __name__ == "__main__":
    main()

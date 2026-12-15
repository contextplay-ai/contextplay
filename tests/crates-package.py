"""Verify public Rust source archives and compare packaged planner decisions."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tomllib
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml

ROOT = Path(__file__).resolve().parents[1]
SOURCE_TARGET = ROOT / "target"
ARCHIVE_NAMES = {
    ".cargo_vcs_info.json", "Cargo.toml", "Cargo.toml.orig", "Cargo.lock",
    "README.md", "LICENSE", "NOTICE",
}


def cargo(*args: str, target: Path) -> None:
    """Build the workspace or use Cargo's extracted-archive verification."""
    tools = {name: os.environ[name] for name in ("PATH", "HOME", "CARGO_HOME", "RUSTUP_HOME", "RUSTUP_TOOLCHAIN")
             if name in os.environ}
    subprocess.run(["cargo", *args], cwd=ROOT,
                   env={**tools, "CARGO_TARGET_DIR": str(target)}, check=True)


def fixture_env(directory: Path) -> dict[str, str]:
    """Use only the local tool path and disposable home and scratch directories."""
    return {"PATH": os.defpath, "HOME": str(directory), "TMPDIR": str(directory), "LC_ALL": "C"}


def command(binary: Path, arguments: list[str], directory: Path, data: str | None = None) -> str:
    """Execute a local packaged binary without using operator state."""
    return subprocess.check_output([binary, *arguments], cwd=directory, env=fixture_env(directory), text=True,
                                   input=data, timeout=45)


def check_archive(target: Path, name: str, extra: set[str], directories: tuple[str, ...]) -> None:
    """Check the release allowlist against the actual tar member paths."""
    manifest = ROOT / ("Cargo.toml" if name == "contextplay" else "crates/contextplay-plan/Cargo.toml")
    stem = name + "-" + tomllib.loads(manifest.read_text())["package"]["version"]
    with tarfile.open(target / "package" / (stem + ".crate")) as archive:
        names = {item.name.removeprefix(stem + "/") for item in archive}
    assert {"Cargo.lock", "Cargo.toml", "LICENSE", "NOTICE", "README.md"} <= names
    unexpected = {name for name in names if name not in ARCHIVE_NAMES | extra
                  and not name.startswith(directories)}
    assert not unexpected, unexpected


def plan_digest(binary: Path, scratch: Path) -> str:
    """Return the fingerprint from a fresh offline registered plan."""
    scratch.mkdir()
    config = yaml.safe_load((ROOT / "config.yaml").read_bytes())
    config["worker"].update(executable=sys.executable, pythonpath=str(ROOT / "sdk/python"))
    config["platform"]["workflows"] = {"research": str(ROOT / "workflows/research.yaml")}
    path = scratch / "config.yaml"
    path.write_text(yaml.safe_dump(config))
    prefix = ["--config", str(path), "platform"]
    workflow = json.loads(command(binary, [*prefix, "show", "research"], scratch))
    result = json.loads(command(
        binary, [*prefix, "plan", "research", workflow["default_version"], "--scope", "workflow", "--input", "-"],
        scratch, json.dumps({"query": "battery storage"}),
    ))
    return result["planner_digest"]


def main(output: Path | None) -> None:
    """Check the locked source build and each independently extracted archive."""
    cargo("build", "--workspace", "--locked", "--offline", target=SOURCE_TARGET)
    # Cargo caches unpacked registry packages by source and version. A fresh
    # target gives Cargo's staging registry a unique path on every check.
    with TemporaryDirectory(prefix="contextplay-crates-", dir=SOURCE_TARGET) as directory:
        scratch = Path(directory)
        archive_target = scratch / "artifact-target"
        cargo("package", "--workspace", "--locked", "--offline", "--allow-dirty", target=archive_target)
        check_archive(archive_target, "contextplay-plan", {"build.rs"}, ("src/",))
        check_archive(archive_target, "contextplay", {"CHANGELOG.md", "config.yaml", "team.example.yaml"},
                      ("src/", "web/dist/", "workflows/"))
        packaged = archive_target / "debug"
        for name in ("contextplay", "contextplay-customer", "contextplay-sidecar"):
            assert command(packaged / name, ["--help"], scratch)
        dispatch = subprocess.run(
            [packaged / "contextplay-dispatch"], cwd=scratch, env=fixture_env(scratch),
            capture_output=True, text=True, timeout=45,
        )
        assert dispatch.returncode == 2 and json.loads(dispatch.stdout) == {"ok": False, "code": "INVALID_REQUEST"}
        installed = scratch / "initialized"
        installed.mkdir()
        command(packaged / "contextplay", ["init"], installed)
        assert (installed / "workflows/research.yaml").read_bytes() == (ROOT / "workflows/research.yaml").read_bytes()
        assert (installed / "web/dist/index.html").read_bytes() == (ROOT / "web/dist/index.html").read_bytes()
        fixtures = json.loads((ROOT / "sdk/fixtures/planner.json").read_bytes())
        for case in fixtures:
            args = ([], scratch, case["raw"] if "raw" in case else json.dumps(case["input"]))
            source = command(SOURCE_TARGET / "debug/contextplay-plan", *args)
            assert source == command(packaged / "contextplay-plan", *args), case["name"]
            assert json.loads(source) == case["expected"], case["name"]
        renderer = json.loads((ROOT / "sdk/fixtures/renderer.json").read_bytes())
        args = (["--render"], scratch, json.dumps(renderer["base"]))
        assert command(SOURCE_TARGET / "debug/contextplay-plan", *args) == command(
            packaged / "contextplay-plan", *args,
        )
        assert plan_digest(SOURCE_TARGET / "debug/contextplay", scratch / "source") == plan_digest(
            packaged / "contextplay", scratch / "archive"
        )

        if output is not None:
            for archive in (archive_target / "package").glob("*.crate"):
                shutil.copyfile(archive, output / archive.name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    main(parser.parse_args().output)

"""Bind each tested package to its runtime, platform, protocol and source inputs."""

from __future__ import annotations

import argparse
from hashlib import file_digest
import json
from pathlib import Path
import platform
import tomllib
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
NAME = "release-compatibility.json"
CORE = ["contextplay-plan-v1", "contextplay-render-v1"]


def fingerprint(path: Path) -> str:
    """Read an existing artifact without accepting an empty file or a symlink."""
    if path.is_symlink() or not path.is_file() or not path.stat().st_size:
        raise ValueError(f"Missing or unsupported artifact {path.name}")
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def catalog(folder: Path) -> dict[str, Any]:
    """Describe an exact package set. The separate signed release policy still applies."""
    system = platform.system().lower()
    machine = platform.machine().lower()
    target = f"{system}-{machine}"
    node, wheel = {
        "linux-x86_64": ("linux-x64", "linux_x86_64"),
        "darwin-arm64": ("darwin-arm64", "macosx_*_arm64"),
    }[target]
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    sdk = json.loads((ROOT / "sdk/typescript/package.json").read_text())
    binding = json.loads((ROOT / "bindings/node/package.json").read_text())
    version = project["version"]
    for manifest in ("Cargo.toml", "crates/contextplay-plan/Cargo.toml", "bindings/python/Cargo.toml",
                     "bindings/node/Cargo.toml"):
        if tomllib.loads((ROOT / manifest).read_text())["package"]["version"] != version:
            raise ValueError(f"Release train mismatch in {manifest}")
    if sdk["version"] != version or binding["version"] != version:
        raise ValueError("Node package version differs from the release train")
    artifacts: dict[str, Any] = {}

    def add(pattern: str, role: str, runtime: str, protocols: list[str], host: str = "portable") -> None:
        matches = list(folder.glob(pattern))
        if len(matches) != 1:
            raise ValueError(f"Expected one {role} artifact")
        path = matches[0]
        artifacts[path.name] = dict(role=role, runtime=runtime, target=host, protocols=protocols,
                                    sha256=fingerprint(path))

    add(f"contextplay-{target}.tar.gz", "application", "native", [*CORE, "CP01", "kit-v1"], target)
    add(f"contextplay-{version}-py3-none-any.whl", "python-sdk", "python" + project["requires-python"],
        [*CORE, "CP01"])
    add(f"contextplay-sdk-{version}.tgz", "typescript-sdk", "node" + sdk["engines"]["node"], [*CORE, "CP01"])
    add(f"contextplay_plan_native-{version}-cp311-abi3-{wheel}.whl", "python-binding",
        "CPython >=3.11, GIL, abi3", CORE, target)
    add(f"contextplay-plan-native-{version}-{node}.tgz", "node-binding",
        "node" + binding["engines"]["node"] + ", Node-API v8", CORE, target)
    add("python-requirements.txt", "worker-dependencies", "uv", [])
    add("client-compatibility.json", "remote-contract", "json", ["kit-v1"])
    remote = json.loads((folder / "client-compatibility.json").read_text())
    for name, runtime in (("contextplay-go.zip", "go"), ("contextplay-jvm.jar", "jvm")):
        item = remote["artifacts"][name]
        add(name, runtime + "-client", runtime + ">=" + item["minimum_version"], ["kit-v1"])
        if item["sha256"] != artifacts[name]["sha256"] or item["runtime"] != runtime:
            raise ValueError(f"Remote package mismatch for {name}")
    if set(p.name for p in folder.iterdir()) - {NAME, "SHA256SUMS"} != set(artifacts):
        raise ValueError("Unexpected files in release directory")
    inputs = ["Cargo.lock", "uv.lock", "bindings/node/Cargo.lock", "bindings/python/Cargo.lock",
              "sdk/typescript/package-lock.json", "sdk/fixtures/planner.json", "sdk/fixtures/renderer.json",
              "scripts/ci/native.txt", "scripts/ci/wheel-build-requirements.txt"]
    return {"format": "contextplay-compatibility-v1", "version": version, "build_target": target,
            "source_sha256": {name: fingerprint(ROOT / name) for name in inputs}, "artifacts": artifacts}


def main() -> None:
    """Write once during packaging or compare with a freshly measured catalog."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    output = args.folder / NAME
    data = json.dumps(catalog(args.folder), sort_keys=True, indent=2) + "\n"
    if args.check:
        if output.is_symlink() or output.read_bytes() != data.encode():
            raise ValueError("Release compatibility check failed")
    else:
        with output.open("x", encoding="utf-8") as stream:
            stream.write(data)


if __name__ == "__main__":
    main()

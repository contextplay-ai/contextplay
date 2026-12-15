"""Verify the Rust dependency boundaries against locked, target-neutral Cargo graphs."""

from __future__ import annotations

import argparse
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
from typing import Any, Iterator

ROOT = Path(__file__).resolve().parents[2]
CONTRACT = ROOT / "contracts/rust-graph.json"
PURE = "contextplay-plan"
REGISTRY = "registry+https://github.com/rust-lang/crates.io-index"
MANIFESTS = ("Cargo.toml", "bindings/node/Cargo.toml", "bindings/python/Cargo.toml")

# Recognize literals before inspecting Rust code for handwritten unsafe and lint overrides.
TOKEN = re.compile(
    r'(?P<line>//[^\n]*)|(?P<block>/\*)|'
    r'(?P<raw>(?:br|cr|r)(?P<hashes>\#*)")|'
    r'(?P<literal>(?:b|c)?"(?:\\.|[^"\\])*"|(?:b)?\'(?:\\u\{[a-fA-F0-9_]+\}|'
    r'\\x[a-fA-F0-9]{2}|\\[^\n]|[^\'\\\n])\')|'
    r'(?P<code>(?:r#)?[^\W\d]\w*|[^\s])',
    re.DOTALL,
)
COMMENT = re.compile(r"/\*|\*/")


class PolicyError(ValueError):
    """A locked graph or owned source file violates the boundary contract."""


def cargo_metadata(manifest: str, all_features: bool) -> dict[str, Any]:
    """Resolve every declared target without binding the graph to the runner's OS."""
    command = ["cargo", "metadata", "--locked", "--format-version", "1", "--manifest-path", manifest]
    if all_features:
        command.append("--all-features")
    output = subprocess.check_output(command, cwd=ROOT, text=True)
    return json.loads(output)


def version_parts(version: str) -> tuple[int, ...]:
    """Compare the declared Rust version independently of trailing zeroes."""
    return tuple(int(part) for part in (version + ".0.0").split(".")[:3])


def local_dependencies(package: dict[str, Any]) -> list[dict[str, Any]]:
    """Retain Cargo manifest intent, including unused dependency features and aliases."""
    dependencies = []
    for dep in package["dependencies"]:
        declaration = {key: dep[key] for key in (
            "name", "source", "req", "kind", "rename", "optional", "uses_default_features", "target", "registry",
        )}
        declaration["features"] = sorted(dep["features"])
        if dep.get("path"):
            declaration["path"] = Path(dep["path"]).relative_to(ROOT).as_posix()
        dependencies.append(declaration)
    return sorted(dependencies, key=canonical)


def canonical(value: Any) -> str:
    """Serialize a projection consistently across OSes and Cargo versions."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def validate_edges(
    packages: dict[str, dict[str, Any]], edges: dict[str, set[str]], pure_allow: set[str],
) -> None:
    """Reject cycles and enforce pure transitive dependency membership."""
    complete: set[str] = set()
    active: set[str] = set()

    def visit(package: str) -> None:
        if package in active:
            raise PolicyError(f"dependency cycle involving {packages[package]['name']}")
        if package in complete:
            return
        active.add(package)
        for dependency in sorted(edges[package]):
            visit(dependency)
        active.remove(package)
        complete.add(package)

    pure = next(package for package, info in packages.items() if info["name"] == PURE and info["source"] is None)
    visit(pure)
    verify_pure({packages[package]["name"] for package in complete - {pure}}, pure_allow)
    for package in sorted(packages):
        visit(package)


def verify_pure(dependencies: set[str], allowed: set[str]) -> None:
    """Reject dependencies outside the planner's reviewed closure."""
    if unexpected := dependencies - allowed:
        raise PolicyError(f"denied pure planner dependencies: {', '.join(sorted(unexpected))}")


def standalone_pure_dependencies() -> set[str]:
    """Read the planner-only build tree without workspace feature unification."""
    command = [
        "cargo", "tree", "--locked", "--package", PURE, "--target", "all",
        "--all-features", "--prefix", "none", "--format", "{p}",
    ]
    output = subprocess.check_output(command, cwd=ROOT, text=True)
    packages = {line.split()[0] for line in output.splitlines() if line.strip()}
    if PURE not in packages:
        raise PolicyError("Cargo did not report a standalone planner tree")
    return packages - {PURE}


def normalize(data: dict[str, Any], project: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any]:
    """Check explicit boundaries and project a locked graph onto portable data."""
    packages = {item["id"]: item for item in data["packages"]}
    nodes = {item["id"]: item for item in data["resolve"]["nodes"]}
    if packages.keys() != nodes.keys():
        raise PolicyError("metadata package set differs from the resolved graph")
    members = {packages[member]["name"] for member in data["workspace_members"]}
    if members != set(project["members"]):
        raise PolicyError(f"unexpected workspace members: {sorted(members)}")

    labels = {key: f'{package["name"]}@{package["version"]}' for key, package in packages.items()}
    if len(set(labels.values())) != len(labels):
        raise PolicyError("ambiguous package identity in Cargo graph")
    local = {package["name"]: package for package in packages.values() if package["source"] is None}
    if local.keys() != project["direct"].keys():
        raise PolicyError(f"unexpected local dependency boundary: {sorted(local)}")
    for name, package in local.items():
        expected_manifest = policy["local_manifests"][name]
        if Path(package["manifest_path"]).resolve() != (ROOT / expected_manifest).resolve():
            raise PolicyError(f"{name} must come from {expected_manifest}")
        if package["rust_version"] != policy["rust_version"]:
            raise PolicyError(f"{name} must declare Rust {policy['rust_version']}")
        direct = {dep["name"] for dep in package["dependencies"]}
        if direct != set(project["direct"][name]):
            raise PolicyError(f"{name} direct dependencies changed: {sorted(direct ^ set(project['direct'][name]))}")
    if "native" in project:
        native = local[project["native"]]
        if len(native["targets"]) != 2 or {tuple(target["kind"]) for target in native["targets"]} != {
            ("cdylib",), ("custom-build",),
        }:
            raise PolicyError(f"{project['native']} must remain an extension library and build script")

    edges = {key: {dep["pkg"] for dep in node["deps"]} for key, node in nodes.items()}
    pure_allow = set(policy["standalone_pure_packages"]) | set(project.get("unified_pure_packages", []))
    validate_edges(packages, edges, pure_allow)

    graph = {}
    for key, package in packages.items():
        name = package["name"]
        if package["source"] not in (None, REGISTRY):
            raise PolicyError(f"{name} has an unapproved dependency source")
        floor = package["rust_version"]
        if floor and version_parts(floor) > version_parts(policy["rust_version"]):
            raise PolicyError(f"{name} requires Rust {floor}, above the supported Rust {policy['rust_version']}")
        dependencies = [
            {
                "alias": dep["name"], "package": labels[dep["pkg"]],
                "kinds": sorted(dep["dep_kinds"], key=canonical),
            }
            for dep in nodes[key]["deps"]
        ]
        node = {
            "features": sorted(nodes[key]["features"]),
            "dependencies": sorted(dependencies, key=canonical),
            "links": package["links"],
        }
        if package["source"] is None:
            node["declared_features"] = package["features"]
            node["declared_dependencies"] = local_dependencies(package)
        graph[labels[key]] = node
    return graph


def verify_graph(manifest: str, mode: str, graph: dict[str, Any], expected: str) -> None:
    """Require an exact lock, dependency edge, and feature projection."""
    actual = sha256(canonical(graph).encode()).hexdigest()
    if actual != expected:
        mode_option = " --all-features" if mode == "all_features" else ""
        raise PolicyError(
            f"{manifest} ({mode}) changed the resolved dependencies or features. "
            f"Review with --describe {manifest}{mode_option}. New digest: {actual}"
        )


def rust_tokens(source: str) -> Iterator[str]:
    """Skip Rust literals and comments, including nested block comments."""
    index = 0
    while match := TOKEN.search(source, index):
        index = match.end()
        if match.group("block"):
            depth = 1
            while depth:
                marker = COMMENT.search(source, index)
                if marker is None:
                    raise PolicyError("unclosed Rust block comment")
                depth += 1 if marker.group() == "/*" else -1
                index = marker.end()
        elif match.group("raw"):
            delimiter = '"' + match.group("hashes")
            end = source.find(delimiter, index)
            if end < 0:
                raise PolicyError("unclosed Rust raw string")
            index = end + len(delimiter)
        elif code := match.group("code"):
            yield code


def verify_source(source: str, description: str, lint: str | None) -> None:
    """Reject handwritten unsafe and prevent local suppression of the lint."""
    tokens = list(rust_tokens(source))
    if lint is not None:
        required = ["#", "!", "[", lint, "(", "unsafe_code", ")", "]"]
        if tokens[:len(required)] != required:
            raise PolicyError(f"{description} must start with #![{lint}(unsafe_code)]")
        del tokens[:len(required)]
    if "unsafe" in tokens or "unsafe_code" in tokens:
        raise PolicyError(f"{description} contains handwritten unsafe or an unsafe lint override")
    if any(left == "include" and right == "!" for left, right in zip(tokens, tokens[1:])):
        raise PolicyError(f"{description} uses unreviewed generated Rust source")


def verify_sources(policy: dict[str, Any], metadata: list[dict[str, Any]]) -> None:
    """Check the known Rust source trees and every Cargo-discovered local target."""
    roots = ("src", "tests", "crates/contextplay-plan/src", "crates/contextplay-plan/tests",
             "bindings/node/src", "bindings/python/src")
    paths = {file for directory in roots for file in (ROOT / directory).rglob("*.rs")}
    for data in metadata:
        for package in data["packages"]:
            if package["source"] is None:
                paths.update(Path(target["src_path"]) for target in package["targets"])
    guarded = policy["source_lints"]
    for file in sorted(paths | {ROOT / name for name in guarded}):
        relative = file.resolve().relative_to(ROOT).as_posix()
        verify_source(file.read_text(encoding="utf-8"), relative, guarded.get(relative))


def main() -> int:
    """Compare the default and all-feature graphs, or print one graph for review."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--describe", metavar="MANIFEST", help="Print the normalized graph of this manifest")
    parser.add_argument("--all-features", action="store_true", help="Describe the graph with all features enabled")
    args = parser.parse_args()
    policy = json.loads(CONTRACT.read_text(encoding="utf-8"))
    if policy["format"] != 1:
        raise PolicyError("unsupported Rust graph contract")
    if set(policy["projects"]) != set(MANIFESTS):
        raise PolicyError("the contract must cover the workspace and both native manifests")
    if args.describe:
        if args.describe not in policy["projects"]:
            parser.error(f"unknown manifest: {args.describe}")
        project = policy["projects"][args.describe]
        data = cargo_metadata(args.describe, args.all_features)
        print(json.dumps(normalize(data, project, policy), indent=2, sort_keys=True))
        return 0
    if args.all_features:
        parser.error("--all-features requires --describe")
    verify_pure(standalone_pure_dependencies(), set(policy["standalone_pure_packages"]))
    metadata = []
    for manifest in MANIFESTS:
        project = policy["projects"][manifest]
        for mode in ("default", "all_features"):
            data = cargo_metadata(manifest, mode == "all_features")
            metadata.append(data)
            graph = normalize(data, project, policy)
            verify_graph(manifest, mode, graph, project[mode])
        print(f"{manifest}: locked dependency direction and features verified")
    verify_sources(policy, metadata)
    print("Rust source unsafe boundaries verified")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        raise SystemExit(f"Rust graph policy: {error}") from error

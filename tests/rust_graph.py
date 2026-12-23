"""Exercise refusals against locked Cargo metadata and synthetic Rust source."""

from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import runpy
from typing import Any
import unittest

ROOT = Path(__file__).resolve().parents[1]
GATE = runpy.run_path(str(ROOT / "scripts/ci/rust_graph.py"))
POLICY = json.loads((ROOT / "contracts/rust-graph.json").read_text(encoding="utf-8"))
PolicyError = GATE["PolicyError"]
cargo_metadata = GATE["cargo_metadata"]
normalize = GATE["normalize"]
verify_graph = GATE["verify_graph"]
verify_source = GATE["verify_source"]

WORKSPACE = "Cargo.toml"
NODE = "bindings/node/Cargo.toml"


def package(data: dict[str, Any], name: str) -> dict[str, Any]:
    """Locate one fixture package by name."""
    return next(item for item in data["packages"] if item["name"] == name)


def node(data: dict[str, Any], name: str) -> dict[str, Any]:
    """Locate one resolved node by package name."""
    package_id = package(data, name)["id"]
    return next(item for item in data["resolve"]["nodes"] if item["id"] == package_id)


class RustGraphTests(unittest.TestCase):
    """Prove that individual graph and source changes fail closed."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.workspace = cargo_metadata(WORKSPACE, False)
        cls.native = cargo_metadata(NODE, False)

    def test_feature_activation_changes_contract(self) -> None:
        data = deepcopy(self.native)
        node(data, "napi")["features"].append("unexpected-feature")
        project = POLICY["projects"][NODE]
        graph = normalize(data, project, POLICY)
        with self.assertRaisesRegex(PolicyError, "resolved dependencies or features"):
            verify_graph(NODE, "default", graph, project["default"])

    def test_unused_feature_declaration_changes_contract(self) -> None:
        data = deepcopy(self.native)
        package(data, "contextplay-plan-node")["features"]["native-opt-in"] = ["napi/tokio_rt"]
        project = POLICY["projects"][NODE]
        graph = normalize(data, project, POLICY)
        with self.assertRaisesRegex(PolicyError, "resolved dependencies or features"):
            verify_graph(NODE, "default", graph, project["default"])

    def test_new_native_dependency(self) -> None:
        data = deepcopy(self.native)
        package(data, "contextplay-plan-node")["dependencies"].append({"name": "libloading"})
        with self.assertRaisesRegex(PolicyError, "direct dependencies changed.*libloading"):
            normalize(data, POLICY["projects"][NODE], POLICY)

    def test_pure_transitive_dependency(self) -> None:
        data = deepcopy(self.workspace)
        node(data, "serde")["deps"].append({"pkg": package(data, "mio")["id"]})
        with self.assertRaisesRegex(PolicyError, "denied pure planner dependencies.*mio"):
            normalize(data, POLICY["projects"][WORKSPACE], POLICY)

    def test_cycle(self) -> None:
        data = deepcopy(self.workspace)
        owner = package(data, "contextplay")["id"]
        node(data, "contextplay-plan")["deps"].append({"pkg": owner})
        with self.assertRaisesRegex(PolicyError, "dependency cycle"):
            normalize(data, POLICY["projects"][WORKSPACE], POLICY)

    def test_rust_floor(self) -> None:
        data = deepcopy(self.workspace)
        package(data, "serde")["rust_version"] = "1.100"
        with self.assertRaisesRegex(PolicyError, "above the supported Rust 1.89"):
            normalize(data, POLICY["projects"][WORKSPACE], POLICY)

    def test_unapproved_registry(self) -> None:
        data = deepcopy(self.workspace)
        package(data, "serde")["source"] = "git+https://example.invalid/serde"
        with self.assertRaisesRegex(PolicyError, "unapproved dependency source"):
            normalize(data, POLICY["projects"][WORKSPACE], POLICY)

    def test_forbid_is_required_for_pure_crates(self) -> None:
        with self.assertRaisesRegex(PolicyError, "must start with"):
            verify_source("#![deny(unsafe_code)]", "planner", "forbid")

    def test_local_unsafe_and_overrides(self) -> None:
        verify_source("#![deny(unsafe_code)]\nfn call() {}", "binding", "deny")
        for body in ("unsafe { call() }", "#[allow(unsafe_code)] fn call() {}",
                     "#[unsafe(no_mangle)] fn call() {}", 'include!("generated.rs");'):
            with self.subTest(body=body), self.assertRaisesRegex(PolicyError, "handwritten unsafe|generated Rust"):
                verify_source(f"#![deny(unsafe_code)]\n{body}", "binding", "deny")

    def test_comments_and_literals_are_ignored(self) -> None:
        verify_source(r"""
            //! unsafe in documentation
            #![forbid(unsafe_code)]
            /* /* nested unsafe */ unsafe */
            const DEMO: &str = r##"#\"unsafe"##;
            const ESCAPED: &str = "unsafe_code";
            const QUOTE: char = '\'';
        """, "planner", "forbid")


if __name__ == "__main__":
    unittest.main()

# Rust dependency boundaries

The service and its helper binaries depend on `contextplay-plan`. The planner is a pure Rust crate with no local crate dependencies. Its approved dependency closure supplies serialization, encoding, hashing and supporting compiler macros and target helpers. The separate Node and Python extension workspaces depend on the planner and their own native ABI libraries. Neither binding is a dependency of the service, the planner or the other binding.

```mermaid
flowchart TD
    Service[Service and CLI] --> Planner[Pure planner]
    Node[Node extension] --> Planner
    Python[Python extension] --> Planner
    Node --> NAPI[Node-API dependencies]
    Python --> PyO3[PyO3 dependencies]
```

[The contract](../contracts/rust-graph.json) records the approved workspace members, local manifests, direct dependencies, pure dependency closures and graph fingerprints. The [checker](../scripts/ci/rust_graph.py) reads each of the three lockfiles through Cargo metadata. It checks default features and all features. Cargo reports dependencies across all declared targets in that mode. The checker retains dependency aliases, kinds and target conditions while removing absolute paths and Cargo's opaque package IDs. It rejects cycles, additional local crates, unapproved registries, new native dependencies and changes to locked dependencies or features. A planner-only Cargo tree checks the tighter dependency set used when building the planner independently. The service-wide graph records additional packages activated by workspace feature unification. [Cargo metadata reference](https://doc.rust-lang.org/cargo/commands/cargo-metadata.html).

The planner library and executable, Python binding and restricted service binaries require `forbid(unsafe_code)`. The Node binding uses `deny(unsafe_code)` and its approved Node-API macro supplies generated ABI glue. The source check rejects handwritten `unsafe`, local `unsafe_code` overrides and `include!` source expansion in the owned Rust source trees and Cargo-discovered local targets. Compilation still checks the generated binding code. [Rust lint levels](https://doc.rust-lang.org/rustc/lints/levels.html).

## Run and review the gate

```sh
.venv/bin/python scripts/ci/rust_graph.py
.venv/bin/python tests/rust_graph.py
```

For an intentional dependency change, review the lockfile and compare the normalized graph with the base revision before updating the contract. The checker reports a new SHA-256 for each changed mode. Use the same description command from both revisions to inspect dependencies and features.

```sh
.venv/bin/python scripts/ci/rust_graph.py --describe Cargo.toml
.venv/bin/python scripts/ci/rust_graph.py --describe bindings/node/Cargo.toml --all-features
```

All four local packages declare Rust 1.89 as the minimum supported toolchain. Check compilation with the minimum toolchain after dependency updates. Install a supported Python interpreter for the PyO3 compile check. [Cargo minimum Rust version](https://doc.rust-lang.org/cargo/reference/rust-version.html).

```sh
cargo +1.89.0 check --locked --workspace --all-targets
cargo +1.89.0 check --locked --manifest-path bindings/node/Cargo.toml
PYO3_PYTHON="$PWD/.venv/bin/python" cargo +1.89.0 check --locked --manifest-path bindings/python/Cargo.toml
```

The planner manifest contributes to the saved-plan identity. After changing it, preview again before running an existing plan. Rebuild any signed distribution to capture the updated source digest.

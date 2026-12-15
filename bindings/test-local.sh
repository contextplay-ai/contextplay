#!/bin/sh
# Build and exercise the native ABI and subprocess transports for the pure planner.
set -eu
cd "$(dirname "$0")/.."
root=$(pwd -P)
target="$root/target/planner-bindings"
case "$(uname -s)" in
    Darwin) library_suffix=dylib ;;
    Linux) library_suffix=so ;;
    *) echo "This runner supports macOS and Linux." >&2; exit 1 ;;
esac

python=$(uv run --locked --quiet python -c 'import sys; print(sys.executable)')
CARGO_TARGET_DIR="$target/core" cargo build --locked -p contextplay-plan
CARGO_TARGET_DIR="$target/core" cargo test --locked -p contextplay-plan
PYO3_PYTHON="$python" CARGO_TARGET_DIR="$target/python" \
    cargo build --locked --manifest-path bindings/python/Cargo.toml
CARGO_TARGET_DIR="$target/node" cargo build --locked --manifest-path bindings/node/Cargo.toml
cp "$target/node/debug/libcontextplay_plan_node.$library_suffix" "$target/node/debug/contextplay_plan.node"

export CONTEXTPLAY_PLANNER_EXECUTABLE="$target/core/debug/contextplay-plan"
export CONTEXTPLAY_PLANNER_PYTHON_NATIVE="$target/python/debug/libcontextplay_plan_native.$library_suffix"
export CONTEXTPLAY_PLANNER_NODE_NATIVE="$target/node/debug/contextplay_plan.node"
uv run --locked pytest -q sdk/python/tests/test_planner.py sdk/python/tests/test_render_interop.py
npm test --prefix sdk/typescript

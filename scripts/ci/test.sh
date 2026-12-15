#!/usr/bin/env bash
# Use the same local test entry points as the full verification script.
set -euo pipefail
cd "$(dirname "$0")/../.."
unset CONTEXTPLAY_URL CONTEXTPLAY_TOKEN CONTEXTPLAY_CONFIG CONTEXTPLAY_OLLAMA_ENDPOINT
unset CONTEXTPLAY_PLANNER_PYTHON_NATIVE CONTEXTPLAY_PLANNER_NODE_NATIVE
export CONTEXTPLAY_DISPATCH_EXECUTABLE="$PWD/target/debug/contextplay-dispatch"
export CONTEXTPLAY_PLANNER_EXECUTABLE="$PWD/target/debug/contextplay-plan"

case "${1:-}" in
    core)
        .venv/bin/python scripts/ci/rust_graph.py
        .venv/bin/python tests/rust_graph.py
        .venv/bin/python tests/test_release_policy.py
        .venv/bin/python -m pytest -q tests/test_registry_release.py
        cargo fmt --all -- --check
        cargo clippy --locked --workspace --all-targets -- -D warnings
        cargo build --locked --workspace
        cargo test --locked --workspace
        .venv/bin/python -m pytest -q -rs
        .venv/bin/python -m examples.python.quickstart
        .venv/bin/python -m unittest examples.test_startup examples.test_evidence
        .venv/bin/python -m examples.check python langgraph
        npm test --prefix sdk/typescript
        node tests/cli.mjs
        node tests/platform-cli.mjs
        node tests/components.mjs
        node tests/governance.mjs --reviewer-revocation
        .venv/bin/python tests/kit-api.py --two-scope
        node tests/traces.mjs
        .venv/bin/python tests/replay.py
        node tests/observe.mjs
        .venv/bin/python tests/repository.py
        .venv/bin/python tests/diagrams.py
        ;;
    browser)
        cargo build --locked --workspace
        npm run build --prefix sdk/typescript
        CONTEXTPLAY_WEBKIT=1 scripts/test-web.sh
        CONTEXTPLAY_TEAM_BROWSER=1 node tests/team.mjs
        "${PLAYWRIGHT_PYTHON:?Set PLAYWRIGHT_PYTHON to a browser-enabled interpreter}" web/tests/federation_browser.py
        "$PLAYWRIGHT_PYTHON" tests/docs-site.py
        if [[ -n "${RUNNER_TEMP:-}" ]]; then
            "$PLAYWRIGHT_PYTHON" tests/diagram_browser.py "$RUNNER_TEMP/public"
        fi
        CONTEXTPLAY_GOVERNANCE_BROWSER=chromium node tests/governance.mjs
        CONTEXTPLAY_GOVERNANCE_BROWSER=webkit node tests/governance.mjs
        ;;
    clients)
        # Keep debug assertions, but optimize hashing and request processing
        # within the production clients' loopback deadlines on shared runners.
        CARGO_PROFILE_DEV_OPT_LEVEL=1 cargo build --locked --workspace
        npm run build --prefix sdk/typescript
        scripts/test-remote.sh
        ;;
    native)
        cargo build --locked --workspace
        bindings/test-local.sh
        scripts/test-packages.sh
        bash scripts/ci/native.sh
        bash scripts/ci/registries.sh
        ;;
    frameworks)
        bash scripts/ci/frameworks.sh
        ;;
    *)
        echo "Usage: $0 {core|browser|clients|native|frameworks}" >&2
        exit 2
        ;;
esac

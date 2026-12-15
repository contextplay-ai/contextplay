#!/usr/bin/env bash
# Local verification. All application and database mutations use disposable fixtures.
set -euo pipefail
cd "$(dirname "$0")/.."
unset CONTEXTPLAY_URL CONTEXTPLAY_TOKEN CONTEXTPLAY_CONFIG CONTEXTPLAY_OLLAMA_ENDPOINT
unset CONTEXTPLAY_PLANNER_PYTHON_NATIVE CONTEXTPLAY_PLANNER_NODE_NATIVE
export CONTEXTPLAY_DISPATCH_EXECUTABLE="$PWD/target/debug/contextplay-dispatch"
export CONTEXTPLAY_PLANNER_EXECUTABLE="$PWD/target/debug/contextplay-plan"

packages=false
native=false
compose=false
browser=false
remote=false
handoff=false
for option in "$@"; do
    case "$option" in
        --packages) packages=true ;;
        --native) native=true ;;
        --compose) compose=true ;;
        --browsers) browser=true ;;
        --remote) remote=true ;;
        --handoff) handoff=true ;;
        *) echo "Usage: scripts/verify.sh [--native] [--packages] [--compose] [--browsers] [--remote] [--handoff]" >&2; exit 2 ;;
    esac
done

.venv/bin/python scripts/ci/rust_graph.py
.venv/bin/python tests/rust_graph.py
.venv/bin/python tests/test_release_policy.py
.venv/bin/python -m pytest -q tests/test_registry_release.py
cargo build --locked --workspace
cargo test --locked --workspace
if "$remote"; then scripts/test-remote.sh; fi
.venv/bin/python -m pytest -q -rs
.venv/bin/python -m examples.python.quickstart
.venv/bin/python -m unittest examples.test_startup examples.test_evidence
.venv/bin/python -m examples.check python langgraph
npm test --prefix sdk/typescript
.venv/bin/python tests/worker-build.py
.venv/bin/python tests/worker-supply.py
.venv/bin/python tests/worker-admission.py
python3 tests/sidecar-faults.py
.venv/bin/python tests/kit-api.py
.venv/bin/python tests/kit-api.py --two-scope
.venv/bin/python tests/customer-worker.py
.venv/bin/python -I tests/customer.py
.venv/bin/python tests/repository.py
.venv/bin/python tests/diagrams.py
if .venv/bin/python -c 'import sys; sys.exit(not hasattr(sys, "monitoring"))'; then
    .venv/bin/python tests/replay.py
    node tests/observe.mjs
else
    echo "Standalone observation and replay require CPython 3.12+ (covered by CI)"
fi
node tests/cli.mjs
node tests/platform-cli.mjs
node tests/components.mjs
if "$browser"; then CONTEXTPLAY_COMPONENT_BROWSER=1 node tests/team-components.mjs
else node tests/team-components.mjs
fi
.venv/bin/python tests/render-host.py
node tests/dispatch.mjs
node tests/dispatch-platform.mjs
node tests/dispatch-postgres.mjs
node tests/dispatch-platform.mjs --postgres
node tests/dispatch-inventory.mjs
node tests/queue.mjs
node tests/autoscaling.mjs
node tests/collector.mjs
node tests/collector-lifecycle.mjs
node tests/registry-reads.mjs
node tests/placement.mjs
node tests/placement-recovery.mjs
node tests/placement-cli.mjs
node tests/queue-sli.mjs
node tests/distribution.mjs
node tests/objectives.mjs
node tests/study-pages.mjs
node tests/identity.mjs
node tests/governance.mjs
node tests/governance.mjs --reviewer-revocation
if "$browser"; then
    CONTEXTPLAY_GOVERNANCE_BROWSER=chromium node tests/governance.mjs
    CONTEXTPLAY_GOVERNANCE_BROWSER=webkit node tests/governance.mjs
fi
if "$browser"; then CONTEXTPLAY_BINDING_BROWSER=1 node tests/bindings.mjs
else node tests/bindings.mjs
fi
if "$browser"; then CONTEXTPLAY_ARCHIVE_BROWSER=1 node tests/bindings.mjs target/debug/contextplay --archives
else node tests/bindings.mjs target/debug/contextplay --archives
fi
node tests/retention.mjs
node tests/bindings.mjs target/debug/contextplay --retention
.venv/bin/python tests/team-continuity.py
.venv/bin/python tests/recovery-memory.py
node tests/governance-recovery.mjs
.venv/bin/python tests/verify-governance.py
.venv/bin/python tests/team-keys.py
node tests/envelope.mjs
node tests/traces.mjs
.venv/bin/python tests/parallel_pins.py
node tests/key-rotation.mjs
node tests/snapshots.mjs
if "$handoff"; then scripts/test-handoff.sh; fi
if "$packages"; then scripts/test-packages.sh; fi
if "$native"; then
    bindings/test-local.sh
    case "$(uname -s):$(uname -m)" in
        Darwin:arm64|Linux:x86_64) bash scripts/ci/native.sh ;;
        *) echo "Local binding checks passed. No native package target for this host." ;;
    esac
fi
if "$compose"; then
    .venv/bin/python deploy/test_deployment.py
    .venv/bin/python deploy/test_drill_api.py
    .venv/bin/python deploy/test_drill.py
fi
if "$browser"; then
    "${PLAYWRIGHT_PYTHON:-python3}" tests/docs-site.py
    CONTEXTPLAY_WEBKIT=1 scripts/test-web.sh
    CONTEXTPLAY_TEAM_BROWSER=1 node tests/team.mjs
    "${PLAYWRIGHT_PYTHON:-python3}" web/tests/federation_browser.py
else
    CONTEXTPLAY_TEAM_BROWSER=0 node tests/team.mjs
fi
echo "Completed requested local checks (native=$native, packages=$packages, compose=$compose, browsers=$browser, remote=$remote)"

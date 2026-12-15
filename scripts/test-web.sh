#!/usr/bin/env bash
# Run the real UI against temporary state. Never move a developer's local channel.
set -euo pipefail
cd "$(dirname "$0")/.."
scratch="$(mktemp -d)"
stop_contextplay_browser_server() {
    if [[ -n "${server_pid:-}" ]]; then
        kill "$server_pid" 2>/dev/null || true
        wait "$server_pid" 2>/dev/null || true
        unset server_pid
    fi
}
cleanup_contextplay_browser_test() {
    stop_contextplay_browser_server
    python3 -c 'import shutil, sys; shutil.rmtree(sys.argv[1])' "$scratch"
}
trap cleanup_contextplay_browser_test EXIT
unset CONTEXTPLAY_URL
start_contextplay_browser_server() {
    local workspace="$scratch/$1"
    local seed_invocation="$2"
    mkdir "$workspace"
    sed -e 's|database: .*|database: studio.sqlite3|' \
        -e "s|^seed_demo_invocation: .*|seed_demo_invocation: $seed_invocation|" \
        -e "s|research: workflows/|research: $PWD/workflows/|" \
        -e "s|web_dir: .*|web_dir: $PWD/web/dist|" \
        -e "s|executable: .*|executable: $PWD/.venv/bin/python|" \
        -e "s|pythonpath: .*|pythonpath: $PWD/sdk/python|" config.yaml >"$workspace/config.yaml"
    target/debug/contextplay --config "$workspace/config.yaml" serve --listen 127.0.0.1:0 2>"$workspace/service.log" &
    server_pid=$!
    for attempt in {1..100}; do
        if grep -q '^ContextPlay at ' "$workspace/service.log"; then break; fi
        sleep 0.1
    done
    CONTEXTPLAY_WEB_URL="$(sed -n 's/^ContextPlay at //p' "$workspace/service.log" | head -1)"
    if [[ -z "$CONTEXTPLAY_WEB_URL" ]]; then cat "$workspace/service.log" >&2; exit 1; fi
    export CONTEXTPLAY_WEB_URL
}

start_contextplay_browser_server seeded true
"${PLAYWRIGHT_PYTHON:-python3}" web/tests/browser.py
stop_contextplay_browser_server

engines=(chromium)
if [[ "${CONTEXTPLAY_WEBKIT:-}" == 1 ]]; then
    engines+=(webkit)
fi
for engine in "${engines[@]}"; do
    for first_scope in prompt workflow; do
        start_contextplay_browser_server "$engine-$first_scope" false
        "${PLAYWRIGHT_PYTHON:-python3}" web/tests/browser.py --empty-history "$engine" "$first_scope"
        stop_contextplay_browser_server
    done
done

# Keep component imports and competing branch edits apart from the Slides fixtures.
start_contextplay_browser_server components false
"${PLAYWRIGHT_PYTHON:-python3}" web/tests/component_browser.py
stop_contextplay_browser_server

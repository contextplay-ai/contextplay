#!/usr/bin/env bash
# Run every standalone application in two isolated, locked dependency sets.
set -euo pipefail
cd "$(dirname "$0")/../.."
unset CONTEXTPLAY_CONFIG CONTEXTPLAY_URL CONTEXTPLAY_TOKEN CONTEXTPLAY_OLLAMA_ENDPOINT
unset CONTEXTPLAY_PLANNER_PYTHON_NATIVE CONTEXTPLAY_PLANNER_NODE_NATIVE PYTHONPATH
export CONTEXTPLAY_PLANNER_EXECUTABLE="$PWD/target/debug/contextplay-plan"
export CREWAI_DISABLE_TELEMETRY=true CREWAI_TRACING_ENABLED=false OTEL_SDK_DISABLED=true
export LANGSMITH_TRACING=false LANGCHAIN_TRACING_V2=false
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cargo build --locked --workspace
uv build --wheel --require-hashes --build-constraints scripts/ci/wheel-build-requirements.txt --out-dir "$work"
for group in frameworks crew; do
    uv venv --python 3.13.12 "$work/$group"
    python="$work/$group/bin/python"
    uv pip sync --require-hashes --python "$python" "scripts/ci/$group.txt"
    uv pip install --no-deps --python "$python" "$work"/*.whl
    uv pip check --python "$python"
done
standard="$work/frameworks/bin/python"
crew="$work/crew/bin/python"
"$standard" -I -c 'import deepagents, google.adk, langchain, langgraph'
"$crew" -I -c 'import crewai.events'
"$standard" -I -m pytest -q -rs sdk/python/tests/test_integrations.py -k 'not crewai'
"$crew" -I -m pytest -q -rs sdk/python/tests/test_crewai_native.py sdk/python/tests/test_integrations.py -k crewai
"$standard" -m examples.check --http python langgraph langchain deepagents adk
"$crew" -m examples.check --http crewai
"$standard" -I tests/standalone.py --python "$standard" --crew-python "$crew"
"$standard" -I tests/replay.py --python "$standard" --crew-python "$crew"
node tests/observe.mjs "$standard" "$crew"

#!/usr/bin/env bash
# Verify the archives intended for the public registries. Never upload from CI.
set -euo pipefail
cd "$(dirname "$0")/../.."
unset CONTEXTPLAY_URL CONTEXTPLAY_TOKEN CONTEXTPLAY_CONFIG CONTEXTPLAY_OLLAMA_ENDPOINT
if [[ $# -gt 1 || ( $# -eq 1 && ( -e "$1" || -L "$1" ) ) ]]; then
    echo "Usage: $0 [NEW_OUTPUT_DIRECTORY]" >&2
    exit 2
fi
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
uv build --require-hashes --build-constraints scripts/ci/wheel-build-requirements.txt --out-dir "$scratch"
.venv/bin/python -I tests/python-distribution.py "$scratch"
npm run build --prefix sdk/typescript
npm pack ./sdk/typescript --ignore-scripts --pack-destination "$scratch" --silent
.venv/bin/python -I tests/npm-distribution.py "$scratch"/*.tgz
.venv/bin/python -I tests/crates-package.py --output "$scratch"
node tests/cli-init.mjs
if [[ $# -eq 1 ]]; then
    mv "$scratch" "$1"
fi

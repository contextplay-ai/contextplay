#!/usr/bin/env bash
# Keep the native build frontend out of application and SDK installations.
set -euo pipefail
cd "$(dirname "$0")/../.."
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
uv venv --python "$PWD/.venv/bin/python" "$work/tools"
export CONTEXTPLAY_NATIVE_PYTHON="$work/tools/bin/python"
uv pip sync --require-hashes --python "$CONTEXTPLAY_NATIVE_PYTHON" scripts/ci/native.txt
bindings/package.sh "${1:-$work/artifacts}"

#!/usr/bin/env bash
# Build an unsigned artifact set from a checked-out source revision.
set -euo pipefail
if [[ $# != 1 || -e "$1" || -L "$1" ]]; then
    echo "Usage: $0 NEW_OUTPUT_DIRECTORY" >&2
    exit 2
fi
output_parent=$(cd "$(dirname "$1")" && pwd -P)
output="$output_parent/$(basename "$1")"
scratch=$(mktemp -d "$output_parent/.contextplay-package.XXXXXXXX")
trap 'rm -rf "$scratch"' EXIT
cd "$(dirname "$0")/../.."

cargo build --locked --release --workspace --bins
stage="$scratch/contextplay"
packages="$scratch/packages"
mkdir -p "$stage/bin" "$stage/web" "$packages"
for binary in contextplay contextplay-customer contextplay-dispatch contextplay-plan contextplay-sidecar; do
    install -m 0755 "target/release/$binary" "$stage/bin/$binary"
done
cp LICENSE NOTICE config.yaml team.example.yaml uv.lock "$stage/"
cp -R web/dist "$stage/web/"
cp -R workflows "$stage/"
"$stage/bin/contextplay" --help >/dev/null
platform="$(uname -s | tr '[:upper:]' '[:lower:]')-$(uname -m)"
tar -C "$scratch" -czf "$packages/contextplay-$platform.tar.gz" contextplay

uv build --wheel --require-hashes --build-constraints scripts/ci/wheel-build-requirements.txt --out-dir "$scratch/wheel"
mv "$scratch/wheel"/contextplay-*.whl "$packages/"
uv export --locked --no-header --no-dev --extra worker --no-emit-project --format requirements-txt \
    --output-file "$packages/python-requirements.txt" >/dev/null
npm run build --prefix sdk/typescript
npm pack ./sdk/typescript --ignore-scripts --pack-destination "$packages" --silent
export GOPROXY=off GOTOOLCHAIN=local GOWORK=off
.venv/bin/python scripts/package-clients.py --output "$packages"
.venv/bin/python scripts/package-clients.py --check --output "$packages"
bash scripts/ci/native.sh "$packages"
.venv/bin/python scripts/ci/compatibility.py "$packages"
.venv/bin/python scripts/ci/compatibility.py "$packages" --check
(
    cd "$packages"
    # Hash an explicit artifact set and verify it before making anything available.
    shasum -a 256 -- contextplay-*.tar.gz ./*.whl ./*.tgz python-requirements.txt \
        contextplay-go.zip contextplay-jvm.jar client-compatibility.json release-compatibility.json > SHA256SUMS
    shasum -a 256 -c SHA256SUMS
)
# Install exactly the archived application and wheel in disposable state.
mkdir "$scratch/installed"
tar -xzf "$packages/contextplay-$platform.tar.gz" -C "$scratch/installed"
uv export --locked --no-dev --no-emit-project --format requirements-txt \
    --output-file "$scratch/base.txt" >/dev/null
cp tests/arm-parity.{py,mjs} sdk/fixtures/slides.json "$scratch/installed/contextplay/"
uv venv --python "$PWD/.venv/bin/python" "$scratch/installed/contextplay/.venv"
(
    cd "$scratch/installed/contextplay"
    unset PYTHONPATH NODE_PATH CONTEXTPLAY_URL CONTEXTPLAY_TOKEN CONTEXTPLAY_CONFIG CONTEXTPLAY_OLLAMA_ENDPOINT
    npm install --offline --ignore-scripts --no-audit --no-fund --no-package-lock --prefix "$PWD" "$packages"/contextplay-[0-9]*.tgz
    uv pip sync --require-hashes --python .venv/bin/python "$scratch/base.txt"
    uv pip install --no-deps --python .venv/bin/python "$packages"/contextplay-[0-9]*.whl
    uv pip check --python .venv/bin/python
    .venv/bin/python -I arm-parity.py
    uv pip sync --require-hashes --python .venv/bin/python "$packages/python-requirements.txt"
    uv pip install --no-deps --python .venv/bin/python "$packages"/*.whl
    uv pip check --python .venv/bin/python
    bin/contextplay replay > ../prompt.json
    bin/contextplay replay --mode workflow --compare > ../workflow.json
    bin/contextplay platform show > ../research.json
    .venv/bin/python -I - <<'PYTHON'
import json
from pathlib import Path

prompt = json.loads(Path("../prompt.json").read_text())["candidate"]
workflow = json.loads(Path("../workflow.json").read_text())["candidate"]
assert prompt["trace"] == ["title"]
assert workflow["trace"] == ["outline", "title", "layout"]
assert prompt["calls"][0]["request"] == workflow["calls"][1]["request"]
assert prompt["counts"]["write"] == workflow["counts"]["write"] == 0
PYTHON
)
mv "$packages" "$output"

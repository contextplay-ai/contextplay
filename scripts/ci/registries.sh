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
version=$(.venv/bin/python -I -c 'import tomllib; from pathlib import Path; print(tomllib.loads(Path("pyproject.toml").read_text())["project"]["version"])')
if [[ ! "$version" =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]]; then
    echo "Expected a stable release version" >&2
    exit 2
fi
stage="$scratch/public"
mkdir "$stage"
mv "$scratch"/contextplay-"$version".{crate,tgz,tar.gz} \
   "$scratch"/contextplay-plan-"$version".crate \
   "$scratch"/contextplay-"$version"-py3-none-any.whl "$stage/"
# Exercise the same exact-inventory and crate checks as the release workflow.
printf '{"action":"published","release":{"tag_name":"v%s","draft":false,"prerelease":false,"id":1}}\n' \
    "$version" > "$scratch/rehearsal-event.json"
GITHUB_EVENT_PATH="$scratch/rehearsal-event.json" GITHUB_REPOSITORY=contextplay-ai/contextplay \
    GITHUB_SHA="$(git rev-parse HEAD)" \
    .venv/bin/python -I scripts/ci/release_artifacts.py seal "$stage" "$version"
rm "$stage/release.json"
if [[ $# -eq 1 ]]; then
    mv "$stage" "$1"
fi

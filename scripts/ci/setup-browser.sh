#!/usr/bin/env bash
# Keep Playwright out of the application's locked Python environment.
set -euo pipefail
browser_env="${RUNNER_TEMP:?}/contextplay-browser"
uv venv --python "$PWD/.venv/bin/python" "$browser_env"
uv pip sync --require-hashes --python "$browser_env/bin/python" scripts/ci/browser-requirements.txt
"$browser_env/bin/python" -m playwright install --with-deps chromium webkit
printf 'PLAYWRIGHT_PYTHON=%s\n' "$browser_env/bin/python" >> "${GITHUB_ENV:?}"

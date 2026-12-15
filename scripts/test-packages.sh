#!/usr/bin/env bash
# Verify the ordinary Python wheel and Node package away from the source checkout.
set -euo pipefail
cd "$(dirname "$0")/.."
scratch=$(mktemp -d /tmp/contextplay-packages.XXXXXXXX)
trap 'rm -rf "$scratch"' EXIT
unset PYTHONPATH NODE_PATH CONTEXTPLAY_URL CONTEXTPLAY_TOKEN
cargo build --locked -p contextplay-plan
cargo build --locked --bin contextplay-sidecar
uv build --wheel --out-dir "$scratch"
uv export --locked --no-dev --no-emit-project --format requirements-txt -o "$scratch/requirements.txt" >/dev/null
uv venv --python "$PWD/.venv/bin/python" "$scratch/env"
uv pip sync --require-hashes --python "$scratch/env/bin/python" "$scratch/requirements.txt"
npm run build --prefix sdk/typescript
npm pack ./sdk/typescript --pack-destination "$scratch" --silent
.venv/bin/python -I tests/package-release.py "$scratch"
uv pip install --no-deps --python "$scratch/env/bin/python" "$scratch/verified"/*.whl
export CONTEXTPLAY_PLANNER_EXECUTABLE="$scratch/verified/contextplay-plan"
cp tests/arm-parity.{py,mjs} tests/push-socket.{py,mjs} tests/sidecar-node.mjs tests/sidecar-clients.py sdk/fixtures/{planner,slides,renderer}.json "$scratch/"
cd "$scratch"
npm install --offline --ignore-scripts --no-audit --no-fund --prefix "$scratch" ./verified/*.tgz
env/bin/python -I arm-parity.py
env/bin/python -I sidecar-clients.py
env/bin/python -I push-socket.py
node push-socket.mjs

env/bin/python -I - <<'PY'
import json
import os
from pathlib import Path

from importlib.util import find_spec
from importlib.metadata import metadata
import contextplay

# This clean host exercises the SDK with no framework dependency.
assert all(find_spec(name) is None for name in ("langgraph", "langchain", "crewai", "deepagents", "google"))
assert {"worker", "langgraph", "langchain", "adk", "crewai", "deepagents"} <= set(
    metadata("contextplay").get_all("Provides-Extra")
)
from contextplay import Edit, Experiment, ManifestCache, Scope, SigningTrust, render
import asyncio

try:
    asyncio.run(ManifestCache.from_snapshot(Scope("test", "studio"), SigningTrust(1, {}),
                                            "missing", "", "invalid"))
except ValueError as error:
    assert "digest" in str(error)
else:
    raise AssertionError("invalid checkpoint accepted")
from contextplay.dispatch import DispatchLedger
from contextplay.planner import plan_decision
from contextplay.render import scripted, digest
from contextplay.renderer import render_registered

assert Path(contextplay.__file__).resolve().is_relative_to(Path("env").resolve())
fixture = json.loads(Path("slides.json").read_text())
app = Experiment(fixture["release"], render, scripted, lambda entry, invoke: invoke("title", entry))
arm = app.run("prompt", Edit("title", "instruction", fixture["candidate"]["title"]["instruction"]),
              snapshot=fixture["invocation"])["candidate"]
assert arm["revision"] == fixture["candidate_revision"]
assert arm["calls"][0]["request"] == fixture["candidate_request"]
for case in json.loads(Path("planner.json").read_text()):
    payload = case["raw"].encode() if "raw" in case else case["input"]
    assert plan_decision(payload, executable=Path(os.environ["CONTEXTPLAY_PLANNER_EXECUTABLE"])) == case["expected"]
suite = json.loads(Path("renderer.json").read_text())
for case in suite["cases"]:
    base = suite["base"]
    document = {**base, **{k: case[k] for k in ("provider", "tool_choice") if k in case},
                "context": {**base["context"], **case["context"]}}
    report = render_registered(document, executable=Path(os.environ["CONTEXTPLAY_PLANNER_EXECUTABLE"]))
    assert report.get("code") == case["code"]
    if not case["code"]:
        assert digest(report) == case["report_sha256"]
PY

node --input-type=module <<'JS'
import { deepStrictEqual, equal } from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { Experiment, ManifestCache, SigningTrust, render, digest } from '@contextplay/sdk';
import { rejects } from 'node:assert/strict';
await rejects(ManifestCache.fromSnapshot({tenant:"test",project:"studio",channel:"production"},
    new SigningTrust(1,{}),"missing","","invalid"),/digest/);
import { DispatchLedger } from '@contextplay/sdk/dispatch';
equal(typeof DispatchLedger, 'function');
import { planDecisionSync } from '@contextplay/sdk/planner';
const fixture = JSON.parse(readFileSync('slides.json'));
const lab = new Experiment(fixture.release, render, () => 'Keyboard shortcuts for beginners',
    (entry, invoke) => invoke('title',entry));
const edit = { step: 'title', field: 'instruction', value: fixture.candidate.title.instruction };
const { candidate } = lab.run('prompt', edit, { snapshot: fixture.invocation });
equal(candidate.revision, fixture.candidate_revision);
deepStrictEqual(candidate.calls[0].request, fixture.candidate_request);
for (const entry of JSON.parse(readFileSync('planner.json'))) {
    const payload = entry.raw === undefined ? entry.input : Buffer.from(entry.raw);
    deepStrictEqual(planDecisionSync(payload, process.env.CONTEXTPLAY_PLANNER_EXECUTABLE), entry.expected);
}
import { renderRegisteredSync } from '@contextplay/sdk/renderer';
const {base,cases} = JSON.parse(readFileSync('renderer.json'));
for (const {context,provider=base.provider,tool_choice=base.tool_choice,code,report_sha256} of cases) {
    const report = renderRegisteredSync({...base,provider,tool_choice,context:{...base.context,...context}},
        process.env.CONTEXTPLAY_PLANNER_EXECUTABLE);
    equal(report.code ?? null,code);
    if (!code) equal(digest(report),report_sha256);
}
JS
echo "Installed wheel and npm package passed rendering and planner conformance"

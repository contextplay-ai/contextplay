#!/usr/bin/env bash
# Verify the exact, reviewed revision of the independent engineering examples.
set -euo pipefail
cd "$(dirname "$0")/.."
root=$PWD
python="$root/.venv/bin/python"
work=$(mktemp -d /tmp/contextplay-handoff.XXXXXXXX)
cleanup() {
  if [[ -e "$work/dbdata/postmaster.pid" ]]; then
    pg_ctl -D "$work/dbdata" -m fast -w stop >/dev/null || return 1
  fi
  rm -rf "$work"
}
trap cleanup EXIT
"$python" - "$work" <<'PY'
import hashlib
import json
import re
import sys
import zipfile
from pathlib import Path

import yaml

kit = Path("references/ContextPlay-Engineering-Kit.zip")
if hashlib.sha256(kit.read_bytes()).hexdigest() != "5a0a2a9ca5748ea995285972fed761b2ec791b9b04726b286ea8d152d5ffbe54":
    sys.exit("Review the changed engineering kit before running it.")
with zipfile.ZipFile(kit) as archive:
    entries = {name.removeprefix("ContextPlay/"): archive.read(name) for name in archive.namelist()}
checksums = dict(line.split("  ", 1)[::-1] for line in entries.pop("SHA256SUMS").decode().splitlines())
if checksums != {name: hashlib.sha256(raw).hexdigest() for name, raw in entries.items()}:
    sys.exit("Engineering kit inventory mismatch")
catalog = yaml.safe_load(Path("contracts/kit-v1.yaml").read_text())
if catalog["source_sha256"] != hashlib.sha256(kit.read_bytes()).hexdigest():
    sys.exit("Public kit provenance does not match the reviewed archive")
openapi = json.loads(entries["contracts/openapi.json"])
prefix = "/v1/projects/{project}/"
operations = {}
for path, methods in openapi["paths"].items():
    if not path.startswith(prefix):
        sys.exit("Unexpected kit operation scope")
    for method, details in methods.items():
        name = details["operationId"]
        status, = (int(key) for key in details["responses"] if key.startswith("2"))
        operations["reference" + name[0].upper() + name[1:]] = [method.upper(), path[len(prefix):], status]
if list(catalog["operations"].items()) != list(operations.items()):
    sys.exit("Public kit operations disagree with the reviewed archive")
schemas = json.loads(Path("contracts/kit-v1.schemas.json").read_text())
if schemas != openapi["components"]["schemas"]:
    sys.exit("Public kit schemas disagree with the reviewed archive")

source = Path("references/ContextPlay-Codex-Handoff.md").read_bytes()
if hashlib.sha256(source).hexdigest() != "537f8f2304b1f9583a6b77757b1c242fa1bb420f57c67e4f2cabe9dae6dfc292":
    sys.exit("Handoff changed. Review the new samples before running them.")
appendix = source.decode().split("# Engineering reference appendix\n", 1)[1]
samples = re.findall(r"^## ([\w./-]+)\n\n````\w+\n(.*?)^````$", appendix, re.M | re.S)
if len(samples) != 19:
    sys.exit(f"Unexpected file count {len(samples)}")
for relative, body in samples:
    path = Path(relative)
    if path.is_absolute() or ".." in path.parts:
        sys.exit("Unsafe sample path")
    output = Path(sys.argv[1]) / path
    output.parent.mkdir(parents=True, exist_ok=True)
    if entries[relative].rstrip(b"\n") != body.encode().rstrip(b"\n"):
        sys.exit(f"Kit and appendix disagree on {relative}")
    with output.open("xb") as handle:
        handle.write(entries[relative])
PY
cd "$work"
unset PYTHONPATH PGHOSTADDR PGSERVICE PGOPTIONS
"$python" -m unittest discover -s reference -v
"$python" -m unittest discover -s tests -v
node reference/parity.ts
cargo test --offline --manifest-path rust/contextplay-plan/Cargo.toml
initdb -D "$work/dbdata" -A trust -E UTF8 --locale=C -U kit_owner >/dev/null
pg_ctl -D "$work/dbdata" -o "-k $work -h ''" -l "$work/server.log" -w start >/dev/null
psql -X -v ON_ERROR_STOP=1 -h "$work" -U kit_owner -d postgres -f db/control.sql -f "$root/tests/handoff-rls.sql"

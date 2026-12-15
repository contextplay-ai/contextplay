"""Build the offline Go module, Java 25 JAR and their local compatibility record."""

from __future__ import annotations

import argparse
from hashlib import sha256
import json
import logging
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile, ZipInfo

import yaml

ROOT = Path(__file__).resolve().parents[1]
OUTPUTS = ("contextplay-go.zip", "contextplay-jvm.jar", "client-compatibility.json")


def digest(path: Path) -> str:
    """Identify a local artifact by its exact bytes."""
    return sha256(path.read_bytes()).hexdigest()


def bundle(path: Path, entries: dict[str, bytes]) -> None:
    """Use stable ZIP metadata independent of checkout times and permissions."""
    with ZipFile(path, "w") as archive:
        for name, content in entries.items():
            item = ZipInfo(name)
            item.create_system = 3
            item.external_attr = 0o100644 << 16
            archive.writestr(item, content)
    with ZipFile(path) as archive:
        if archive.namelist() != list(entries) or any(archive.read(k) != v for k, v in entries.items()):
            raise ValueError("Client package did not round-trip")


def build(stage: Path) -> None:
    """Check generated transports and assemble only the reviewed public source sets."""
    subprocess.run([sys.executable, "scripts/generate-clients.py", "--check"], cwd=ROOT, check=True)
    go = ROOT / "sdk/go-client"
    public = ["go.mod", "README.md", "client.go", "kit_channel.go", "operations_gen.go", "observe.go", "stream.go"]
    notices = {name: (ROOT / name).read_bytes() for name in ("LICENSE", "NOTICE")}
    module = {f"go-client/{name}": (go / name).read_bytes() for name in public}
    module.update({f"go-client/{name}": data for name, data in notices.items()})
    bundle(stage / OUTPUTS[0], module)
    java = ROOT / "sdk/jvm-client/src/main/java/ai/contextplay"
    classes = stage / "classes"
    sources = [java / name for name in ("Client.java", "Operations.java", "Response.java", "ObservationRecorder.java")]
    subprocess.run(["javac", "--release", "25", "-encoding", "UTF-8", "-proc:none", "-Xlint:all",
                    "-Werror", "-d", str(classes), *map(str, sources)], check=True)
    contents = {"META-INF/MANIFEST.MF": b"Manifest-Version: 1.0\r\nAutomatic-Module-Name: ai.contextplay\r\n\r\n"}
    contents.update({f"META-INF/{name}": data for name, data in notices.items()})
    for file in sorted(classes.rglob("*.class")):
        contents[file.relative_to(classes).as_posix()] = file.read_bytes()
    bundle(stage / OUTPUTS[1], contents)
    catalog = ROOT / "contracts/remote.yaml"
    profile = yaml.safe_load(catalog.read_bytes())
    kit_catalog = ROOT / "contracts/kit-v1.yaml"
    kit = yaml.safe_load(kit_catalog.read_bytes())
    artifacts = {}
    for filename, language, minimum in [(OUTPUTS[0], "go", "1.22"), (OUTPUTS[1], "jvm", "25")]:
        artifacts[filename] = {"runtime": language, "minimum_version": minimum, "sha256": digest(stage / filename),
                               "observation_format": 1, "metadata_only": True, "automatic_capture": False,
                               "local_replay": False, "local_execution": False}
    document = {"format": 1, "scope": "unsigned local client build", "artifacts": artifacts,
                "catalog_version": profile["version"], "catalog_sha256": digest(catalog),
                "required": profile["required"], "service_methods": list(profile["operations"]),
                "kit_profile": "kit-v1", "kit_sha256": kit["source_sha256"],
                "kit_catalog_sha256": digest(kit_catalog),
                "manual_callbacks": ["graph", "agent", "task", "tool", "model", "provider"],
                "provider_stream": {"mode": "pull", "sequence_start": 1, "final_marker": "required",
                                    "terminal_summary": True, "payload_capture": False,
                                    "maximum_reported_chunks": 1_000_000_000},
                "maximum_batch_events": 128, "maximum_batch_bytes": 262144}
    (stage / OUTPUTS[2]).write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def main() -> None:
    """Publish a local artifact set with its manifest last, or compare an existing set."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--check", action="store_true", help="Rebuild for byte comparison without publishing")
    args = parser.parse_args()
    if not args.check:
        args.output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=args.output) as temporary:
        stage = Path(temporary)
        build(stage)
        for name in OUTPUTS:
            destination = args.output / name
            if args.check:
                if not destination.is_file() or destination.is_symlink() or digest(stage / name) != digest(destination):
                    raise SystemExit(f"Client package mismatch in {name}")
            else:
                (stage / name).replace(destination)
    logging.info("Client compatibility record and two artifacts %s", "verified" if args.check else "built")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    main()

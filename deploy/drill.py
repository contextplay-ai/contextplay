"""Build and recover two disposable, loopback-only ContextPlay installations."""

from __future__ import annotations

import argparse
import base64
from contextlib import ExitStack
from datetime import datetime, timezone
import hashlib
import http.client
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from typing import Any
from uuid import uuid4

from prepare import initialize, secret_file

DEPLOY = Path(__file__).resolve().parent
ROOT = DEPLOY.parent
STAGES = {"api": "application", "runner": "application", "db": "database",
          "backup": "backup", "gateway": "gateway"}
PYTHON = "/opt/contextplay/.venv/bin/python"
LOG = logging.getLogger(__name__)
SUMMARY = {"format": 1, "run_id": "summary-drill", "path": "slides/title", "step": "title",
           "turn": 1, "attempt": 1, "status": "complete", "fidelity": "metadata",
           "boundary": "client_request"}


def capture_digest(body: bytes) -> str:
    """Require one complete metadata event and fingerprint every field, including its stored ID."""
    events = json.loads(body)
    if not isinstance(events, list) or len(events) != 1 or not isinstance(events[0], dict):
        raise ValueError("Expected a single stored call")
    call = events[0]
    if not call.get("id") or any(type(call.get(k)) is not type(v) or call[k] != v for k, v in SUMMARY.items()):
        raise ValueError("Stored call does not match the test input")
    return hashlib.sha256(json.dumps(call, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def check_fresh(original: dict[str, Any], fresh: dict[str, Any]) -> None:
    """Require independent new executions on the same worker, release and title edit."""
    before, after = original["research"], fresh["research"]
    if original["release"] != fresh["release"] or any(
        before[key] != after[key] for key in ("version", "worker_sha256")
    ):
        raise RuntimeError("Worker, research version or release changed after restore")
    for field in ("id", "report_id"):
        identities = {row[field] for batch in (original, fresh)
                      for row in (batch["research"], batch["jobs"]["prompt"], batch["jobs"]["workflow"])}
        if len(identities) != 6:
            raise RuntimeError("Recovered execution reused a job or report identity")
    for name in ("prompt", "workflow"):
        old, new = original["jobs"][name], fresh["jobs"][name]
        if any(old[key] != new[key] for key in ("candidate_revision", "title_request_sha256")):
            raise RuntimeError("Replayed job did not independently reproduce the title request")


def docker(*args: str, data: str | None = None, refusal: str | None = None,
           timeout: int = 150, env: dict[str, str] | None = None) -> str:
    """Run a bounded CLI operation. Never print generated credentials or service logs."""
    proc = subprocess.run(["docker", *args], input=data, cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=timeout)
    if refusal is not None:
        if not proc.returncode or refusal not in proc.stderr:
            raise RuntimeError(f"Expected refusal containing {refusal}")
    elif proc.returncode:
        raise RuntimeError(f"Docker {args[0]} failed with exit {proc.returncode}: "
                           + re.sub(r"[A-Za-z0-9+/=_-]{40,}", "[redacted]", proc.stderr[-750:]))
    return proc.stdout.strip()


def local_engine() -> str:
    """Reject remote daemons. All state mounts refer to a disposable local folder."""
    endpoint = os.environ.get("DOCKER_HOST")
    if not endpoint or os.environ.get("DOCKER_CONTEXT"):
        endpoint = docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
    if not endpoint.startswith("unix:///"):
        raise ValueError("Choose a local Docker Unix socket")
    engine = docker("version", "--format", "{{.Server.Os}}/{{.Server.Arch}}/{{.Server.Version}}")
    if not engine.startswith("linux/") or int(engine.split("/")[-1].split(".")[0]) < 28:
        raise RuntimeError("The drill requires Linux Docker Engine 28 or newer")
    return engine


def images(prefix: str, cleanup: ExitStack) -> dict[str, str]:
    """Build each stage under a fresh tag and remove only these tags on exit."""
    tags = {}
    for stage in sorted(set(STAGES.values())):
        tag = f"{prefix}:{stage}"
        LOG.info("Building %s", stage)
        docker("build", "-f", "deploy/Dockerfile", "--target", stage, "-t", tag, ".", timeout=1800)
        cleanup.callback(docker, "image", "rm", tag)
        tags[stage] = tag
    return tags


def seal(tag: str, state: Path) -> None:
    """Generate a disposable attestation and test both missing and modified envelopes."""
    seed = base64.b64encode(secrets.token_bytes(32)).decode("ascii") + "\n"
    run = ["run", "--rm", "--pull", "never", "--read-only", "--network", "none",
           "--cap-drop", "ALL", "--entrypoint", PYTHON]
    key = docker(*run, "-i", tag, "build-key.py", data=seed)
    signed = docker(*run, "-i", tag, "attest-worker.py", "--expires-at", str(int(time.time()) + 3600),
                    data=seed)
    secret_file(state / "seals/worker-public-key", key)
    verify = [*run, "-e", "CONTEXTPLAY_WORKER_PUBLIC_KEY=" + key]
    docker(*verify, tag, "check-build.py", refusal="FileNotFoundError")
    bad = json.loads(signed)
    bad["payload"]["expires_at"] += 1
    secret_file(state / "seals/bad.json", json.dumps(bad))
    secret_file(state / "seals/worker.json", signed)
    for name, reason in (("bad.json", "InvalidSignature"), ("worker.json", None)):
        docker(*verify, "-v", f"{state}/seals/{name}:/run/seals/worker.json:ro", tag,
               "check-build.py", refusal=reason)


def storage(cleanup: ExitStack, tag: str, name: str) -> None:
    """Seed a private maintenance volume from the image's UID 10001 directory."""
    docker("volume", "create", name)
    cleanup.callback(docker, "volume", "rm", name)
    docker("run", "--rm", "--network", "none", "--read-only", "--pull", "never", "--cap-drop", "ALL",
           "-v", f"{name}:/var/lib/contextplay", "--entrypoint", "test", tag,
           "-w", "/var/lib/contextplay")


class Stack:
    """An isolated Compose project with new database, objects, credentials and socket."""

    def __init__(self, base: Path, name: str, tags: dict[str, str], split: bool) -> None:
        self.state = base / name
        initialize(self.state)
        stages = dict(STAGES)
        files = ["-f", str(DEPLOY / "compose.yaml")]
        if split:
            subprocess.run([sys.executable, str(DEPLOY / "prepare-collector.py"), str(self.state)], check=True)
            stages["collector"] = "application"
            files.extend(["-f", str(DEPLOY / "compose.collector.yaml")])
        overlay = self.state / "images.json"
        overlay.write_text(json.dumps({"services": {
            service: {"image": tags[stage], "restart": "no"} for service, stage in stages.items()
        }}))
        self.command = ["compose", "--env-file", os.devnull, "-p", name, *files, "-f", str(overlay)]
        self.env = {k: v for k, v in os.environ.items() if k in {
            "PATH", "HOME", "DOCKER_CONFIG", "DOCKER_HOST", "DOCKER_CONTEXT", "TMPDIR",
        }}
        self.env.update(CONTEXTPLAY_STATE=str(self.state), CONTEXTPLAY_PORT="0")
        self.services = [k for k in stages if k not in ("backup", "db")]

    def run(self, *args: str, refusal: str | None = None) -> str:
        """Select only this project and the temporary credentials for this boot."""
        return docker(*self.command, *args, env=self.env, refusal=refusal)

    def start(self, *services: str) -> None:
        """Wait for image startup checks and fail if the runner has exited."""
        self.run("up", "--wait", "--wait-timeout", "90", "--no-build", "--pull", "never", *services)
        for name in services:
            ident = self.run("ps", "--status", "running", "-q", name)
            config = json.loads(docker("inspect", "--format", "{{json .HostConfig}}", ident))
            if not config["ReadonlyRootfs"] or "ALL" not in config["CapDrop"]:
                raise RuntimeError(f"Missing runtime restrictions for {name}")
            if name in ("db", "runner") and config["NetworkMode"] != "none":
                raise RuntimeError(f"Unexpected network for {name}")
            if name in ("api", "collector"):
                network = docker("network", "inspect", "--format", "{{.Internal}}", config["NetworkMode"])
                if network != "true":
                    raise RuntimeError("Unexpected application network")
            if name in ("api", "collector", "db", "runner"):
                routes = self.run("exec", "-T", name, "cat", "/proc/net/route")
                if not routes.startswith("Iface") or any(
                    line.split()[1] == "00000000" for line in routes.splitlines()[1:] if line.strip()
                ):
                    raise RuntimeError(f"Unexpected IPv4 default route for {name}")
        if "gateway" in services:
            self.wait_for_studio()

    def wait_for_studio(self) -> None:
        """Wait for the loopback gateway to serve the packaged browser, without credentials."""
        port = int(self.url().rsplit(":", 1)[1])
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            try:
                connection.request("GET", "/slides.html")
                response = connection.getresponse()
                if response.status == 200 and b"ContextPlay" in response.read(65536):
                    return
            except (OSError, http.client.HTTPException):
                pass
            finally:
                connection.close()
            time.sleep(0.25)
        raise RuntimeError("The gateway did not serve Slides Studio")

    def url(self) -> str:
        """Discover the randomly assigned, loopback-only gateway port."""
        address = self.run("port", "gateway", "8080")
        if not re.fullmatch(r"127\.0\.0\.1:[1-9][0-9]{0,4}", address):
            raise RuntimeError("Unexpected gateway listener")
        return "http://" + address

    def down(self) -> None:
        """Remove the current random project, including its own database volumes."""
        self.run("--profile", "maintenance", "down", "--volumes", "--timeout", "8")

    def intake(self, *, read: bool = False, outage: bool = False) -> str | None:
        """Send one synthetic call summary through the gateway and check it after restore."""
        conn = http.client.HTTPConnection("127.0.0.1", int(self.url().rsplit(":", 1)[1]), timeout=15)
        token = (self.state / "secrets/CONTEXTPLAY_AUTHOR_TOKEN").read_text().strip()
        headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
        route = "/v1/projects/studio/"
        try:
            if read:
                conn.request("GET", route + "runs/summary-drill/calls", headers=headers)
            else:
                headers["Idempotency-Key"] = "collector-drill"
                if outage:
                    headers["Idempotency-Key"] = "collector-stopped"
                conn.request("POST", route + "events:batch",
                             json.dumps({"events": [{"id": "drill", "invocation": SUMMARY}]}), headers)
            response = conn.getresponse()
            body = response.read(65536)
            if outage:
                if response.status not in (502, 504):
                    raise RuntimeError("Gateway did not isolate the collector outage")
                return str(response.status)
            if response.status != 200:
                raise RuntimeError(f"Collector read={read} failed with HTTP {response.status}")
            return capture_digest(body) if read else None
        finally:
            conn.close()


def backup_and_restore(source: Stack, target: Stack, prefix: str, base: Path) -> str:
    """Restore verified artifacts only after refusing an incorrect deletion digest."""
    authority = str(uuid4())
    deletion_key = base / f"{prefix}-key"
    secret_file(deletion_key, base64.b64encode(secrets.token_bytes(32)).decode("ascii"))
    run = ["run", "--rm", "--no-deps", "--pull", "never", "-T"]
    backup = ["--authority", authority, "--backup", "/archive/run"]
    checkpoint = ["--checkpoint", "/deletion/current.json"]
    key = ["-v", f"{deletion_key}:/run/secrets/deletion_key:ro"]
    source.run(*run, "-v", f"{prefix}data:/archive", "backup", "snapshot", *backup)
    digest = source.run(*run, *key, "-v", f"{prefix}anchor:/deletion", "backup", "checkpoint",
                        "--authority", authority, *checkpoint)
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise RuntimeError("Missing independent checkpoint digest")
    # Retire all original writers before creating the recovery installation.
    source.run("stop", "db")
    target.start("db")
    tenant_key = target.state / "secrets/CONTEXTPLAY_SANDBOX_KEY"
    restore = [*run, *key, "-v", f"{prefix}anchor:/deletion:ro", "-v", f"{prefix}data:/archive:ro",
               "-v", f"{tenant_key}:/run/secrets/CONTEXTPLAY_SANDBOX_KEY:ro", "backup", "restore",
               *backup, *checkpoint, "--team", "/run/contextplay/team.yaml", "--expected-checkpoint-digest"]
    altered = ("1" if digest[0] == "0" else "0") + digest[1:]
    target.run(*restore, altered, refusal="Deletion checkpoint digest mismatch")
    target.run(*restore, digest)
    return digest


def drill(base: Path, tags: dict[str, str], split: bool) -> dict[str, Any]:
    """Recover a project into separate volumes with fresh passwords and membership tokens."""
    from drill_api import exercise, verify_restored

    prefix = "cpdrill" + secrets.token_hex(9)
    with ExitStack() as cleanup:
        storage(cleanup, tags["backup"], prefix + "data")
        storage(cleanup, tags["backup"], prefix + "anchor")
        source = Stack(base, prefix + "src", tags, split)
        target = Stack(base, prefix + "dst", tags, split)
        seal(tags["application"], source.state)
        for name in ("seals/worker.json", "seals/worker-public-key", "secrets/CONTEXTPLAY_SANDBOX_KEY",
                     "secrets/CONTEXTPLAY_SIGNING_KEY", "secrets/backup_key"):
            (target.state / name).unlink(missing_ok=True)
            shutil.copy2(source.state / name, target.state / name)
        cleanup.callback(source.down)
        cleanup.callback(target.down)
        LOG.info("Starting %s pilot on an empty volume", "split" if split else "default")
        source.start("db", *source.services)
        evidence = exercise(source.url(), source.state)
        source.intake()
        captured = source.intake(read=True)
        outage_status = None
        if split:
            source.run("stop", "collector")
            outage_status = source.intake(outage=True)
            if source.intake(read=True) != captured:
                raise RuntimeError("Capture reads changed while intake was down")
        source.run("stop", *source.services)
        LOG.info("Writers stopped, testing backup and independent checkpoint")
        digest = backup_and_restore(source, target, prefix, base)
        target.start(*target.services)
        verify_restored(target.url(), target.state, evidence)
        if target.intake(read=True) != captured:
            raise RuntimeError("Recovered call differs from the original")
        LOG.info("Recovered calls and jobs matched, checking new jobs on restored storage")
        fresh = exercise(target.url(), target.state)
        check_fresh(evidence, fresh)
        return {"profile": "split" if split else "default", "checkpoint_sha256": digest,
                "no_default_ipv4_route": ["db", "runner", "api"] + (["collector"] if split else []),
                "collector_outage_status": outage_status,
                "rejected_wrong_checkpoint": True, "refused_missing_and_tampered_seals": True,
                "verified_restored_jobs": True, "capture_sha256": captured,
                "collector_outage_readback": "passed" if split else "not applicable",
                "original": evidence, "after_restore": fresh}


def main() -> None:
    """Build disposable tags for the selected profile and print only the measured report."""
    logging.basicConfig(level=logging.INFO)
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--profile", choices=("default", "split", "both"), default="both")
    args = cli.parse_args()
    engine = local_engine()
    profiles = [False, True] if args.profile == "both" else [args.profile == "split"]
    with TemporaryDirectory(prefix="cp-recovery-") as tmp, ExitStack() as cleanup:
        tags = images("cpdrill" + secrets.token_hex(9), cleanup)
        digests = {name: docker("image", "inspect", "--format", "{{.Id}}", tag)
                   for name, tag in tags.items()}
        rows = [drill(Path(tmp).resolve(), tags, split) for split in profiles]
    json.dump({"completed_utc": datetime.now(timezone.utc).isoformat(), "engine": engine,
               "compose": docker("compose", "version", "--short"), "image_ids": digests,
               "source": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(), "results": rows},
              sys.stdout, indent=2)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()

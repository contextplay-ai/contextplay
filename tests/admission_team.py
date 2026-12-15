"""Exercise signed job admission with an offline, disposable team registry."""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import secrets
import select
import shlex
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import httpx
import yaml
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from contextplay.platform import PlatformScope, verify_platform_attestation

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "target/debug/contextplay"
FLOW = "platform/workflows/research"
LOG = logging.getLogger(__name__)


def exercise_team(work: Path, cfg: Path, env: dict[str, str], identity: str) -> None:
    """Prove live enqueue revocation and build identity enforcement at claim."""
    tools: dict[str, Path] = {}
    for name in ("initdb", "pg_ctl", "psql"):
        tool = shutil.which(name, path=os.environ["PATH"])
        assert tool is not None, f"PostgreSQL tool {name} is required"
        tools[name] = Path(tool).absolute()

    team = work / "team.yaml"
    settings = yaml.safe_load((ROOT / "team.example.yaml").read_bytes())
    settings["objects"] = str(work / "team-objects")
    team.write_text(yaml.safe_dump(settings))
    unsigned = work / "unsigned.yaml"
    config = yaml.safe_load(cfg.read_bytes())
    for key in ("admission", "attestation", "verify_key_env"):
        del config["worker"][key]
    unsigned.write_text(yaml.safe_dump(config))
    team_env = {**env, "LC_ALL": "C"}
    for variable in ("CONTEXTPLAY_SIGNING_KEY", "CONTEXTPLAY_SANDBOX_KEY",
                     "CONTEXTPLAY_AUTHOR_TOKEN", "CONTEXTPLAY_REVIEWER_TOKEN"):
        team_env[variable] = base64.b64encode(secrets.token_bytes(32)).decode("ascii")

    def run(*args: str | Path) -> str:
        """Run a local fixture command with bounded execution and captured diagnostics."""
        result = subprocess.run(args, cwd=work, env=team_env, text=True,
                                capture_output=True, timeout=90)
        assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
        return result.stdout

    # PostgreSQL Unix-socket paths are short even if the signed fixture path is long.
    with TemporaryDirectory(prefix="cp-adm-", dir="/tmp") as temp:
        cluster = Path(temp) / "db"
        team_env["CONTEXTPLAY_DB_URL"] = f"host={temp} user=contextplay dbname=postgres"
        run(tools["initdb"], "-D", cluster, "-U", "contextplay",
            "-A", "trust", "--no-locale", "-E", "UTF8")
        options = shlex.join(["-k", temp, "-c", "listen_addresses=", "-c", "shared_buffers=16MB"])
        try:
            run(tools["pg_ctl"], "-D", cluster, "-l", Path(temp) / "postgres.log",
                "-o", options, "-w", "start")
            exercise_jobs(work, cfg, unsigned, team, team_env, identity, tools["psql"])
        finally:
            if (cluster / "postmaster.pid").exists():
                run(tools["pg_ctl"], "-D", cluster, "-m", "immediate", "-w", "stop")
    LOG.info("Team worker admission verified across live enqueue revocation, unsigned claims, and signed execution.")


def exercise_jobs(work: Path, cfg: Path, unsigned: Path, team: Path,
                  env: dict[str, str], identity: str, psql: Path) -> None:
    """Run API and worker assertions against the same temporary database."""
    marker = work / "started"
    marker.unlink(missing_ok=True)
    revocations = work / "revocations.yaml"
    command = [CLI, "--config", cfg, "serve", "--team", team, "--listen", "127.0.0.1:0"]
    with subprocess.Popen(command, stderr=subprocess.PIPE, env=env, cwd=work) as server:
        try:
            assert server.stderr is not None
            startup = b""
            endpoint = None
            deadline = time.monotonic() + 20
            while endpoint is None and select.select([server.stderr], [], [],
                                                     max(0, deadline - time.monotonic()))[0]:
                chunk = os.read(server.stderr.fileno(), 4096)
                if not chunk:
                    break
                startup += chunk
                endpoint = re.search(rb"ContextPlay at (http://127\.0\.0\.1:\d+)\r?\n", startup)
            assert endpoint is not None, startup.decode(errors="replace")
            headers = {"Authorization": "Bearer " + env["CONTEXTPLAY_AUTHOR_TOKEN"]}
            with httpx.Client(base_url=endpoint[1].decode() + "/v1/projects/studio/", headers=headers,
                              trust_env=False, timeout=90) as client:
                def request(path: str, data: dict[str, Any] | None = None,
                            status: int | None = None) -> dict[str, Any]:
                    """Make one job request with the isolated team's author credentials."""
                    response = client.get(path) if data is None else client.post(
                        path, json=data, headers={"Idempotency-Key": str(uuid.uuid4())})
                    result = response.json()
                    if status is not None:
                        assert response.status_code == status, (path, response.status_code, result)
                    else:
                        assert response.is_success, (path, response.status_code, result)
                    return result

                def claim(path: Path) -> None:
                    """Have a fresh process with the supplied worker policy claim one job."""
                    worker = subprocess.run(
                        [CLI, "--config", path, "worker", "--team", team, "--once"],
                        cwd=work, env=env, text=True, capture_output=True, timeout=90)
                    assert worker.returncode == 0, (worker.stdout, worker.stderr)

                baseline = request(FLOW)["default_version"]
                plan = request(FLOW + "/plans", {"candidate": baseline, "scope": "workflow",
                                                "input": {"query": "battery storage"}})
                run = {"operation": "runs", "request": {"plan": plan["id"]}}
                marker.unlink(missing_ok=True)
                revocations.write_text(json.dumps({"revoked_builds": [identity]}))
                rejected = client.post(FLOW + "/jobs", json=run,
                                       headers={"Idempotency-Key": str(uuid.uuid4())})
                assert rejected.is_error and rejected.json()["code"] == "WORKER_UNTRUSTED", rejected.text
                queued_count = subprocess.check_output(
                    [psql, "-XqAt", "-v", "ON_ERROR_STOP=1", env["CONTEXTPLAY_DB_URL"],
                     "-c", "SELECT count(*) FROM cp_jobs"], cwd=work, env=env, timeout=15, text=True)
                assert queued_count.strip() == "0" and not marker.exists()
                revocations.write_text("revoked_builds: []")

                datasets = {}
                for split, query in (("development", "battery storage"), ("selection", "solar panels"),
                                     ("holdout", "heat pumps")):
                    datasets[split] = request(FLOW + "/datasets", {
                        "name": f"synthetic-{split}", "split": split,
                        "cases": [{"id": split, "group": split, "input": {"query": query},
                                   "checks": [{"path": "/report", "contains": query}]}],
                    })["id"]
                study_input = {
                    "baseline": baseline, "scope": "workflow", "dataset": datasets["development"],
                    "selection": datasets["selection"], "holdout": datasets["holdout"],
                    "max_calls": 160, "repeats": 2,
                    "dimensions": [{"path": "/analysis/analyze/system_prompt",
                                    "values": ["Separate observations from assumptions."]}],
                    "objectives": [{"metric": "quality", "direction": "maximize"}],
                }
                study = request(FLOW + "/jobs", {"operation": "optimize", "request": study_input}, 202)
                marker.unlink(missing_ok=True)
                claim(unsigned)
                failed = request(f"jobs/{study['id']}")
                assert failed["state"] == "failed" and failed["result"]["code"] == "INVALID_JOB", failed
                assert failed["attempt"] == 1 and failed["study_pages"] == 0 and not marker.exists(), failed

                queued = request(FLOW + "/jobs", run, 202)
                marker.unlink(missing_ok=True)
                claim(cfg)
                succeeded = request(f"jobs/{queued['id']}")
                assert succeeded["state"] == "complete" and succeeded["attempt"] == 1, succeeded
                assert succeeded["result"]["candidate"]["counts"]["model"] == plan["estimated_calls"]
                assert marker.exists() and not (work / "unsafe-startup").exists()
                # A signed receipt must expire with the inner claim, even when the
                # team would normally issue a longer-lived authorization.
                result = request(FLOW + "/optimize", study_input)
                public = Ed25519PrivateKey.from_private_bytes(
                    base64.b64decode(env["CONTEXTPLAY_SIGNING_KEY"])).public_key()
                scope = PlatformScope("sandbox", "studio", "research", "production", plan["workflow_digest"])
                claims = verify_platform_attestation(result, scope, public, kinds=("optimize",))
                expiry = plan["worker_admission"]["expires_at"]
                assert result["worker_admission"] == plan["worker_admission"]
                assert claims["expires_at"] == result["evidence"]["claim"]["expires_at"] == expiry
                message = dict(result=result["attestation"], key=base64.b64encode(
                    public.public_bytes_raw()).decode(), digest=scope.workflow_digest)
                subprocess.run(["node", "--input-type=module", "-e", """
import {readFileSync} from "node:fs";
import {verifyPlatformAttestation} from "./sdk/typescript/dist/index.js";
const {result, key, digest} = JSON.parse(readFileSync(0,"utf8"));
verifyPlatformAttestation(result, {tenant:"sandbox",project:"studio",workflow:"research",
  environment:"production",workflowDigest:digest}, key, {kinds:["optimize"]});
"""], input=json.dumps(message), cwd=ROOT, env={"PATH": env["PATH"]},
                               text=True, check=True, timeout=10)
                LOG.info("Both SDKs verified signed study evidence capped by the worker review.")
        finally:
            revocations.write_text("revoked_builds: []")
            server.terminate()
            server.wait(timeout=10)

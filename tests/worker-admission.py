"""Exercise two signed worker paths and revocation on one long-lived Rust service."""

from __future__ import annotations

import base64
import json
import logging
import os
import shutil
import subprocess
import sys
import sysconfig
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from admission_team import exercise_team

import httpx
import rfc8785
import yaml
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "target/debug/contextplay"
PLATFORM = "platform/workflows/research"
DENIED = "WORKER_UNTRUSTED"
LOG = logging.getLogger(__name__)


def exercise(work: Path) -> None:
    """Stage disposable dependency, interpreter and workflow evidence."""
    package = work / "sdk/contextplay"
    site = work / "site"
    forbidden = work / "unsafe-startup"
    blocked = work / "block"
    started = work / "started"
    for source, target in [(ROOT / "sdk/python/contextplay", package),
                           (Path(sysconfig.get_path("purelib")), site)]:
        shutil.copytree(source, target, ignore=shutil.ignore_patterns("__pycache__"))
    # A harmless import probe in the signed fixture makes revocation deterministic.
    with (package / "__init__.py").open("a") as stream:
        stream.write(f"""
import pathlib, time
pathlib.Path({str(started)!r}).touch()
while pathlib.Path({str(blocked)!r}).exists():
    time.sleep(0.025)
""")
    sentinel = f"import pathlib; pathlib.Path({str(forbidden)!r}).touch()\n"
    (site / "probe.pth").write_text(sentinel)
    (package.parent / "pydantic.py").write_text(sentinel)
    lock = work / "uv.lock"
    shutil.copyfile(ROOT / "uv.lock", lock)
    revocations = work / "revocations.yaml"
    revocations.write_text("revoked_builds: []")
    cfg = work / "config.yaml"
    settings = yaml.safe_load((ROOT / "config.yaml").read_bytes())
    settings.update(seed_demo_invocation=False, web_dir=str(ROOT / "web/dist"))
    settings["worker"].update(
        pythonpath="sdk", executable=sys.executable, attestation="build.json",
        verify_key_env="TEST_BUILD_KEY", admission=dict(
            site_packages="site", lockfile=lock.name, review="review.json",
            review_key_env="TEST_REVIEW_KEY", revocations=revocations.name))
    settings["platform"]["workflows"] = {"research": str(ROOT / "workflows/research.yaml")}
    settings["platform"]["rollout"]["pin_seconds"] = 7200
    settings["platform"]["plan_ttl_seconds"] = 7200
    cfg.write_text(yaml.safe_dump(settings))
    build_key, review_key = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
    env = {"PATH": os.environ["PATH"]}
    for name, key in [("TEST_BUILD_KEY", build_key), ("TEST_REVIEW_KEY", review_key)]:
        env[name] = base64.b64encode(key.public_key().public_bytes_raw()).decode()

    def operator(action: str, key: Ed25519PrivateKey | None, *options: str) -> bytes:
        return subprocess.check_output(
            [sys.executable, ROOT / "scripts/worker_supply.py", action, "--config", cfg, *options],
            env=env, cwd=work, timeout=45,
            input=base64.b64encode(key.private_bytes_raw()) if key else b"")

    now = int(time.time())
    review_expiry = now + 3600
    (work / "build.json").write_bytes(operator(
        "build", build_key, "--builder", "ci", "--expires-at", str(now + 7200),
        "--source-revision", "a" * 64))
    identity = operator("digest", None).decode().strip()
    scan = work / "scan.json"
    scan.write_text(json.dumps(dict(build_sha256=identity, scanner="fixture", scanned_at=now,
                                    critical=0, high=0)))
    review = work / "review.json"
    approved = operator("review", review_key, "--expires-at", str(review_expiry), "--scan", str(scan))
    review.write_bytes(approved)
    command = [CLI, "--config", cfg, "serve", "--listen", "127.0.0.1:0"]
    with subprocess.Popen(command, stderr=subprocess.PIPE, text=True, env=env, cwd=work) as server:
        try:
            assert server.stderr is not None
            line = server.stderr.readline().strip()
            assert line.startswith("ContextPlay at http://127.0.0.1:"), line
            with httpx.Client(base_url=line.split()[-1] + "/v1/projects/studio/",
                              trust_env=False, timeout=90) as client:
                def request(path: str, data: dict[str, Any] | None = None,
                            error: str | None = None) -> dict[str, Any]:
                    response = client.get(path) if data is None else client.post(
                        path, json=data, headers={"Idempotency-Key": str(uuid.uuid4())})
                    result = response.json()
                    if error:
                        assert response.is_error and result.get("code") == error, (path, result)
                    else:
                        assert response.is_success, (path, result)
                    return result

                release = request("channel")
                slides = dict(scope="workflow", instruction="Write a short title.")
                prompt = dict(scope="prompt", instruction=slides["instruction"],
                              inputs=dict(topic="solar power", audience="developers"))
                assert request("experiments", prompt)["candidate"]["counts"]["model"] == 1
                assert not started.exists()
                report = request("experiments", slides)
                assert report["candidate"]["counts"]["model"] >= 2
                assert report["plan"]["worker_admission"]["build_sha256"] == identity
                assert started.exists() and not forbidden.exists()
                base = request(PLATFORM)["default_version"]
                plan = request(PLATFORM + "/plans", dict(candidate=base, scope="workflow",
                                                         input=dict(query="battery storage")))
                assert plan["worker_admission"] == report["plan"]["worker_admission"]
                assert plan["expires_at"] == review_expiry
                assert plan["worker_admission"]["digest"] == plan["worker_digest"]
                run = dict(plan=plan["id"])
                success = request(PLATFORM + "/runs", run)
                assert success["candidate"]["counts"]["model"] == 8
                resolution = dict(environment="production")
                pin = request(PLATFORM + "/resolve", resolution)
                assert pin["expires_at"] == review_expiry
                old = dict(**resolution, pin_id=pin["pin_id"])
                started.unlink(missing_ok=True)
                dependency = site / "pydantic/__init__.py"
                for path in [dependency, lock]:
                    original = path.read_bytes()
                    path.write_bytes(original + b"\n")
                    request("experiments", slides, DENIED)
                    request(PLATFORM + "/runs", run, DENIED)
                    request(PLATFORM + "/resolve", old, DENIED)
                    path.write_bytes(original)
                for key, value in [("high", 1), ("scanned_at", now - 8 * 86400),
                                   ("entries", ["unapproved", "contextplay.runtime.worker"]),
                                   ("expires_at", review_expiry + 5)]:
                    # The last mutation is a *valid* replacement, requiring an explicit restart.
                    payload = json.loads(approved)["payload"]
                    payload[key] = value
                    signature = base64.b64encode(review_key.sign(rfc8785.dumps(payload))).decode()
                    review.write_text(json.dumps(dict(payload=payload, signature=signature)))
                    request(PLATFORM + "/resolve", resolution, DENIED)
                review.write_bytes(approved.replace(b'{"payload":', b'{"payload":{},"payload":'))
                request(PLATFORM + "/resolve", old, DENIED)
                review.write_bytes(approved)
                revocations.write_text("revoked_builds: [invalid]")
                request(PLATFORM + "/resolve", old, DENIED)
                revocations.write_text("revoked_builds: []")
                assert not started.exists()
                assert request(PLATFORM + "/resolve", old)["version"] == base
                before = request("experiments")
                blocked.touch()
                with ThreadPoolExecutor(max_workers=1) as pool:
                    pending = pool.submit(request, "experiments", slides, DENIED)
                    try:
                        deadline = time.monotonic() + 45
                        while not started.exists() and not pending.done() and time.monotonic() < deadline:
                            time.sleep(0.025)
                        assert started.exists() and not pending.done()
                        revocations.write_text(json.dumps(dict(revoked_builds=[identity])))
                    finally:
                        blocked.unlink(missing_ok=True)
                    pending.result(timeout=60)
                assert request("experiments") == before
                request(PLATFORM + "/resolve", old, DENIED)
                request(PLATFORM + "/resolve", resolution, DENIED)
                request(PLATFORM + "/runs", run, DENIED)
                request("experiments", slides, DENIED)
                assert request("experiments", prompt)["candidate"]["counts"]["model"] == 1
                assert request("channel") == release and not forbidden.exists()
        finally:
            blocked.unlink(missing_ok=True)
            server.terminate()
            server.wait(timeout=10)
    rejected = subprocess.run([CLI, "--config", cfg, "replay", "--mode", "workflow"], env=env,
                              text=True, cwd=work, capture_output=True, timeout=30)
    assert rejected.returncode and DENIED in rejected.stderr, rejected.stderr
    revocations.write_text("revoked_builds: []")
    exercise_team(work, cfg, env, identity)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    with TemporaryDirectory() as scratch:
        exercise(Path(scratch))
    LOG.info("Worker admission verified across dispatch, leased pins and in-flight revocation.")

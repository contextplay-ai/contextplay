"""Exercise metered slide scopes in both orders with synthetic data on local Ollama."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from base64 import b64encode
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import httpx
import yaml
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from contextplay.local import Profile
from contextplay.render import digest

ROOT = Path(__file__).resolve().parents[1]
KEY = "CONTEXTPLAY_RECONCILE_PUBLIC_KEY"


def verify_installation(profile: Profile) -> None:
    """Refuse unavailable or cloud-routed tags before loading a model."""
    with httpx.Client(timeout=5, trust_env=False, follow_redirects=False) as client:
        response = client.get(profile.endpoint.removesuffix("/chat") + "/tags")
        response.raise_for_status()
        installed = response.json()["models"]
    if not any(m.get("name") == profile.model and not m.get("remote_host")
               and not m.get("remote_model") and m.get("size", 0) > 0 for m in installed):
        raise ValueError("the synthetic slide model must be installed locally")


def exercise(directory: Path, profile: Profile, order: tuple[str, str]) -> dict[str, Any]:
    """Use a fresh ledger, temporary verifier and independent client process for each action."""
    authority = ROOT / "target/debug/contextplay-dispatch"
    settings = directory / "campaign.yaml"
    configuration = directory / "local.yaml"
    (directory / "receipts").mkdir(mode=0o700)
    policy = yaml.safe_load((ROOT / "sdk/dispatch.example.yaml").read_text())
    if (policy["model"], policy["endpoint"]) != (profile.model, profile.endpoint):
        raise ValueError("campaign and model profile disagree")
    policy["max_calls"] = 3
    settings.write_text(yaml.safe_dump(policy))
    settings.chmod(0o600)
    configuration.write_text(yaml.safe_dump({
        **profile.model_dump(), "dispatch": {"executable": str(authority), "config": str(settings)},
    }))
    public = Ed25519PrivateKey.generate().public_key().public_bytes_raw()
    env = {KEY: b64encode(public).decode(), "PYTHONDONTWRITEBYTECODE": "1"}

    def ledger(op: str) -> dict[str, Any]:
        result = subprocess.run(
            [authority, "--config", settings], input=json.dumps({"op": op}), text=True,
            capture_output=True, env=env, timeout=10, check=True,
        )
        return json.loads(result.stdout)

    def execute(scope: str, *, duplicate: bool = False) -> dict[str, Any]:
        child = subprocess.run(
            [sys.executable, "-m", "contextplay.local", "--config", configuration,
             scope, "--run-id", f"check-{scope}"],
            text=True, env=env, capture_output=True, timeout=profile.timeout_seconds + 12,
        )
        result = json.loads(child.stdout)
        if duplicate:
            if child.returncode != 2 or result.get("code") != "DISPATCH_BLOCKED":
                raise ValueError("duplicate visit was not blocked")
        elif child.returncode or result["status"] != "completed":
            raise ValueError(f"local dispatch failed with {result.get('code')}")
        return result

    ledger("init")
    reports = {scope: execute(scope) for scope in order}
    prompt, workflow = reports["prompt"], reports["workflow"]
    for field in ("effective", "release"):
        if prompt[field] != workflow[field]:
            raise ValueError("scope changed draft or release")
    if prompt["release"] == prompt["effective"]:
        raise ValueError("the example requires an edited candidate")
    execute(order[0], duplicate=True)
    snapshot = ledger("status")
    attempts, totals = snapshot["attempts"], snapshot["totals"]
    if len(attempts) != 3 or totals["pending_units"] or totals["reserved_units"]:
        raise ValueError("unsettled or unexpected provider attempts")
    for scope in order:
        calls = reports[scope]["candidate"]["calls"]
        steps = ["title"] if scope == "prompt" else ["outline", "title"]
        rows = [row for row in attempts if row["run_id"] == f"check-{scope}"]
        if [call["step"] for call in calls] != steps or [row["step"] for row in rows] != steps:
            raise ValueError("unexpected scope execution")
        for row, call in zip(rows, calls, strict=True):
            if row["state"] != "completed" or row["request_digest"] != digest(call["request"]):
                raise ValueError("the settled request does not match the client record")
    units = sum(row["input_tokens"] * policy["input_units_per_token"]
                + row["output_tokens"] * policy["output_units_per_token"] for row in attempts)
    if units != totals["consumed_units"] or units <= 0:
        raise ValueError("provider usage did not settle at the configured rates")
    title = workflow["candidate"]["result"]
    if title["layout"] != ("single line" if len(title["title"]) <= profile.layout_limit else "wrap"):
        raise ValueError("unexpected consumer decision")
    return {
        "first": order[0], "calls": len(attempts), "tokens": totals["consumed_tokens"],
        "synthetic_units": units, "layout": title["layout"],
        "same_title_request": prompt["candidate"]["calls"][0]["request"]
        == workflow["candidate"]["calls"][1]["request"],
        "checks": {scope: reports[scope]["candidate"]["checks"] for scope in order},
    }


def main() -> int:
    """Require explicit loopback opt-in and emit only aggregate results."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", action="store_true", required=True, help="run six synthetic local inferences")
    parser.parse_args()
    profile = Profile.model_validate(yaml.safe_load((ROOT / "sdk/ollama.yaml").read_text()))
    verify_installation(profile)
    for order in (("prompt", "workflow"), ("workflow", "prompt")):
        with TemporaryDirectory(prefix="contextplay-local-") as directory:
            sys.stdout.write(json.dumps(exercise(Path(directory), profile, order)) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

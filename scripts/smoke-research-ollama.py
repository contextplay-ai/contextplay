#!/usr/bin/env python3
"""Exercise one registered research prompt against an installed loopback model."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import yaml

ORIGIN = "http://127.0.0.1:11434"
MODEL = "qwen2.5:0.5b"
MANIFEST = Path(__file__).resolve().parents[1] / "workflows" / "research.yaml"


def require_installed_model() -> None:
    """Check the numeric-loopback model inventory before issuing any inference."""
    try:
        with httpx.Client(timeout=3, trust_env=False, follow_redirects=False) as client:
            result = client.get(f"{ORIGIN}/api/tags")
            result.raise_for_status()
            inventory = result.json()
    except (httpx.HTTPError, ValueError):
        raise ValueError("Ollama is unavailable at 127.0.0.1:11434") from None
    models = inventory.get("models") if isinstance(inventory, dict) else None
    if not isinstance(models, list) or not any(
        isinstance(entry, dict) and MODEL in (entry.get("name"), entry.get("model"))
        for entry in models
    ):
        raise ValueError(f"the approved local model {MODEL} is not installed")


def run() -> dict[str, Any]:
    """Execute a single local prompt through the actual registered worker entry point."""
    manifest = yaml.safe_load(MANIFEST.read_text())
    profile = manifest["models"]["local"]
    if profile["provider"] != "ollama" or profile["name"] != MODEL:
        raise ValueError("the research manifest no longer declares the approved model profile")
    require_installed_model()
    job = {
        "op": "execute", "workflow": manifest, "scope": "prompt", "target": "research", "call": "gather",
        "input": {"query": "battery storage"}, "allow_ollama": True,
        "context": {"research": {"gather": {
            "system_prompt": "Answer in one short sentence.",
            "user_prompt": "What is one benefit of battery storage?",
            "tools": [], "model": {"id": "local", "max_output_tokens": 96},
        }}},
    }
    process = subprocess.run(
        [sys.executable, "-m", "contextplay.runtime.worker"], input=json.dumps(job), text=True,
        env={"CONTEXTPLAY_OLLAMA_ENDPOINT": f"{ORIGIN}/api/chat", "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True, check=True, timeout=45,
    )
    envelope = json.loads(process.stdout)
    if not envelope.get("ok"):
        raise ValueError(f"registered worker rejected the smoke: {envelope.get('code', 'UNKNOWN')}")
    report = envelope["result"]
    calls = report["calls"]
    counts = report["counts"]
    if (len(calls) != 1 or counts != {"model": 1, "tool": 0, "fixture_read": 0, "write": 0}
        or report["effects"] or calls[0]["agent"] != "research" or calls[0]["call"] != "gather"
        or calls[0]["request"]["requested_model"] != MODEL
        or calls[0]["response"]["observed_model"] != MODEL
        or calls[0]["response"]["usage"]["source"] != "provider"
        or not isinstance(report["output"], str) or not report["output"].strip()):
        raise ValueError("local inference did not satisfy the registered prompt smoke contract")
    return {"status": "passed", "workflow": manifest["id"], "scope": "prompt", "model": MODEL,
            "counts": counts, "usage": calls[0]["response"]["usage"]}


def main() -> int:
    """Require explicit operator opt-in and print the check result as JSON."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", action="store_true", help="authorize one synthetic local model call")
    if not parser.parse_args().run:
        parser.error("pass --run to authorize the local model call")
    try:
        sys.stdout.write(json.dumps(run(), sort_keys=True) + "\n")
    except (KeyError, TypeError, ValueError, subprocess.SubprocessError) as error:
        sys.stderr.write(f"Local smoke failed: {error}\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

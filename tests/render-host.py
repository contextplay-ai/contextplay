"""Exercise registered workflow rendering proofs through a disposable worker."""

from __future__ import annotations

import json
import logging
import os
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
Document = dict[str, Any]


def worker(mode: str) -> None:
    """Run the real worker and corrupt one kind of evidence before admission."""
    job = json.load(sys.stdin)
    raw = subprocess.run([sys.executable, *sys.argv[1:]], input=json.dumps(job),
                         text=True, capture_output=True, check=True, timeout=20).stdout
    envelope = json.loads(raw)
    result = envelope["result"]
    if job["op"] == "validate" and mode == "discovery":
        result["agents"][0]["calls"][0]["context"]["system_prompt"] = "different base"
    if job["op"] == "plan":
        rows = result["requests"]
        if mode == "preview_missing":
            rows.pop()
        elif mode == "preview_binding":
            rows[0]["call"] = "synthesize"
        elif mode == "preview_reads":
            rows[0]["provenance"]["reads"] = []
    if job["op"] == "batch":
        arm = result["results"][-1]["result"]
        if mode == "compact_digest":
            arm["preview"]["requests"][0]["provenance_digest"] = "0" * 64
        elif mode == "compact_revision":
            arm["execution"]["calls"][0]["provenance"]["parts"][0]["revision"] = "invented"
        elif mode.startswith("arm_"):
            call = next(c for c in arm["calls"] if c["id"] == "research/gather:1")
            proof = call["provenance"]
            if mode == "arm_parts":
                proof["parts"] = []
            elif mode == "arm_reads":
                proof["reads"] = []
            elif mode == "arm_ranking":
                proof["retrieval"]["candidates"][0]["score"] += 5
                next(r for r in proof["retained"] if r["dimension"] == "rag")["score"] += 5
            elif mode == "arm_transport":
                call["request"]["extra"] = True
            elif mode == "arm_fidelity":
                proof["fidelity"] = "incomplete"
    message = json.dumps(envelope)
    if mode == f'duplicate_{job["op"]}':
        assert '"reads":' in message
        message = message.replace('"reads":', '"reads": [], "reads":')
    sys.stdout.write(message)


def run(directory: Path) -> None:
    """Ensure altered reports never become usable evidence and clean controls still pass."""
    mode = directory / "scenario"
    wrapper = directory / "worker"
    executable = ROOT / ".venv/bin/python"
    command = shlex.join([str(executable), str(Path(__file__).resolve()), str(mode)])
    wrapper.write_text(f'#!/bin/sh\nexec {command} "$@"\n')
    wrapper.chmod(0o700)
    config = yaml.safe_load((ROOT / "config.yaml").read_text())
    config.update(database=str(directory / "test.sqlite"), seed_demo_invocation=False)
    config["worker"].update(executable=str(wrapper), pythonpath=str(ROOT / "sdk/python"))
    suite = json.loads((ROOT / "sdk/fixtures/renderer.json").read_text())
    contexts = {case["name"]: case["context"] for case in suite["cases"]}
    history = contexts["parallel-tool-history"]["history"] + contexts["ordered-fixtures"]["history"]
    context = {**suite["base"]["context"], "system_prompt": "Describe 😀", "history": history}
    media = {"id": "media", "format": 1, "output_agent": "story", "entry_schema": {"type": "object"},
             "models": {"basic": suite["base"]["provider"]},
             "agents": [{"id": "story", "calls": [{"id": "first", "context": context,
                                                    "offline_output": "done"}]}]}
    manifest = directory / "media.json"
    manifest.write_text(json.dumps(media, ensure_ascii=True))
    config["platform"].update(workflows={"research": str(ROOT / "workflows/research.yaml"),
                                        "media": str(manifest)}, allow_ollama=False)
    settings = directory / "app.yaml"
    settings.write_text(yaml.safe_dump(config))

    def cli(*args: str, body: Document | None = None, scenario: str = "clean") -> Document:
        mode.write_text(scenario)
        response = subprocess.run([ROOT / "target/debug/contextplay", "--config", settings, "platform", *args],
                                  cwd=directory, env={"PATH": os.environ["PATH"], "HOME": str(directory)},
                                  capture_output=True, text=True, input=json.dumps(body), timeout=35)
        data = json.loads(response.stdout or response.stderr)
        if scenario == "clean":
            assert response.returncode == 0, (args, str(data)[:300])
        return data

    assert cli("show", "research", scenario="discovery")["code"] == "WORKER_ERROR"
    version = cli("show", "research")["default_version"]
    entry = {"query": "battery storage Straße ς ẞ 😀"}

    def plan(scenario: str = "clean") -> Document:
        return cli("plan", "research", version, "--scope", "workflow", "--input", "-",
                   body=entry, scenario=scenario)

    for mutation in ("preview_missing", "preview_binding", "preview_reads", "duplicate_plan"):
        assert plan(mutation)["code"] == "WORKER_ERROR", mutation
    for mutation in ("arm_parts", "arm_reads", "arm_ranking", "arm_fidelity", "arm_transport",
                     "duplicate_batch", "clean"):
        result = cli("run", "research", plan()["id"], scenario=mutation)
        if mutation == "clean":
            assert result["status"] == "completed"
        else:
            assert result.get("code") == "WORKER_ERROR" or (
                result["status"] == "failed" and result["candidate"]["error"]["code"] == "WORKER_ERROR"
            ), mutation

    version = cli("show", "media")["default_version"]
    entry = {"topic": "東京 😀"}
    preview = cli("plan", "media", version, "--scope", "workflow", "--input", "-", body=entry)
    call = cli("run", "media", preview["id"])["candidate"]["calls"][0]
    assert call["provenance"] == preview["preview"]["candidate"]["requests"][0]["provenance"]
    assert [part["revision"] for part in call["provenance"]["parts"]
            if part["transform"] == "identity"] == ["icon-v1", "handout-v3"]
    dataset = cli("dataset", "media", "-", body={"split": "development", "name": "review",
                  "cases": [{"id": "one", "input": entry, "checks": [{"path": "", "contains": "done"}]}]})
    for mutation in ("compact_digest", "compact_revision", "clean"):
        result = cli("experiment", "media", "-", scenario=mutation, body={
            "dataset": dataset["id"], "baseline": version, "scope": "workflow",
            "dimensions": [{"path": "/story/first/system_prompt", "values": ["Describe this"]}]})
        assert (result["winner"] is not None) == (mutation == "clean"), mutation
    logging.info("Renderer admission passed discovery, preview, execution, compact evidence and media controls")


if __name__ == "__main__":
    if len(sys.argv) > 1:
        worker(Path(sys.argv.pop(1)).read_text())
    else:
        logging.basicConfig(level=logging.INFO)
        with tempfile.TemporaryDirectory(prefix="contextplay-render-") as scratch:
            run(Path(scratch))


"""Exercise isolated replay, native handoff, registration and failure boundaries."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
HOST = ROOT / "scripts/replay.py"
SAMPLE = ROOT / "examples/python/standalone"
SURVEY = ("North Pier low tide: 17:25.", "17:25", "Open the survey gate at 17:25.", "Close the survey gate at 17:25.")
ORDER = ("Filter kit AB-17: 2", "Reserve two Filter kit AB-17 units.", "Dispatch note: Reserve two Filter kit AB-17 units.",
         "Priority dispatch: Reserve two Filter kit AB-17 units.")
PARCEL = ("  ceramic cups  ", "Ceramic Cups", "FRAGILE | Ceramic Cups", "HANDLE GENTLY | Ceramic Cups")


def execute(folder: Path, python: Path, track: str, scope: str, *args: str, reject: bool = False) -> dict[str, Any]:
    """Run a single CLI invocation in a clean working directory, preserving no credentials."""
    env = {"PATH": os.environ["PATH"], "HOME": str(folder)}
    if os.environ.get("CONTEXTPLAY_PLANNER_EXECUTABLE"):
        env["CONTEXTPLAY_PLANNER_EXECUTABLE"] = os.environ["CONTEXTPLAY_PLANNER_EXECUTABLE"]
    proc = subprocess.run([python, "-I", HOST, track, scope, *args], cwd=folder, env=env,
                          text=True, capture_output=True, timeout=120)
    if reject:
        assert proc.returncode == 2 and not proc.stdout, (track, scope, args)
        return {}
    assert proc.returncode == 0, (track, scope, args, proc.stderr[-250:])
    return json.loads(proc.stdout)


def check_track(track: str, python: Path) -> dict[str, Any]:
    """Repeat both orders with independent explicit inputs and a saved handoff."""
    entry, text, base, draft = PARCEL if track == "python" else ORDER if track in ("adk", "crewai") else SURVEY
    path = ROOT / "examples" / track / "standalone/chain.py"
    before = sha256(path.read_bytes()).hexdigest()
    runs, requests, drafts, releases = set(), set(), set(), set()
    for order in (("prompt", "workflow"), ("workflow", "prompt")):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            saved = folder / "handoff.json"
            for source in ("explicit", "saved"):
                for scope in order:
                    if source == "explicit":
                        args = ["--input", text if scope == "prompt" else entry]
                        if scope == "workflow":
                            args += ["--save", str(saved)]
                    else:
                        args = ["--saved", str(saved), "--sha256", receipt, "--compare"]
                    result = execute(folder, python, track, scope, *args)
                    if source == "explicit" and scope == "workflow":
                        receipt = result["saved_sha256"]
                        snapshot = json.loads(saved.read_bytes())
                        assert snapshot["candidate_sha256"] == result["arms"]["candidate"]["writer_request_sha256"]
                        assert snapshot["reconstructed_base"]["text"] == text
                        assert snapshot["reconstructed_base"]["instruction"] == yaml.safe_load(
                            (path.parent / "replay.yaml").read_text())["base"]
                        assert receipt == sha256(saved.read_bytes()).hexdigest() and saved.stat().st_mode & 0o077 == 0
                    assert list(result["arms"]) == (["candidate"] if source == "explicit" else ["baseline", "candidate"])
                    runs.add(result["id"])
                    drafts.add(result["draft"])
                    releases.add(result["release"])
                    used = 0
                    for name, arm in result["arms"].items():
                        assert arm["target"] == "visited"
                        assert arm["result"] == (base if name == "baseline" else draft), (track, scope, arm)
                        assert arm["trace"] == (["writer"] if scope == "prompt" else ["root", "extract", "writer"])
                        assert arm["inferences"] == (1 if scope == "prompt" else 2)
                        assert (arm["revision"] == result["release"]) == (name == "baseline")
                        assert "writer_input" not in arm
                        used += arm["inferences"]
                    assert used == result["budget"]
                    requests.add(result["arms"]["candidate"]["writer_request_sha256"])
                    if source == "saved":
                        assert result["arms"]["baseline"]["writer_request_sha256"] not in requests
            assert sha256(saved.read_bytes()).hexdigest() == receipt
    assert before == sha256(path.read_bytes()).hexdigest()
    assert len(runs) == 8 and len(drafts) == len(requests) == len(releases) == 1
    return {"framework": track, "source_sha256": before, "experiments": len(runs), "arms": 12,
            "prompt_inferences_per_arm": 1, "workflow_inferences_per_arm": 2,
            "same_request_sha256": requests.pop(), "unchanged_release": releases.pop()}


def negatives() -> None:
    """Check stale pins, tamper, missing evidence, skipped routes, cancellation and competing edits."""
    with TemporaryDirectory() as tmp:
        folder = Path(tmp)
        file, profile = folder / "chain.py", folder / "replay.yaml"
        app = (SAMPLE / "chain.py").read_text()
        config = yaml.safe_load((SAMPLE / "replay.yaml").read_text())

        def install(script: str = app, **fields: Any) -> None:
            file.write_text(script)
            profile.write_text(yaml.safe_dump({**config, "sha256": sha256(file.read_bytes()).hexdigest(), **fields}))

        def launch(scope: str, *args: str, reject: bool = False) -> dict[str, Any]:
            return execute(folder, Path(sys.executable), "python", scope, "--profile", str(profile), *args, reject=reject)

        install()
        saved = folder / "saved.json"
        receipt = launch("workflow", "--save", str(saved))["saved_sha256"]
        raw = saved.read_bytes()
        launch("workflow", "--save", str(saved), reject=True)
        launch("prompt", "--saved", str(saved), reject=True)
        launch("prompt", "--saved", str(saved), "--sha256", "0"*64, reject=True)
        launch("prompt", "--input", "", reject=True)
        # Refusals share one message, so first show that this rewrite is accepted without a change.
        saved.write_text(json.dumps(json.loads(raw)))
        launch("prompt", "--saved", str(saved), "--sha256", sha256(saved.read_bytes()).hexdigest())
        for change in ({"build": "x"}, {"expires": 1}, {"reconstructed_base": {}}, {"candidate_sha256": "invalid"}, {"extra": 1}):
            saved.write_text(json.dumps({**json.loads(raw), **change}))
            launch("prompt", "--saved", str(saved), "--sha256", sha256(saved.read_bytes()).hexdigest(), reject=True)
        saved.write_bytes(raw)
        file.write_text(app + "\n")
        launch("prompt", reject=True)
        for change in ({"base": "changed"}, {"framework": "adk"}, {"policy": "live"}, {"writer": "extract"},
                       {"packages": {"contextplay": "0.0.0"}}, {"max_inferences": 1}):
            install(**change)
            launch("workflow", reject=True)
        install(max_inferences=2)
        launch("workflow", "--compare", reject=True)
        for script in (app.replace("def run(", "alias = write\n\ndef run(").replace("return write(", "return alias("),
                       app.replace("return write(extract(entry))", "write(extract(entry))\n    return write('duplicate')"),
                       app.replace("return write(extract(entry))", "return write('substitution')"),
                       app.replace("return write(extract(entry))", "import socket\n    socket.getaddrinfo('localhost', 1)\n    return 'bad'"),
                       app.replace("return entry.strip().title()", "raise ValueError('fixture failure')").replace(
                           "return write(extract(entry))", "try:\n        return write(extract(entry))\n    except ValueError:\n        return 'hidden'")):
            install(script)
            launch("workflow", reject=True)
        install(app.replace("return write(extract(entry))", "return 'nothing to label'"))
        skipped = launch("workflow")["arms"]["candidate"]
        assert skipped["trace"] == ["root"] and skipped["target"] == "skipped" and skipped["inferences"] == 0
        assert launch("prompt")["arms"]["candidate"]["trace"] == ["writer"]
        ready = folder / "worker-pid"
        delayed = app.replace("return write(extract(entry))",
            f"import os, time\n    from pathlib import Path\n    Path({str(ready)!r}).write_text(str(os.getpid()))\n    time.sleep(30)\n    return 'late'")
        install(delayed, timeout_seconds=1)
        launch("workflow", reject=True)
        ready.unlink(missing_ok=True)
        install(delayed)
        with subprocess.Popen([sys.executable, "-I", HOST, "python", "workflow", "--profile", profile],
                              cwd=tmp, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            try:
                for _ in range(200):
                    if ready.exists() and ready.stat().st_size:
                        break
                    time.sleep(0.05)
                pid = int(ready.read_text())
                proc.terminate()
                out, _ = proc.communicate(timeout=6)
                assert proc.returncode == 130 and not out
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    pass
                else:
                    raise AssertionError("Cancelled worker is still live")
            finally:
                if proc.poll() is None:
                    proc.kill()
        install()
        with ThreadPoolExecutor(max_workers=4) as pool:
            jobs = [pool.submit(launch, scope, "--edit", value)
                    for value in ("RED", "BLUE") for scope in ("prompt", "workflow")]
            answers = [job.result()["arms"]["candidate"]["result"] for job in jobs]
        assert answers == [v+" | Glass Laboratory Jars" for v in ("RED", "RED", "BLUE", "BLUE")]


def main() -> None:
    """Run the core pair by default or add the four optional native tracks."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--python", type=Path, help="Interpreter with LangChain, Deep Agents and ADK")
    parser.add_argument("--crew-python", type=Path, help="Dedicated CrewAI interpreter")
    options = parser.parse_args()
    pairs = [(name, Path(sys.executable)) for name in ("python", "langgraph")]
    if options.python:
        pairs.extend((name, options.python.absolute()) for name in ("langchain", "deepagents", "adk"))
    if options.crew_python:
        pairs.append(("crewai", options.crew_python.absolute()))
    negatives()
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda pair: check_track(*pair), pairs))
    json.dump({"negative_cases": "passed", "results": results}, sys.stdout, indent=2)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()

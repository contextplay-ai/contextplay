"""Check unchanged standalone lessons with and without external observation."""

from __future__ import annotations

import argparse
import ast
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from typing import Any
from uuid import UUID


ROOT = Path(__file__).resolve().parents[1]
TRACKS = ("python", "langchain", "langgraph", "deepagents", "adk", "crewai")
LESSONS = ("prompt", "chain", "tools", "team")
TITLE_RESULTS = (
    "Order note: Gasket kit GX-42 is needed Friday.",
    "Dispatch note: Reserve two Gasket kit GX-42 units.",
    "Stock note: Cedar Parts has 7 GX-42 kits and ships Thursday.",
    "Buyer brief: Cedar Parts has 7 GX-42 kits and ships Thursday. Reserve two kits today.",
)
PIER_RESULTS = (
    "Check the tide board before opening North Pier.",
    "Open the survey gate at 06:40.",
    "North Pier: low tide at 06:40.",
    "Field dispatch for North Pier: low tide at 06:40.",
)
RESULTS = {
    "python": (
        "FRAGILE | Glass jars",
        "FRAGILE | Glass Laboratory Jars",
        "P-104 | ROUTE TO Dock 7",
        "P-104 | DISPATCH TO Dock 7",
    ),
    "langchain": PIER_RESULTS,
    "langgraph": PIER_RESULTS,
    "deepagents": PIER_RESULTS,
    "adk": TITLE_RESULTS,
    "crewai": TITLE_RESULTS,
}
FRAMEWORK_IMPORTS = {
    "python": set(),
    "langchain": {"langchain", "langchain_core", "langsmith"},
    "langgraph": {"langgraph", "langchain_core", "langsmith"},
    "deepagents": {"deepagents", "langchain_core", "langsmith"},
    "adk": {"google"},
    "crewai": {"crewai"},
}
EVENT_KEYS = {
    "format", "id", "run_id", "invocation_id", "attempt", "framework", "kind", "boundary", "fidelity", "path", "status",
}


class ParityError(RuntimeError):
    """One standalone example violated its parity or metadata contract."""


def require(condition: bool, detail: str) -> None:
    """Fail with a bounded message that never echoes application output."""
    if not condition:
        raise ParityError(detail)


def expected_counts(track: str, lesson: int) -> dict[str, int]:
    """Return counts fixed by the native flow and current observer profiles."""
    counts = {"model": (1, 2, 2, 3)[lesson]}
    if lesson >= 2:
        counts["tool"] = 1
    if track == "python":
        counts["model"] = (1, 2, 1, 1)[lesson]
        if lesson == 3:
            counts["agent"] = 2
    elif track == "adk":
        counts["agent"] = (1, 3, 1, 3)[lesson]
    elif track == "crewai":
        counts.update(graph=1, agent=(1, 2, 1, 2)[lesson], task=(1, 2, 1, 2)[lesson])
    elif track in {"deepagents", "langgraph"}:
        counts["graph"] = (1, 2, 1, 2)[lesson] if track == "deepagents" else 1
    return counts


def check_imports(source: bytes, track: str) -> None:
    """Allow only standard library and track-specific framework imports."""
    allowed = (sys.stdlib_module_names | FRAMEWORK_IMPORTS[track]) - {"importlib"}
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom):
            package = (node.module or "").partition(".")[0]
            require(node.level == 0 and package in allowed, "non-standalone from-import")
        elif isinstance(node, ast.Import):
            require(all(name.name.partition(".")[0] in allowed for name in node.names),
                    "non-standalone import")
        elif isinstance(node, ast.Name):
            require(node.id != "__import__", "dynamic import is outside the standalone contract")


def environment(work: Path) -> dict[str, str]:
    """Keep credentials and ambient tracing out of both child processes."""
    return {
        "HOME": str(work),
        "USERPROFILE": str(work),
        "PATH": os.defpath,
        "LC_ALL": "C",
        "PYTHONUTF8": "1",
        "XDG_CACHE_HOME": str(work / "cache"),
        "XDG_DATA_HOME": str(work / "data"),
        "XDG_CONFIG_HOME": str(work / "config"),
        "CREWAI_STORAGE_DIR": str(work / "crew"),
        "CREWAI_DISABLE_TELEMETRY": "true",
        "CREWAI_TRACING_ENABLED": "false",
        "LANGCHAIN_TRACING": "false",
        "LANGCHAIN_TRACING_V2": "false",
        "LANGSMITH_TRACING": "false",
        "OTEL_SDK_DISABLED": "true",
    }


def execute(command: list[str], work: Path, outcome: str, phase: str) -> None:
    """Check the exact result line while allowing framework and observer diagnostics."""
    try:
        result = subprocess.run(
            command, cwd=work, env=environment(work), capture_output=True,
            check=False, text=True, encoding="utf-8", timeout=90,
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        raise ParityError(f"{phase} could not complete") from None
    require(result.returncode == 0, f"{phase} exited with status {result.returncode}")
    result_lines = result.stdout.splitlines() + result.stderr.splitlines()
    require(result_lines.count(outcome) == 1, f"{phase} must emit exactly one expected result line")


def uuid_string(value: Any) -> bool:
    """Check the generated identifier spelling without retaining it in test output."""
    if not isinstance(value, str):
        return False
    try:
        parsed = UUID(value)
    except ValueError:
        return False
    return parsed.version == 4 and str(parsed) == value


def unique_fields(fields: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject duplicate JSON keys before validating payload-free field values."""
    mapping = dict(fields)
    require(len(fields) == len(mapping), "observer report contains duplicate fields")
    return mapping


def check_report(report: Path, track: str, expected: dict[str, int]) -> None:
    """Require an exact metadata schema and assert each reported entry is an attempt."""
    try:
        with report.open("rb") as source:
            raw = source.read(64 * 1024 + 1)
        require(len(raw) <= 64 * 1024, "observer report is too large")
        payload = json.loads(raw, object_pairs_hook=unique_fields)
    except (OSError, UnicodeError, ValueError):
        raise ParityError("observer report is missing or invalid JSON") from None

    framework = "google-adk" if track == "adk" else track
    require(isinstance(payload, dict) and payload.keys() == {
        "run_id", "framework", "script_status", "entries", "dropped", "events",
    }, "observer report must contain metadata fields only")
    require(payload["framework"] == framework and payload["script_status"] == "complete" and
            type(payload["dropped"]) is int and payload["dropped"] == 0 and
            uuid_string(payload["run_id"]), "invalid observer report scope or state")
    counts = payload["entries"]
    require(isinstance(counts, dict) and all(type(value) is int for value in counts.values()) and
            counts == expected, "unexpected observation counts")
    events = payload["events"]
    require(isinstance(events, list) and len(events) == sum(expected.values()), "unexpected event count")
    kinds: Counter[str] = Counter()
    ids: set[str] = set()
    invocations: set[str] = set()
    for event in events:
        require(isinstance(event, dict) and event.keys() == EVENT_KEYS,
                "observer events must contain metadata fields only")
        kind = event["kind"]
        require(isinstance(kind, str) and kind in expected and event["path"] == [kind] and
                event["framework"] == framework and event["run_id"] == payload["run_id"] and
                event["boundary"] == "framework_hook" and event["fidelity"] == "metadata" and
                event["status"] == "attempted" and type(event["attempt"]) is int and event["attempt"] == 0 and
                type(event["format"]) is int and event["format"] == 1, "invalid observer event metadata")
        require(uuid_string(event["id"]) and uuid_string(event["invocation_id"]) and
                event["id"] not in ids and event["invocation_id"] not in invocations,
                "invalid or repeated event identity")
        kinds[kind] += 1
        ids.add(event["id"])
        invocations.add(event["invocation_id"])
    require(dict(kinds) == expected, "event list disagrees with report counts")


def parity(track: str, lesson: int, interpreter: str) -> dict[str, Any]:
    """Execute two fresh copies of a single unchanged file and verify the report."""
    name = LESSONS[lesson]
    original = ROOT / "examples" / track / "standalone" / f"{name}.py"
    source = original.read_bytes()
    check_imports(source, track)
    expected = expected_counts(track, lesson)
    with TemporaryDirectory(prefix="contextplay-standalone-") as folder:
        for phase in ("direct", "observed"):
            work = Path(folder) / phase
            work.mkdir()
            copy = work / original.name
            shutil.copyfile(original, copy)
            require(copy.read_bytes() == source, "standalone copy differs from its source")
            report = work / "report.json"
            command = [interpreter, "-I"]
            if phase == "observed":
                command.extend([str(ROOT / "scripts" / "observe.py"), "--out", str(report)])
                if track == "python":
                    config = original.parent / "observe.yaml"
                    command.extend(["--config", str(config)])
                command.append(track)
            command.append(str(copy))
            execute(command, work, RESULTS[track][lesson], phase)
            require(copy.read_bytes() == source, "execution modified the standalone script")
            if phase == "observed":
                check_report(report, track, expected)
            else:
                require(not report.exists(), "direct execution unexpectedly generated an observation report")
    return {"track": track, "lesson": name, "source_sha256": hashlib.sha256(source).hexdigest(),
            "output_parity": True, "entries": expected}


def interpreter_path(argument: str) -> str:
    """Resolve the command without following a virtual environment's interpreter symlink."""
    path = shutil.which(argument)
    if path is None:
        raise argparse.ArgumentTypeError("interpreter must be an executable or on PATH")
    return os.path.abspath(path)


def main() -> None:
    """Run all standalone parity checks and print only sanitized JSON evidence."""
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--python", type=interpreter_path, default=sys.executable,
                     help="Interpreter with the native example packages and ContextPlay installed")
    cli.add_argument("--crew-python", type=interpreter_path, default=None,
                     help="Interpreter with the separate CrewAI packages and ContextPlay installed")
    args = cli.parse_args()
    evidence = []
    for track in TRACKS:
        interpreter = args.crew_python if track == "crewai" and args.crew_python else args.python
        for lesson, name in enumerate(LESSONS):
            try:
                evidence.append(parity(track, lesson, interpreter))
            except (OSError, SyntaxError, ParityError) as error:
                detail = str(error) if isinstance(error, ParityError) else "could not read or parse the example"
                cli.exit(1, f"{track}/{name}: {detail}\n")
    json.dump({"status": "passed", "examples": evidence}, sys.stdout, indent=2)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()

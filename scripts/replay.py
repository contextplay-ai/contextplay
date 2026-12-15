"""Run an authorized two-call Python application or only its final offline provider."""

from __future__ import annotations

import argparse
import contextlib
from hashlib import sha256
import hmac
import inspect
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from types import CodeType, ModuleType
from threading import Lock, local
from typing import Any, Literal
from uuid import uuid4

import yaml
from importlib.metadata import PackageNotFoundError, version
from pydantic import BaseModel, ConfigDict, Field

from contextplay import Edit, Experiment, digest
from contextplay.planner import FORMAT, PlannerUnavailable, plan_decision

ROOT = Path(__file__).resolve().parents[1]
PROFILES = ("python", "langgraph", "langchain", "deepagents", "adk", "crewai")
LIMIT = 65_536


class Profile(BaseModel):
    """Operator-controlled binding for a reviewed, import-safe local script."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    format: Literal["two-call-v1"]
    framework: Literal["python", "langgraph", "langchain", "deepagents", "adk", "crewai"]
    script: str = Field(pattern=r"^[A-Za-z0-9_-]+\.py$")
    sha256: str = Field(pattern="^[a-f0-9]{64}$")
    packages: dict[str, str]
    binding: str = Field(pattern="^[A-Za-z0-9_/-]{1,100}$")
    root: str
    first: str
    writer: str
    policy: Literal["offline-no-tools"]
    base: str
    draft: str
    entry: str
    text: str
    input_pattern: str
    text_pattern: str
    ttl_seconds: int = Field(ge=1, le=86400)
    timeout_seconds: int = Field(ge=1, le=120)
    max_inferences: int = Field(ge=1, le=4)

    def identity(self) -> str:
        """Pin provider code, runtime and policy independently of the chosen draft."""
        return digest({"profile": self.model_dump(exclude={"draft", "entry", "text"}),
                       "runtime": list(sys.version_info[:3]), "sdk": version("contextplay")})


def unique(items: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject duplicate fields in a saved input or a local profile."""
    result = dict(items)
    if len(result) != len(items) or not all(isinstance(key, str) for key in result):
        raise ValueError("Ambiguous fields")
    return result


class Loader(yaml.SafeLoader):
    """Restrict operator profiles to unambiguous YAML objects."""

    def construct_mapping(self, node: Any, deep: bool = False) -> dict[str, Any]:
        """Keep duplicate keys visible until the mapping is checked."""
        return unique(self.construct_pairs(node, deep=deep))


def bounded(path: Path) -> bytes:
    """Read one small local regular file without accepting a symbolic link."""
    if path.is_symlink() or not path.is_file():
        raise ValueError("Missing local input or symbolic link")
    with path.open("rb") as stream:
        raw = stream.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise ValueError("Oversized input")
    return raw


def checked(value: Any, pattern: str = r"[^\r\n]+") -> str:
    """Accept bounded printable text conforming to the binding's declared schema."""
    if (not isinstance(value, str) or not value.strip() or len(value.encode()) > 1024
            or not value.isprintable() or not re.fullmatch(pattern, value)):
        raise ValueError("Invalid fixture text")
    return value


def load(path: Path) -> tuple[Profile, bytes]:
    """Read a trusted registration and verify exact application bytes before import."""
    profile = Profile.model_validate(yaml.load(bounded(path), Loader=Loader))
    names = {profile.root, profile.first, profile.writer}
    if len(names) != 3 or any(not name.isidentifier() or name.startswith("_") for name in names):
        raise ValueError("Invalid binding")
    data = bounded(path.parent / profile.script)
    if sha256(data).hexdigest() != profile.sha256:
        raise ValueError("WRONG_BUILD")
    for name, pin in profile.packages.items():
        if version(name) != pin:
            raise ValueError("Unsupported package version")
    checked(profile.base)
    checked(profile.draft)
    checked(profile.entry, profile.input_pattern)
    checked(profile.text, profile.text_pattern)
    return profile, data


def request(profile: Profile, text: str, instruction: str) -> dict[str, str]:
    """Construct the entire two-argument request to the selected local provider."""
    return {"binding": profile.binding, "text": checked(text, profile.text_pattern),
            "instruction": checked(instruction)}


def saved_inputs(profile: Profile, path: Path, expected: str) -> tuple[str, str, int]:
    """Require the separately retained receipt and the same current base recipe."""
    raw = bounded(path)
    if not hmac.compare_digest(sha256(raw).hexdigest(), expected):
        raise ValueError("Saved input digest mismatch")
    doc = json.loads(raw, object_pairs_hook=unique)
    if (not isinstance(doc, dict) or set(doc) != {"format", "build", "entry", "reconstructed_base", "candidate_sha256", "expires"}
            or doc["format"] != "writer-input-v1" or doc["build"] != profile.identity()
            or type(doc["expires"]) is not int or not time.time() < doc["expires"] <= time.time() + profile.ttl_seconds
            or not isinstance(doc["candidate_sha256"], str)
            or not re.fullmatch(r"[a-f0-9]{64}", doc["candidate_sha256"])
            or not isinstance(doc["reconstructed_base"], dict)):
        raise ValueError("Stale or incomplete saved input")
    text = checked(doc["reconstructed_base"].get("text"), profile.text_pattern)
    if doc["reconstructed_base"] != request(profile, text, profile.base):
        raise ValueError("Saved request disagrees with the original binding")
    return checked(doc["entry"], profile.input_pattern), text, doc["expires"]


def plan(profile: Profile, scope: str, edit: str, compare: bool, executable: Path) -> dict[str, Any]:
    """Ask Rust for the permitted operation, target, arm ordering and budget."""
    build = profile.identity()
    selection = ({"kind": "direct", "binding": profile.binding} if scope == "prompt"
                 else {"kind": "workflow", "build": build})
    target = {"binding": profile.binding, "slot": "instruction"}
    token = digest(profile.base)
    patch = {**target, "expected": token, "value": checked(edit)}
    decision = plan_decision({
        "format": FORMAT, "request": {"input": selection, "patch": patch, "compare": compare,
                                       "max_inferences": profile.max_inferences},
        "environment": {"bindings": [{**target, "current": token}], "root_inferences": 2,
                        "build": build, "inert_provider": True, "isolated_root": True},
    }, executable=executable)
    if not decision["ok"]:
        raise ValueError(decision["code"])
    action = {"kind": "infer_one"} if scope == "prompt" else {"kind": "run_root", "build": build}
    expected = [{**action, "patch": item} for item in ([None, patch] if compare else [patch])]
    if decision["actions"] != expected or decision["inferences"] != len(expected) * (1 if scope == "prompt" else 2):
        raise ValueError("Planner response differs from the requested experiment")
    return decision


def execute_arm(payload: dict[str, Any]) -> dict[str, Any]:
    """Execute a single planned arm inside a clean, credential-free interpreter."""
    profile = Profile.model_validate(payload["profile"])
    if profile.identity() != payload["build"]:
        raise ValueError("Build changed")
    if any(version(name) != pin for name, pin in profile.packages.items()):
        raise ValueError("Worker dependency changed")
    source = bounded(Path(profile.script))
    if sha256(source).hexdigest() != profile.sha256:
        raise ValueError("Source changed")
    action = payload["action"]
    scope = "prompt" if action["kind"] == "infer_one" else "workflow"
    patch = action["patch"]
    edit = Edit(profile.binding, "instruction", patch["value"]) if patch else None
    entry, text = payload["entry"], payload["text"]
    expiry = payload["expires"]
    if expiry is not None and time.time() >= expiry:
        raise ValueError("Expired input")
    trace: list[str] = []
    refused: list[str] = []

    def deny(reason: str) -> None:
        refused.append(reason)
        raise PermissionError(reason)

    def offline(event: str, args: tuple[Any, ...]) -> None:
        # urllib3 checks IPv6 support by binding ::1 on an ephemeral port.
        if event == "socket.bind" and args[1] == ("::1", 0):
            return
        if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto", "socket.bind",
                     "os.system", "subprocess.Popen", "os.posix_spawn", "os.exec", "os.fork", "os.forkpty"}:
            deny("Forbidden external operation")

    state = local()
    admission = Lock()

    def call(func: Any, *args: Any, **kwargs: Any) -> str:
        # Consume this thread's permit at the first instruction in the selected function.
        state.permit = func.__code__
        completed = False
        try:
            value = checked(func(*args, **kwargs))
            if state.permit is not None:
                deny("Unobserved provider")
            completed = True
            return value
        finally:
            state.permit = None
            if not completed:
                refused.append("Incomplete call")

    def admit(name: str) -> None:
        with admission:
            reserve(name)

    def reserve(name: str) -> None:
        if expiry is not None and time.time() >= expiry:
            deny("Expired input")
        expected = ["writer"] if scope == "prompt" else ["root", "extract", "writer"]
        if refused or len(trace) >= len(expected) or expected[len(trace)] != name:
            deny("Unexpected call")
        trace.append(name)

    sys.addaudithook(offline)
    module = ModuleType("registered_app")
    module.__file__ = str(Path(profile.script).absolute())
    sys.modules[module.__name__] = module
    program = compile(source, module.__file__, "exec", dont_inherit=True)
    # Watch the actual code objects before import, including pre-bound aliases.
    names = {profile.root, profile.first, profile.writer}
    functions = [c for c in program.co_consts if isinstance(c, CodeType) and c.co_name in names]
    if len(functions) != 3 or {c.co_name for c in functions} != names:
        deny("Expected three distinct top-level functions")

    def guard(code: CodeType, offset: int) -> None:
        if getattr(state, "permit", None) is not code:
            deny("Unplanned call to a registered function")
        state.permit = None

    # The fresh worker owns this registration until exit. No process is reused.
    monitor = sys.monitoring
    monitor.use_tool_id(4, "ContextPlay replay")
    monitor.register_callback(4, monitor.events.PY_START, guard)
    for func in functions:
        monitor.set_local_events(4, func, monitor.events.PY_START)
    exec(program, vars(module))
    root, first, writer = (vars(module)[name] for name in (profile.root, profile.first, profile.writer))
    for function, count in ((root, 1), (first, 1), (writer, 2)):
        if (not inspect.isfunction(function) or function.__globals__ is not vars(module)
                or not any(function.__code__ is code for code in functions)
                or inspect.iscoroutinefunction(function) or inspect.isgeneratorfunction(function)
                or len(inspect.signature(function).parameters) != count):
            raise ValueError("Unsupported application signature")
    params = list(inspect.signature(writer).parameters.values())
    if params[1].name != "instruction" or params[1].default != profile.base:
        raise ValueError("STALE")
    first_output: list[str] = []
    writer_input: list[str] = []

    def render(step: str, config: dict[str, str], value: str) -> dict[str, str]:
        if step != profile.binding:
            deny("Wrong target")
        return request(profile, value, config["instruction"])

    def infer(step: str, body: dict[str, str]) -> str:
        admit("writer")
        writer_input.append(body["text"])
        return call(writer, body["text"], instruction=body["instruction"])

    def read(value: str) -> str:
        admit("extract")
        if value != entry:
            deny("Wrong workflow input")
        output = checked(call(first, value), profile.text_pattern)
        if expiry is not None and output != text:
            deny("Stored writer input differs from the new extraction")
        first_output.append(output)
        return output

    def workflow(value: str, invoke: Any) -> str:
        def selected(current: str, instruction: str = profile.base) -> str:
            if instruction != profile.base or first_output != [current]:
                deny("Writer input differs from the extraction")
            return invoke(profile.binding, current)

        admit("root")
        setattr(module, profile.writer, selected)
        return call(root, value)

    def blocked(*args: Any, **kwargs: Any) -> None:
        deny("Unplanned entry")

    # Only the fresh application's private namespace changes, never the caller's framework.
    setattr(module, profile.root, blocked)
    setattr(module, profile.first, read if scope == "workflow" else blocked)
    setattr(module, profile.writer, blocked)
    experiment = Experiment({profile.binding: {"instruction": profile.base}}, render, infer, workflow)
    result = experiment.run(scope, edit, entry=entry, snapshot={"step": profile.binding, "inputs": text})["candidate"]
    if refused or (expiry is not None and time.time() >= expiry):
        raise ValueError("Incomplete or expired experiment")
    calls = result["calls"]
    if "extract" in trace and not first_output:
        raise ValueError("Unfinished extraction")
    if len(calls) != len(writer_input) or (scope == "prompt" and len(calls) != 1):
        raise ValueError("Missing or ambiguous provider evidence")
    return {"result": result["result"], "trace": trace, "inferences": len(trace) - trace.count("root"),
            "writer_request_sha256": digest(calls[0]["request"]) if calls else None,
            "target": "visited" if calls else "skipped", "revision": result["revision"],
            "writer_input": writer_input[0] if writer_input else None}


def launch(profile: Profile, source: bytes, action: dict[str, Any], entry: str,
           text: str, expiry: int | None) -> dict[str, Any]:
    """Start a disposable arm and reap it on deadline, interrupt or parent cancellation."""
    with TemporaryDirectory(prefix="cp-replay-") as tmp:
        home = Path(tmp)
        (home / profile.script).write_bytes(source)
        env = {"HOME": tmp, "TMPDIR": tmp, "XDG_CACHE_HOME": tmp, "XDG_CONFIG_HOME": tmp,
               "XDG_DATA_HOME": tmp, "PATH": os.defpath, "CREWAI_STORAGE_DIR": str(home / "crew"),
               "CREWAI_DISABLE_TELEMETRY": "true", "CREWAI_TRACING_ENABLED": "false",
               "OTEL_SDK_DISABLED": "true", "LANGSMITH_TRACING": "false", "LANGCHAIN_TRACING_V2": "false"}
        body = {"profile": profile.model_dump(), "build": profile.identity(), "action": action,
                "entry": entry, "text": text, "expires": expiry}
        with subprocess.Popen([sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--arm"],
                              cwd=tmp, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, env=env, start_new_session=True) as proc:
            try:
                output, _ = proc.communicate(json.dumps(body).encode(), timeout=profile.timeout_seconds)
            finally:
                if proc.poll() is None:
                    if os.name == "posix":
                        with contextlib.suppress(ProcessLookupError):
                            os.killpg(proc.pid, signal.SIGKILL)
                    else:
                        proc.kill()
                    proc.wait()
            if proc.returncode != 0 or len(output) > LIMIT:
                raise ValueError("Offline arm refused or incomplete")
            return json.loads(output, object_pairs_hook=unique)


def run(args: argparse.Namespace) -> dict[str, Any]:
    """Verify the selected registration, plan once and return only completed arms."""
    profile_path = args.profile or ROOT / "examples" / args.framework / "standalone/replay.yaml"
    profile, source = load(profile_path)
    if profile.framework != args.framework or not hasattr(sys, "monitoring"):
        raise ValueError("Profile or Python runtime mismatch")
    entry, text, expires = profile.entry, profile.text, None
    if args.saved:
        if not args.sha256 or args.input is not None:
            raise ValueError("A saved fixture requires its separate SHA-256 receipt and no input override")
        entry, text, expires = saved_inputs(profile, args.saved, args.sha256)
    elif args.sha256:
        raise ValueError("Missing saved input")
    if args.input is not None:
        if args.scope == "prompt":
            text = checked(args.input, profile.text_pattern)
        else:
            entry = checked(args.input, profile.input_pattern)
    if args.save and (args.saved or args.scope != "workflow" or args.save.exists() or args.save.is_symlink()):
        raise ValueError("Saving requires workflow scope and a new path")
    edit = checked(profile.draft if args.edit is None else args.edit)
    executable = Path(os.environ.get("CONTEXTPLAY_PLANNER_EXECUTABLE", ROOT / "target/debug/contextplay-plan"))
    approved = plan(profile, args.scope, edit, args.compare, executable)
    arms = {}
    for action in approved["actions"]:
        label = "candidate" if action["patch"] else "baseline"
        arms[label] = launch(profile, source, action, entry, text, expires)
    if expires is not None and time.time() >= expires:
        raise ValueError("Expired input")
    candidate = arms["candidate"]
    if args.compare and arms["baseline"]["writer_input"] != candidate["writer_input"]:
        raise ValueError("Comparison input drift")
    if args.saved and candidate["writer_input"] != text:
        raise ValueError("Saved handoff changed")
    report = {"format": "two-call-v1", "id": str(uuid4()), "binding": profile.binding,
              "scope": args.scope, "build": profile.identity(), "release": digest({profile.binding: {"instruction": profile.base}}),
              "draft": digest({"binding": profile.binding, "base": profile.base, "instruction": edit}),
              "budget": approved["inferences"], "arms": arms}
    if args.save:
        if candidate["writer_input"] is None:
            raise ValueError("Cannot save a skipped writer")
        snapshot = {"format": "writer-input-v1", "build": profile.identity(), "entry": entry,
                    "reconstructed_base": request(profile, candidate["writer_input"], profile.base),
                    "candidate_sha256": candidate["writer_request_sha256"],
                    "expires": int(time.time()) + profile.ttl_seconds}
        raw = (json.dumps(snapshot, indent=2) + "\n").encode()
        with open(args.save, "xb", opener=lambda p, flags: os.open(p, flags, 0o600)) as f:
            f.write(raw)
        report["saved_sha256"] = sha256(raw).hexdigest()
    for result in arms.values():
        result.pop("writer_input")
    return report


def main() -> None:
    """Execute one explicitly chosen action. Never rerun on failure."""
    if sys.argv[1:] == ["--arm"]:
        with contextlib.redirect_stdout(sys.stderr):
            output = execute_arm(json.loads(sys.stdin.buffer.read(LIMIT)))
        sys.stdout.write(json.dumps(output))
        return
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("framework", choices=PROFILES)
    cli.add_argument("scope", choices=("prompt", "workflow"))
    cli.add_argument("--profile", type=Path, help="Trusted registration beside the approved script")
    cli.add_argument("--edit", help="Temporary replacement for the writer instruction")
    cli.add_argument("--input", help="Explicit writer input or workflow entry, according to scope")
    cli.add_argument("--compare", action="store_true", help="Also run the baseline in its own process")
    cli.add_argument("--save", type=Path, help="Opt in to saving the synthetic workflow handoff")
    cli.add_argument("--saved", type=Path, help="Load a verified handoff")
    cli.add_argument("--sha256", help="Trusted receipt from the original save")
    args = cli.parse_args()

    def cancel(signum: int, frame: Any) -> None:
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, cancel)
    try:
        output = run(args)
    except KeyboardInterrupt:
        cli.exit(130, "Experiment cancelled\n")
    except (ValueError, OSError, TypeError, KeyError, PackageNotFoundError, PlannerUnavailable,
            subprocess.TimeoutExpired, yaml.YAMLError, re.error, RecursionError):
        cli.exit(2, "Experiment refused. Check the pinned script, dependencies, planner, inputs and budget.\n")
    sys.stdout.write(json.dumps(output, indent=2, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()

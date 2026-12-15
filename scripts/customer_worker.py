"""Run approved offline Slides jobs on a customer-owned host."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import selectors
import signal
import stat
import subprocess
import threading
import time
import unicodedata
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable, Protocol

from customer_client import Client, CustomerError

import rfc8785
import yaml

LOG = logging.getLogger(__name__)
Document = dict[str, Any]
MAX_CONFIG = 262_144
MAX_OUTPUT = 1_048_576
MAX_BUILD = 128 * 1024 * 1024
HEX = re.compile(r"[0-9a-f]{64}")
SOURCE_PART = re.compile(r"[A-Za-z0-9_.-]+")
OUTLINE = "Extract the topic."
BASELINE = "Write a descriptive title."
SHORT = "Write a short title."
FRAMEWORK = "contextplay-0.1.0"
CODEC = "slides-v1"
PROMPTS = (BASELINE, SHORT, "Write a question.")
TRACES = {"prompt": ["title"], "workflow": ["outline", "title", "layout"]}


class Rejected(Exception):
    """Stop a lease with one wire-safe failure code."""

    def __init__(self, code: str = "DENIED") -> None:
        super().__init__(code)
        self.code = code


class Revoked(Exception):
    """Stop a lease without reporting against a withdrawn attempt."""


class PrivateLoader(yaml.SafeLoader):
    """Parse an operator-owned YAML document with unique mapping keys."""

    def construct_mapping(self, node: yaml.nodes.MappingNode, deep: bool = False) -> Document:
        """Reject duplicate and non-string keys in every mapping."""
        result: Document = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str) or key in result:
                raise Rejected()
            result[key] = self.construct_object(value_node, deep=deep)
        return result


def digest(value: object) -> str:
    """Return the SHA-256 of the RFC 8785 JSON representation."""
    return hashlib.sha256(rfc8785.dumps(value)).hexdigest()


def _mapping(value: object, fields: set[str]) -> Document:
    if type(value) is not dict or value.keys() != fields:
        raise Rejected()
    return value


def _integer(value: object, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise Rejected()
    return value


def _bool(value: object) -> bool:
    if type(value) is not bool:
        raise Rejected()
    return value


def _text(value: object, limit: int) -> str:
    if (not isinstance(value, str) or not value.strip()
            or any(unicodedata.category(char) == "Cc" for char in value)):
        raise Rejected()
    try:
        if len(value.encode("utf-8")) > limit:
            raise Rejected()
    except UnicodeError:
        raise Rejected() from None
    return value


def _hash(value: object) -> str:
    if not isinstance(value, str) or not HEX.fullmatch(value):
        raise Rejected()
    return value


def _uuid(value: object) -> str:
    if not isinstance(value, str) or len(value) != 36:
        raise Rejected()
    try:
        if str(uuid.UUID(value)) == value:
            return value
    except ValueError:
        pass
    raise Rejected()


def _path(value: object, *, canonical: bool = True) -> Path:
    name = _text(value, 2048)
    path = Path(name)
    if not path.is_absolute() or ".." in path.parts:
        raise Rejected()
    if canonical and path.resolve(strict=True) != path:
        raise Rejected()
    return path


def _file_hash(
    path: Path, remaining: int, *, follow: bool = False, copy_to: Path | None = None,
) -> tuple[str, int]:
    flags = os.O_RDONLY | os.O_NONBLOCK
    if not follow:
        flags |= os.O_NOFOLLOW
    hasher = hashlib.sha256()
    with os.fdopen(os.open(path, flags), "rb") as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise Rejected()
        with (copy_to.open("xb") if copy_to is not None else nullcontext()) as target:
            while data := file.read(min(1_048_576, remaining + 1)):
                remaining -= len(data)
                if remaining < 0:
                    raise Rejected()
                hasher.update(data)
                if target is not None:
                    target.write(data)
    return hasher.hexdigest(), remaining


def file_digest(path: Path) -> str:
    """Measure an independently installed CLI without following a symlink."""
    return _file_hash(path, MAX_BUILD)[0]


def application_digest(interpreter: Path, pythonpath: Path) -> str:
    """Measure the supported offline interpreter and registered source tree."""
    return _application_digest(interpreter, pythonpath)


def _application_digest(interpreter: Path, pythonpath: Path, copy_to: Path | None = None) -> str:
    root = pythonpath / "contextplay"
    target_root = copy_to / "contextplay" if copy_to is not None else None
    if target_root is not None:
        target_root.mkdir(parents=True, mode=0o700)
    if root.is_symlink() or not (root / "worker.py").is_file():
        raise Rejected()
    interpreter_hash, remaining = _file_hash(interpreter, MAX_BUILD, follow=True)
    files: dict[str, str] = {}
    directories = [(root, 0)]
    entries = 0
    while directories:
        directory, depth = directories.pop()
        if depth > 16:
            raise Rejected()
        for path in directory.iterdir():
            entries += 1
            if entries > 4096:
                raise Rejected()
            if path.name == "__pycache__":
                continue
            if not SOURCE_PART.fullmatch(path.name):
                raise Rejected()
            kind = path.lstat().st_mode
            relative = path.relative_to(root)
            target = target_root / relative if target_root is not None else None
            if stat.S_ISDIR(kind):
                if target is not None:
                    target.mkdir(mode=0o700)
                directories.append((path, depth + 1))
            elif stat.S_ISREG(kind) and path.suffix != ".pyc":
                files[relative.as_posix()], remaining = _file_hash(path, remaining, copy_to=target)
            else:
                raise Rejected()
    return digest({"format": "contextplay-kit-worker-v1",
                   "interpreter": interpreter_hash, "files": files})


@dataclass(frozen=True)
class Local:
    """Operator-owned executable paths and local runtime limit."""

    cli: Path
    interpreter: Path
    pythonpath: Path
    scratch: Path
    timeout_seconds: int

    @classmethod
    def parse(cls, value: object) -> Local:
        """Validate the local paths before using them for a process."""
        fields = _mapping(value, {"cli", "interpreter", "pythonpath", "scratch", "timeout_seconds"})
        local = cls(_path(fields["cli"]), _path(fields["interpreter"], canonical=False),
                    _path(fields["pythonpath"]), _path(fields["scratch"]),
                    _integer(fields["timeout_seconds"], 1, 300))
        info = local.scratch.stat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise Rejected()
        if not local.pythonpath.is_dir() or not all(
            path.is_file() and os.access(path, os.X_OK) for path in (local.cli, local.interpreter)
        ):
            raise Rejected()
        return local


@dataclass(frozen=True)
class Catalog:
    """A snapshot of the private, live customer authorization catalog."""

    client: Document
    inventory: Document
    local: Local
    policy: Document
    artifacts: dict[str, Document]

    @classmethod
    def load(cls, path: Path) -> Catalog:
        """Read one small owner-only YAML file without following a final symlink."""
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
            info = os.fstat(file.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o600):
                raise Rejected()
            raw = file.read(MAX_CONFIG + 1)
        if len(raw) > MAX_CONFIG:
            raise Rejected()
        try:
            root = yaml.load(raw, Loader=PrivateLoader)
        except (yaml.YAMLError, RecursionError, UnicodeError):
            raise Rejected() from None
        root = _mapping(root, {"client", "inventory", "local", "policy", "artifacts"})
        client = _mapping(root["client"], {
            "url", "tenant", "project", "region", "actor", "signing_key_env", "control_public_key",
        })
        inventory = _mapping(root["inventory"], {
            "application", "cli", "framework", "codec", "cpu", "memory_mb", "slots",
        })
        for name in ("application", "cli"):
            _hash(inventory[name])
        if inventory["framework"] != FRAMEWORK or inventory["codec"] != CODEC:
            raise Rejected()
        for name in ("cpu", "memory_mb"):
            _integer(inventory[name], 1, 2**32 - 1)
        _integer(inventory["slots"], 1, 16)
        policy = _mapping(root["policy"], {"allowed_scopes", "allow_compare", "max_calls", "expires_at"})
        scopes = policy["allowed_scopes"]
        if (type(scopes) is not list or not 1 <= len(scopes) <= 2
                or any(not isinstance(scope, str) or scope not in TRACES for scope in scopes)
                or len(set(scopes)) != len(scopes)):
            raise Rejected()
        _bool(policy["allow_compare"])
        _integer(policy["max_calls"], 1, 4)
        _integer(policy["expires_at"], 1, 2**53 - 1)
        rows = root["artifacts"]
        if type(rows) is not list or len(rows) > 256:
            raise Rejected()
        artifacts = {}
        for row in rows:
            artifact = _mapping(row, {"brief", "audience", "instruction"})
            brief = _text(artifact["brief"], 512)
            _text(brief.split(":", 1)[0], 256)
            _text(artifact["audience"], 128)
            if artifact["instruction"] not in PROMPTS:
                raise Rejected()
            key = digest(artifact)
            if key in artifacts:
                raise Rejected()
            artifacts[key] = artifact
        return cls(client, inventory, Local.parse(root["local"]), policy, artifacts)

    def measured_inventory(self) -> Document:
        """Return an inventory whose two build identities are actually measured."""
        return {**self.inventory, "cli": file_digest(self.local.cli),
                "application": application_digest(self.local.interpreter, self.local.pythonpath)}

    def verify_build(self) -> None:
        """Require exact independently configured pins before local execution."""
        if self.measured_inventory() != self.inventory:
            raise Rejected()


@dataclass(frozen=True)
class Lease:
    """One authenticated attempt and its customer-local expiry."""

    session: str
    job_id: str
    attempt_id: str
    expires_at: int
    deadline: float
    task: Document

    @classmethod
    def parse(cls, grant: object, session: str, audience: str) -> Lease:
        """Bind the signed grant to this customer, session and attempt."""
        data = _mapping(grant, {
            "audience", "session", "job_id", "attempt_id", "attempt", "issued_at", "expires_at", "task",
        })
        task = data["task"]
        if data["session"] != session or data["audience"] != audience or type(task) is not dict:
            raise Rejected()
        _integer(data["attempt"], 1, 2**32 - 1)
        issued = _integer(data["issued_at"], 1, 2**53 - 1)
        expires = _integer(data["expires_at"], issued + 1, issued + 600)
        current = time.time()
        if issued > current + 5 or expires <= current:
            raise Rejected("DEADLINE")
        return cls(session, _uuid(data["job_id"]), _uuid(data["attempt_id"]), expires,
                   time.monotonic() + expires - current, task)

    def identity(self) -> Document:
        """Return the fenced identifiers accepted by the control service."""
        return {"session": self.session, "job_id": self.job_id, "attempt_id": self.attempt_id}

    def required_calls(self) -> int:
        """Return the exact offline execution count if the grant budget permits it."""
        arms = 2 if self.task["compare"] else 1
        calls = (1 if self.task["scope"] == "prompt" else 2) * arms
        if calls > self.task["max_calls"]:
            raise Rejected()
        return calls

    def authorize(self, catalog: Catalog) -> Document:
        """Match all signed task constraints to the current local catalog."""
        task = _mapping(self.task, {
            "application", "cli", "framework", "codec", "cpu", "memory_mb", "artifact",
            "policy", "policy_expires_at", "scope", "compare", "max_calls",
        })
        for name in ("application", "cli", "framework", "codec"):
            if task[name] != catalog.inventory[name]:
                raise Rejected()
        for name in ("cpu", "memory_mb"):
            _integer(task[name], 1, catalog.inventory[name])
        expires = _integer(task["policy_expires_at"], 1, 2**53 - 1)
        if (_hash(task["policy"]) != digest(catalog.policy)
                or expires != catalog.policy["expires_at"] or self.expires_at > expires
                or expires <= time.time()
                or task["scope"] not in catalog.policy["allowed_scopes"]
                or (_bool(task["compare"]) and not catalog.policy["allow_compare"])):
            raise Rejected()
        _integer(task["max_calls"], 1, catalog.policy["max_calls"])
        self.required_calls()
        source = catalog.artifacts.get(_hash(task["artifact"]))
        if source is None:
            raise Rejected()
        return source


def current_catalog(path: Path, baseline: Catalog, lease: Lease) -> tuple[Catalog, Document]:
    """Re-read the local authorization file and revoke changed inputs or pins."""
    try:
        catalog = Catalog.load(path)
    except (OSError, ValueError, RecursionError):
        raise Rejected() from None
    if (catalog.client != baseline.client or catalog.inventory != baseline.inventory
            or catalog.local != baseline.local):
        raise Rejected()
    return catalog, lease.authorize(catalog)


class Control(Protocol):
    """Signed, authenticated control transport exposed to the worker loop."""

    def call(self, op: str, body: Document) -> Document:
        """Send one scoped request and verify its signed response."""
        ...


class Health:
    """Share heartbeat freshness with local execution threads."""

    def __init__(
        self, request_started: float, ttl: int, stopped: threading.Event | None = None,
    ) -> None:
        self._stopped = stopped if stopped is not None else threading.Event()
        self._ttl = ttl
        self._trusted_until = request_started + ttl
        self._lock = threading.Lock()

    def check(self) -> None:
        """Stop work when the last acknowledged heartbeat is too old."""
        with self._lock:
            if self._stopped.is_set() or time.monotonic() >= self._trusted_until:
                raise Revoked()

    def renew(self, request_started: float) -> None:
        """Extend freshness from send time while the previous heartbeat is valid."""
        with self._lock:
            if self._stopped.is_set() or time.monotonic() >= self._trusted_until:
                raise Revoked()
            self._trusted_until = request_started + self._ttl


def _kill(process: subprocess.Popen[bytes]) -> None:
    # The unreaped, privately launched CLI pins the process-group identity.
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        # Darwin may report EPERM for a group containing only the exited leader.
        if not _exited(process):
            raise
    process.wait()


def _exited(process: subprocess.Popen[bytes]) -> bool:
    """Observe completion without releasing the process-group identity."""
    return os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None


def _json_object(raw: bytes) -> Document:
    value = json.loads(raw)
    if type(value) is not dict:
        raise Rejected("EXECUTION_FAILED")
    return value


def _cli(
    directory: Path, arguments: list[str], checkpoint: Callable[[], None],
) -> Document:
    checkpoint()
    env = {"HOME": str(directory), "TMPDIR": str(directory),
           "XDG_CACHE_HOME": str(directory / "cache"), "LC_ALL": "C",
           "CONTEXTPLAY_SUPERVISED_WORKER_GROUP": "1"}
    process = subprocess.Popen(
        [str(directory / "contextplay"), "--config", str(directory / "slides.yaml"), *arguments],
        cwd=directory, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, start_new_session=True,
    )
    try:
        assert process.stdout is not None
        output = bytearray()
        with selectors.DefaultSelector() as readers:
            readers.register(process.stdout, selectors.EVENT_READ)
            while True:
                checkpoint()
                if not readers.select(0.1):
                    continue
                chunk = os.read(process.stdout.fileno(), 65_536)
                if not chunk:
                    break
                output.extend(chunk)
                if len(output) > MAX_OUTPUT:
                    raise Rejected("EXECUTION_FAILED")
        while not _exited(process):
            checkpoint()
            time.sleep(0.02)
        _kill(process)
        if process.returncode != 0:
            raise Rejected("EXECUTION_FAILED")
        return _json_object(bytes(output))
    except BaseException:
        if process.returncode is None:
            _kill(process)
        raise
    finally:
        if process.stdout is not None:
            process.stdout.close()


def _materialize(catalog: Catalog, artifact: Document, directory: Path, budget: int) -> None:
    cli = directory / "contextplay"
    pythonpath = directory / "app"
    cli_hash, _ = _file_hash(catalog.local.cli, MAX_BUILD, copy_to=cli)
    application = _application_digest(catalog.local.interpreter, catalog.local.pythonpath, pythonpath)
    if cli_hash != catalog.inventory["cli"] or application != catalog.inventory["application"]:
        raise Rejected()
    cli.chmod(0o500)
    entry = {"brief": artifact["brief"], "audience": artifact["audience"]}
    config = {
        "platform": {"workflows": {}, "allow_ollama": False},
        "project": catalog.client["project"], "listen": "127.0.0.1:0",
        "database": "slides.sqlite3", "web_dir": "web",
        "worker": {"executable": str(catalog.local.interpreter), "pythonpath": str(pythonpath),
                   "timeout_ms": catalog.local.timeout_seconds * 1000, "max_inferences": budget,
                   "max_parallel": 1, "slides_max_attempts": 1},
        "seed_demo_invocation": False,
        "baseline": {"outline": {"instruction": OUTLINE},
                     "title": {"instruction": BASELINE, "include_audience": True}},
        "draft_prompt": SHORT, "available_prompts": list(PROMPTS), "layout_limit": 36,
        "entry": entry,
        "datasets": [{"id": "offline-holdout", "split": "holdout",
                      "cases": [{"id": "synthetic", "entry": {
                          "brief": "Page layout: Test fixture", "audience": "beginners",
                      }}]}],
    }
    (directory / "slides.yaml").write_bytes(rfc8785.dumps(config))
    (directory / "entry.json").write_bytes(rfc8785.dumps(entry))
    inputs = {"topic": entry["brief"].split(":", 1)[0], "audience": entry["audience"]}
    (directory / "inputs.json").write_bytes(rfc8785.dumps(inputs))
    (directory / "draft.txt").write_text(artifact["instruction"], encoding="utf-8")


def _plan_digest(plan: Document, lease: Lease) -> str:
    expected = lease.required_calls()
    if (plan.get("provider") != "offline" or plan.get("scope") != lease.task["scope"]
            or plan.get("compare") is not lease.task["compare"] or plan.get("inferences") != expected
            or plan.get("max_attempts") != expected or plan.get("blockers") != []
            or any(plan.get(name) != 0 for name in ("fixture_reads", "tool_executions", "live_writes"))):
        raise Rejected("EXECUTION_FAILED")
    return _hash(plan.get("plan_digest"))


def _outcome(report: Document, lease: Lease, plan_digest: str) -> Document:
    scope, compare = lease.task["scope"], lease.task["compare"]
    if (report.get("scope") != scope or report.get("status") != "completed"
            or ("baseline" in report) != compare
            or type(report.get("plan")) is not dict or _plan_digest(report["plan"], lease) != plan_digest):
        raise Rejected("EXECUTION_FAILED")
    expected = 1 if scope == "prompt" else 2
    request_arms = []
    response_arms = []
    for name in ("baseline", "candidate") if compare else ("candidate",):
        arm = report.get(name)
        if type(arm) is not dict or arm.get("trace") != TRACES[scope]:
            raise Rejected("EXECUTION_FAILED")
        if arm.get("counts") != {"model": expected, "fixture_read": 0, "tool": 0, "write": 0}:
            raise Rejected("EXECUTION_FAILED")
        calls = arm.get("calls")
        if type(calls) is not list or len(calls) != expected:
            raise Rejected("EXECUTION_FAILED")
        requests = []
        for call in calls:
            request = call.get("request") if type(call) is dict else None
            if type(request) is not dict or request.get("model") != "offline":
                raise Rejected("EXECUTION_FAILED")
            requests.append(request)
        if "result" not in arm:
            raise Rejected("EXECUTION_FAILED")
        request_arms.append(requests)
        response_arms.append(arm["result"])
    return {"request_sha256": digest(request_arms),
            "response_sha256": digest(response_arms),
            "policy": lease.task["policy"], "calls": lease.required_calls(), "tools": 0, "writes": 0}


def execute(
    path: Path, baseline: Catalog, lease: Lease, health: Health, cancelled: threading.Event,
) -> Document:
    """Stage, preview and execute one fresh local job and reduce it to wire-safe evidence."""
    local_deadline = time.monotonic() + baseline.local.timeout_seconds

    def checkpoint() -> None:
        if cancelled.is_set():
            raise Revoked()
        health.check()
        if (time.monotonic() >= min(local_deadline, lease.deadline) or time.time() >= lease.expires_at):
            raise Rejected("DEADLINE")
        current_catalog(path, baseline, lease)

    try:
        checkpoint()
        catalog, artifact = current_catalog(path, baseline, lease)
        with TemporaryDirectory(prefix="job-", dir=catalog.local.scratch) as scratch:
            directory = Path(scratch)
            _materialize(catalog, artifact, directory, lease.required_calls())
            draft = _cli(directory, ["draft", "--file", "draft.txt"], checkpoint)
            draft_id = _uuid(draft.get("id"))
            scope = lease.task["scope"]
            command = ["replay", "--mode", scope, "--draft", draft_id,
                       "--expected-slot-hash", digest(BASELINE)]
            command += ["--entry", "entry.json"] if scope == "workflow" else ["--inputs", "inputs.json"]
            if lease.task["compare"]:
                command.append("--compare")
            preview = _cli(directory, [*command, "--dry-run"], checkpoint)
            plan_digest = _plan_digest(preview, lease)
            catalog.verify_build()
            report = _cli(directory, [*command, "--expected-plan-digest", plan_digest], checkpoint)
            outcome = _outcome(report, lease, plan_digest)
            catalog.verify_build()
            checkpoint()
            return outcome
    except (OSError, ValueError, RecursionError):
        raise Rejected("EXECUTION_FAILED") from None


@dataclass
class Running:
    """A bounded local thread and its independent revocation signal."""

    lease: Lease
    cancelled: threading.Event
    future: Future[Document]


def work(
    path: Path, baseline: Catalog, control: Control, once: bool,
    stopped: threading.Event | None = None,
) -> None:
    """Enroll once and maintain outbound heartbeats until local work drains."""
    stopping = stopped if stopped is not None else threading.Event()
    baseline.verify_build()
    started = time.monotonic()
    enrollment = _mapping(control.call("enroll", {"inventory": baseline.inventory}),
                          {"session", "heartbeat_seconds"})
    session = _uuid(enrollment["session"])
    ttl = _integer(enrollment["heartbeat_seconds"], 2, 120)
    health = Health(started, ttl, stopping)
    interval = min(ttl / 3, 1.0)
    next_beat = 0.0
    active: dict[str, Running] = {}
    consumed: dict[str, float] = {}
    submitted = False

    def heartbeat() -> set[str]:
        nonlocal next_beat
        health.check()
        began = time.monotonic()
        reply = _mapping(control.call("heartbeat", {"session": session}), {"active"})
        activity = reply["active"]
        if type(activity) is not list or len(activity) > baseline.inventory["slots"]:
            raise Rejected()
        accepted = {_uuid(identifier) for identifier in activity}
        if len(accepted) != len(activity):
            raise Rejected()
        health.renew(began)
        next_beat = began + interval
        for identifier, running in active.items():
            if identifier not in accepted:
                running.cancelled.set()
        return accepted

    def report(running: Running, *, result: Document | None = None, failure: str | None = None) -> None:
        lease = running.lease
        if (running.cancelled.is_set() or lease.attempt_id not in heartbeat()
                or time.monotonic() >= lease.deadline or time.time() >= lease.expires_at):
            return
        body = lease.identity()
        if result is not None:
            try:
                current_catalog(path, baseline, lease)
            except (Rejected, OSError, ValueError):
                failure, result = "DENIED", None
        op = "complete" if result is not None else "fail"
        body.update({"result": result} if result is not None else {"code": failure})
        health.check()
        if time.monotonic() >= lease.deadline or time.time() >= lease.expires_at:
            return
        try:
            control.call(op, body)
        except CustomerError as error:
            if error.code == "STALE_ATTEMPT":
                return
            if op != "complete" or error.code != "UNAVAILABLE":
                raise
            # The first completion may have committed. Use the same result and
            # fence with a fresh wire nonce and no intervening attempt lookup.
            health.check()
            if time.monotonic() >= lease.deadline or time.time() >= lease.expires_at:
                return
            try:
                current_catalog(path, baseline, lease)
            except Rejected:
                return
            try:
                control.call(op, body)
            except CustomerError as retry:
                if retry.code != "STALE_ATTEMPT":
                    raise

    # Keep the verified inventory local. All threads can independently observe the
    # monotonic heartbeat deadline while the control thread is waiting on network I/O.
    with ThreadPoolExecutor(max_workers=baseline.inventory["slots"]) as pool:
        try:
            while not stopping.is_set():
                if time.monotonic() >= next_beat:
                    heartbeat()
                for identifier, running in list(active.items()):
                    if not running.future.done():
                        continue
                    active.pop(identifier)
                    try:
                        result = running.future.result()
                    except Revoked:
                        continue
                    except Rejected as error:
                        report(running, failure=error.code)
                    else:
                        report(running, result=result)
                if once and submitted:
                    if not active:
                        return
                elif len(active) < baseline.inventory["slots"]:
                    health.check()
                    now = time.monotonic()
                    consumed = {key: expiry for key, expiry in consumed.items() if expiry > now}
                    grant = _mapping(control.call("pull", {"session": session}), {"grant"})["grant"]
                    if grant is None:
                        if once:
                            return
                    else:
                        submitted = True
                        lease = Lease.parse(grant, session, baseline.client["actor"])
                        if lease.attempt_id in consumed:
                            raise Rejected()
                        consumed[lease.attempt_id] = lease.deadline
                        recent = heartbeat()
                        if lease.attempt_id in recent:
                            cancelled = threading.Event()
                            future = pool.submit(execute, path, baseline, lease, health, cancelled)
                            active[lease.attempt_id] = Running(lease, cancelled, future)
                stopping.wait(0.1)
        finally:
            for running in active.values():
                running.cancelled.set()


def main() -> None:
    """Describe local pins or run the private customer worker."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    options = parser.add_mutually_exclusive_group()
    options.add_argument("--once", action="store_true")
    options.add_argument("--describe", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    stopped = threading.Event()

    def stop(_number: int, _frame: object) -> None:
        stopped.set()

    signal.signal(signal.SIGTERM, stop)
    try:
        catalog = Catalog.load(args.config)
        if args.describe:
            description = {"inventory": catalog.measured_inventory(),
                           "policy": digest(catalog.policy), "artifacts": sorted(catalog.artifacts)}
            os.write(1, rfc8785.dumps(description) + b"\n")
        else:
            work(args.config, catalog, Client(catalog.client), args.once, stopped)
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except (CustomerError, Rejected, Revoked, OSError, ValueError):
        if not stopped.is_set():
            LOG.error("customer worker stopped")
            raise SystemExit(1) from None


if __name__ == "__main__":
    main()

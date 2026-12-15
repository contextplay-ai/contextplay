"""Exercise three offline execution profiles and the durable customer-worker boundary."""

from __future__ import annotations

import base64
import importlib.util
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from uuid import uuid4

import httpx
import rfc8785
import yaml
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path.cwd()
sys.path.insert(0, str(ROOT / "scripts"))
from customer_client import SIGNATURE, Client, CustomerError
from customer_worker import application_digest, file_digest

BUILD = ROOT / ("target/release" if sys.argv[1:] == ["--release"] else "target/debug")
CONTROL = BUILD / "contextplay-customer"
CLI = BUILD / "contextplay"
PYTHON = ROOT / ".venv/bin/python"
ARTIFACT = {
    "brief": "Keyboard shortcuts: Use the keys to navigate faster.",
    "audience": "beginners",
    "instruction": "Write a short title.",
}
PRIVATE = {
    "brief": "orchid-boundary-8adfe: Never export this private prompt",
    "audience": "canary-local-17e3",
    "instruction": "Write a question.",
}
LOG = logging.getLogger(__name__)
Doc = dict[str, Any]


def digest(value: Any) -> str:
    """Hash exactly the canonical data rather than one SDK's serialized bytes."""
    return sha256(rfc8785.dumps(value)).hexdigest()


def write(path: Path, value: Doc) -> None:
    """Replace an owner-only operator file atomically."""
    temp = path.with_suffix(".next")
    temp.write_bytes(rfc8785.dumps(value))
    temp.chmod(0o600)
    temp.replace(path)


@contextmanager
def refused(*codes: str) -> Iterator[None]:
    """Require a specific signed denial or a local verification failure."""
    try:
        yield
    except CustomerError as exc:
        assert exc.code in codes, (codes, exc.code)
    else:
        raise AssertionError(f"Expected refusal {codes}")


class Lab:
    """One private database, two submitters, two worker identities and real processes."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.control = root / "control"
        self.control.mkdir(mode=0o700)
        self.scratch = root / "scratch"
        self.scratch.mkdir(mode=0o700)
        self.env = {"HOME": str(root), "PATH": os.environ["PATH"], "LC_ALL": "C"}
        self.keys: dict[str, str] = {}
        self.public: dict[str, str] = {}
        for role in ["authority", "owner", "peer", "worker", "spare"]:
            seed = Ed25519PrivateKey.generate()
            self.keys[role] = base64.b64encode(seed.private_bytes_raw()).decode()
            self.public[role] = base64.b64encode(
                seed.public_key().public_bytes_raw()
            ).decode()
            os.environ["LAB_" + role] = self.keys[role]
        self.source = root / "source"
        shutil.copytree(
            ROOT / "sdk/python/contextplay",
            self.source / "contextplay",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        self.inventory = {
            "application": application_digest(PYTHON, self.source),
            "cli": file_digest(CLI),
            "framework": "contextplay-0.1.0",
            "codec": "slides-v1",
            "cpu": 2,
            "memory_mb": 512,
            "slots": 2,
        }
        self.scope = {"tenant": "sandbox", "project": "studio", "region": "lab"}
        self.policy = {
            "allowed_scopes": ["prompt", "workflow"],
            "allow_compare": True,
            "max_calls": 4,
            "expires_at": int(time.time()) + 1800,
        }
        self.tasks = [
            self.task(scope, compare)
            for scope in ("prompt", "workflow")
            for compare in (False, True)
        ] + [self.task("prompt", False, PRIVATE)]
        self.settings: Doc = dict(
            **self.scope,
            listen="127.0.0.1:0",
            database="control.sqlite",
            signing_key_env="LAB_authority",
            operators={a: self.public[a] for a in ["owner", "peer"]},
            workers={
                a: {"public_key": self.public[a], "inventory": self.inventory}
                for a in ["worker", "spare"]
            },
            tasks=self.tasks,
            heartbeat_seconds=5,
            lease_seconds=60,
            max_attempts=2,
            max_running=2,
            max_jobs=128,
        )
        self.path = self.control / "server.yaml"
        self.local = root / "worker.yaml"
        self.operator = root / "owner.yaml"
        self.server: subprocess.Popen[str] | None = None
        self.log = ""
        self.url = ""

    def task(self, scope: str, compare: bool, source: Doc = ARTIFACT) -> Doc:
        """Make a descriptor with no source body, shell command, credential or file path."""
        return {
            **{k: v for k, v in self.inventory.items() if k != "slots"},
            "policy": digest(self.policy),
            "policy_expires_at": self.policy["expires_at"],
            "artifact": digest(source),
            "scope": scope,
            "compare": compare,
            "max_calls": (1 if scope == "prompt" else 2) * (1 + compare),
        }

    def client(self, actor: str) -> Client:
        """Select one isolated identity."""
        return Client(
            dict(
                **self.scope,
                url=self.url,
                actor=actor,
                signing_key_env="LAB_" + actor,
                control_public_key=self.public["authority"],
            )
        )

    def catalog(self) -> Doc:
        """Allow only the private fixture and the standard three-way control."""
        return {
            "client": self.client("worker").config,
            "inventory": self.inventory,
            "local": {
                "cli": str(CLI),
                "interpreter": str(PYTHON),
                "pythonpath": str(self.source),
                "scratch": str(self.scratch),
                "timeout_seconds": 30,
            },
            "policy": self.policy,
            "artifacts": [ARTIFACT, PRIVATE],
        }

    def start(self) -> None:
        """Provision the loopback control as a process with only its own identity."""
        write(self.path, self.settings)
        self.server = subprocess.Popen(
            [CONTROL, "--config", self.path],
            cwd=self.control,
            env={**self.env, "LAB_authority": self.keys["authority"]},
            stderr=subprocess.PIPE,
            text=True,
        )
        assert self.server.stderr
        line = self.server.stderr.readline()
        assert line.startswith("ContextPlay customer control at http://127.0.0.1:"), (
            line
        )
        self.url = line.split()[-1]
        write(self.local, self.catalog())
        write(self.operator, self.client("owner").config)

    def stop(self) -> None:
        """Terminate just this test authority."""
        if self.server:
            self.server.terminate()
            self.server.wait(timeout=8)
            assert self.server.stderr
            self.log += self.server.stderr.read()
            self.server.stderr.close()
            self.server = None

    def run(
        self, script: str, actor: str, *args: str, check: bool = True
    ) -> subprocess.CompletedProcess[str]:
        """Invoke a trusted command with one role key and capture both streams for leak checks."""
        cfg = self.local if actor == "worker" else self.operator
        result = subprocess.run(
            [PYTHON, ROOT / "scripts" / script, "--config", cfg, *args],
            check=False,
            env={**self.env, "LAB_" + actor: self.keys[actor]},
            text=True,
            capture_output=True,
            cwd=self.root,
            timeout=65,
        )
        self.log += result.stdout + result.stderr
        if check:
            assert result.returncode == 0, result.stderr[:200]
        return result

    def check_disclosure(self) -> None:
        """Inspect control files and process output for the private fixture and signing seeds."""
        data = self.log.encode() + b"".join(
            p.read_bytes() for p in self.control.iterdir() if p.is_file()
        )
        for marker in [
            *PRIVATE.values(),
            ARTIFACT["brief"],
            ARTIFACT["instruction"],
            *self.keys.values(),
            str(self.scratch),
            str(self.source),
        ]:
            assert marker.encode() not in data
        assert not list(self.scratch.iterdir())


def fences(lab: Lab) -> None:
    """Check authenticated enrollment, concurrency, restart, replay, loss and cancellation."""
    owner, peer, worker = [lab.client(actor) for actor in ("owner", "peer", "worker")]
    with refused("FORBIDDEN"):
        worker.call("submit", {})
    with refused("FORBIDDEN"):
        owner.call("pull", {})
    with refused("INVENTORY_DENIED"):
        worker.call("enroll", {"inventory": dict(lab.inventory, slots=3)})
    with refused("TASK_DENIED"):
        owner.call(
            "submit", {"key": str(uuid4()), "task": dict(lab.tasks[0], policy="0" * 64)}
        )
    for field in ("project", "tenant", "region", "actor"):
        with refused("INVALID_REPLY"):
            Client({**owner.config, field: "other"}).call(
                "status", {"job_id": str(uuid4())}
            )
    with refused("INVALID_REPLY"):
        Client(dict(owner.config, control_public_key=lab.public["peer"])).call(
            "status", {}
        )
    submit = {"key": str(uuid4()), "task": lab.tasks[0]}
    raw, sig = owner.prepare("submit", submit)
    endpoint = lab.url + "/v1/customer/"

    def send(action: str, message: bytes = raw) -> httpx.Response:
        return httpx.post(
            endpoint + action,
            content=message,
            headers={SIGNATURE: sig},
            trust_env=False,
        )

    assert send("submit", b"x" * 16385).status_code == 413
    assert (
        httpx.post(
            endpoint + "submit",
            content=raw,
            headers=[(SIGNATURE, sig)] * 2,
            trust_env=False,
        ).status_code
        == 401
    )
    assert send("cancel").status_code == 401
    assert send("submit", raw + b" ").status_code == 401
    response = send("submit")
    receipt = owner.verify(raw, response.content, 202, response.headers[SIGNATURE])
    with refused("INVALID_REPLY"):
        owner.verify(
            owner.prepare("submit", submit)[0],
            response.content,
            202,
            response.headers[SIGNATURE],
        )
    with refused("INVALID_REPLY"):
        owner.verify(raw, response.content + b" ", 202, response.headers[SIGNATURE])
    assert send("submit").status_code == 409
    lab.stop()
    lab.start()
    endpoint = lab.url + "/v1/customer/"
    assert send("submit").status_code == 409
    owner, peer, worker, spare = [
        lab.client(actor) for actor in ("owner", "peer", "worker", "spare")
    ]
    job = {"job_id": receipt["job_id"]}
    with ThreadPoolExecutor(4) as pool:
        assert all(
            result == receipt
            for result in pool.map(lambda _: owner.call("submit", submit), range(4))
        )
    with refused("SUBMISSION_CONFLICT"):
        owner.call("submit", dict(submit, task=lab.tasks[1]))
    for op in ("status", "cancel"):
        with refused("NOT_FOUND"):
            peer.call(op, job)

    def enroll(client: Client) -> Doc:
        return {
            "session": client.call("enroll", {"inventory": lab.inventory})["session"]
        }

    session = enroll(worker)
    with ThreadPoolExecutor(4) as pool:
        grants = list(
            pool.map(lambda _: worker.call("pull", session)["grant"], range(4))
        )
    (grant,) = [g for g in grants if g]
    assert grant["job_id"] == job["job_id"] and grant["attempt"] == 1
    assert worker.call("heartbeat", session)["active"] == [grant["attempt_id"]]
    old = {**session, **job, "attempt_id": grant["attempt_id"], "code": "DENIED"}
    with refused("STALE_ATTEMPT"):
        spare.call("fail", old)
    time.sleep(lab.settings["heartbeat_seconds"] + 0.1)
    with refused("STALE_SESSION"):
        worker.call("heartbeat", session)
    other = enroll(spare)
    next_grant = spare.call("pull", other)["grant"]
    assert next_grant["job_id"] == job["job_id"] and next_grant["attempt"] == 2
    assert next_grant["attempt_id"] != grant["attempt_id"]
    with refused("STALE_ATTEMPT"):
        worker.call("fail", old)
    assert owner.call("cancel", job)["state"] == "cancelled"
    with refused("STALE_ATTEMPT"):
        spare.call("fail", {**old, **other, "attempt_id": next_grant["attempt_id"]})
    assert spare.call("heartbeat", other) == {"active": []}
    assert owner.call("status", job)["attempts"] == 2
    lab.stop()
    for overrides in [
        {"region": "another"},
        {"database": ":memory:"},
        {"database": "file:test?mode=memory"},
        {"operators": {"owner": lab.public["worker"]}},
    ]:
        write(lab.path, dict(lab.settings, **overrides))
        drift = subprocess.run(
            [CONTROL, "--config", lab.path],
            check=False,
            env={**lab.env, "LAB_authority": lab.keys["authority"]},
            capture_output=True,
            timeout=5,
        )
        assert drift.returncode != 0
    lab.start()
    assert lab.client("owner").call("status", job)["state"] == "cancelled"
    LOG.info(
        "Customer ledger passed signed inventory, scoped authority, restart, nonce, claim race, missed heartbeat and stale worker fences"
    )


def summarize(report: Doc, task: Doc) -> Doc:
    """Derive only public request and response digests plus observed policy decisions."""
    calls = 0
    prompt = task["scope"] == "prompt"
    assert ("baseline" in report) == task["compare"]
    requests = []
    outputs = []
    for side in ["baseline", "candidate"] if task["compare"] else ["candidate"]:
        arm = report[side]
        assert arm["trace"] == (["title"] if prompt else ["outline", "title", "layout"])
        assert arm["counts"] == {
            "model": 1 if prompt else 2,
            "fixture_read": 0,
            "tool": 0,
            "write": 0,
        }
        calls += arm["counts"]["model"]
        requests.append([c["request"] for c in arm["calls"]])
        outputs.append(arm["result"])
    assert calls == task["max_calls"]
    assert all(r["model"] == "offline" for arm in requests for r in arm)
    return {
        "request_sha256": digest(requests),
        "response_sha256": digest(outputs),
        "calls": calls,
        "tools": 0,
        "writes": 0,
    }


def profiles(lab: Lab, pilot: Any) -> None:
    """Compare the same approved edit across local, PostgreSQL team and customer lanes."""
    root = lab.root / "developer"
    root.mkdir()
    config = yaml.safe_load(Path("config.yaml").read_text())
    config.update(seed_demo_invocation=False)
    config["platform"]["workflows"] = {}
    config["worker"].update(executable=str(PYTHON), pythonpath=str(ROOT / "sdk/python"))
    path = root / "local.yaml"
    write(path, config)

    def cli(*parts: str, data: Doc | None = None) -> Doc:
        return json.loads(
            subprocess.check_output(
                [CLI, "--config", path, *parts],
                cwd=root,
                env=lab.env,
                input=rfc8785.dumps(data) if data else None,
                timeout=40,
            )
        )

    initial = cli("workspace")
    regional = pilot.call("workspace", explicit=False).json()
    assert not initial["invocations"] and not regional["invocations"]
    refs = pilot.call("plan-inputs").json()
    draft = cli("draft", "--instruction", ARTIFACT["instruction"])
    version = {
        "binding": "slides/title",
        "slot": "instruction",
        "operation": "replace",
        "expected_digest": refs["expected_digest"],
        "value": ARTIFACT["instruction"],
    }
    description = json.loads(
        lab.run("customer_worker.py", "worker", "--describe").stdout
    )
    assert description == {
        "inventory": lab.inventory,
        "policy": digest(lab.policy),
        "artifacts": sorted([digest(ARTIFACT), digest(PRIVATE)]),
    }
    for index in (0, 2, 3, 1):
        task = lab.tasks[index]
        scope = task["scope"]
        isolated = scope == "prompt"
        params = ["replay", "--mode", scope, "--draft", draft["id"]]
        data = None
        if isolated:
            params += ["--inputs", "-"]
            data = {"topic": "Keyboard shortcuts", "audience": "beginners"}
        if task["compare"]:
            params.append("--compare")
        preview = cli(*params, "--dry-run", data=data)
        assert (
            preview["inferences"] == task["max_calls"] and preview["live_writes"] == 0
        )
        local = cli(
            *params, "--expected-plan-digest", preview["plan_digest"], data=data
        )
        source = (
            {"typed_input_id": refs["typed_input_id"]}
            if isolated
            else {"entry_id": refs["entry_id"], "build_digest": refs["build_digest"]}
        )
        plan = pilot.call(
            "plans",
            {
                "base": refs["base"],
                "edit": version,
                "compare": task["compare"],
                "max_calls": task["max_calls"],
                "effect_policy": "inert",
                "scope": scope,
                "input": source,
            },
            schema="Plan",
        ).json()
        assert plan["max_calls"] == task["max_calls"]
        queued = pilot.call(
            "experiments", {"plan_id": plan["id"], "digest": plan["digest"]}, code=202
        ).json()
        pilot.worker()
        team = pilot.call("jobs/" + queued["id"], explicit=False).json()
        assert team["state"] == "complete"
        task_path = lab.root / "task.yaml"
        write(task_path, task)
        ticket = json.loads(
            lab.run(
                "customer_client.py",
                "owner",
                "submit",
                "--task",
                str(task_path),
                "--key",
                str(uuid4()),
            ).stdout
        )
        lab.run("customer_worker.py", "worker", "--once")
        completed = json.loads(
            lab.run("customer_client.py", "owner", "status", ticket["job_id"]).stdout
        )
        assert completed["state"] == "completed" and completed["attempts"] == 1, (
            completed
        )
        returned = completed["result"]
        assert returned.pop("policy") == digest(lab.policy)
        direct = summarize(local, task)
        assert direct == summarize(team["result"], task) == returned
        LOG.info(
            "Parity %s compare=%s %s",
            scope,
            task["compare"],
            json.dumps(direct, sort_keys=True),
        )
        assert not list(lab.scratch.iterdir())
    for before, after in [
        (initial, cli("workspace")),
        (regional, pilot.call("workspace", explicit=False).json()),
    ]:
        assert all(before[k] == after[k] for k in ["channel", "audit"])


def private_jobs(lab: Lab) -> None:
    """Deny a missing source, then process a fresh job without exporting its contents."""
    owner = lab.client("owner")

    def job() -> Doc:
        return {
            "job_id": owner.call(
                "submit", {"task": lab.tasks[-1], "key": str(uuid4())}
            )["job_id"]
        }

    missing = job()
    write(lab.local, dict(lab.catalog(), artifacts=[ARTIFACT]))
    lab.run("customer_worker.py", "worker", "--once")
    denied = owner.call("status", missing)
    assert denied["state"] == "failed" and denied["code"] == "DENIED", denied
    write(lab.local, lab.catalog())
    accepted = job()
    lab.run("customer_worker.py", "worker", "--once")
    assert owner.call("status", accepted)["state"] == "completed"
    assert owner.call("status", missing) == denied
    assert (
        lab.run(
            "customer_client.py",
            "owner",
            "submit",
            "--task",
            str(lab.local),
            "--key",
            str(uuid4()),
            check=False,
        ).returncode
        == 1
    )
    LOG.info(
        "Customer worker enforced local source withdrawal and kept the previous failure terminal"
    )


def active_revocation(lab: Lab) -> None:
    """Hold two real children in private scratch, revoke independently and reuse capacity."""
    markers, release = lab.root / "ready", lab.root / "release"
    markers.mkdir()
    # Instrument only this copy, before the customer independently pins its bytes.
    source = lab.source / "contextplay/worker.py"
    text = source.read_text()
    assert text.count("    raise SystemExit(main())") == 1
    source.write_text(
        text.replace(
            "    raise SystemExit(main())",
            f"""
    import os, time
    from pathlib import Path
    if any(k.startswith(('LAB_', 'CONTEXTPLAY_TOKEN')) for k in os.environ):
        raise SystemExit(51)
    marker = Path({str(markers)!r}) / str(os.getpid())
    pending = marker.parent.parent / ("ready-" + marker.name)
    pending.write_text(str(os.getpgid(0)))
    pending.replace(marker)
    for _ in range(300):
        if Path({str(release)!r}).exists():
            break
        time.sleep(0.1)
    else:
        raise SystemExit(52)
    raise SystemExit(main())""",
        )
    )
    lab.inventory["application"] = application_digest(PYTHON, lab.source)
    for task in lab.tasks:
        task["application"] = lab.inventory["application"]
    lab.tasks.append(lab.task("workflow", False, PRIVATE))
    lab.start()
    owner = lab.client("owner")

    def enqueue(task: Doc) -> Doc:
        return {
            "job_id": owner.call("submit", {"key": str(uuid4()), "task": task})[
                "job_id"
            ]
        }

    first, second = enqueue(lab.tasks[2]), enqueue(lab.tasks[-1])
    proc = subprocess.Popen(
        [PYTHON, ROOT / "scripts/customer_worker.py", "--config", lab.local],
        cwd=lab.root,
        env={**lab.env, "LAB_worker": lab.keys["worker"]},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    def until(predicate: Callable[[], bool]) -> None:
        deadline = time.monotonic() + 18
        while not predicate():
            assert time.monotonic() < deadline and proc.poll() is None, (
                owner.call("status", first),
                owner.call("status", second),
            )
            time.sleep(0.1)

    try:
        until(lambda: len(list(markers.iterdir())) == 2)
        for marker in markers.iterdir():
            pid = int(marker.name)
            group = int(marker.read_text())
            assert group != pid and group == os.getsid(pid) == os.getpgid(pid)
        for job in (first, second):
            assert owner.call("status", job)["state"] == "running"
        assert owner.call("cancel", first)["state"] == "cancelled"
        write(lab.local, dict(lab.catalog(), artifacts=[ARTIFACT]))
        until(lambda: owner.call("status", second)["state"] == "failed")
        assert owner.call("status", second)["code"] == "DENIED"
        until(lambda: not any(lab.scratch.iterdir()))

        def stopped() -> bool:
            for marker in markers.iterdir():
                try:
                    os.kill(int(marker.name), 0)
                except ProcessLookupError:
                    continue
                return False
            return True

        until(stopped)
        release.touch()
        fresh = enqueue(lab.tasks[2])
        until(lambda: owner.call("status", fresh)["state"] == "completed")
        assert owner.call("status", first)["state"] == "cancelled"
        assert owner.call("status", second)["state"] == "failed"
    finally:
        proc.terminate()
        try:
            out, err = proc.communicate(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            raise
        lab.log += out + err
    assert proc.returncode == 0
    LOG.info(
        "Customer worker stopped two running children on cancellation and local withdrawal, cleaned scratch and reused capacity"
    )


def main() -> None:
    """Run the isolated fixtures without inheriting deployment keys or configured endpoints."""
    if not __debug__:
        raise RuntimeError("Enable assertions for this suite.")
    spec = importlib.util.spec_from_file_location("kit_fixture", "tests/kit-api.py")
    assert spec and spec.loader
    kit = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(kit)
    kit.BINARY = CLI
    with TemporaryDirectory(prefix="cp-revocation-") as scratch:
        lab = Lab(Path(scratch).resolve())
        try:
            active_revocation(lab)
        finally:
            lab.stop()
        lab.check_disclosure()
    with TemporaryDirectory(prefix="cp-customer-") as scratch:
        lab = Lab(Path(scratch).resolve())
        try:
            lab.start()
            fences(lab)
            kit.scenarios = lambda pilot: profiles(lab, pilot)
            kit.main()
            private_jobs(lab)
        finally:
            lab.stop()
        lab.check_disclosure()
    LOG.info(
        "Customer worker passed three-profile parity, offline effects, local authorization and metadata-only control"
    )


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    main()

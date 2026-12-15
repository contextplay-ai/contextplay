"""Check the live team API against the public kit schemas and transaction fences."""

from __future__ import annotations

import base64
import errno
import json
import logging
import os
import secrets
import shlex
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from uuid import uuid4

import httpx
import jsonschema
import rfc8785
import yaml
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

LOG = logging.getLogger(__name__)
BINARY = Path("target/debug/contextplay").resolve()
PROFILE = "x-contextplay-contract"
CONTRACTS = Path(__file__).resolve().parents[1] / "contracts"
SCHEMAS = json.loads((CONTRACTS / "kit-v1.schemas.json").read_text())
EXAMPLE = json.loads((CONTRACTS / "kit-v1.prompt.json").read_text())


def token() -> str:
    """Return a disposable key usable by the example team configuration."""
    return base64.b64encode(secrets.token_bytes(32)).decode()


class Pilot:
    """One isolated tenant, project, database, and ephemeral server per test suite."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.config = root / "config.yaml"
        self.team = root / "team.yaml"
        self.env = {
            "PATH": os.environ["PATH"],
            "LC_ALL": "C",
            "HOME": str(root),
            "TMPDIR": str(root),
            "CONTEXTPLAY_DB_URL": f"host={root} user=contextplay dbname=postgres",
            "CONTEXTPLAY_SIGNING_KEY": token(),
            "CONTEXTPLAY_SANDBOX_KEY": token(),
        }
        policy = yaml.safe_load(Path("team.example.yaml").read_text())
        self.actors = {"author": token(), "peer": token(), "reviewer": token()}
        members = policy["tenants"][0]["members"]
        members.append(dict(members[0], actor="peer", token_env="PEER_TOKEN"))
        for member in members:
            self.env[member["token_env"]] = self.actors[member["actor"]]
        policy.update(region="lab", source_grants="grants.yaml", poll_ms=100)
        self.team.write_text(json.dumps(policy))
        self.grant()
        self.cluster = root / "postgres"
        self.control = ["pg_ctl", "-D", str(self.cluster)]
        self.args = ["--config", str(self.config)]
        self.url = ""

    def grant(self, enabled: bool = True) -> None:
        """Update the live source permission independently of stored requests."""
        rule = {
            "project": "studio",
            "tenant": "sandbox",
            "region": "lab",
            "workflow": "@slides",
            "actors": list(self.actors),
            "expires_at": int(time.time()) + 1800,
        }
        (self.root / "grants.yaml").write_text(
            json.dumps({"grants": [rule] if enabled else []})
        )

    def command(self, *args: str) -> str:
        """Execute a trusted local fixture command."""
        return subprocess.check_output(
            args, text=True, env=self.env, cwd=self.root, timeout=45
        ).strip()

    def sql(self, query: str) -> str:
        """Read or alter only this suite's temporary cluster."""
        return self.command(
            "psql",
            "-XAtq",
            "-v",
            "ON_ERROR_STOP=1",
            self.env["CONTEXTPLAY_DB_URL"],
            "-c",
            query,
        )

    def start(
        self, ttl: int = 900, executable: Path | None = None,
        *, workflows: dict[str, str] | None = None, timeout_ms: int | None = None,
    ) -> None:
        """Boot the test worker and service configuration with the same plan TTL."""
        cfg = yaml.safe_load(Path("config.yaml").read_text())
        cfg["seed_demo_invocation"] = False
        cfg["platform"].update(plan_ttl_seconds=ttl, workflows=workflows or {})
        cfg["worker"].update(
            executable=str(executable or Path.cwd() / ".venv/bin/python"),
            pythonpath=str(Path.cwd() / "sdk/python"),
        )
        if timeout_ms is not None:
            cfg["worker"]["timeout_ms"] = timeout_ms
        self.config.write_text(yaml.safe_dump(cfg))
        self.server = subprocess.Popen(
            [
                BINARY,
                *self.args,
                "serve",
                "--team",
                self.team,
                "--listen",
                "127.0.0.1:0",
            ],
            env=self.env,
            cwd=self.root,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert self.server.stderr
        for line in self.server.stderr:
            if line.startswith("ContextPlay at "):
                self.url = line.strip().split()[-1] + "/v1/projects/studio/"
                return
        raise RuntimeError("Service startup failed")

    def stop(self) -> None:
        """Stop only the process started by this fixture."""
        self.server.terminate()
        self.server.wait(timeout=10)
        if self.server.stderr:
            self.server.stderr.close()

    def worker(self) -> None:
        """Run one real leased worker."""
        self.command(
            str(BINARY), *self.args, "worker", "--team", str(self.team), "--once"
        )

    def call(
        self,
        route: str,
        data: Any = None,
        *,
        code: int | tuple[int, ...] = 200,
        actor: str = "author",
        explicit: bool = True,
        key: str = "",
        tag: str = "",
        schema: str = "",
        headers: tuple[tuple[str, str], ...] = (),
    ) -> httpx.Response:
        """Exercise one route and enforce the exact wire schema including errors."""
        request_headers = list(headers)
        if explicit:
            request_headers.append((PROFILE, "kit-v1"))
        if actor:
            request_headers.append(("authorization", "Bearer " + self.actors[actor]))
        if tag:
            request_headers.append(("if-match", tag))
        body = (
            data
            if isinstance(data, bytes)
            else json.dumps(data).encode()
            if data is not None
            else None
        )
        if body is not None:
            request_headers.extend(
                [
                    ("content-type", "application/json"),
                    ("idempotency-key", key or str(uuid4())),
                ]
            )
        response = httpx.request(
            "POST" if body is not None else "GET",
            self.url + route,
            headers=request_headers,
            content=body,
            trust_env=False,
            timeout=20,
        )
        allowed = code if isinstance(code, tuple) else (code,)
        assert response.status_code in allowed, (
            route,
            response.status_code,
            response.text[:320],
        )
        if explicit:
            assert response.headers.get_list(PROFILE) == ["kit-v1"]
            assert "no-store" in response.headers["cache-control"]
            if response.is_error:
                schema = "Error"
        if schema:
            jsonschema.validate(
                response.json(),
                SCHEMAS[schema],
                format_checker=jsonschema.FormatChecker(),
            )
        return response


def staging_expiry(pilot: Pilot, route: str, move: dict[str, Any], tag: str) -> None:
    """Stall only the final permission read until the exact staging review expires."""
    path = pilot.root / "grants.yaml"
    original = path.read_bytes()
    pilot.sql("""CREATE FUNCTION pause_move() RETURNS trigger LANGUAGE plpgsql AS $$
      BEGIN
        PERFORM pg_sleep(1);
        UPDATE cp_reviews SET expires=clock_timestamp()+interval '1 second';
        RETURN NEW;
      END $$;
      CREATE TRIGGER pause_move BEFORE INSERT ON cp_outbox FOR EACH ROW
      WHEN (NEW.event='channels/production/transitions') EXECUTE FUNCTION pause_move()""")
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(
            pilot.call, route, move, actor="reviewer", tag=tag, key="expiry", code=409
        )
        end = time.monotonic() + 8
        while (
            pilot.sql(
                "SELECT count(*) FROM pg_stat_activity WHERE wait_event='PgSleep'"
            )
            != "1"
        ):
            assert time.monotonic() < end and not pending.done()
            time.sleep(0.02)
        pipe = pilot.root / "permission"
        os.mkfifo(pipe)
        pipe.replace(path)
        while True:
            try:
                writer = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
                break
            except OSError as error:
                if error.errno != errno.ENXIO or time.monotonic() >= end:
                    raise
                time.sleep(0.02)
        with os.fdopen(writer, "wb") as output:
            pipe.write_bytes(original)
            pipe.replace(path)
            time.sleep(1.2)
            output.write(original)
        assert pending.result().json()["code"] == "INVALID_REVIEW"
    pilot.sql("DROP TRIGGER pause_move ON cp_outbox")
    assert (
        pilot.sql("SELECT count(*) FROM cp_requests WHERE request_key='expiry'") == "0"
    )
    assert pilot.sql("SELECT generation FROM cp_projects") == "1"
    LOG.info("Staging review expiry during the final permission read passed")


def scenarios(pilot: Pilot) -> None:
    """Cover ownership, request replay, grants, ETags, queue and commit-time expiry."""
    call = pilot.call
    inputs = call("plan-inputs").json()
    request = dict(
        EXAMPLE,
        base=inputs["base"],
        input={"typed_input_id": inputs["typed_input_id"]},
        edit=dict(EXAMPLE["edit"], expected_digest=inputs["expected_digest"]),
    )
    jsonschema.validate(request, SCHEMAS["PlanRequest"])
    call("plan-inputs", actor="", code=401)
    call("workspace", code=404)
    call("plan-inputs", code=400, headers=((PROFILE, "unknown"),))
    call("plans", request, code=400, headers=(("idempotency-key", "other"),))
    call("plans", b'{"base":1,"base":2}', code=400)
    call("plans", b'{"secret":"no-echo","secret":3}', code=400)
    bad = call("plans", dict(request, secret="no-echo"), code=422)
    assert "no-echo" not in bad.text
    call("plans", dict(request, compare=True), code=422)
    call(
        "plans",
        dict(request, edit=dict(request["edit"], expected_digest="0" * 64)),
        code=409,
    )
    plan = call("plans", request, key="preview", schema="Plan").json()
    assert plan["max_calls"] == 1
    submit = {"plan_id": plan["id"], "digest": plan["digest"]}
    jsonschema.validate(submit, SCHEMAS["Submit"])
    call("experiments", submit, actor="peer", code=404)
    call("experiments", dict(submit, digest="0" * 64), code=409)
    call("experiments", submit, explicit=False, code=422)
    call("experiments", {"scope": "prompt"}, code=422)
    assert pilot.sql("SELECT count(*) FROM cp_jobs") == "0"
    pilot.stop()
    pilot.start()
    assert call("plans", request, key="preview").json() == plan
    pilot.grant(False)
    call("plans", request, code=403, key="preview")
    call("experiments", submit, code=403)
    pilot.grant()
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [
            pool.submit(
                call, "experiments", submit, key="same", code=202, schema="Experiment"
            )
            for _ in range(4)
        ]
        responses = [future.result().json() for future in futures]
    queued = responses[0]
    assert (
        responses == [queued] * 4 and pilot.sql("SELECT count(*) FROM cp_jobs") == "1"
    )
    call("experiments", dict(submit, digest="0" * 64), key="same", code=409)
    call("jobs", {"scope": "workflow"}, explicit=False, key="same", code=409)
    resource = "experiments/" + queued["id"]
    for suffix in ("", "/events", "/cancel"):
        call(
            resource + suffix,
            {} if suffix == "/cancel" else None,
            actor="peer",
            code=404,
        )
    pilot.grant(False)
    call(resource, code=403)
    call("experiments", submit, key="same", code=403)
    pilot.grant()
    call(resource + "/events", code=400, headers=(("last-event-id", "other:0"),))
    call(resource + "/cancel", {}, schema="Experiment")
    assert call(resource, schema="Experiment").json()["state"] == "cancelled"
    assert call("experiments", submit, key="same", code=202).json() == queued
    events = call(resource + "/events").text
    cursor = next(
        line[3:].strip() for line in events.splitlines() if line.startswith("id:")
    )
    assert cursor.startswith(queued["id"] + ":") and "cancelled" in events
    assert not call(resource + "/events", headers=(("last-event-id", cursor),)).text
    legacy_id = call("jobs", {"scope": "workflow"}, explicit=False, code=202).json()[
        "id"
    ]
    call("experiments/" + legacy_id, code=404)
    call("experiments/" + legacy_id + "/cancel", {}, code=404)
    call("jobs/" + legacy_id + "/cancel", {}, explicit=False)
    LOG.info("Actor, grant, replay, cancellation and event cursor fences passed")

    channel = "channels/production"
    route = channel + "/transitions"
    original = call(channel, schema="Channel")
    tag = original.headers["etag"]
    assert tag == '"generation-1"'
    signed = b"ContextPlay\0kit-channel\0v1\0" + rfc8785.dumps(
        ["sandbox", "studio", original.json()]
    )
    key = Ed25519PrivateKey.from_private_bytes(
        base64.b64decode(pilot.env["CONTEXTPLAY_SIGNING_KEY"])
    )
    key.public_key().verify(
        base64.b64decode(original.headers["x-contextplay-signature"]), signed
    )
    call(channel, headers=(("if-none-match", tag),), code=304)
    draft = call(
        "drafts", {"instruction": request["edit"]["value"]}, explicit=False
    ).json()
    version = call("versions", {"draft_id": draft["id"]}, explicit=False).json()
    evidence = call(
        "evaluations", {"revision": version["revision"]}, explicit=False
    ).json()
    approval = {
        "expected_generation": 1,
        "evidence_id": evidence["id"],
        "revision": evidence["revision"],
    }
    move = {
        "operation": "promote",
        "manifest": version["revision"],
        "evidence_id": evidence["id"],
    }
    jsonschema.validate(move, SCHEMAS["Move"])
    reviewer = {"actor": "reviewer"}
    call(route, move, tag=tag, code=403)
    call(route, move, code=428, **reviewer)
    call(route, move, tag="W/" + tag, code=412, **reviewer)
    call(route, move, tag=tag, code=409, **reviewer)
    call("approvals", approval, explicit=False, **reviewer)
    staging_expiry(pilot, route, move, tag)
    pending = call("experiments", submit, code=202).json()
    with ThreadPoolExecutor(max_workers=2) as pool:
        calls = [
            pool.submit(
                call,
                route,
                move,
                tag=tag,
                key="promote-" + str(i),
                code=(200, 412),
                **reviewer,
            )
            for i in range(2)
        ]
        results = [f.result() for f in calls]
    assert sorted(r.status_code for r in results) == [200, 412]
    winner = next(i for i, r in enumerate(results) if r.status_code == 200)
    current = results[winner]
    assert current.json() == call(channel, schema="Channel").json()
    assert current.json()["generation"] == 2
    assert (
        call(route, move, tag=tag, key="promote-" + str(winner), **reviewer).json()
        == current.json()
    )
    call(
        route,
        move,
        tag=current.headers["etag"],
        key="promote-" + str(winner),
        code=409,
        **reviewer,
    )
    call("experiments", submit, code=409)
    pilot.worker()
    assert call("experiments/" + pending["id"]).json()["state"] == "failed"
    undo = dict(move, operation="rollback", manifest=inputs["base"])
    tag2 = current.headers["etag"]
    call(route, dict(undo, evidence_id="other"), tag=tag2, code=409, **reviewer)
    restored = call(route, undo, tag=tag2, schema="Channel", **reviewer)
    assert restored.json() == dict(original.json(), generation=3)
    call(route, move, tag=tag, code=412, **reviewer)
    call("experiments", submit, code=409)
    LOG.info(
        "Signed index, conditional race, worker drift and evidence-bound rollback passed"
    )

    pilot.stop()
    pilot.start(ttl=2)
    new = call("plans", request).json()
    old = {"plan_id": new["id"], "digest": new["digest"]}
    waiting = call("experiments", old, code=202).json()
    pilot.sql("""CREATE FUNCTION delay_commit() RETURNS trigger LANGUAGE plpgsql AS $$
      BEGIN PERFORM pg_sleep(2.2); RETURN NEW; END $$;
      CREATE TRIGGER delay_commit BEFORE INSERT ON cp_outbox FOR EACH ROW
      WHEN (NEW.event='experiments') EXECUTE FUNCTION delay_commit()""")
    before = pilot.sql("SELECT count(*) FROM cp_jobs")
    assert (
        call("experiments", old, key="blocked", code=409).json()["code"] == "STALE_PLAN"
    )
    assert pilot.sql("SELECT count(*) FROM cp_jobs") == before
    assert (
        pilot.sql("SELECT count(*) FROM cp_requests WHERE request_key='blocked'") == "0"
    )
    pilot.sql("DROP TRIGGER delay_commit ON cp_outbox")
    pilot.worker()
    assert call("experiments/" + waiting["id"]).json()["state"] == "failed"
    assert not call("workspace", explicit=False).json()["experiments"]
    pilot.stop()
    launches = pilot.root / "launches"
    wrapper = pilot.root / "delayed-worker"
    interpreter = Path.cwd() / ".venv/bin/python"
    wrapper.write_text(
        "#!/bin/sh\n"
        f"echo launch >> {shlex.quote(str(launches))}\n"
        "/bin/sleep 3.1\n"
        f'exec {shlex.quote(str(interpreter))} "$@"\n'
    )
    wrapper.chmod(0o700)
    pilot.start(ttl=3, executable=wrapper)
    ids = call("plan-inputs").json()
    paired = dict(
        request,
        scope="workflow",
        compare=True,
        max_calls=4,
        input={"entry_id": ids["entry_id"], "build_digest": ids["build_digest"]},
    )
    plan = call("plans", paired).json()
    job = call(
        "experiments", {"plan_id": plan["id"], "digest": plan["digest"]}, code=202
    ).json()
    pilot.worker()
    outcome = call("jobs/" + job["id"], explicit=False).json()
    assert outcome["state"] == "failed" and outcome["result"]["code"] == "STALE_PLAN", (
        outcome
    )
    assert launches.read_text().splitlines() == ["launch"]
    assert not call("workspace", explicit=False).json()["experiments"]
    LOG.info("Expired comparison stopped before its candidate worker started")
    LOG.info(
        "Kit API passed · exact schemas, encrypted restart, stale queue refusal and delayed commit rollback"
    )


def two_scope(pilot: Pilot) -> None:
    """Compare opposite scope orders with cross-tenant replay and failure fences."""
    policy = json.loads(pilot.team.read_text())
    pilot.actors["second"] = token()
    pilot.env.update(SECOND_TOKEN=pilot.actors["second"], SECOND_KEY=token())
    policy["tenants"].append({
        "name": "second", "key_env": "SECOND_KEY",
        "members": [dict(policy["tenants"][0]["members"][0], token_env="SECOND_TOKEN")],
    })
    pilot.team.write_text(json.dumps(policy))

    def grants(*tenants: str) -> None:
        temporary = pilot.root / "grants.next"
        temporary.write_text(json.dumps({"grants": [
            {"project": "studio", "tenant": tenant, "region": "lab",
             "workflow": workflow, "actors": ["author"], "expires_at": int(time.time()) + 900}
            for tenant in tenants for workflow in ("@slides", "paired")
        ]}))
        temporary.replace(pilot.root / "grants.yaml")

    grants("sandbox", "second")
    manifest = pilot.root / "paired.json"
    model = {"id": "offline", "max_output_tokens": 256}
    parameters = {"type": "object", "properties": {"layout": {"type": "string"}},
                  "required": ["layout"], "additionalProperties": False}
    arguments = {"layout": "single line"}
    layout = {"name": "layout", "description": "Read the reviewed layout.", "parameters": parameters}
    layout_result = {"columns": 1}
    manifest_hash = sha256(rfc8785.dumps(parameters)).hexdigest()
    manifest.write_text(json.dumps({
        "format": 1, "id": "paired", "entry_schema": {"type": "object"},
        "models": {"offline": {"provider": "offline", "name": "offline-pair:1"}},
        "tool_bindings": {"layout": "fixture"},
        "fixtures": [{"agent": "title", "call": "write", "name": "layout", "occurrence": 1,
                      "schema_digest": manifest_hash, "arguments": arguments,
                      "version": "reviewed-layout-v1", "result": layout_result}],
        "output_agent": "title", "agents": [
            {"id": "outline", "calls": [{"id": "extract", "context": {
                "model": model, "system_prompt": "Extract the topic.",
                "user_prompt": "{{ entry.topic }}",
            }, "offline_output": "{{ entry.topic }}"}]},
            {"id": "title", "depends_on": ["outline"], "calls": [{"id": "write", "context": {
                "model": model, "system_prompt": "Write a short title.",
                "user_prompt": "{{ upstream.outline }}", "tools": [layout],
            }, "offline_output": "Title for {{ upstream.outline }}",
                "offline_tools": [{"name": "layout", "arguments": arguments}]}]},
        ],
    }))
    wrapper = pilot.root / "selective-worker"
    stall = pilot.root / "stall"
    launched = pilot.root / "stalled"
    interpreter = Path.cwd() / ".venv/bin/python"
    wrapper.write_text(
        "#!/bin/sh\n"
        f"if [ -f {shlex.quote(str(stall))} ]; then\n"
        f"  echo started >> {shlex.quote(str(launched))}\n"
        f"  while [ -f {shlex.quote(str(stall))} ]; do /bin/sleep 0.025; done\nfi\n"
        f'exec {shlex.quote(str(interpreter))} "$@"\n'
    )
    wrapper.chmod(0o700)
    pilot.start(executable=wrapper, workflows={"paired": str(manifest)}, timeout_ms=4_000)
    base = "platform/workflows/paired"
    actors = ("author", "second")
    channel = {actor: pilot.call(base + "/environments", explicit=False, actor=actor).json() for actor in actors}

    def request(actor: str, route: str, body: Any = None, **options: Any) -> Any:
        return pilot.call(route, body, explicit=False, actor=actor, **options).json()

    def exercise(actor: str, order: tuple[str, str]) -> dict[str, Any]:
        topic = "tenant-specific-" + actor
        baseline = request(actor, base)["default_version"]
        candidate = request(actor, base + "/versions", {
            "context": {"title": {"write": {"system_prompt": "Write a precise beginner title."}}},
        }, key="candidate")["id"]
        results = {}
        for scope in order:
            body = {"candidate": candidate, "baseline": baseline, "scope": scope, "input": {"topic": topic}}
            if scope == "prompt":
                body.update(target="title", call="write", direct_upstream={"outline": topic})
            plan = request(actor, base + "/plans", body, key=scope + "-plan")
            run = request(actor, base + "/runs", {"plan": plan["id"]}, key=scope + "-run")
            assert run["status"] == "completed", run
            assert run["actual_calls"] == (2 if scope == "prompt" else 4)
            for arm in ("baseline", "candidate"):
                execution = run[arm]
                assert execution["counts"]["write"] == 0 and not execution["effects"]
                assert execution["steps"] == (["title"] if scope == "prompt" else ["outline", "title"])
                assert execution["output"] == "Title for " + topic
                reads = [event for event in execution["trace"] if event["kind"] == "fixture_read"]
                if scope == "prompt":
                    assert reads == [] and execution["counts"]["tool"] == 0
                else:
                    read, = reads
                    assert execution["counts"]["tool"] == 1
                    assert read["causal_parent"] == "title/write:1" and read["tool"] == "layout"
                    assert read["result_digest"] == sha256(rfc8785.dumps(layout_result)).hexdigest()
            results[scope] = (body, plan, run)
        for arm in ("baseline", "candidate"):
            isolated = results["prompt"][2][arm]["calls"][0]
            complete = results["workflow"][2][arm]["calls"]
            assert len(complete) == 2
            assert rfc8785.dumps(isolated["transport"]) == rfc8785.dumps(complete[1]["transport"])
        complete = results["workflow"][2]
        assert complete["baseline"]["calls"][0]["transport"] == complete["candidate"]["calls"][0]["transport"]
        assert complete["baseline"]["calls"][1]["transport"] != complete["candidate"]["calls"][1]["transport"]
        return results

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(exercise, "author", ("prompt", "workflow"))
        second = pool.submit(exercise, "second", ("workflow", "prompt"))
        a, b = first.result(), second.result()
    for scope in ("workflow", "prompt"):
        assert a[scope][2]["id"] != b[scope][2]["id"]
        request("second", base + "/runs/" + a[scope][2]["id"], code=404)

    queued = {}
    for actor, results in zip(actors, (a, b), strict=True):
        queued[actor] = request(actor, base + "/jobs", {
            "operation": "runs", "request": {"plan": results["workflow"][1]["id"]},
        }, code=202, key="same-job")["id"]
    assert queued["author"] != queued["second"]
    grants("second")
    request("author", base + "/plans", a["workflow"][0], code=403, key="workflow-plan")
    request("second", base + "/plans", b["workflow"][0], key="workflow-plan")
    stall.touch()
    with ThreadPoolExecutor(max_workers=2) as pool:
        for future in (pool.submit(pilot.worker), pool.submit(pilot.worker)):
            future.result()
    assert launched.read_text().splitlines() == ["started"]
    grants("sandbox", "second")
    for actor, expected in zip(actors, ("SOURCE_DENIED", "BUDGET_EXCEEDED"), strict=True):
        outcome = request(actor, "jobs/" + queued[actor])
        assert outcome["state"] == "failed" and outcome["result"]["code"] == expected, outcome
        assert "provider_evidence" not in outcome["result"] and "candidate" not in outcome["result"]
        assert request(actor, base + "/environments") == channel[actor]
        assert len(request(actor, base + "/runs")["items"]) == 2

    # Revoke an already-running job while its worker is blocked before Python.
    launched.unlink()
    inflight = request("author", base + "/jobs", {
        "operation": "runs", "request": {"plan": a["workflow"][1]["id"]},
    }, code=202, key="in-flight")["id"]
    with ThreadPoolExecutor(max_workers=1) as pool:
        work = pool.submit(pilot.worker)
        try:
            deadline = time.monotonic() + 3
            while not launched.exists() and not work.done() and time.monotonic() < deadline:
                time.sleep(0.025)
            assert launched.exists() and not work.done()
            grants("second")
            request("author", "jobs/" + inflight, code=403)
        finally:
            stall.unlink()
        work.result()
    grants("sandbox", "second")
    outcome = request("author", "jobs/" + inflight)
    assert outcome["state"] == "failed" and outcome["result"]["code"] == "SOURCE_DENIED", outcome
    assert len(request("author", base + "/runs")["items"]) == 2
    assert request("author", base + "/environments") == channel["author"]
    LOG.info("Two-scope regression passed · opposite tenant orders, exact second request, grant loss and timeout")



def main() -> None:
    """Run with a private PostgreSQL socket and ephemeral project credentials."""
    for schema in SCHEMAS.values():
        jsonschema.Draft202012Validator.check_schema(schema)
    jsonschema.validate(EXAMPLE, SCHEMAS["PlanRequest"])
    with TemporaryDirectory(prefix="cp-kit-", dir="/tmp") as scratch:
        pilot = Pilot(Path(scratch))
        pilot.command(
            "initdb",
            "-U",
            "contextplay",
            "-D",
            str(pilot.cluster),
            "-A",
            "trust",
            "--no-locale",
            "-E",
            "UTF8",
        )
        pilot.command(
            *pilot.control,
            "-l",
            str(pilot.root / "db.log"),
            "-o",
            f"-k {scratch} -c listen_addresses='' -c shared_buffers=16MB",
            "-w",
            "start",
        )
        try:
            if sys.argv[1:] == ["--two-scope"]:
                two_scope(pilot)
            else:
                pilot.start()
                scenarios(pilot)
        finally:
            if hasattr(pilot, "server") and pilot.server.poll() is None:
                pilot.stop()
            pilot.command(*pilot.control, "-m", "fast", "-w", "stop")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    main()

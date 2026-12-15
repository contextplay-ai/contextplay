"""Restart a signed, nested native run in fresh interpreters and roll back the vault."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import time
from base64 import b64encode
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from contextplay.integrations.fork_build import NativeBuild, sign_build
from contextplay.integrations.fork_claims import ForkClaims
from contextplay.integrations.fork_store import ForkStore, ForkStoreConfig, ForkTicket
from contextplay.integrations.langgraph_fork import (
    ForkApprovalPolicy, ForkAuthorization, ForkDurability, ForkPermissions, ReadFixture, RegisteredFork,
)
from contextplay.platform import PlatformAuthority, PlatformScope
from test_fork_build import prepare_application
from test_platform import Issuer


async def _worker(inputs: dict[str, Any]) -> dict[str, Any]:
    """Run exactly one transfer phase without holding a signing key."""
    scope = PlatformScope(**inputs["scope"])
    authority = PlatformAuthority(scope, inputs["public"])
    authority.install(inputs["current"])
    if "revoked" in inputs:
        authority.observe_revocation(inputs["revoked"])
    directory = Path(inputs["path"])
    build = await NativeBuild.verify(directory / "build.yaml", tenant=scope.tenant,
                                     project=scope.project, workflow=scope.workflow)
    sys.path.insert(0, str(directory / "replay-app"))
    from review_graph import build_trial

    config = ForkStoreConfig.load(directory / "settings.yaml")
    if "replica" in inputs:
        config = replace(config, database=config.database.with_name(f"copy-{inputs['replica']}.db"))
    claims = ForkClaims(directory / "claims", inputs["authority"])
    settings = ForkDurability(
        store=await ForkStore.open(config), tenant=scope.tenant, project=scope.project,
        workflow=scope.workflow, policy_revision="policy-1",
        claims=claims,
    )
    decisions = []

    async def authorize(request: ForkAuthorization) -> bool:
        await build.check(request)
        if "replica" in inputs and not decisions and request.action == "restore":
            # All copies have passed authentication before any of them proceeds to claim.
            (directory / f"ready-{inputs['replica']}").touch()
            async with asyncio.timeout(10):
                while len(list(directory.glob("ready-*"))) < 5:
                    await asyncio.sleep(0.01)
        decisions.append(request.action)
        return request.actor == "reviewer" and request.pause.run.release_generation == 1

    registration = RegisteredFork(
        lambda: build_trial(authority, build.settings), revision=build.revision,
        outputs=frozenset({"report", "labels"}), entries=(), authority=authority,
        approval=ForkApprovalPolicy(authorize), resume_limit=2, durability=settings,
        child_permissions={("child",): ForkPermissions(frozenset({"catalog"}), frozenset({"audit"}))},
    )
    fixtures = {"catalog": ReadFixture("fixture-v1", {"query": "wind"}, "synthetic source token")}
    if "ticket" not in inputs:
        async with registration.workflow({"query": "wind"}, fixtures=fixtures, arm="candidate") as run:
            result = await run.run()
            assert result.pause is not None and not result.effects
            ticket = await run.suspend(result.pause, actor="reviewer")
            return {"ticket": asdict(ticket), "pause": result.pause.id, "run": result.pause.run.id}
    try:
        recovered = await registration.restore(ForkTicket(**inputs["ticket"]), actor="reviewer",
                                               fixtures=fixtures, arm="candidate")
    except ValueError as error:
        return {"denied": str(error), "decisions": decisions}
    async with recovered:
        ready = await recovered.paused_result()
        assert ready.pause and ready.pause.run.id == inputs["run"] and ready.pause.id != inputs["pause"]
        assert len(ready.interrupts) == 1
        answers = {key: inputs["answer"] for key in ready.interrupts}
        approval = await recovered.approve(ready.pause, answers, actor="reviewer")
        result = await recovered.resume(answers, approval=approval)
        if inputs.get("lose_result"):
            # Simulate process loss after native dispatch, before acknowledging the caller.
            assert result.pause
            os._exit(73)
        if result.pause:
            assert not result.effects
            ticket = await recovered.suspend(result.pause, actor="reviewer")
            return {"ticket": asdict(ticket), "pause": result.pause.id, "run": result.pause.run.id}
        return {"state": result.state, "effects": result.effects, "current": authority.resolve().generation}


async def test_restart_pinned_child_across_releases_and_reject_rollback(tmp_path: Path) -> None:
    """A copied vault cannot reactivate completed phases with an independent live witness."""
    claims = await ForkClaims.provision(tmp_path / "claims")
    key = b64encode(os.urandom(32)).decode()
    (tmp_path / "settings.yaml").write_text(
        "database: private/pauses.db\nenabled: true\nencryption_key_env: TEST_FORK_KEY\n", encoding="utf-8",
    )
    db = tmp_path / "private" / "pauses.db"
    application = prepare_application(tmp_path)
    build_key = Ed25519PrivateKey.generate()
    public = b64encode(build_key.public_key().public_bytes_raw()).decode()
    receipt = sign_build(application, int(time.time()) + 300, build_key)
    seal = tmp_path / "native-build.json"
    seal.write_text(json.dumps(receipt))
    signer = Issuer()
    now = int(time.time())
    initial, next_release = (signer.lease(n, now=now) for n in (1, 2))
    revocation = signer.sign("revoke", signer.revoke("1" * 64)["attestation"]["payload"]["record"],
                             now=now, actor="publisher", cohort=None)

    async def process(current: dict[str, Any], **params: Any) -> dict[str, Any]:
        data = {"authority": claims.authority_id, "path": str(tmp_path), "current": current,
                "public": signer.public, "scope": asdict(signer.scope), **params}
        proc = await asyncio.create_subprocess_exec(
            sys.executable, str(Path(__file__).resolve()), env={
                "TEST_FORK_KEY": key, "PATH": os.environ["PATH"], "CONTEXTPLAY_NATIVE_BUILD_PUBLIC_KEY": public,
            },
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(proc.communicate(json.dumps(data).encode()), 20)
        if params.get("lose_result"):
            assert proc.returncode == 73 and not stdout, stderr.decode()
            return {}
        assert proc.returncode == 0, stderr.decode()
        return json.loads(stdout)

    first = await process(initial)
    assert "ticket" in first and b"synthetic source token" not in db.read_bytes()
    backup = tmp_path / "before.db"
    shutil.copy2(db, backup)
    denied = await process(next_release, **first, revoked=revocation, answer="unapproved")
    assert "denied" in denied and not denied["decisions"]
    options = tmp_path / "replay-app/settings.json"
    options.write_text('{"active":"changed"}')
    seal.write_text(json.dumps(sign_build(application, int(time.time()) + 300, build_key)))
    changed = await process(next_release, **first, answer="unapproved")
    assert "registration" in changed["denied"] and not changed["decisions"]
    options.write_text('{"active":"pinned"}')
    seal.write_text(json.dumps(receipt))
    second = await process(next_release, **first, answer="yes")
    assert second.get("run") == first["run"], second
    assert second["ticket"] != first["ticket"]
    for index in range(5):
        shutil.copy2(db, db.with_name(f"copy-{index}.db"))
    race = await asyncio.gather(*(
        process(next_release, **second, answer="signed", replica=index) for index in range(5)
    ))
    done, = [outcome for outcome in race if "state" in outcome]
    assert sum("claim" in outcome.get("denied", "") and outcome["decisions"] == ["restore"]
               for outcome in race) == 4
    assert done["current"] == 2
    assert done["state"] == {"labels": ["label:root", "label:left", "label:right"],
                             "report": f"pinned/{receipt['revision']}/1/yes/signed"}
    assert [item["arguments"] for item in done["effects"]] == [{"preflight": "wind"}, {"query": "wind"}]
    failed = await process(initial)
    shutil.copy2(db, tmp_path / "before-loss.db")
    await process(next_release, **failed, answer="yes", lose_result=True)
    shutil.copyfile(tmp_path / "before-loss.db", db)
    spent = await process(next_release, **failed, answer="again")
    assert "claim" in spent["denied"] and "resume" not in spent["decisions"]
    shutil.copyfile(backup, db)
    denied = await process(next_release, **first, answer="replayed")
    assert "claim" in denied["denied"] and "resume" not in denied["decisions"]


if __name__ == "__main__":
    json.dump(asyncio.run(_worker(json.load(sys.stdin))), sys.stdout)

"""Exercise encrypted paused-run storage with synthetic data and real SQLite processes."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sqlite3
import sys
import time
from dataclasses import asdict, replace
from hashlib import sha256
from pathlib import Path
from threading import Event
from typing import Any

import pytest

from contextplay.integrations.fork_store import (
    ForkStore,
    ForkStoreConfig,
    ForkStoreError,
    ForkStoreScope,
    ForkTicket,
    _aad,
)

_KEY_NAME = "CONTEXTPLAY_TEST_FORK_KEY"
_SCOPE = ForkStoreScope("tenant-a", "project-a", "native-graph", "candidate")


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ForkStoreConfig:
    """Set an ephemeral key and isolate each test database."""
    monkeypatch.setenv(_KEY_NAME, base64.b64encode(os.urandom(32)).decode("ascii"))
    return ForkStoreConfig(tmp_path / "private" / "forks.sqlite3", _KEY_NAME, enabled=True)


async def test_persistence_encryption_and_scope(config: ForkStoreConfig) -> None:
    """Reopen with only the independent ticket, and reject all cross-scope reads and claims."""
    payload = {"state": "checkpoint-synthetic-plaintext-sentinel", "value": [4, 1.0, None]}
    initial = await ForkStore.open(config)
    ticket = await initial.save(_SCOPE, payload, expires_at=time.time() + 60)
    repeated_payload = await initial.save(_SCOPE, payload, expires_at=ticket.expires_at)
    assert repeated_payload != ticket
    for file in config.database.parent.iterdir():
        assert b"checkpoint-synthetic-plaintext-sentinel" not in file.read_bytes()
        assert b"tenant-a" not in file.read_bytes()
        assert file.stat().st_mode & 0o777 == 0o600
    assert config.database.parent.stat().st_mode & 0o777 == 0o700

    recovered = await ForkStore.open(config)
    trusted = ForkTicket(**asdict(ticket))
    loaded = await recovered.load(_SCOPE, trusted)
    assert loaded == payload and type(loaded["value"][1]) is float
    for other in (
        replace(_SCOPE, tenant="tenant-b"), replace(_SCOPE, project="project-b"),
        replace(_SCOPE, workflow="other"), replace(_SCOPE, arm="control"),
    ):
        for operation in (recovered.load, recovered.consume, recovered.cancel):
            with pytest.raises(ForkStoreError, match="ticket is unavailable"):
                await operation(other, trusted)

    stale = replace(trusted, digest=repeated_payload.digest)
    with pytest.raises(ForkStoreError, match="ticket is unavailable"):
        await recovered.load(_SCOPE, stale)
    await recovered.consume(_SCOPE, trusted)
    for operation in (initial.load, initial.consume, initial.cancel):
        with pytest.raises(ForkStoreError, match="ticket is unavailable"):
            await operation(_SCOPE, trusted)
    assert await recovered.load(_SCOPE, repeated_payload) == payload


async def test_wrong_key_and_ciphertext_tampering(config: ForkStoreConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify the trusted external digest and GCM tag independently under tampering."""
    authentic = await ForkStore.open(config)
    ticket = await authentic.save(_SCOPE, {"value": "sealed"}, expires_at=time.time() + 60)
    monkeypatch.setenv(_KEY_NAME, base64.b64encode(os.urandom(32)).decode("ascii"))
    wrong_key = await ForkStore.open(config)
    for operation in (wrong_key.load, wrong_key.consume, wrong_key.cancel):
        with pytest.raises(ForkStoreError, match="ticket is unavailable"):
            await operation(_SCOPE, ticket)
    assert await authentic.load(_SCOPE, ticket) == {"value": "sealed"}

    with sqlite3.connect(config.database) as connection:
        wire = connection.execute("SELECT wire FROM pauses WHERE handle=?", (ticket.handle,)).fetchone()[0]
        damaged = wire[:-1] + bytes([wire[-1] ^ 1])
        connection.execute("UPDATE pauses SET wire=? WHERE handle=?", (damaged, ticket.handle))
    forged = replace(ticket, digest=sha256(_aad(_SCOPE, ticket.handle, ticket.expires_at) + damaged).hexdigest())
    for candidate in (ticket, forged):
        for operation in (authentic.load, authentic.consume, authentic.cancel):
            with pytest.raises(ForkStoreError, match="ticket is unavailable"):
                await operation(_SCOPE, candidate)

    # Even a matching external digest cannot authorize arbitrary metadata relabeling.
    other = replace(_SCOPE, arm="control")
    moved_expiry = ticket.expires_at + 1
    with sqlite3.connect(config.database) as connection:
        connection.execute("UPDATE pauses SET wire=?, expires_at=? WHERE handle=?", (wire, moved_expiry, ticket.handle))
    digest = sha256(_aad(other, ticket.handle, moved_expiry) + wire).hexdigest()
    with pytest.raises(ForkStoreError, match="ticket is unavailable"):
        await authentic.load(other, replace(ticket, digest=digest, expires_at=moved_expiry))


async def test_cancellation_and_expiry(config: ForkStoreConfig) -> None:
    """Cancel a ticket durably and deny expired tickets before decrypting or consuming."""
    now = 1_000.0
    store = await ForkStore.open(config, clock=lambda: now)
    cancelled = await store.save(_SCOPE, {"value": "one"}, expires_at=1_001.0)
    expiring = await store.save(_SCOPE, {"value": "two"}, expires_at=1_001.0)
    await store.cancel(_SCOPE, cancelled)
    store = await ForkStore.open(config, clock=lambda: now)
    with pytest.raises(ForkStoreError, match="ticket is unavailable"):
        await store.consume(_SCOPE, cancelled)
    now = expiring.expires_at
    for operation in (store.load, store.consume, store.cancel):
        with pytest.raises(ForkStoreError, match="ticket is unavailable"):
            await operation(_SCOPE, expiring)
    assert await store.purge_expired() == 1
    assert await store.purge_expired() == 0
    with pytest.raises(ForkStoreError, match="expiry"):
        await store.save(_SCOPE, {}, expires_at=now + 86_401)


async def test_discard_requires_actual_sqlite_removal(config: ForkStoreConfig) -> None:
    """An altered database that suppresses or reverses deletion cannot authorize dispatch."""
    store = await ForkStore.open(config)
    ticket = await store.save(_SCOPE, {}, expires_at=time.time() + 60)
    triggers = (
        "BEFORE DELETE ON pauses BEGIN SELECT RAISE(IGNORE); END",
        "AFTER DELETE ON pauses BEGIN INSERT INTO pauses VALUES(old.handle, old.expires_at, old.wire); END",
    )
    for trigger in triggers:
        with sqlite3.connect(config.database) as connection:
            connection.execute(f"CREATE TRIGGER altered_store {trigger}")
        with pytest.raises(ForkStoreError, match="ticket is unavailable"):
            await store.consume(_SCOPE, ticket)
        assert await store.load(_SCOPE, ticket) == {}
        with sqlite3.connect(config.database) as connection:
            connection.execute("DROP TRIGGER altered_store")
    await store.consume(_SCOPE, ticket)


async def test_claim_rechecks_expiry_after_waiting_for_writer(
    config: ForkStoreConfig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A valid ticket that expires while waiting to claim cannot advance the run."""
    now = 1_000.0
    store = await ForkStore.open(config, clock=lambda: now)
    ticket = await store.save(_SCOPE, {}, expires_at=1_001.0)
    start_claim = Event()
    connect = sqlite3.connect

    class ObservedConnection(sqlite3.Connection):
        def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
            if sql == "BEGIN IMMEDIATE":
                start_claim.set()
            return super().execute(sql, parameters)

    blocker = connect(config.database)
    blocker.execute("BEGIN IMMEDIATE")
    monkeypatch.setattr(sqlite3, "connect", lambda *args, **kwargs: connect(*args, **kwargs, factory=ObservedConnection))
    claim = asyncio.create_task(store.consume(_SCOPE, ticket))
    try:
        assert await asyncio.to_thread(start_claim.wait, 3)
        now = ticket.expires_at
    finally:
        blocker.close()
    with pytest.raises(ForkStoreError, match="ticket is unavailable"):
        await claim
    assert await store.purge_expired() == 1


async def test_strict_json_and_size_bounds(config: ForkStoreConfig) -> None:
    """Reject non-JSON state, deeply nested values, and oversized UTF-8 without storing records."""
    store = await ForkStore.open(replace(config, max_payload_bytes=512))
    deep: dict = {}
    for _ in range(65):
        deep = {"child": deep}
    cycle: list = []
    cycle.append(cycle)
    rejected = (
        {1: "numeric key"}, {"bytes": b"bytes"}, {"tuple": ()}, {"n": float("inf")},
        {"n": float("nan")}, {"n": 2**53}, {"s": "\ud800"}, {"s": "é" * 320}, deep, {"l": cycle},
    )
    for payload in rejected:
        with pytest.raises(ForkStoreError, match="JSON"):
            await store.save(_SCOPE, payload, expires_at=time.time() + 60)
    with sqlite3.connect(config.database) as connection:
        assert connection.execute("SELECT count(*) FROM pauses").fetchone() == (0,)


async def test_operator_configuration_and_private_storage(
    config: ForkStoreConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Require opt-in, valid environment key, a private directory, and an ordinary database file."""
    settings = tmp_path / "store.yaml"
    settings.write_text(f"database: private/forks.sqlite3\nencryption_key_env: {_KEY_NAME}\n", encoding="utf-8")
    with pytest.raises(ForkStoreError, match="disabled"):
        await ForkStore.open(ForkStoreConfig.load(settings))
    assert not config.database.parent.exists()
    with settings.open("a", encoding="utf-8") as file:
        file.write("enabled: true\n")
    assert ForkStoreConfig.load(settings) == config
    with settings.open("a", encoding="utf-8") as file:
        file.write("enabled: false\n")
    with pytest.raises(ForkStoreError, match="duplicate"):
        ForkStoreConfig.load(settings)
    with monkeypatch.context() as env:
        env.setenv(_KEY_NAME, "a deliberately malformed synthetic key")
        with pytest.raises(ForkStoreError, match="canonical Base64") as caught:
            await ForkStore.open(config)
        assert "deliberately malformed" not in str(caught.value)
    config.database.parent.mkdir(mode=0o755)
    with pytest.raises(ForkStoreError, match="0700"):
        await ForkStore.open(config)
    config.database.parent.chmod(0o700)
    target = tmp_path / "unrelated.sqlite3"
    target.touch(mode=0o600)
    config.database.symlink_to(target)
    with pytest.raises(ForkStoreError, match="regular file"):
        await ForkStore.open(config)
    assert target.stat().st_size == 0
    config.database.unlink()
    await ForkStore.open(config)
    config.database.chmod(0o640)
    with pytest.raises(ForkStoreError, match="0600"):
        await ForkStore.open(config)
    config.database.chmod(0o600)
    journal = config.database.with_name(config.database.name + "-journal")
    journal.symlink_to(target)
    with pytest.raises(ForkStoreError, match="database journal"):
        await ForkStore.open(config)


async def test_consume_and_cancel_race_across_processes(config: ForkStoreConfig) -> None:
    """Allow exactly one process to consume a ticket and at most one to consume or cancel."""
    store = await ForkStore.open(config)
    script = """
import asyncio, json, sys
from pathlib import Path
from contextplay.integrations.fork_store import ForkStore, ForkStoreConfig, ForkStoreError, ForkStoreScope, ForkTicket

async def main():
    database, key_name, operation = sys.argv[1:]
    store = await ForkStore.open(ForkStoreConfig(Path(database), key_name, enabled=True))
    print('ready', flush=True)
    record = json.loads(sys.stdin.readline())
    scope, receipt = ForkStoreScope(**record['scope']), ForkTicket(**record['ticket'])
    try:
        await getattr(store, operation)(scope, receipt)
    except ForkStoreError:
        print('rejected', flush=True)
    else:
        print(operation, flush=True)

asyncio.run(main())
"""
    for operations in (("consume", "consume", "consume"), ("cancel", "consume", "cancel")):
        ticket = await store.save(_SCOPE, {}, expires_at=time.time() + 60)
        workers = await asyncio.gather(*(
            asyncio.create_subprocess_exec(
                sys.executable, "-c", script, str(config.database), _KEY_NAME, operation,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            ) for operation in operations
        ))
        record = json.dumps({"scope": asdict(_SCOPE), "ticket": asdict(ticket)}).encode("utf-8") + b"\n"
        try:
            readiness = await asyncio.wait_for(asyncio.gather(*(worker.stdout.readline() for worker in workers)), 15)
            assert readiness == [b"ready\n"] * len(operations)
            outputs = await asyncio.wait_for(asyncio.gather(*(worker.communicate(record) for worker in workers)), 15)
        finally:
            for worker in workers:
                if worker.returncode is None:
                    worker.kill()
                    await worker.wait()
        assert all(worker.returncode == 0 for worker in workers)
        results = [out.strip().decode("ascii") for out, _ in outputs]
        assert results.count("rejected") == len(operations) - 1
        assert all(result in (*operations, "rejected") for result in results)
        with pytest.raises(ForkStoreError, match="ticket is unavailable"):
            await store.load(_SCOPE, ticket)

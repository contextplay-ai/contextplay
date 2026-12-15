"""Single-use receipts stay current across copies of a local pause database."""

from __future__ import annotations

import asyncio
import base64
import os
import shutil
import time
from pathlib import Path

import pytest

from contextplay.integrations.fork_claims import ForkClaims
from contextplay.integrations.fork_store import ForkStore, ForkStoreConfig, ForkStoreScope


async def test_fork_claims_live_copies_and_cancel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """One independent receipt wins and cancelled tickets remain fenced after rollback."""
    monkeypatch.setenv("TEST_FORK_KEY", base64.b64encode(os.urandom(32)).decode())
    scope = ForkStoreScope("sandbox", "studio", "research", "candidate")
    config = ForkStoreConfig(tmp_path / "vault" / "test.sqlite", "TEST_FORK_KEY", enabled=True)
    store = await ForkStore.open(config)
    path = tmp_path / "authority"
    witness = await ForkClaims.provision(path)
    current = ForkClaims(path, witness.authority_id)
    ticket = await store.save(scope, {"private": "fixture", "claim_authority": witness.authority_id}, expires_at=time.time() + 120)
    claims = await asyncio.gather(*(current.claim(ticket) for _ in range(12)))
    assert sum(claims) == 1
    assert not await witness.claim(ticket)
    ticket = await store.save(scope, {"private": "fixture", "claim_authority": witness.authority_id}, expires_at=time.time() + 120)
    backup = tmp_path / "backup"
    shutil.copyfile(config.database, backup)
    other = await ForkClaims.provision(tmp_path / "other")
    with pytest.raises(ValueError, match="different claim authority"):
        await other.cancel(store, scope, ticket)
    await current.cancel(store, scope, ticket)
    shutil.copyfile(backup, config.database)
    assert await store.load(scope, ticket) == {"private": "fixture", "claim_authority": witness.authority_id}
    assert not await current.claim(ticket)
    assert all(b"fixture" not in item.read_bytes() for item in path.iterdir())


async def test_fork_claims_deny_missing_or_changed_authority(tmp_path: Path) -> None:
    """Prevent implicit recreation when an authority is offline or replaced."""
    from contextplay.integrations.fork_store import ForkTicket

    path = tmp_path / "authority"
    witness = await ForkClaims.provision(path)
    ticket = ForkTicket("1" * 64, "2" * 64, time.time() + 120)
    path.rename(tmp_path / "old")
    with pytest.raises(ValueError):
        await witness.claim(ticket)
    assert not path.exists()
    replacement = await ForkClaims.provision(path)
    assert replacement.authority_id != witness.authority_id
    with pytest.raises(ValueError):
        await witness.claim(ticket)
    path.chmod(0o755)
    with pytest.raises(ValueError):
        await replacement.claim(ticket)


async def test_cancel_claim_when_restore_already_removed_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Deletion can finish before the losing restore reaches the independent claim."""
    from contextplay.integrations.fork_store import ForkTicket

    monkeypatch.setenv("TEST_FORK_KEY", base64.b64encode(os.urandom(32)).decode())
    scope = ForkStoreScope("sandbox", "studio", "research", "candidate")
    store = await ForkStore.open(ForkStoreConfig(tmp_path / "vault" / "test.sqlite", "TEST_FORK_KEY", enabled=True))
    witness = await ForkClaims.provision(tmp_path / "authority")
    ticket = await store.save(scope, {"claim_authority": witness.authority_id}, expires_at=time.time() + 60)
    claim = ForkClaims.claim

    async def consume_first(self: ForkClaims, pending: ForkTicket) -> bool:
        await store.consume(scope, pending)
        return await claim(self, pending)

    monkeypatch.setattr(ForkClaims, "claim", consume_first)
    await witness.cancel(store, scope, ticket)
    assert not await claim(witness, ticket)

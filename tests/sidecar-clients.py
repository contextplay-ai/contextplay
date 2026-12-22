"""Test installed clients against the staged service and a disposable local peer."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hmac
import json
import logging
import os
from pathlib import Path
import secrets
import tempfile
from typing import Any

from contextplay.planner import PlannerUnavailable
from contextplay.render import digest
from contextplay.sidecar import Sidecar

PLANS = json.loads(Path("planner.json").read_bytes())
RENDER = json.loads(Path("renderer.json").read_bytes())


async def _reject(call: Any) -> None:
    try:
        await call
    except PlannerUnavailable:
        return
    raise AssertionError("invalid local peer accepted")


async def _python(path: Path, probe: Path, key: bytes) -> None:
    for bad, secret in [(Path("relative"), key), (path, key[:-1])]:
        try:
            Sidecar(bad, secret)
        except ValueError:
            continue
        raise AssertionError("invalid configuration accepted")
    client = Sidecar(path, key)
    for case in PLANS:
        data = case["raw"].encode() if "raw" in case else case["input"]
        assert await client.plan(data) == case["expected"]
    for case in RENDER["cases"]:
        base = RENDER["base"]
        doc = {**base, **{k: case[k] for k in ("provider", "tool_choice") if k in case},
               "context": {**base["context"], **case["context"]}}
        reply = await client.render(doc)
        assert reply.get("code") == case["code"]
        if not case["code"]:
            assert digest(reply) == case["report_sha256"]
    assert (await client.plan(bytes(262145)))["code"] == "INVALID_INPUT"
    doc = PLANS[0]["input"]
    await _reject(Sidecar(path, bytes(32)).plan(doc))
    results = await asyncio.gather(*(client.plan(case["input"]) for case in PLANS[:4]))
    assert results == [case["expected"] for case in PLANS[:4]]
    fake = Sidecar(probe, key)
    for _ in range(6):
        await _reject(fake.plan(doc))
    await _reject(Sidecar(probe, key, timeout=0.15).plan(doc))
    task = asyncio.create_task(fake.plan(doc))
    await asyncio.sleep(0.1)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert task.cancelled()
    # The unmodified frame must be accepted, or every refusal above proves nothing.
    assert await fake.plan(doc) == PLANS[0]["expected"]
    assert await client.plan(doc) == PLANS[0]["expected"]


async def _peer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                mode: int, key: bytes) -> None:
    hello = await reader.readexactly(37)
    assert hello[:5] == b"CP01\x01"
    challenge = secrets.token_bytes(32)
    if mode == 0:
        writer.write(challenge + bytes(32))
        await writer.drain()
        assert await reader.read(1) == b"", "client disclosed data to an unauthenticated peer"
        return
    if mode in (6, 7):
        # A cancelled operation must close the pending connection promptly.
        assert await asyncio.wait_for(reader.read(1), 2) == b""
        return
    auth = hmac.digest(key, b"server" + hello + challenge, "sha256")
    writer.write(challenge + auth)
    await writer.drain()
    size = await reader.readexactly(4)
    data = await reader.readexactly(int.from_bytes(size, "big"))
    tag = await reader.readexactly(32)
    assert tag == hmac.digest(key, b"request" + hello + challenge + size + data, "sha256")
    assert await reader.read(1) == b""
    payload = json.dumps(PLANS[0]["expected"]).encode()
    if mode == 4:
        payload = b"{"
    if mode == 5:
        payload = payload.replace(b"contextplay-plan-v1", b"contextplay-plan-v9")
    response = len(payload).to_bytes(4, "big") + payload
    mac = hmac.digest(key, b"response" + hello + challenge + tag + response, "sha256")
    wire = response + (bytes(32) if mode == 1 else mac)
    if mode == 2:
        wire = (263169).to_bytes(4, "big")
    writer.write(wire + (b"extra" if mode == 3 else b""))
    await writer.drain()


async def _exercise(root: Path) -> None:
    key = secrets.token_bytes(32)
    path, probe = root / "live", root / "fake"
    config = root / "service.yaml"
    config.write_text(json.dumps({"socket": str(path), "key_env": "CP_TEST_KEY",
                                  "max_connections": 8, "timeout_ms": 3000}))
    environment = {"PATH": os.environ["PATH"], "CP_TEST_KEY": base64.b64encode(key).decode()}
    proc = await asyncio.create_subprocess_exec(str(Path("verified/contextplay-sidecar").resolve()),
                                                "--config", str(config), env=environment,
                                                stderr=asyncio.subprocess.PIPE)
    tasks: list[asyncio.Task[None]] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, mode: int) -> None:
        try:
            await asyncio.wait_for(_peer(reader, writer, mode, key), 3)
        finally:
            writer.close()

    def connected(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        tasks.append(asyncio.create_task(handle(reader, writer, len(tasks) % 9)))

    try:
        assert proc.stderr is not None
        assert b"ContextPlay sidecar ready" in await asyncio.wait_for(proc.stderr.readline(), 5)
        async with await asyncio.start_unix_server(connected, probe):
            probe.chmod(0o600)
            await _python(path, probe, key)
            assert len(tasks) == 9
            await asyncio.gather(*tasks)
            node = await asyncio.create_subprocess_exec("node", "sidecar-node.mjs", str(path), str(probe),
                                                        env=environment)
            try:
                assert await asyncio.wait_for(node.wait(), 25) == 0
            finally:
                if node.returncode is None:
                    node.kill()
                    await node.wait()
            assert len(tasks) == 18
            await asyncio.gather(*tasks)
    finally:
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 8)
            except TimeoutError:
                proc.kill()
                await proc.wait()
        assert proc.returncode == 0
    assert not path.exists()
    await _reject(Sidecar(path, key).plan(PLANS[0]["input"]))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    with tempfile.TemporaryDirectory(dir="/tmp") as private:
        asyncio.run(_exercise(Path(private).resolve()))
    logging.info("Installed sidecar clients passed %d planner and %d renderer vectors each, authentication and cancellation",
                 len(PLANS), len(RENDER["cases"]))

"""Verify propagation of two signed second-call drafts through 50 overlapping scopes."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
from pathlib import Path
from typing import Any

import rfc8785
import yaml
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from contextplay.platform import PlatformAuthority, PlatformScope
from contextplay.render import digest

MANIFEST = yaml.safe_load(Path("workflows/research.yaml").read_text())
SCOPE = PlatformScope("test", "studio", "research", "production", digest(MANIFEST))
INPUTS = {"entry": {"query": "battery storage"},
          "internal": {"gather": {"output": "α\\β", "tool_results": [None, {"key": "⚡"}]}}}


def signed(key: Ed25519PrivateKey, generation: int, instruction: str) -> dict[str, Any]:
    """Issue a short synthetic lease at a fixed test clock."""
    context = {"research": {"synthesize": {"system_prompt": instruction}}}
    record = {
        "generation": generation, "environment": "production", "pin_id": f"pin-{generation}",
        "version": digest(context), "workflow_digest": SCOPE.workflow_digest, "canary": False,
        "evidence": None, "worker_digest": "a" * 64, "policy_digest": "b" * 64,
        "issued_at": 100, "expires_at": 130, "context": context,
    }
    payload = {"format": 1, "tenant": "test", "project": "studio", "workflow": "research",
               "kind": "resolve", "actor": "test", "issued_at": 100, "expires_at": 130,
               "record": record, "cohort_key": None}
    signature = base64.b64encode(key.sign(rfc8785.dumps(payload))).decode()
    return {"attestation": {"payload": payload, "signature": signature}}


async def verify() -> None:
    """Compare every nested and repeated render with the JavaScript SDK and assigned draft."""
    key = Ed25519PrivateKey.generate()
    public = base64.b64encode(key.public_key().public_bytes_raw()).decode()
    drafts = ["Draft A • cite evidence", "Draft B • qualify uncertainty"]
    pins = [signed(key, i + 1, text) for i, text in enumerate(drafts)]
    authority = PlatformAuthority(SCOPE, public)
    original = authority.install(signed(key, 0, "Original"), now=101)
    gates = [asyncio.Event() for _ in range(50)]
    ready = asyncio.Event()
    entered: list[int] = []
    order: list[int] = []

    async def task(index: int) -> list[str]:
        arm = index % 2
        with authority.run(pins[arm], now=101) as active:
            first = active.render(MANIFEST, "research", "gather", entry=INPUTS["entry"], now=101)
            entered.append(index)
            if len(entered) == len(gates):
                ready.set()
            await gates[index].wait()
            calls = []
            for attempt in (1, 2):
                await asyncio.sleep(0)
                with authority.run(now=101 + attempt) as nested:
                    assert nested.pin == active.pin
                    request = nested.render(MANIFEST, "research", "synthesize", **INPUTS, now=101 + attempt)
                    assert request.transport["messages"][0]["content"] == drafts[arm]
                    calls.append(digest(request.transport))
            assert calls[0] == calls[1]
            order.append(index)
            return [digest(first.transport), *calls]

    work = [asyncio.create_task(task(i)) for i in range(50)]
    await ready.wait()
    for gate in reversed(gates):
        gate.set()
    expected = await asyncio.gather(*work)
    assert order == list(reversed(range(50)))
    assert len({row[0] for row in expected}) == 1 and len({row[1] for row in expected}) == 2
    assert authority.resolve(now=105) == original
    payload = {"key": public, "manifest": MANIFEST, "pins": pins, "inputs": INPUTS,
               "original": original.export(), "expected": expected}
    child = await asyncio.create_subprocess_exec(
        "node", "tests/parallel-pins.mjs", stdin=asyncio.subprocess.PIPE,
    )
    await child.communicate(json.dumps(payload).encode())
    assert child.returncode == 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(asyncio.wait_for(verify(), timeout=30))
    logging.info("Python and Node passed 50 concurrent tasks with two second-call drafts and unchanged default pins")

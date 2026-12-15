"""Bind trusted native replay code and factory options to the authorized scope."""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
import time
from base64 import b64encode
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from contextplay.integrations.fork_build import NativeBuild, sign_build

ROOT = Path(__file__).resolve().parents[3]
SCOPE = dict(tenant="sandbox", project="studio", workflow="research")


def prepare_application(directory: Path) -> Path:
    """Stage the real synthetic trial factory, lock and detached closure settings."""
    config = directory / "build.yaml"
    shutil.copyfile(ROOT / "sdk/native-build.example.yaml", config)
    package = directory / "replay-app"
    package.mkdir()
    shutil.copyfile(Path(__file__).with_name("test_fork_resume.py"), package / "review_graph.py")
    shutil.copyfile(ROOT / "uv.lock", package / "uv.lock")
    (package / "settings.json").write_text('{"active":"pinned"}', encoding="utf-8")
    return config


async def test_native_deployment_receipt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Renew a seal, then deny scope, signer, code, settings and lock changes."""
    config = prepare_application(tmp_path)
    signer = Ed25519PrivateKey.generate()
    key = b64encode(signer.public_key().public_bytes_raw()).decode()
    monkeypatch.setenv("CONTEXTPLAY_NATIVE_BUILD_PUBLIC_KEY", key)
    deadline = int(time.time()) + 300
    proc = await asyncio.create_subprocess_exec(
        sys.executable, str(ROOT / "scripts/attest-native.py"), "--config", str(config),
        "--expires-at", str(deadline), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
    )
    output, _ = await proc.communicate(b64encode(signer.private_bytes_raw()))
    assert proc.returncode == 0 and json.loads(output) == sign_build(config, deadline, signer)
    seal = tmp_path / "native-build.json"
    seal.write_bytes(output)
    original = await NativeBuild.verify(config, **SCOPE)
    original.settings.clear()
    assert original.settings == {"active": "pinned"}
    seal.write_text(json.dumps(sign_build(config, deadline + 1, signer)))
    assert await NativeBuild.verify(config, **SCOPE) == original
    with pytest.raises(ValueError, match="verification failed"):
        await NativeBuild.verify(config, **{**SCOPE, "tenant": "other"})
    with monkeypatch.context() as patch:
        patch.setenv("CONTEXTPLAY_NATIVE_BUILD_PUBLIC_KEY", b64encode(bytes(32)).decode())
        with pytest.raises(ValueError, match="verification failed"):
            await NativeBuild.verify(config, **SCOPE)
    package = tmp_path / "replay-app"
    for name in ("review_graph.py", "settings.json", "uv.lock"):
        path = package / name
        content = path.read_bytes()
        path.write_bytes(content + b" ")
        with pytest.raises(ValueError, match="verification failed"):
            await NativeBuild.verify(config, **SCOPE)
        path.write_bytes(content)
    (package / "alias").symlink_to(config)
    with pytest.raises(ValueError, match="verification failed"):
        await NativeBuild.verify(config, **SCOPE)


async def test_native_seal_deadline_and_forgery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The signed expiry is checked after measurement as well as before it."""
    config = prepare_application(tmp_path)
    signer = Ed25519PrivateKey.generate()
    monkeypatch.setenv("CONTEXTPLAY_NATIVE_BUILD_PUBLIC_KEY", b64encode(signer.public_key().public_bytes_raw()).decode())
    deadline = int(time.time()) + 60
    receipt: dict[str, Any] = sign_build(config, deadline, signer)
    path = tmp_path / "native-build.json"
    path.write_text(json.dumps({**receipt, "expires_at": deadline + 1}))
    with pytest.raises(ValueError, match="verification failed"):
        await NativeBuild.verify(config, **SCOPE)
    path.write_text(json.dumps(receipt))
    times = iter((deadline - 1, deadline, deadline))
    with monkeypatch.context() as patch:
        patch.setattr("contextplay.integrations.fork_build.time", type("Clock", (), {"time": lambda: next(times)}))
        with pytest.raises(ValueError, match="verification failed"):
            await NativeBuild.verify(config, **SCOPE)
        with pytest.raises(ValueError, match="verification failed"):
            await NativeBuild.verify(config, **SCOPE)


async def test_require_release_scope_and_unambiguous_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Reject an unscoped offline approval and ambiguous deployment configuration."""
    from contextplay.integrations.langgraph_fork_policy import ForkAuthorization, ForkPause, ForkRun

    config = prepare_application(tmp_path)
    signer = Ed25519PrivateKey.generate()
    monkeypatch.setenv("CONTEXTPLAY_NATIVE_BUILD_PUBLIC_KEY", b64encode(signer.public_key().public_bytes_raw()).decode())
    deadline = int(time.time()) + 300
    seal = tmp_path / "native-build.json"
    seal.write_text(json.dumps(sign_build(config, deadline, signer)))
    build = await NativeBuild.verify(config, **SCOPE)
    run = ForkRun("run", build.revision, "workflow", "test", "digest", None, None)
    pause = ForkPause("pause", run, "checkpoint", "interrupt", deadline)
    with pytest.raises(ValueError, match="wrong native build"):
        await build.check(ForkAuthorization("restore", pause, "actor"))
    (tmp_path / "replay-app/settings.json").write_text('{"active":0,"active":1}')
    with pytest.raises(ValueError, match="duplicate"):
        sign_build(config, deadline, signer)
    config.write_text(config.read_text() + "project: studio\n")
    with pytest.raises(ValueError, match="duplicate"):
        sign_build(config, deadline, signer)

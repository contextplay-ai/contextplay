"""Exercise registry publication decisions offline with disposable archive bytes."""

from __future__ import annotations

import importlib
import io
import json
from hashlib import sha256, sha512
import base64
from pathlib import Path
import struct
import sys
import tarfile
from typing import Any
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts/ci"))
gate = importlib.import_module("release_gate")
artifacts = importlib.import_module("release_artifacts")
VERSION = "0.1.0"
TAG = "v" + VERSION
EVENT = {
    "action": "published",
    "release": {"tag_name": TAG, "draft": False, "prerelease": False, "id": 19},
}


def test_event_gate_rejects_malformed_and_untrusted_events() -> None:
    assert gate.event_version(EVENT, gate.REPOSITORY, "refs/tags/" + TAG, "true") == VERSION
    rejected = [
        (EVENT, "other/contextplay", "refs/tags/" + TAG, "true"),
        (EVENT, gate.REPOSITORY, "refs/heads/main", "true"),
        (EVENT, gate.REPOSITORY, "refs/tags/" + TAG, "false"),
    ]
    for edits in (
        {"draft": True}, {"prerelease": True}, {"tag_name": "v01.1.0"},
        {"tag_name": "v1.0.0; echo hi"}, {"tag_name": "v1.0.0-beta"},
    ):
        release = {**EVENT["release"], **edits}
        rejected.append(({**EVENT, "release": release}, gate.REPOSITORY, "refs/tags/" + release["tag_name"], "true"))
    for args in rejected:
        with pytest.raises(ValueError):
            gate.event_version(*args)


def test_sealed_inventory_requires_exact_event_and_regular_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    directory = tmp_path / "packages"
    directory.mkdir()
    for filename in sum(artifacts.files(VERSION).values(), ()):
        (directory / filename).write_text(filename)
    event = tmp_path / "event.json"
    event.write_text(json.dumps(EVENT))
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_REPOSITORY", gate.REPOSITORY)
    monkeypatch.setenv("GITHUB_SHA", "a" * 40)
    with patch.object(artifacts, "crate_request"):
        artifacts.seal(directory, VERSION)
    published = {**EVENT["release"], "published_at": "2026-12-15T00:00:00Z"}
    with patch.object(artifacts, "api", return_value=published):
        assert artifacts.verify(directory, VERSION) == artifacts.hashes(directory, VERSION, sealed=True)
    with patch.object(artifacts, "api", return_value={**published, "draft": True}):
        with pytest.raises(ValueError, match="no longer"):
            artifacts.verify(directory, VERSION)
    target = directory / f"contextplay-{VERSION}.tgz"
    target.write_text("replacement")
    with pytest.raises(ValueError, match="does not match"):
        artifacts.verify(directory, VERSION)
    target.unlink()
    target.symlink_to(event)
    with pytest.raises(ValueError, match="regular"):
        artifacts.verify(directory, VERSION)


def test_github_token_reaches_only_the_github_api(monkeypatch: pytest.MonkeyPatch) -> None:
    urls = {"https://api.github.com/repos/contextplay-ai/contextplay/releases/19": "Bearer synthetic-token",
            "https://registry.npmjs.org/contextplay/0.1.0": None,
            "https://api.github.com.example/releases/19": None}
    with patch.object(artifacts, "build_opener") as opener:
        send = opener.return_value.open
        send.return_value.__enter__.return_value.read.return_value = b"{}"
        for token in ("synthetic-token", "", None):
            if token is None:
                monkeypatch.delenv("GH_TOKEN")
            else:
                monkeypatch.setenv("GH_TOKEN", token)
            for url, authorization in urls.items():
                assert artifacts.api(url) == {}
                assert send.call_args.args[0].get_header("Authorization") == (authorization if token else None)
        monkeypatch.setenv("GH_TOKEN", "synthetic-token")
        send.side_effect = artifacts.HTTPError(next(iter(urls)), 403, "rate limited", None, None)
        with pytest.raises(RuntimeError, match="HTTP 403") as failure:
            artifacts.api(next(iter(urls)))
        assert "synthetic-token" not in str(failure.value)


def test_crates_wire_keeps_checked_archive_bytes(tmp_path: Path) -> None:
    archive = tmp_path / "contextplay-0.1.0.crate"
    with tarfile.open(archive, "w:gz") as bundle:
        documents = {
            "Cargo.toml": b"""
[package]
name = "contextplay"
version = "0.1.0"
readme = "README.md"
[dependencies.contextplay-plan]
version = "=0.1.0"
[target."cfg(unix)".dependencies.sha2_11]
package = "sha2"
version = "0.11"
default-features = false
""",
            "README.md": b"# ContextPlay",
        }
        for path, content in documents.items():
            member = tarfile.TarInfo(f"contextplay-{VERSION}/{path}")
            member.size = len(content)
            bundle.addfile(member, io.BytesIO(content))
    wire = artifacts.crate_request(archive, "contextplay", VERSION)
    (length,) = struct.unpack_from("<I", wire)
    metadata = json.loads(wire[4:4 + length])
    assert metadata["name"] == "contextplay" and metadata["vers"] == VERSION
    plan, renamed = metadata["deps"]
    assert plan["name"] == "contextplay-plan" and plan["version_req"] == "=0.1.0"
    assert renamed["name"] == "sha2" and renamed["explicit_name_in_toml"] == "sha2_11"
    assert renamed["target"] == "cfg(unix)" and renamed["default_features"] is False
    (binary_length,) = struct.unpack_from("<I", wire, 4 + length)
    assert wire[8 + length:] == archive.read_bytes()
    assert binary_length == archive.stat().st_size


def test_crates_retry_uses_index_and_never_resends_present_planner(tmp_path: Path) -> None:
    archived = {name: f"{name}-{VERSION}.crate" for name in artifacts.CRATES}
    digests = {filename: sha256(filename.encode()).hexdigest() for filename in archived.values()}
    planner, service = artifacts.CRATES
    status = {planner: True, service: False}
    queries = []

    def index(name: str, version: str, expected: str) -> bool:
        queries.append(name)
        assert version == VERSION and expected == digests[archived[name]]
        return status[name]

    def upload(url: str, *, upload: bytes) -> dict[str, Any]:
        assert url == "https://crates.io/api/v1/crates/new" and upload == service.encode()
        assert queries == [planner, service, planner]
        status[service] = True
        return {}

    with (patch.object(artifacts, "crate_index", side_effect=index),
          patch.object(artifacts, "crate_request", side_effect=lambda _path, name, _version: name.encode()),
          patch.object(artifacts, "api", side_effect=upload) as calls):
        artifacts.publish_crates(tmp_path, VERSION, digests)
        assert calls.call_count == 1
        artifacts.publish_crates(tmp_path, VERSION, digests)
        assert calls.call_count == 1
    with patch.object(artifacts, "api", return_value=[
        {"name": planner, "vers": VERSION, "cksum": digests[archived[planner]], "yanked": True},
    ]):
        with pytest.raises(ValueError, match="yanked"):
            artifacts.crate_index(planner, VERSION, digests[archived[planner]])


def test_partial_pypi_and_matching_or_conflicting_npm_versions(tmp_path: Path) -> None:
    sdist, wheel = artifacts.files(VERSION)["pypi"]
    digest = sha256(b"wheel").hexdigest()
    metadata = {"info": {"name": "contextplay", "version": VERSION},
                "urls": [{"filename": wheel, "digests": {"sha256": digest}, "yanked": False}]}
    with patch.object(artifacts, "api", return_value=metadata):
        assert artifacts.pypi_missing(VERSION, {wheel: digest}) == {sdist}
        with pytest.raises(ValueError, match="changed"):
            artifacts.pypi_missing(VERSION, {wheel: "different"})
    archive = tmp_path / f"contextplay-{VERSION}.tgz"
    archive.write_bytes(b"npm")
    integrity = "sha512-" + base64.b64encode(sha512(b"npm").digest()).decode()
    npm = {"name": "contextplay", "version": VERSION, "dist": {"integrity": integrity}}
    with patch.object(artifacts, "api", return_value=npm):
        assert not artifacts.npm_missing(tmp_path, VERSION)
        archive.write_bytes(b"other")
        with pytest.raises(ValueError, match="different bytes"):
            artifacts.npm_missing(tmp_path, VERSION)
    with patch.object(artifacts, "api", return_value={"latest": "1.0.0"}):
        with pytest.raises(ValueError, match="backwards"):
            artifacts.require_current_npm_version(VERSION)


def test_npm_delayed_visibility_does_not_signal_another_upload() -> None:
    with patch.object(artifacts, "api", return_value={"latest": "0.0.0-stage"}):
        with pytest.raises(ValueError, match="still processing"):
            artifacts.require_current_npm_version(VERSION)
    with (patch.object(artifacts.time, "sleep"),
          patch.object(artifacts, "npm_missing", side_effect=[True, True, False]) as missing):
        artifacts.wait_visible(lambda: artifacts.npm_missing(Path("."), VERSION), attempts=61)
        assert missing.call_count == 3


def test_npm_retained_stage_version_does_not_block_new_release() -> None:
    def metadata(url: str) -> dict:
        if url.endswith("/0.0.0-stage"):
            return {"name": "contextplay", "version": "0.0.0-stage"}
        assert url.endswith("/dist-tags")
        return {"latest": "0.1.0"}

    with patch.object(artifacts, "api", side_effect=metadata) as calls:
        artifacts.require_current_npm_version("0.2.0")
        assert calls.call_count == 1

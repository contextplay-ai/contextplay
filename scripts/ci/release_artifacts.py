"""Seal checked archives and reconcile exact registry versions before publication."""

from __future__ import annotations

import argparse
from collections.abc import Callable
import base64
from hashlib import sha256, sha512
import json
import os
import re
from pathlib import Path
import shutil
import struct
import tarfile
import time
import tomllib
from typing import Any
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

REPOSITORY = "contextplay-ai/contextplay"
CRATES = ("contextplay-plan", "contextplay")
MAX_BODY = 8 * 1024 * 1024


class NoRedirect(HTTPRedirectHandler):
    """Keep authenticated requests on their fixed registry endpoint."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        """Reject redirections."""
        return None


def api(url: str, *, upload: bytes | None = None) -> Any:
    """Read bounded public metadata or upload one exact crate with short-lived OIDC."""
    headers = {"Accept": "application/json", "User-Agent": "ContextPlay release CI"}
    if upload is not None:
        headers.update(Authorization=os.environ["CARGO_REGISTRY_TOKEN"],
                       **{"Content-Type": "application/octet-stream"})
    elif url.startswith("https://api.github.com/") and (token := os.environ.get("GH_TOKEN")):
        # Shared runner addresses exhaust GitHub's unauthenticated rate limit.
        headers["Authorization"] = f"Bearer {token}"
    request = Request(url, data=upload, headers=headers, method="PUT" if upload is not None else "GET")
    try:
        with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=20) as response:
            payload = response.read(MAX_BODY + 1)
    except HTTPError as error:
        if upload is None and error.code == 404:
            return None
        raise RuntimeError(f"Registry request failed at {url} with HTTP {error.code}") from None
    if len(payload) > MAX_BODY:
        raise ValueError("Registry response exceeded the allowed size")
    if upload is None and url.startswith("https://index.crates.io/"):
        return [json.loads(line) for line in payload.splitlines()]
    return json.loads(payload)


def files(version: str) -> dict[str, tuple[str, ...]]:
    """Enumerate the only archives approved for public registries."""
    return {
        "crates": tuple(f"{name}-{version}.crate" for name in CRATES),
        "pypi": (f"contextplay-{version}.tar.gz", f"contextplay-{version}-py3-none-any.whl"),
        "npm": (f"contextplay-{version}.tgz",),
    }


def context(version: str) -> dict[str, Any]:
    """Bind the artifact to the event's immutable release and commit."""
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    release = event["release"]
    if (os.environ["GITHUB_REPOSITORY"] != REPOSITORY or event["action"] != "published"
            or release["draft"] or release["prerelease"] or release["tag_name"] != f"v{version}"):
        raise ValueError("Artifact is outside the stable ContextPlay release event")
    return {"tag": release["tag_name"], "release_id": release["id"], "sha": os.environ["GITHUB_SHA"]}


def hashes(directory: Path, version: str, *, sealed: bool) -> dict[str, str]:
    """Hash exactly the allowed inventory and reject extras, links and directories."""
    expected = set(sum(files(version).values(), ()))
    manifest = {"release.json"} if sealed else set()
    if {file.name for file in directory.iterdir()} != expected | manifest:
        raise ValueError("Unexpected registry artifact inventory")
    result = {}
    for path in directory.iterdir():
        if path.is_symlink() or not path.is_file():
            raise ValueError("Expected regular archive files")
        if path.name in expected:
            result[path.name] = sha256(path.read_bytes()).hexdigest()
    return result


def seal(directory: Path, version: str) -> None:
    """Record the audited bytes only after all archive tests pass."""
    source = context(version)
    digests = hashes(directory, version, sealed=False)
    for name in CRATES:
        crate_request(directory / f"{name}-{version}.crate", name, version)
    (directory / "release.json").write_text(
        json.dumps({"source": source, "sha256": digests},
                   sort_keys=True) + "\n"
    )


def verify(directory: Path, version: str) -> dict[str, str]:
    """Check the downloaded bytes and current release before accessing registries."""
    source = context(version)
    digests = hashes(directory, version, sealed=True)
    if json.loads((directory / "release.json").read_text()) != {"source": source, "sha256": digests}:
        raise ValueError("Downloaded registry artifact does not match this release")
    current = api(f"https://api.github.com/repos/{REPOSITORY}/releases/{source['release_id']}")
    if (not current or current["tag_name"] != source["tag"] or current["draft"]
            or current["prerelease"] or not current["published_at"]):
        raise ValueError("Release is no longer publicly published")
    return digests


def crate_index(name: str, version: str, expected: str) -> bool:
    """Confirm the exact crates.io version is listed, usable, and byte-identical."""
    records = api(f"https://index.crates.io/{name[:2]}/{name[2:4]}/{name}") or []
    entry = next((record for record in records if record["vers"] == version), None)
    if entry is None:
        return False
    if entry["name"] != name or entry["cksum"] != expected or entry["yanked"]:
        raise ValueError(f"Existing {name} {version} has different bytes or is yanked")
    return True


def dependency_entries(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """Translate normalized manifest dependencies into Cargo Registry API metadata."""
    deps = []
    for target, group in [(None, manifest), *manifest.get("target", {}).items()]:
        for kind, table in (("normal", "dependencies"), ("build", "build-dependencies"),
                            ("dev", "dev-dependencies")):
            for alias, entry in group.get(table, {}).items():
                package = entry.get("package", alias)
                if set(entry) - {"package", "version", "features", "optional", "default-features"}:
                    raise ValueError("Unsupported normalized crate dependency")
                deps.append({"name": package, "version_req": entry["version"],
                             "features": entry.get("features", []), "optional": entry.get("optional", False),
                             "default_features": entry.get("default-features", True), "target": target,
                             "kind": kind, "registry": None,
                             "explicit_name_in_toml": alias if package != alias else None})
    return deps


def crate_request(archive: Path, name: str, version: str) -> bytes:
    """Frame the already tested archive exactly as Cargo's registry upload protocol."""
    prefix = f"{name}-{version}/"
    with tarfile.open(archive, "r:gz") as bundle:
        manifest = tomllib.loads(bundle.extractfile(prefix + "Cargo.toml").read().decode())
        readme = bundle.extractfile(prefix + "README.md").read().decode()
    package = manifest["package"]
    if (package["name"], package["version"], package["readme"]) != (name, version, "README.md"):
        raise ValueError("Unexpected crate identity")
    metadata = {key.replace("-", "_"): package.get(key) for key in
                ("description", "documentation", "homepage", "keywords", "categories",
                 "license", "license-file", "repository", "links", "rust-version")}
    metadata.update(name=name, vers=version, readme=readme, readme_file="README.md",
                    deps=dependency_entries(manifest), features=manifest.get("features", {}),
                    authors=package.get("authors", []), badges=manifest.get("badges", {}))
    encoded = json.dumps(metadata, separators=(",", ":")).encode()
    body = archive.read_bytes()
    return struct.pack("<I", len(encoded)) + encoded + struct.pack("<I", len(body)) + body


def wait_index(name: str, version: str, expected: str) -> None:
    """Wait for crates.io's sparse index before processing a dependent crate."""
    for attempt in range(24):
        if crate_index(name, version, expected):
            return
        if attempt < 23:
            time.sleep(5)
    raise RuntimeError(f"{name} {version} has not appeared in the crates.io index")


def publish_crates(directory: Path, version: str, digests: dict[str, str]) -> None:
    """Upload missing verified crates in dependency order, skipping exact matches."""
    # Check both versions before uploading either to catch conflicts early.
    present = {name: crate_index(name, version, digests[f"{name}-{version}.crate"]) for name in CRATES}
    for name in CRATES:
        filename = f"{name}-{version}.crate"
        if not present[name]:
            response = api("https://crates.io/api/v1/crates/new",
                           upload=crate_request(directory / filename, name, version))
            if response.get("errors"):
                raise ValueError(f"crates.io refused {name} {version}")
        wait_index(name, version, digests[filename])


def pypi_missing(version: str, digests: dict[str, str]) -> set[str]:
    """Return missing PyPI files, rejecting mismatched and yanked releases."""
    expected = set(files(version)["pypi"])
    metadata = api(f"https://pypi.org/pypi/contextplay/{version}/json")
    if metadata is None:
        return expected
    if (metadata["info"]["name"], metadata["info"]["version"]) != ("contextplay", version):
        raise ValueError("Unexpected PyPI release identity")
    for entry in metadata["urls"]:
        name = entry["filename"]
        if name not in expected or entry["digests"]["sha256"] != digests[name] or entry["yanked"]:
            raise ValueError("Existing PyPI release contains unexpected, changed or yanked files")
        expected.remove(name)
    return expected


def npm_missing(directory: Path, version: str) -> bool:
    """Check the exact npm tarball digest without resolving mutable dist-tags."""
    metadata = api(f"https://registry.npmjs.org/contextplay/{version}")
    if metadata is None:
        return True
    if (metadata["name"], metadata["version"]) != ("contextplay", version) or metadata.get("deprecated"):
        raise ValueError("Unexpected or deprecated npm release identity")
    archive = directory / files(version)["npm"][0]
    integrity = "sha512-" + base64.b64encode(sha512(archive.read_bytes()).digest()).decode()
    if metadata["dist"]["integrity"] != integrity:
        raise ValueError("Existing npm release has different bytes")
    return False


def require_current_npm_version(version: str) -> None:
    """Keep a retry of an older release from moving npm latest backwards."""
    tags = api("https://registry.npmjs.org/-/package/contextplay/dist-tags") or {}
    latest = tags.get("latest")
    if latest is not None and latest != "0.0.0-stage":
        if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", latest):
            raise ValueError("Expected a stable npm latest tag before publishing")
        if tuple(map(int, latest.split("."))) > tuple(map(int, version.split("."))):
            raise ValueError("Publishing this missing version would move npm latest backwards")
    if latest == "0.0.0-stage":
        raise ValueError("npm is still processing a publication. Do not submit the archive again.")


def wait_visible(missing: Callable[[], bool | set[str]], attempts: int = 12) -> None:
    """Allow registry propagation without retrying a publish operation."""
    for attempt in range(attempts):
        if not missing():
            return
        if attempt + 1 < attempts:
            time.sleep(5)
    raise ValueError("Expected immutable files are not available at the registry")


def main() -> None:
    """Dispatch the sealed artifact and registry-specific release stages."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["seal", "crates", "crates-check", "crates-preflight", "pypi", "pypi-check", "npm", "npm-check"])
    parser.add_argument("directory", type=Path)
    parser.add_argument("version")
    args = parser.parse_args()
    mode, directory, version = args.operation, args.directory, args.version
    if mode == "seal":
        seal(directory, version)
        return
    digests = verify(directory, version)
    if mode == "crates":
        publish_crates(directory, version, digests)
        return
    if mode == "pypi-check":
        wait_visible(lambda: pypi_missing(version, digests))
        return
    if mode == "npm-check":
        wait_visible(lambda: npm_missing(directory, version), attempts=61)
        return
    if mode.startswith("crates-"):
        status = [crate_index(name, version, digests[f"{name}-{version}.crate"]) for name in CRATES]
        missing = not all(status)
        if mode == "crates-check":
            if missing:
                raise ValueError("Expected immutable crate versions are not available")
            return
    elif mode == "pypi":
        pending = pypi_missing(version, digests)
        missing = bool(pending)
        if missing:
            stage = Path("pypi-upload")
            stage.mkdir()
            for filename in sorted(pending):
                shutil.copyfile(directory / filename, stage / filename)
    else:
        missing = npm_missing(directory, version)
        if missing:
            require_current_npm_version(version)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        output.write(f"missing={str(missing).lower()}\n")


if __name__ == "__main__":
    main()

"""Check public documentation, GitHub Actions and branch policy together, offline."""

from __future__ import annotations

import json
import logging
from pathlib import Path
import re
import sys
from urllib.parse import unquote, urlsplit

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from package_source import sources


def check_workflows() -> None:
    """Require pinned workflows with isolated Pages publishing and a merge gate covering every CI shard."""
    for path in (ROOT / ".github").rglob("*.yml"):
        content = path.read_text()
        config = yaml.load(content, Loader=yaml.BaseLoader)
        if path.name == "dependabot.yml":
            assert {update["package-ecosystem"] for update in config["updates"]} == {
                "github-actions", "cargo", "npm", "uv", "docker", "gomod"}
            continue
        if "jobs" in config:
            assert config["permissions"] == {"contents": "read"}, path
            assert "pull_request_target" not in config["on"], path
            for name, job in config["jobs"].items():
                if path.name == "pages.yml" and name == "deploy":
                    assert config["on"]["push"]["branches"] == ["main"]
                    assert job["if"] == "github.ref == 'refs/heads/main'"
                    assert job["needs"] == "build" and job["environment"]["name"] == "github-pages"
                    assert job["permissions"] == {"pages": "write", "id-token": "write"}
                    deploy, = job["steps"]
                    assert deploy["uses"].startswith("actions/deploy-pages@")
                elif path.name == "package.yml" and name == "attest":
                    assert job["needs"] == "package"
                    assert job["permissions"] == {"contents": "read", "id-token": "write", "attestations": "write"}
                    assert [step["uses"].split("@")[0] for step in job["steps"]] == [
                        "actions/download-artifact", "actions/download-artifact", "actions/attest", "actions/attest"]
                    assert all(s["with"]["digest-mismatch"] == "error" for s in job["steps"][:2])
                    assert all(s["with"]["subject-path"] == "packages/*" for s in job["steps"][2:])
                    assert job["steps"][3]["with"]["sbom-path"] == "inventory/sbom.spdx.json"
                elif path.name == "release.yml" and name in {"verify", "attest", "crates", "pypi", "npm"}:
                    expected = {"contents": "read", "id-token": "write"}
                    if name in {"verify", "attest"}:
                        expected["attestations"] = "write"
                    assert job["permissions"] == expected
                else:
                    assert not job.get("permissions"), path
            steps = [step for job in config["jobs"].values() for step in job.get("steps", [])]
        else:
            steps = config["runs"]["steps"]
        for step in steps:
            ref = step.get("uses", "")
            if not ref or ref.startswith("./"):
                continue
            assert re.fullmatch(r"[\w./-]+@[a-f0-9]{40}", ref), (path, ref)
            if ref.startswith("actions/checkout@"):
                assert step["with"]["persist-credentials"] == "false", path
                if path.name == "release.yml":
                    assert step["with"].get("submodules") in {None, "true"}, path
                else:
                    assert step["with"]["submodules"] == "true", path

    ci = yaml.load((ROOT / ".github/workflows/ci.yml").read_text(), Loader=yaml.BaseLoader)
    assert {"push", "pull_request", "merge_group"} <= set(ci["on"])
    assert not ci["on"]["pull_request"] and ci["on"]["push"] == {"branches": ["main"]}
    assert ci["on"]["merge_group"]["types"] == ["checks_requested"]
    gate = ci["jobs"]["required"]
    assert set(gate["needs"]) == set(ci["jobs"]) - {"required"} == {"lint", "test"}
    assert gate["if"] == "${{ always() }}" and gate["name"] == "Required checks"
    assert ci["jobs"]["test"]["needs"] == "lint"
    shards = ci["jobs"]["test"]["strategy"]["matrix"]["include"]
    assert {item["suite"] for item in shards} == {"core", "browser", "clients", "native", "frameworks"}
    release = yaml.load((ROOT / ".github/workflows/package.yml").read_text(), Loader=yaml.BaseLoader)
    assert release["jobs"]["verify"]["uses"] == "./.github/workflows/ci.yml"
    jobs = release["jobs"]
    assert set(jobs["package"]["needs"]) == {"verify", "extended", "recovery"}
    assert all(jobs[job]["needs"] == "ancestry" for job in ("verify", "extended", "recovery"))
    assert jobs["extended"]["uses"] == "./.github/workflows/extended.yml"
    check = jobs["ancestry"]["steps"][-1]["run"]
    assert 'test "$GITHUB_REF_PROTECTED" = true' in check
    assert 'git merge-base --is-ancestor "$GITHUB_SHA" refs/remotes/origin/main' in check
    assert any("deploy/drill.py --profile both" in step.get("run", "") for step in jobs["recovery"]["steps"])
    assert any(step.get("uses", "").startswith("anchore/sbom-action@") for step in jobs["package"]["steps"])
    assert "attest" in jobs

    publish = yaml.load((ROOT / ".github/workflows/release.yml").read_text(), Loader=yaml.BaseLoader)
    assert publish["on"] == {"release": {"types": ["published"]}}
    assert publish["concurrency"] == {"group": "public-registry-publication", "cancel-in-progress": "false"}
    jobs = publish["jobs"]
    assert jobs["verify"]["needs"] == "gate" and jobs["verify"]["uses"] == "./.github/workflows/package.yml"
    assert set(jobs["archives"]["needs"]) == {"gate", "verify"}
    assert jobs["attest"]["needs"] == "archives"
    for name, env in (("crates", "crates-io"), ("pypi", "pypi"), ("npm", "npm")):
        job = jobs[name]
        assert job["runs-on"] == "ubuntu-24.04"
        assert set(job["needs"]) == {"gate", "attest"} and job["environment"] == env
        assert all(not step.get("uses", "").startswith("actions/upload-artifact@") for step in job["steps"])
        assert all("secrets." not in str(step) for step in job["steps"])
        # Only the steps that verify the release read the job's token. Publishing steps never do.
        for step in job["steps"]:
            verifies = "release_artifacts.py" in step.get("run", "")
            assert step.get("env", {}).get("GH_TOKEN") == ("${{ github.token }}" if verifies else None)
    for name in ("attest", "crates", "pypi", "npm"):
        downloads = [step for step in jobs[name]["steps"]
                     if step.get("uses", "").startswith("actions/download-artifact@")]
        download, = downloads
        assert download["with"]["name"] == "registry-archives-${{ github.sha }}"
        assert download["with"]["digest-mismatch"] == "error"


    tags = json.loads((ROOT / "ops/release-tags.ruleset.json").read_text())
    assert tags["target"] == "tag" and tags["enforcement"] == "active" and not tags["bypass_actors"]
    assert tags["conditions"] == {"ref_name": {"include": ["refs/tags/v*"], "exclude": []}}
    assert {r["type"] for r in tags["rules"]} == {"deletion", "update"}
    policy = json.loads((ROOT / "ops/main.ruleset.json").read_text())
    assert policy["conditions"] == {"ref_name": {"include": ["refs/heads/main"], "exclude": []}}
    assert policy["target"] == "branch" and policy["enforcement"] == "active" and not policy["bypass_actors"]
    rules = {item["type"]: item.get("parameters", {}) for item in policy["rules"]}
    assert {"non_fast_forward", "deletion", "required_linear_history"} <= rules.keys()
    review = rules["pull_request"]
    assert review["required_approving_review_count"] >= 1
    assert all(review[key] for key in ("dismiss_stale_reviews_on_push", "require_last_push_approval",
                                       "required_review_thread_resolution"))
    checks = rules["required_status_checks"]
    assert checks["strict_required_status_checks_policy"]
    assert checks["required_status_checks"] == [{"context": gate["name"], "integration_id": 15368}]


def check_sources() -> None:
    """Resolve repository links using only the files present in the public package."""
    from configparser import ConfigParser

    modules = ConfigParser()
    modules.read(ROOT / ".gitmodules")
    expected = {"docs": "docs", "examples": "examples", "tools": "bench", "tutorials": "tutorials"}
    assert len(modules.sections()) == len(expected)
    for directory, name in expected.items():
        module = modules[f'submodule "{directory}"']
        assert dict(module) == {"path": directory, "url": f"https://github.com/contextplay-ai/contextplay-{name}.git"}
    paths = set(sources())
    for name in ("LICENSE", "NOTICE"):
        reference = (ROOT / name).read_bytes()
        for package in ("sdk/typescript", "bindings/python"):
            assert (ROOT / package / name).read_bytes() == reference, package
    directories = {parent for path in paths for parent in path.parents}
    broken = []
    for path in sorted(paths):
        assert not set(path.parts).intersection({"references", "output", "tmp", ".contextplay", ".git"})
        assert path.suffix.lower() not in {".key", ".pem", ".zip", ".pdf", ".db", ".sqlite"}
        if path.suffix != ".md":
            continue
        body = re.sub(r"(?ms)^```.*?^```[^\n]*", "", (ROOT / path).read_text())
        for href in re.findall(r"\]\(([^)\s]+)\)", body):
            link = urlsplit(href)
            if link.scheme or not link.path:
                continue
            dest = (ROOT / path.parent / unquote(link.path)).resolve().relative_to(ROOT)
            if dest not in paths and dest not in directories:
                broken.append((str(path), href))
    assert not broken, broken
    logging.info("Checked %d public source files and their Markdown links", len(paths))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    check_workflows()
    check_sources()

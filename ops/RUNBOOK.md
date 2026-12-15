# Repository operations

## Prepare a candidate locally

1. Read the [verification prerequisites](../README.md#verify). Install from the locks and run the [CI suites](../docs/ci.md).
2. Run `.venv/bin/python tests/repository.py` to check source paths, documentation links, action pins and merge policy. Review the file list and contents before distribution. These structural checks do not detect every secret.
3. Create a clean ZIP with `python3 scripts/package_source.py output/contextplay-source.zip`. Extract to a fresh directory and run verification there. The archive omits local evidence, state, credentials directories and original design attachments.
4. Compare artifacts with `shasum -a 256 -c SHA256SUMS` inside the package directory. Validate the selected commit and signer independently for [restricted hosts](../docs/restricted-host.md).

## Protect main after repository setup

[The ruleset](main.ruleset.json) defines the GitHub.com branch policy. Check the effective rule in the repository settings. The file alone has no effect. It requires linear history, a pull request, one independent approval after the latest push, resolved review conversations and an up-to-date **Required checks** result from GitHub Actions. It dismisses stale approvals and blocks deletion and force pushes. There are no bypass actors.

Before enabling it, confirm that the repository supports rulesets, that another reviewer has access and that squash or rebase merging is enabled. A solo maintainer cannot self-approve. Assign real organization teams as code owners for workflows and release infrastructure before enabling mandatory owner review. Keep default workflow token permissions read-only and disable Actions approval of pull requests. Use hosted runners for untrusted contributions.

Once an owner authorizes setup, complete the first reviewed import and verify CI on the default branch. Check that the check run has the name `Required checks` and its app is `github-actions` with ID `15368`. Review inherited rules first. An administrator can use GitHub's [repository ruleset API](https://docs.github.com/en/rest/repos/rules#create-a-repository-ruleset) to create the policy from the JSON, or update an existing ruleset by ID. Re-read the effective rules for `main`. Avoid duplicate rulesets.

Use a disposable PR to verify blocking on a failed job, missing review and unresolved conversation. Push a fix and confirm the stale review is dismissed. Require a new approval, rerun on the latest base and verify the merge queue event if enabled. Record the run URL and policy ID. See [GitHub ruleset behavior](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/available-rules-for-rulesets).

## Release and recovery

The [package workflow](../.github/workflows/package.yml) produces a checksummed candidate after verification. Use the [release tag ruleset](release-tags.ruleset.json) to prevent updates or deletion of existing `v*` tags. Only create a new tag for a separately approved commit on protected main. Verify the exact commit against an independent record before installing artifacts. The workflow checks protected references and main ancestry, runs ordinary and extended verification and exercises both disposable recovery profiles. Only the final job has OIDC and attestation privileges. Verify the package and SPDX attestations against an approved source digest before installation. Never distribute a partially completed run. The build signs provenance only. Production rollout and signing an offline trust manifest require separate authorization. No registry tokens are needed here.

For a failed candidate, keep the existing version active, open a correction through the same review path, and build a fresh artifact. For an incident involving a running installation, start with [incident response](../docs/incident-response.md) and follow [release governance](../docs/governance.md), [backup and restore](../docs/operations.md) and [recovery drills](../docs/deployment.md). Preserve the independent recovery checkpoint and stop writers before restoring.

## Publishing packages

Run `bash scripts/ci/registries.sh` before submitting release changes. The Rust compiler stage embeds the starter configuration, web assets and research workflow for `contextplay init`. Verify both disposable container profiles after changing these inputs.

Use a clean recursive checkout of the approved commit and a fresh Cargo target directory. Verify the version in both Cargo manifests, `pyproject.toml`, and the npm manifest and lock. Verify the public archive inventories before publishing. Publish the planner crate first and confirm the exact version in the crates.io index before publishing the application. Publish only the checked source archive and wheel to PyPI and the checked scoped tarball to npm. Keep native bindings separate. Record the source commit, checksums and registry responses outside the public tree. Install each published version by its exact name in a clean environment and run the guide examples. If one registry denies publication, keep the other versions intact and resolve access before retrying the missing package. Never replace a published artifact or silently switch scopes.

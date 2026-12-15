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

Run `bash scripts/ci/registries.sh` before submitting release changes. It rehearses the release seal with a synthetic event and stages only the five checked archives. The Rust compiler stage embeds the starter configuration, web assets and research workflow for `contextplay init`. Verify both disposable container profiles after changing these inputs.

Publish a stable GitHub Release for an immutable `vMAJOR.MINOR.PATCH` tag that identifies an independently reviewed commit on protected `main`. Publish it through GitHub as a release manager so the `release.published` event runs [the registry workflow](../.github/workflows/release.yml). Keep the tag and package versions aligned. Update the service and planner Cargo manifests, the Python and Node native binding Cargo manifests, `pyproject.toml`, and the SDK and native binding npm manifests and applicable locks. Prereleases are excluded. GitHub Release assets are independent of registry distribution. A published GitHub Release may still have publication jobs awaiting approval.

### Configure GitHub and the registries

Create the GitHub environments `crates-io`, `pypi` and `npm`. For each, allow deployment only from tags matching `v*`, require an independent release reviewer, prevent self-review, and disable administrator bypass where supported. Apply the immutable release tag ruleset and protect `main`. Use GitHub-hosted runners. Registry jobs exchange GitHub's identity for temporary credentials. Repository and environment secrets are unnecessary for these jobs. [GitHub deployment environments](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments)

| Registry | Package | Owner | Repository | Workflow filename | GitHub environment |
| --- | --- | --- | --- | --- | --- |
| crates.io | `contextplay-plan` and `contextplay`, configured separately | `contextplay-ai` | `contextplay` | `release.yml` | `crates-io` |
| PyPI | `contextplay` | `contextplay-ai` | `contextplay` | `release.yml` | `pypi` |
| npm | `contextplay` | `contextplay-ai` | `contextplay` | `release.yml` | `npm` |

On crates.io, open each crate's **Settings**, then **Trusted Publishing**. The crate must exist before adding a publisher. A crate owner needs to bootstrap the names through crates.io's first-publication process before an OIDC-only release can create a new version. [crates.io Trusted Publishing](https://crates.io/docs/trusted-publishing)

On PyPI, use the project's **Publishing** settings. If the name is available and the project does not yet exist, create a pending Trusted Publisher for `contextplay` with the settings above. [PyPI pending publishers](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/)

On npm, use the package's **Settings**, then **Trusted Publisher**. Authorize direct publication for the GitHub workflow. Leave stage and dist-tag management permissions off. The package must already exist and you must control it. The release identity is unscoped `contextplay`. A prior scoped SDK package has its own ownership and publisher configuration. Use npm 11.5.1 or newer with the supported Node runtime. [npm Trusted Publishing](https://docs.npmjs.com/trusted-publishers/)

### Verify and recover a release

The release run must pass ordinary and extended verification, both disposable Compose recovery profiles, and the public archive checks. Ordinary and extended verification group runs by event so a tag push and a published release can verify the same ref independently. Core CI and local verification both run the registry release tests. It uploads a checksummed, attested `registry-archives-COMMIT` bundle. Approve each registry environment only after verifying the exact commit, artifact digests, provenance, and effective owner on that registry. The crates.io job sends the checked planner archive first, confirms its exact non-yanked digest in the sparse index, then processes the application crate. PyPI receives the checked wheel and source distribution, while npm receives the checked JavaScript tarball. Native binding packages stay outside this publication workflow. [Cargo registry Web API](https://doc.rust-lang.org/cargo/reference/registry-web-api.html#publish)

The three registry jobs can fail independently. Correct access or investigate the failing registry, then rerun the failed jobs of the **same workflow run** before its artifact expires. Keep the original checked archive bytes. Exact existing versions are skipped and a partial PyPI upload can resume with only its missing file. Conflicting bytes, yanked artifacts, and an older missing npm version that would move `latest` backward stop the workflow. An accepted npm upload may take several minutes to become public. The job polls the exact version for up to five minutes and stops before upload if npm points `latest` to `0.0.0-stage`. If the upload was accepted or its outcome is uncertain, confirm that processing has ended before approving another attempt. An interrupted crates.io upload may take time to appear in the sparse index. Inspect the exact versions and recorded hashes before retrying. If the original run's archive has expired, stop and release a new version through review. Never move the tag or attempt to replace immutable package versions.

After all three jobs succeed, record the release run, commit and registry digests. Install each exact published version in a clean environment and run the guide examples before declaring the release ready.

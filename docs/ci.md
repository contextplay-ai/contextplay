# Continuous integration and release packages

[CI](../.github/workflows/ci.yml) runs on pushes to `main`, pull requests, merge queue updates and manual dispatches. It requires no repository secrets. The test environment builds from the Cargo, uv and npm locks. Runtime tests use synthetic inputs, localhost services and disposable state. Dependency installation downloads build tools, libraries and browser binaries.

| Job | Coverage |
| --- | --- |
| Workflow and shell lint | Pinned actionlint and ShellCheck check the workflow definitions and CI scripts. |
| Test (core) | Rust formatting, Clippy with warnings denied, [dependency and unsafe boundaries](rust-graph.md), release policy tests, workspace tests, Python and TypeScript SDKs, local examples, CLI, component and trace APIs, replay and observation integration, and public repository checks. |
| Test (browser) | Chromium and WebKit exercise the workbench, team APIs, federated sign-in and documentation site. |
| Test (clients) | Packaged Go and JVM clients, Go race tests, Java assertions and transport conformance against local services. The Rust test server uses optimization level 1 with debug assertions and the two clients run in [concurrent pairs](remote-clients.md). |
| Test (native) | Minimum Rust 1.89 compilation, native Python and Node bindings, planner and renderer parity, wheel and npm package installation on clean paths. |
| Test (frameworks) | Six standalone tracks plus native SDK integration tests with separate CrewAI dependencies. |
| Required checks | Reports success only after lint and the entire test matrix succeed. |

The merge rule should require the exact **Required checks** status from GitHub Actions. Add it after the first CI run registers the check. Keep the job name stable and avoid path filters on the required workflow so docs-only changes and merge queue updates receive the same check. When it fails, inspect the failed shard in the same run. Cancelled and skipped dependencies fail the gate.

Pull requests that change shipped code must include an added release note in [the changelog](changelog.md). The lint job compares the synthetic merge to the base commit. Docs, tests and lockfile-only changes are exempt. The five test jobs start after lint succeeds so an invalid workflow or missing note does not consume five runners. The required check still fails if lint fails or any test job is skipped.

The Linux runner is Ubuntu 24.04 with Rust 1.100.1, Python 3.12.13, uv 0.10.8 and Node 24.24.0. The clients additionally use Go 1.26.12 and Temurin 25.0.5.1+2. PostgreSQL 16 test tools run as the unprivileged runner. Playwright 1.66.0 runs in a separate environment with hash-checked dependencies. Each executable test shard can run locally once its tools are installed.

```sh
uv sync --locked
npm ci --prefix sdk/typescript --ignore-scripts
bash scripts/ci/test.sh core
bash scripts/ci/test.sh clients
bash scripts/ci/test.sh native
bash scripts/ci/test.sh frameworks
PLAYWRIGHT_PYTHON=/path/to/playwright-venv/bin/python bash scripts/ci/test.sh browser
```

See the [local verification prerequisites](../README.md) for PostgreSQL and browser setup. The Node malformed-response tests use local executables that read the request before replying. The planner check sends a large document within the allowed limit to distinguish pipe errors from incompatible replies. To update the browser and wheel build pins, edit the corresponding requirements inputs in [scripts/ci](../scripts/ci/) and regenerate each hashed file using the command in its header.

[Extended verification](../.github/workflows/extended.yml) runs weekly and on demand. It adds the longer PostgreSQL recovery, governance, dispatch, worker, team and optional browser scenarios and the static Compose checks. The live container recovery drill is described in the [deployment guide](deployment.md).

## Downloadable release packages

[Release packages](../.github/workflows/package.yml) runs on `v*` tags and on demand. It reruns the required verification from the selected revision, then uploads an Actions artifact named by commit. It contains a Linux x86-64 archive of the Rust binaries, sample configuration and browser files, plus the ordinary Python and npm packages, worker requirements, both [native bindings](native-packages.md), Go source ZIP, JVM JAR and two compatibility records. Use the Actions run associated with the intended commit. The artifact is retained for 30 days and can be checked after extraction.

```sh
shasum -a 256 -c SHA256SUMS
```

The checksums detect corrupt or mismatched downloads. Signed offline distribution uses a separately authenticated manifest and public key. This workflow requires read-only repository access and uploads artifacts only to the workflow run. [Signed bundle procedure](restricted-host.md).

## Optional framework coverage

Each PR and the weekly workflow run [the framework suite](../scripts/ci/frameworks.sh) in parallel. It installs the local wheel into two CPython 3.13.12 environments, checks dependency consistency and imports, and runs native SDK tests, 24 direct and observed comparisons, six replay chains and collector restart checks. CrewAI has a separate environment. To reproduce the job on Ubuntu x86-64, run `bash scripts/ci/frameworks.sh` after the repository setup above.

Use the generator commands at the top of `frameworks.txt` and `crew.txt` in [scripts/ci](../scripts/ci/) when updating package pins. Review the matching observation and replay profiles before changing a framework version. The [Dependabot configuration](../.github/dependabot.yml) schedules weekly GitHub Actions, Cargo, uv and npm update proposals. Maintainers review updates through the same checks and [branch policy](../ops/RUNBOOK.md).

## Test an extracted application

Packaging extracts the application into an empty directory. First it installs the ordinary wheel and npm tarball without any agent framework. The [installed SDK check](../tests/arm-parity.py) compares canonical evidence for both scope orders, fresh and saved inputs, and comparison on or off. It also exercises shared recipes, skipped steps, timeouts and callbacks retained beyond a run. Then the job installs the locked worker dependencies, opens the research catalog and compares the title requests across both slide scopes before uploading any artifacts.

For a manual smoke test on the target platform, start in the directory of the downloaded Linux packages with Python 3.12 and uv installed. The first install needs a registry or local package cache. The commands create a new local project.

```sh
shasum -a 256 -c SHA256SUMS
mkdir smoke
tar -xzf contextplay-linux-x86_64.tar.gz -C smoke
cd smoke/contextplay
uv venv --python 3.12 .venv
uv pip sync --python .venv/bin/python --require-hashes ../../python-requirements.txt
uv pip install --python .venv/bin/python --no-deps ../../contextplay-*-py3-none-any.whl
uv pip check --python .venv/bin/python
bin/contextplay replay
bin/contextplay replay --mode workflow --compare
```

The first trace should contain only `title`. The second should include `outline`, `title` and `layout`. Start the studio with `bin/contextplay serve` from this same directory.

## Check compatibility

`release-compatibility.json` identifies all nine payloads by role, target, runtime, supported wire formats and SHA-256. It also pins the build locks and shared fixture files. `client-compatibility.json` describes the Go and JVM client methods separately. Verify the package directory from the matching source on its build platform with `.venv/bin/python scripts/ci/compatibility.py /path/to/packages --check`. Keep this directory free of extracted files.

The package job uses an isolated, hash-locked maturin installation. The resulting stable ABI wheel and Node-API tarball are platform specific. Use the ordinary SDK when the optional native target is unavailable. Native packages on Linux require a compatible glibc environment. The compatibility records and checksums are unsigned. For offline authorization use the separate [signed host procedure](restricted-host.md). Native bindings are outside that host bundle.

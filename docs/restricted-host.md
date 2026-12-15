# Verify a restricted-host distribution

Use the [Rust sidecar](sidecar-server.md) for applications that can connect to a local Unix socket but cannot load a native extension. The owner starts the host once. The [async SDK clients](sidecar-sdk.md) open a new connection for each decision or render. The service does no model work. It does not retrieve missing context, check source authorization or run a workflow. The application must authorize and resolve inputs before sending them.

```text
Trusted builder → Ed25519 signature over a release manifest
                            ↓
Separate public key and latest manifest digest → verifier → private staged files
                                                               ↓
Python or Node → private authenticated Unix socket → pure Rust plan or render
```

Use a dedicated account, a trusted interpreter and trusted path ancestors. Keys for release signatures and for the running socket are separate. The service checks the peer UID. Both parties check message authentication codes. This protects integrity and prevents the clients sending a document to a peer that cannot answer the challenge. A hostile process under the same account could relay the exchange and read plaintext. Keep untrusted processes out of that account.

## Produce the artifacts

On a trusted build machine with the [project prerequisites](../README.md#verify), prepare the build and an empty output directory. This example targets the current host. The service needs Unix-domain sockets. The checked build ran on macOS ARM64.

```sh
uv sync --locked
npm ci --prefix sdk/typescript --ignore-scripts
npm run build --prefix sdk/typescript
cargo build --release --locked --bin contextplay-sidecar
cargo build --release --locked -p contextplay-plan
mkdir -p target/sdk
uv build --wheel --out-dir target/sdk
npm pack ./sdk/typescript --pack-destination target/sdk
scripts/test-packages.sh
```

The build operator controls the source, toolchain, inputs and signing environment. Check the actual bytes, build profile, target, previous compatibility and release authorization before signing. Use a new output path. Set `EXPIRY` to an approved future Unix time no more than 366 days ahead. Pass a standard Base64-encoded random 32-byte Ed25519 signing seed on standard input from the signing environment.

```sh
.venv/bin/python -I scripts/package_release.py build \
  --bin-dir target/release --sdk-dir target/sdk --profile release \
  --output target/restricted-host --expires-at "$EXPIRY" < "$SEED_INPUT"
```

The resulting directory contains the planner, the service, a Python wheel, an npm archive, a lock inventory and `release.json`. The signed manifest binds exact names, roles, byte counts, SHA-256 digests, release version, supported protocols, host platform, profile and validity interval. The inventory covers source hashes and resolved Cargo, Python and npm dependencies including development tools and alternate platforms. It does not determine the exact set of libraries loaded by each binary or establish a vulnerability assessment. The operator attests the build inputs and profile. The tool does not prove the build process by inspecting binaries.

## Verify before installation

Use a separately trusted copy of [the verifier](../scripts/package_release.py) and a trusted Python 3.11+ interpreter with cryptography 44 or later. Authenticate both the Base64 public key and the exact current manifest SHA-256 through your operator channel. A digest shipped with the bundle can check accidental corruption only. Keep the latest approved pin outside release storage. Withdraw the pin and stop affected hosts when trust is revoked. Recheck before restart. No automatic recall of a running process is provided.

Place the unpacked directory under a private parent. Choose a fresh destination under an operator-owned directory. Run the verifier before opening any package or starting any executable.

```sh
.venv/bin/python -I scripts/package_release.py verify \
  --release "$UNPACKED" --key-env HOST_BUILD_PUBLIC \
  --sha256 "$APPROVED_MANIFEST_SHA256" --stage "$NEW_PRIVATE_PATH"
```

The verifier checks the independent digest and signature, freshness, profile, runtime contract and all file bytes. It rejects unexpected entries, symlink files, incorrect modes of use such as a debug profile for a release, and an existing destination. It stages the bytes it verified in a private directory. Run the copied `contextplay-sidecar` with the [operator YAML](sidecar-server.md) and install the staged wheel and npm archive with your locked dependency environment. Keep the verified directory read-only for application users. Re-verify if files are moved or restored. An explicit `--profile debug` is reserved for local tests.

## Compatibility and reproducibility

`scripts/test-packages.sh` signs with a disposable key and tests valid and invalid staging, fresh SDK installations, planner and render vectors, cancellation and failed authentication. [Fault tests](sidecar-faults.md) cover occupied paths, malformed frames, lost capacity and shutdown. The [API guide](api.md#local-sidecar) covers the trust boundary.

A bundle acceptance check is separate from signed execution-worker review, independent build provenance, publishing, notarization or production authorization. For the test distribution, preserve the supplied verification record as evidence of the measured build only. Use your own release process and trust anchor for deployment.

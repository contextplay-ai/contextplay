# Offline worker supply admission

A host can require a signed installed build, an independent scan review, and a current operator revocation list for the local Python worker. This opt-in profile authorizes the isolated Slides Studio and registered runtime worker entry points for offline execution. Set up a separate copy of the worker installation for approval. Give runtime processes read-only access to the interpreter, worker source, dependencies and operator documents.

## Operator configuration

Keep the configuration and public verification keys under host control. Set each public key environment variable to the standard Base64 encoding of the corresponding raw 32-byte Ed25519 public key. Provision two independent key pairs and keep the private seeds with their respective operators. Use an interpreter and dependency installation you trust to run the signing script, separate from the staged worker installation it reads.

```yaml
worker:
  executable: staged/bin/python
  pythonpath: staged/sdk/python
  attestation: worker-build.json
  verify_key_env: CONTEXTPLAY_WORKER_BUILD_PUBLIC_KEY
  admission:
    site_packages: staged/lib/python3.14/site-packages
    lockfile: staged/uv.lock
    review: worker-review.json
    review_key_env: CONTEXTPLAY_WORKER_REVIEW_PUBLIC_KEY
    revocations: worker-revocations.yaml
```

Adjust the paths to your installation. Relative paths are resolved from the configuration file's directory. Prepare the worker dependencies from the locked environment for the target Python version and platform. The signer checks every installed distribution name and version, including editable distribution metadata, against `uv.lock`. Platform-specific lockfile entries may be absent from the installed environment.

The revocation provider maintains this separate YAML document. Initialize it with `revoked_builds: []`. To revoke a build, add its complete lowercase build digest as a quoted YAML string. Publish revocation updates atomically and preserve the current revocation document independently of backups of the worker or service.

## Sign and review the staged installation

The build operator supplies a 64-character lowercase hexadecimal source revision. Builder and scanner identities each allow up to 64 ASCII letters, digits, underscores and hyphens. Use the actual revision digest recorded in your release records. Expiration times are Unix seconds. For each signing command, pipe in the Base64 encoding of the raw 32-byte private seed from the corresponding protected secret input.

```bash
.venv/bin/python scripts/worker_supply.py build \
  --config operator.yaml --expires-at "$BUILD_EXPIRES" \
  --source-revision "$SOURCE_REVISION_SHA256" --builder ci_builder \
  < "$BUILD_SEED_INPUT" > worker-build.json

.venv/bin/python scripts/worker_supply.py digest --config operator.yaml
```

The digest command authenticates the build envelope, remeasures the local installation and prints the digest of the canonical build payload. The independent reviewer checks their scanner's output for that exact build. Supply a scan JSON file with exactly these fields. Replace the variables with the verified build digest and the actual integer scan timestamp.

```json
{
  "build_sha256": "${BUILD_DIGEST}",
  "scanner": "security_scanner",
  "scanned_at": 1797379200,
  "critical": 0,
  "high": 0
}
```

The reviewer checks the builder identity, installed bytes and revocation list before signing. The scan must name a scanner distinct from the builder, report zero critical and high findings, and have occurred by the time of signing. The review must expire in the future, at most seven days after the scan and at or before the build expiry. The command signs operator-supplied scan evidence. Obtain that evidence through your independent scanning process.

```bash
.venv/bin/python scripts/worker_supply.py review \
  --config operator.yaml --expires-at "$REVIEW_EXPIRES" --scan scanner-report.json \
  < "$REVIEW_SEED_INPUT" > worker-review.json
```

Use new output paths while generating replacement documents. Install the resulting documents only after the commands succeed. The host checks its independent revocation list even after a signed review has been installed.

## Evidence covered by the signatures

The `contextplay-worker-v2` envelope binds the interpreter file, the complete ContextPlay package and installed dependency trees, the exact lockfile bytes, the source revision and builder, the expiry, and a component list with the SHA-256 of each installed distribution's `METADATA`. Both tree digests hash canonical JSON maps from relative POSIX paths to lowercase file hashes. Bytecode cache directories are excluded. Symlinks and other nonregular tree entries are rejected. Component names preserve their spelling from `METADATA` and are sorted by normalized Python distribution name. The signer limits names to 64 ASCII characters, versions to 128 ASCII characters and each scan, signed envelope, revocation document and `METADATA` file to 1 MiB. The review binds the build digest, scanner identity and time, finding counts, expiry, offline tier and the two allowed entry modules. Both signatures are Ed25519 over the respective RFC 8785 canonical JSON payload, with a standard Base64 signature in the envelope.

Run `.venv/bin/python tests/worker-supply.py` to check signing and review with disposable synthetic data. The [operations guide](operations.md) covers the existing worker setup.

## How the host uses a review

The local service and team workers load one exact pair of signed documents at startup. The host checks both signatures, both public keys, package and dependency contents, the interpreter file, the lockfile hash, distribution metadata, time window, approved entries and the live denial list. Both operators check lockfile membership. Rust compares the installed bytes to the reviewed inventory. Use files of at most 1 MiB for each signed document, revocation list and distribution metadata record. Keep the operator YAML on a trusted path. The operator selects the two executable modules. A validated workflow declaration is data for those modules. The signature does not express approval of each workflow definition.

The host repeats the check before starting Python, after it exits, when checking release evidence and pins, and before publishing team changes that used the worker. This reads the installation repeatedly, so budget for that work separately from the Python timeout. No live model or metered dispatch is available in this profile. The interpreter starts in isolated mode without site initialization. It loads ContextPlay from the measured package directory, searches the measured dependencies after the standard library, and redirects bytecode lookups to fresh scratch space. Existing package siblings and startup hooks in site-packages are excluded from startup.

Slides worker plans, evaluations, registered plans and completed studies include `worker_admission` with the build and review hashes, combined identity digest, offline tier and expiry. The digest also binds both verification keys. Registered release evidence, previews, runtime leases and signed Slides staging manifests expire no later than the worker review. A production Slides manifest distributes a previously released recipe to the SDK independently. It does not grant permission to run Python.

For team use, install identical artifacts, trust documents and public keys for every API process and runner. Each registered job seals the worker digest in the encrypted queue allowance. A different review, an unsigned runner or a legacy queue allowance cannot be substituted for this profile. A rejected claim needs a new submission. Drain outstanding work before switching profiles. Regenerate registered previews, evaluations and approvals after this service upgrade, since the planner and policy fingerprints include changed code.

## Revocation drill

1. Identify the build using the `build_sha256` in affected plans or the verified operator digest. Preserve the matching signed envelopes. Publish the build hash in the independent revocation list.
2. Check that a new workflow receives `WORKER_UNTRUSTED`. Check the history using the same build hash. A running process can finish its bounded computation. The service checks trust again before accepting its response. Isolated Rust title inference remains available on an already running host. Cached offline leases can remain usable until expiry.
3. Stop the workers and service. Investigate affected runs, rotate any exposed credentials and stage a fresh, reviewed build. Keep revoked hashes across restores. Restart all processes with the same new trust documents. A revoked installation fails the startup check.
4. Run `.venv/bin/python tests/worker-admission.py` after building the Rust workspace and TypeScript SDK. Both SDKs verify the signed study response and its expiry against the inner evidence claim. This exercises both workers and a private PostgreSQL team queue. It uses synthetic scan evidence and disposable keys.

## Operating boundary

Use only trusted installations with immutable mounts. Code running with write access to an approved tree can race a file check. The host supplies the OS, shared libraries, Python standard library and interpreter configuration. The signatures do not establish their integrity. Scanning, CI identity, image verification, egress restrictions, per-attempt compute isolation and child-process cleanup require separate infrastructure. This profile does not qualify customer-supplied code for execution. The [Compose example](deployment.md) uses the earlier single-signature format.

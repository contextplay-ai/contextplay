# Customer-managed offline Slides worker

The customer worker pulls signed job grants from the control service. Keep the signing key, source text, reviewed executable, and offline application installation on the customer host. The control service receives artifact and policy digests, leased attempt identifiers, and aggregate evidence. The worker has no inbound listener.

## Install and enroll

Build the Rust CLI with its locked dependencies and install the locked Python environment. Use the reviewed build of `contextplay` and the matching Python SDK source tree. Install [the worker catalog](../sdk/customer.example.yaml) as a mode-0600 YAML file owned by the customer workload user. Use a dedicated mode-0700 scratch directory on a customer-controlled filesystem. Keep the executable, interpreter, standard library, and the installed Python dependencies read-only to the worker. Use a dedicated nonprivileged identity. Enforce resource and filesystem restrictions on the host, and restrict worker egress to the control origin. Plain HTTP is available for literal loopback fixtures.

Pin the control public key independently. Provision a separate worker signing key through the named environment variable. Only the control transport uses the worker key. Use the supported `contextplay-0.1.0` framework and `slides-v1` codec and set inventory resources to the customer host's assigned limits. The worker supports up to 16 concurrent slots. CPU and memory inventory describe operator-enforced capacity.

Measure the CLI and the application inventory before enrollment. The command returns only digests, policy identity, and nonsensitive inventory fields. Compare measurements with the reviewed build and install the approved pins in the catalog.

```sh
.venv/bin/python scripts/customer_worker.py --config /path/to/worker.yaml --describe
.venv/bin/python scripts/customer_worker.py --config /path/to/worker.yaml --once
```

Omit `--once` for the continuous outbound worker. The one-job form enrolls and claims at most one job. The CLI digest covers the complete executable. The application digest covers the configured interpreter and the bounded `contextplay/` source tree. The worker copies verified sources into private scratch and excludes `__pycache__`. Installed Python dependencies remain part of the customer host's trusted image.

## Authorize inputs and execution

Place each approved Slides brief, audience, and instruction in the private artifact catalog. The submitted descriptor names its RFC 8785 SHA-256 digest, the policy digest, and `policy_expires_at`, the exact Unix expiry declared by the local policy. The signed grant's expiry must fall within that policy lifetime. Match application and CLI pins, resource bounds, scope, comparison permission, and inference budget before running. Remove an artifact or replace the policy atomically to withdraw permission from active work.

Each attempt gets an independent temporary directory and a fresh local SQLite project. The worker prepares one draft and uses the official Rust CLI to preview and execute an isolated title or a full offline workflow. Prompt mode runs title only. Workflow mode runs outline, title, and layout. Comparison retains baseline first and candidate second. The worker checks the offline plan, attempt budget, traces, and zero tool and write counts. It starts children without an inherited environment, shell, remote provider configuration, or control credentials.

## Leases and evidence

The worker checks acknowledged heartbeat freshness against a local monotonic clock, verifies the signed attempt's expiry, and checks the current catalog during execution. A withdrawn attempt stays revoked even if it reappears in a later heartbeat. Lease loss, source withdrawal, or SIGTERM stops the process group and disposes of its private scratch. Host power loss or SIGKILL can leave private files on disk. Clear abandoned scratch directories only when the worker has stopped.

A successful report contains policy identity, total attempted model calls across executed arms, zero tool and write counts, and two SHA-256 digests over RFC 8785 JSON. The request digest covers an outer array of arms, each containing its ordered provider requests. The response digest covers the equally ordered array of arm results. Comparison includes baseline then candidate in both digests. An unpaired run has one candidate arm. Treat these digests as sensitive metadata, particularly for low-entropy inputs.

On transport loss while publishing completion, the worker can resubmit the identical result with a fresh wire nonce once while the local authorization, lease, and heartbeat remain current. Publication failures never trigger local re-execution. Server fences govern acceptance and queue recovery.

This pilot runs the fixed offline Slides implementation within a customer-managed trust boundary. A grant cannot choose an executable, Python module, destination, or process arguments. The worker does not supply a general-purpose sandbox for untrusted applications.

Run `.venv/bin/python tests/customer-worker.py` after building the Rust CLI. It exercises both offline scopes, live local policy checks, comparison evidence, and lost completion and revoked-attempt handling.

# Outbound customer jobs

This optional chapter 10 pilot runs the offline Slides example. The customer retains the brief, audience, title edit, requests and results. A separate control process can authorize a reviewed descriptor, schedule attempts and store aggregate evidence. It has no access to the customer's Python installation or source catalog. The regular developer and team commands need no changes.

```mermaid
sequenceDiagram
    participant O as Task owner
    participant C as Control and SQLite
    participant W as Customer worker
    participant R as Private offline CLI
    O->>C: Submit pinned task and idempotency key
    W->>C: Enroll inventory and pull
    C-->>W: Signed session and attempt grant
    W->>R: Authorize source, preview and replay
    W->>C: Heartbeat
    C-->>W: Active attempts
    R-->>W: Local report
    W->>C: Signed aggregate hashes and counts
    O->>C: Read status or cancel
```

## Run the disposable demonstration

Follow the [build prerequisites](../README.md#verify). These tests use synthetic data, temporary signing keys, loopback ports and disposable PostgreSQL. The second test exercises the same draft content under local SQLite, a local simulation of a regional team service, and the outbound customer profile.

```sh
uv sync --locked
cargo build --workspace --locked
cargo test --locked --bin contextplay-customer
.venv/bin/python tests/customer-worker.py
.venv/bin/python -I tests/customer.py
```

Each action runs with and without comparison. The checks compare ordered request hashes, separate result hashes, call budgets and zero tool and write counts. They verify unchanged release and audit state. An independent test holds two real application processes before inference, cancels one job and removes the other's local source. Both processes must exit, private scratch must be empty and a fresh job must complete. These checks do not measure live model equivalence, distributed availability or production throughput.

## Configure a trusted installation

1. Assign a distinct Ed25519 key pair to each of the control service, operator and worker. Use standard padded Base64 for 32-byte raw seeds and public keys. Provision only the appropriate seed into the named environment variable for each role. Independently verify and distribute the public pins. Keep each configuration file private, with a dedicated mode-0700 directory for the ledger and another for worker scratch.
2. Configure the [worker catalog](../sdk/customer.example.yaml) per the [worker guide](customer-worker.md). Set an approved future Unix expiry before measuring. Use `--describe` locally. Review the measured application and CLI against the trusted installation before pinning both. Approve the exact policy and artifact digests. Keep the original catalog on the worker.
3. Configure the [control roster](../sdk/customer-control.example.yaml) and [operator client](../sdk/customer-client.example.yaml). Match scope, inventory, policy digest and expiry exactly. Authorize one separate task per permitted combination of artifact, scope and comparison. The operator's task file contains a single resolved mapping from the tasks list, without the surrounding list or YAML aliases. Prompt takes one call, workflow takes two. Comparison doubles that ceiling. Example keys and digests are placeholders and the sample policy is expired.
4. Start the separate service. Use one role per shell and substitute your own paths. Reuse the same lowercase UUID on a submission retry. Use the returned job ID for status and cancellation.

```sh
target/debug/contextplay-customer --config /private/control/server.yaml

.venv/bin/python scripts/customer_client.py --config /private/owner/client.yaml submit \
  --task /private/owner/task.yaml --key "$SUBMISSION_UUID"
.venv/bin/python scripts/customer_worker.py --config /private/worker/catalog.yaml --once
.venv/bin/python scripts/customer_client.py --config /private/owner/client.yaml status "$JOB_ID"
.venv/bin/python scripts/customer_client.py --config /private/owner/client.yaml cancel "$JOB_ID"
```

Run the worker without `--once` for continuous polling. A second enrollment replaces the previous session. Keep clocks synchronized. Drain the queue before changing identities or policy and provision a new ledger for the new scope. See [lease recovery and idempotency](customer-control.md). A policy can also be withdrawn locally during a run. Cancellation fences publication immediately. Termination of local work follows the next observed heartbeat or local timeout.

## Wire contract and limits

The service accepts `POST /v1/customer/{op}` on loopback. The [signing client](../scripts/customer_client.py) uses the [control implementation](../src/bin/contextplay-customer.rs) and [fixed metadata records](../src/bin/customer/wire.rs).

| Identity | Operations | Scope |
| --- | --- | --- |
| Operator | submit, status, cancel | Exact allowlist and own jobs |
| Worker | enroll, pull, heartbeat, complete, fail | Exact inventory and current session, audience and attempt |

The sole `X-ContextPlay-Signature` is a Base64 Ed25519 signature over a domain prefix followed by the exact RFC 8785 body. Prefixes are `ContextPlay\0customer-request\0v1\0` and `ContextPlay\0customer-response\0v1\0`, with each `\0` representing one zero byte. Requests include the control public key, tenant, project, region, actor, operation, timestamp, UUID nonce and body. Replies bind the SHA-256 of that request, HTTP status, timestamp and body. The freshness window is 15 seconds. Each transport retry needs a fresh nonce. The service spends an authenticated nonce before applying a job operation. The client rejects unsigned transport failures and mismatched replies. Slow bodies time out after two seconds. At most 32 requests can read or process bodies of up to 16 KiB each.

A successful submission returns 202. Authentication, permission, ownership, conflict and capacity failures can return 401, 403, 404, 409 and 429 respectively. Do not infer that work failed from a lost response. Retry with the original submission identity or check status. Heartbeat and status responses describe snapshots. The worker and control independently enforce the expiry at execution and publication.

Use only a trusted test host. The listener provides no public ingress or TLS termination. Remote connectivity would require a separately qualified HTTPS endpoint, ingress limits and verified identity provisioning. Each single-writer ledger serves one tenant, project and region. Treat hashes as sensitive, potentially guessable metadata. The worker is trusted to report its actual usage. Pinning does not attest hardware or third-party dependencies. Customer administrators must enforce resource limits, filesystem boundaries, sandboxing, network isolation and key lifecycle. This profile adds no general remote-code execution, external models, release mutation or production authorization.

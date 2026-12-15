# Immutable registry read integration checks

Build the workspace and run the registry-read suite with the locked Python environment and PostgreSQL tools on your PATH.

```sh
cargo build --locked --workspace
node tests/registry-reads.mjs
```

The suite starts a private PostgreSQL cluster with loopback control replicas and a separate collector listener. Two tenants register the same synthetic workflow identifier with distinct manifests. The test checks that warm workflow-detail reads can share a project row with a non-key-mutating writer, wait behind a destructive lock, and recheck the live source grant before responding. It withdraws access during separate waits for the project row and for insertion of the access audit. Authorized reads create access records without changing the project object. An actual capture updates the object and the immutable registration remains usable through the second control listener. Missing permissions, missing grants, and an unavailable grant file fail closed without creating those records.

The test corrupts an encrypted projection, substitutes one from a different tenant or workflow, and changes the policy pin. Each lookup recovers the correct manifest through the canonical encrypted snapshot. A workflow discovered only in a disposable read snapshot creates no reusable projection.

The recovery drill restores the canonical state with an independently retained checkpoint. The restored projection table starts empty, and current grants still control which reads can rebuild it. Workflow erasure removes the affected projection and blocks later reads while preserving the other tenant's workflow.

The suite temporarily moves the canonical project file away. A warm detail request succeeds while the operator sees the storage warning and a branch request fails. It also tests a row one byte over 2 MiB, checks the audit source on hits and fallbacks, and inspects the PostgreSQL dump catalog to confirm the projection schema survives without its rows.

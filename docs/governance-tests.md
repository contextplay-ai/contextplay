# Governed release integration checks

From the repository root with the locked Python environment and PostgreSQL server tools on your PATH, build the workspace and run the suite.

```sh
cargo build --locked --workspace
node tests/governance.mjs
```

The suite creates a disposable PostgreSQL cluster, an isolated object directory and random credentials. The registered research workflow runs against its offline synthetic fixtures. Separate development, selection and holdout groups supply release-eligible evidence for prompt, shared context and memory changes.

The suite covers several authorization and release paths.

- Final approval rejects the experiment author and a signer on the same candidate. A binding owner can attest only to an assigned binding. The final approval must reference the same plan as its required signoffs, and a later rejection invalidates that approval.
- A manifest registered through the API cannot become the default release of a governed workflow. Changes to catalog bytes between startup and first registration are rejected. An unrelated unregistered catalog change does not block emergency revocation.
- A routine change moves through staging and a canary. Direct promotion fails. Promotion after allocation requires valid control and candidate telemetry on pinned generations.
- Emergency rollback requires an on-call publisher and an incident with health evidence. Restart preserves the emergency receipt and follow-up requirement. An independent reviewer records the follow-up before releases can proceed. A normal rollback preserves a previously resolved pin, and emergency revocation invalidates it.
- The decision log links canonical record digests, records before and after versions, and omits private plan text, incident references and follow-up notes. The standalone verifier checks signed checkpoints and detects a truncated history.
- A data change requires distinct signers for the binding owner, data owner, security reviewer and service owner roles. The suite checks that an old generation cannot authorize a new signoff, and that a governed database refuses to open with governance disabled. A trusted policy replacement rotates the stored binding and blocks receipt replay and queue claims on processes that still hold the old binding. A current worker rejects jobs admitted under the old binding and executes a fresh submission.
- A bounded study exception covers one exact text edit to one registered baseline. The suite checks independent security approval, the staging and destination review scope, expiry inherited by the evidence, and denial after withdrawal or the approved deadline. A queued study whose approval is withdrawn before the worker claims it fails without a completed study receipt. Emergency rollback denies an exceptional release even while its exception is current. Revocation skips that release in the fallback history and restores an eligible ordinary version.

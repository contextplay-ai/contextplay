# Governed recovery integration checks

Build the workspace and run the recovery suite with the locked Python environment and PostgreSQL tools on your PATH.

```sh
cargo build --locked --workspace
node tests/governance-recovery.mjs
```

The suite uses a temporary PostgreSQL cluster, object store and recovery authority. It stages an offline synthetic research release and takes a backup before revoking it. A later, independently pinned checkpoint must reject that backup. The suite repeats the check with a queued study cancelled after its backup, and confirms that cancellation leaves the active object pointer unchanged.

The stale backups are rejected before the target database or object directory changes. The suite also authenticates a synthetic inventory with the current checkpoint data and a stale SQL dump. The transactional SQL check must reject it and leave no committed tables. A matching backup and checkpoint restore the approval, decision history, revoked release and cancelled job. The suite checks the original transition and revocation receipts after restart and verifies the signature of the recovered revocation notice.

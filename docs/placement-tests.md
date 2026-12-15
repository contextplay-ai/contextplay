# Signed placement integration checks

Build ContextPlay, then run the placement suite with PostgreSQL tools on PATH.

```sh
cargo build --locked --workspace
node tests/placement.mjs
```

The suite uses two synthetic tenants, one disposable PostgreSQL cluster, one shared object directory, and loopback control and collector listeners. A disposable Ed25519 signer produces the same signed placement envelope that the operator installer accepts.

The test rejects tampered signatures, expired routes, cross-region movement, predecessor mismatches, direct moves, stale epochs and activation with a missing object volume. It enrolls both tenants in one cell, freezes and transfers one tenant, and verifies that old listeners cannot read or replay its writes. An open job progress stream closes on the former cell. The job remains queued during transfer and completes on its first attempt on the receiving worker. The other tenant continues to read and capture in its original cell. The original cell’s idle worker still claims that tenant’s job and leaves the transferred tenant’s job for the receiving worker. The receiving cell preserves the workflow, captured observations, and exact idempotent receipt. Reinstalling the exact active route is also idempotent. Restart checks verify that normal serving uses the installed placement state without reopening the operator route file. A missing anchor with signed history remaining or an anchor rewound to a previous epoch blocks startup. Active control and collector processes also refuse startup with an empty object volume.

A separate renewal gives the sandbox placement a short deadline. Both tenants
are on the receiving cell for this check. A temporary quota holds a sandbox
job until the fixture locks its project row. The test then observes the
worker admit the job on its first attempt and wait for the row before the
signed deadline. A capture queues behind the same lock. After expiry,
neither operation publishes a sandbox result, object, or receipt. The longer
placement lease remains current for the sibling tenant, and the same worker
PID completes that tenant's next fresh job. This single-authority fencing
test uses local PostgreSQL and loopback listeners.

## Recover a frozen placement

Run `node tests/placement-recovery.mjs` with the same prerequisites and the locked Python environment. The fixture verifies placement backup format 5 and checkpoint format 4. It rejects restoration from an active owner, a backup from an older epoch, and an independently checkpointed registry whose older history signature changed.

A matching frozen backup restores into an empty database and object directory. Neither cell can serve that frozen state before activation. An operator-signed transition activates the receiving cell, which reads the original workflow and observations and replays the original receipt. The separate source database remains frozen.

## Sign and route from the CLI

Run `node tests/placement-cli.mjs` after building. The disposable signer issues two workspace routes, then the CLI uses the API and collector independently. The test rejects duplicate YAML keys, unknown destinations, illegal regions, unauthenticated records, ambiguous selections, cross-tenant credentials at the same epoch, missing collector mappings and a stale endpoint. After a freeze and transfer it replays the same capture key on the new cell and checks the response and release.

The team key suite checks that each legacy schema inspection and metadata query receives only the allowed PostgreSQL environment. The route signing seed stays private. Run `.venv/bin/python tests/team-keys.py` to repeat the environment checks.

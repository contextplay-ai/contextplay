# Store paused native executions across restarts

The optional Python fork store keeps paused native executions encrypted on one host. The default SDK stays in memory. Enable storage only when the data owner approves retaining the run's selected checkpoint state, any embedded fixture data, prompts and staged effects. Start with synthetic workflows.

## Operator setup

Copy [the example settings](../sdk/fork-store.example.yaml) to an operator-owned file, set `enabled: true`, and point `database` to a private directory on a local POSIX filesystem. Relative paths resolve from the settings file. The store can create the final directory when its parent exists. The final directory must have mode `0700`. The store creates its SQLite file with mode `0600` and rejects a symlink or a database with hard links. Keep the path and its ancestors under trusted administration.

Inject a dedicated key into the environment variable named by `encryption_key_env`. Use 32 random bytes encoded as canonical standard Base64. The default `max_payload_bytes` is 4 MiB and the hard per-pause maximum is 16 MiB. The store accepts strict JSON objects with string keys, finite numbers, interoperable integers and at most 64 levels of nesting.

```python
from contextplay.integrations.fork_store import ForkStore, ForkStoreConfig

store = await ForkStore.open(ForkStoreConfig.load(operator_settings_path))
```

Pass the store to the [native fork integration](native-forks.md). The host supplies tenant, project, workflow and arm from authenticated application context and takes the expected digest from an independent, authenticated current-receipt record. It contains an opaque handle, a digest and a UTC expiry. Bind that record to the exact run and its current pause and serialize replacements. `dataclasses.asdict(ticket)` and `ForkTicket(**record)` convert between the ticket and its trusted JSON record. Keep tickets private and collect human approval through the native integration.

## What storage guarantees

Each record encrypts the complete payload with AES-256-GCM. Its associated data binds the format, tenant, project, workflow, arm, opaque handle and expiry. The database and rollback journal contain ciphertext and the SQLite index holds opaque handles and expiration times. The trusted digest covers the encrypted record and associated data. Loading checks both that digest and the GCM tag. The trusted native integration verifies the checkpoint and reauthorizes against the application policy and pinned release before continuation. [Cryptography authenticated encryption documentation](https://cryptography.io/en/latest/hazmat/primitives/aead/)

After fresh authorization, consuming a ticket rechecks the same record and its expiry under a SQLite writer transaction and commits its removal before native dispatch. Cancellation uses the same conditional removal. Only one contender using the same live database can succeed. Load and validate before consuming, and dispatch only after confirmed consumption. A process crash or task cancellation after the commit can discard a continuation. Treat that outcome as spent or uncertain and never retry it automatically. [SQLite transaction documentation](https://sqlite.org/lang_transaction.html)

The store refuses expired tickets at load and consume. Call `await store.purge_expired()` periodically to delete expired ciphertext in batches of up to 128 records. Retire the matching independent receipt after use or cancellation. An older SQLite copy can contain a pause that has since been consumed. Use [an independently protected claim directory](native-recovery.md) to fence a transfer or cancellation across SQLite restores. Keep the current claim directory and receipt records independent from database backups. If the current claim record or trusted receipts are unavailable, invalidate outstanding tickets and use a fresh store and key. [SQLite atomic commit documentation](https://sqlite.org/atomiccommit.html)

This profile covers local restart and concurrent processes sharing the same live database. Host application identity, release trust, authorization, data retention and filesystem access remain operator responsibilities. Deployment across multiple hosts needs an authoritative shared transaction store and a recovery policy for dispatch outcomes.

## Verify locally

```sh
uv run --locked pytest -q sdk/python/tests/test_fork_store.py
```

The tests reopen the store using synthetic state and an ephemeral key. They cover ciphertext tampering, cross-scope access, expiry, cancellation, file permissions, JSON limits and concurrent processes competing for the same ticket.

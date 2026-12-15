# Reproduce queued study recovery

From the repository root, install the locked Python environment, build the Rust
workspace, and put the PostgreSQL utilities `initdb`, `pg_ctl` and `psql`
on your path. The test starts PostgreSQL on a private Unix socket and removes
its cluster and objects on exit. It runs the registered offline research
fixture with synthetic cases, including independent selection and holdout sets.

```sh
cargo build --locked
node tests/study-pages.mjs
```

The test configures one pair per page and uses a PostgreSQL advisory lock to
pause checkpointing the second page. It verifies that the first page committed
and that a job receipt is still absent. It kills the queue worker, expires its
lease and restarts the server. A new worker must reuse the committed page and
produce the same logical call total and scores as a synchronous control.
The resumed study ID and arm order are checked against the job identity and
pairing algorithm. The interrupted reservation remains conservatively charged
and the successful reservation reconciles to the logical study calls. Holdout
trial details stay private.

The test observes encrypted checkpoint bytes and metadata-only status while
the job is running. It checks page deletion after successful publication,
cancellation, and source grant withdrawal. It rejects resumed attempts after
checkpoint corruption, cross-job ciphertext substitution, page omission, or
a change in evaluation policy.

A separate attempt loses its source grant while the second page is blocked.
When the test releases the barrier, the live worker must fail on the original
attempt without advancing the cursor, publishing a study receipt, or changing
the project snapshot. A six-second lease test holds the same lock until the
worker times out and confirms that the attempt fails without advancing the
cursor or publishing. A one-byte checkpoint cap also exercises bounded failure
before a study can publish.

The cancellation test holds an exclusive lock on the checkpoint table. The
study cancellation returns a storage error within the lease budget and rolls
back the job change. A registered run without checkpoints still cancels under
the lock. After release, the study retains its checkpoint until a successful
cancellation removes it.

The harness waits for the complete loopback address and port line before the first request. Server diagnostics can arrive in separate chunks.

# Local worker autoscaling

The team worker can opt into a bounded local pool. Set the policy in team
YAML and run the regular worker command without `--once`.

```yaml
autoscaling:
  enabled: true
  max_slots: 4
  scale_up_step: 2
  idle_ms: 5000
```

With `max_slots` omitted the effective limit is the smaller of
`queue.running` and 8. An explicit limit can be at most 64 and cannot exceed
`queue.running`. The worker starts with one warm slot. It scales up by at
most `scale_up_step` per polling interval after confirming demand through
a successful scheduler claim. Idle slots release their permits after
`idle_ms`, with one slot kept warm. The pool configuration describes
capacity per worker process. PostgreSQL still enforces the established
project, batch, tenant and call allowances across workers.

Each slot owns a local semaphore permit. The coordinator reserves a permit
before contacting the existing scheduler and immediately starts a task for
a committed lease. Each task opens its own scoped session. There is no local
queue of jobs awaiting dispatch. The coordinator reuses its scheduler
connection and runs bounded snapshot maintenance periodically. A job error
or panic is reported separately from its siblings. Scheduler and connection
failures retry with bounded backoff.

A SIGINT or SIGTERM stops new claims and drains admitted work. A worker
waiting for the scheduler can cancel its uncommitted wait. If a signal
arrives after a claim's commit has started, the worker awaits that commit
and drains a returned lease. The existing lease and placement fences
continue to govern each attempt.

The worker emits JSON records on standard error with the event
`worker_pool`, a lifecycle state of `ready`, `scaled`, `draining`,
`stopped`, or `error`, and the numeric fields `slots`, `busy` and
`max_slots`. These records contain no tenant, project, job, or request
data. Run the local unit checks with
`cargo test --locked --bin contextplay team::autoscaling`.

## Signed placement and drain regression

After building the service, run `node tests/placement.mjs` with local
PostgreSQL tools. The test keeps the prior single-worker and `--once` checks,
then starts a two-slot worker for two synthetic tenants. It holds one
tenant's project lock after a job is admitted and verifies that the pool
opens a second slot and completes a sibling job. The first tenant's signed
lease expires while the lock is held. Expiry prevents a result, receipt, or
snapshot update, and sibling jobs continue on the same process through
expiry and a subsequent signed freeze and transfer.

The test then sends SIGTERM with an admitted sibling job waiting on its
project lock and a second sibling job still queued. It observes a draining
worker, releases the lock, and verifies that the first job completes in
one attempt, the second job remains queued at fence zero, and the original
worker PID exits successfully. This uses one disposable PostgreSQL primary
with local services and synthetic data.

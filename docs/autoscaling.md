# Scaling team workers

Use this option when independent tenants have ready jobs and a single worker process spends time waiting for one of them. The pool changes how many jobs a local process can admit concurrently. It does not provision machines, change placement or relax a tenant's allowance.

## Start a pool

First follow [team setup](team.md). Stop older workers before the first upgrade. The startup migration creates a project policy row on first worker use and a partial index over running jobs. Supply the same trusted team policy to the API and workers. For example, merge the following into a copy of the [team configuration](../team.example.yaml). Keep existing credentials, membership and storage settings.

```yaml
poll_ms: 200             # Delay after an empty poll and minimum time between increases
queue:
  running: 6             # Live leases across the project, including other service cells
  running_batch: 2       # Maximum simultaneous studies across the project
  running_per_tenant: 1  # Prevent one tenant from occupying all six leases
autoscaling:
  enabled: true          # Off by default
  max_slots: 3           # Local upper bound for this process
  scale_up_step: 2       # Maximum growth per poll interval
  idle_ms: 5000          # Time before releasing unused slots
```

```sh
target/debug/contextplay worker --team /path/to/team.yaml
```

With these settings two workers can handle six independent tenants. A seventh tenant waits for a lease. Two concurrent studies leave up to four positions for prompt and workflow jobs. One warm slot means one retained semaphore permit. It holds no live model or Python process. The worker reserves a local permit before a database claim and starts the task on commit. There is no second queue. See [controller details](autoscaling-controller.md) for defaults and signals.

Budget separately for the API, the startup key session, the scheduler, a renewal session and an execution session per active job, and headroom for maintenance and transient connections. Each job opens its own workspace. The per-workspace `worker.max_parallel` setting cannot cap total process CPU, memory or subprocess count. Start with a conservative `max_slots` and measure before increasing it.

## Project policy and transitions

Every worker, including `--once`, holds a shared PostgreSQL advisory lock for its project. The project pins `running`, `running_batch`, `running_per_tenant`, `calls_per_minute`, `outstanding_calls`, `quantum_calls` and `worker.max_inferences`. Keep API limits and tenant weights consistent as well. A worker with a different pinned policy is refused while any scheduler or live lease remains. All members of a project must use the same authoritative PostgreSQL database. Session locks require a stable connection.

The scheduler counts all live leases in the project, even for tenants a worker cannot open. Candidate selection and quota charges stay inside its locally eligible tenant set. A renewal takes a shared scheduler lock for its short write transaction. Another claimant must see that renewal before treating the previous deadline as expired.

1. Pause new submissions during a policy change. Send SIGTERM to each persistent pool. A pending precommit attempt rolls back. If commit already started, the worker waits for it and drains any admitted attempt.
2. Wait for the stopped event and process exit. Database lock waits can outlast an inference timeout. Configure a finite supervisor grace period using measured job duration and lock waits. If a supervisor must kill a stuck worker, inspect outstanding leases and allow expiry before changing policy. The interrupted attempt retains its conservative charge.
3. Restart with matching limits. A lost startup key session stops new admission and the process exits unsuccessfully after draining. Restart from trusted configuration and check key bindings. A failed renewal retains its local permit while execution finishes. Final writes still require a valid fence.
4. Check the operator endpoint, worker logs and a synthetic submission. To revert to serial workers, disable the optional block and restart. Preserve encrypted job rows and lease history.

## Inspect and reproduce

The operator's scoped `GET operations` shows `queue.autoscaling` from the API configuration and `queue.leases` for that tenant only. The latter counts active leases, the batch subset and expired leases. Use each worker's JSON events for process activity. A configuration value alone cannot confirm worker liveness.

Run [pool integration and load tests](autoscaling-tests.md), `node tests/placement.mjs` and `node tests/queue.mjs`. The queue test includes [two disjoint replicas](../tests/autoscaling-replicas.mjs), separate signed-in submitters, actual sealed studies, a renewal held across expiry, loss of only the startup connection, a process crash and a deliberately failed renewal. Fixtures use private PostgreSQL clusters with disposable synthetic jobs. These checks cover one host and one database. Fleet provisioning, independent failure domains and regional capacity still require separate qualification.

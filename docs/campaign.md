# Synthetic replay capacity campaign

The offline campaign exercises admission, tenant fairness, bounded worker state, and retry reconciliation across 10,000 synthetic cases, four variants, and two repeats. Each case belongs to one tenant and every trial has a stable case/variant/repeat identity. Retries get distinct request IDs. The benchmark executes all scheduling transitions in process using a virtual clock and a deterministic synthetic worker. It makes no model or network calls.

Run the default profile or provide a copy of the annotated [campaign YAML](../sdk/campaign.example.yaml).

```bash
uv run python scripts/benchmark-campaign.py
uv run python scripts/benchmark-campaign.py --config sdk/campaign.example.yaml
uv run pytest sdk/python/tests/test_campaign.py
```

The scheduler generates the next case for each tenant as needed. Round-robin dispatch assigns ready lanes a turn and enforces each lane's active and attempt quotas. Global limits independently cap provider attempts in flight, trial state retained for retries, and total attempts. The shared rate buckets debit one call and the trial's reserved tokens before each attempt. Call budgets include retries. A blocked burst waits for the next virtual tick or a completion. Rate accounting has one-millisecond resolution.

A retryable completion enters exponential backoff with deterministic jitter. An uncertain outcome retains its worker slot while a local ledger is consulted by the exact request ID. A confirmed completion finalizes the trial. A confirmed absence permits a bounded retry after backoff. A request that remains ambiguous passes through a quarantine delay, finishes with status `ambiguous`, and never receives a new attempt. The results distinguish terminal failures, ambiguity, and exhausted attempt budgets. A finite trace prefix can be configured for auditing transitions.

## Workflow experiment coverage

The [platform workbench](platform-workbench.md) validates each matrix or optimization dimension against the selected execution scope before starting trials. An isolated prompt admits fields on the selected call, or the first call when the caller omits the call selector. An agent study admits fields in that agent. A downstream study admits the target agent and its registered descendants.

Prompt matrices accept a one-based `visit`, defaulting to the first occurrence. The selected call must declare that occurrence. Matrices reject an explicit visit in other scopes. Each baseline and candidate arm uses the same recorded selector. To run a later visit, source each case from a completed workflow run that provides the prior internal inputs. A case without that boundary reports `BOUNDARY_REQUIRED`. A change affecting those prior inputs reports `STALE_BOUNDARY`.

Each candidate case and repeat must reach every edited binding for the variant to qualify. The same gate applies to a separate selection split and the holdout. Reports retain the outcomes and list missing bindings in `unvisited_bindings`. A holdout that skips an edited binding cannot produce release evidence, even if its other checks pass.

## Measured run

The default CPython 3.14.3 workspace run completed the full logical grid. The reported worker counts and virtual rates are measured scheduler behavior. The physical runtime covers the in-process scheduling loop and excludes package startup and CLI serialization.

| Metric | Observed |
| --- | ---: |
| Planned and started trials | 80,000 |
| Model-attempt reservation and dispatch operations | 81,200 |
| Logical time | 2,038.657 s |
| Physical scheduler runtime | 0.382 s |
| Logical attempts/s | 39.83 |
| Peak provider slots, trial slots and scheduled events | 73 each |
| Reserved synthetic tokens | 20,745,806 |
| Trial p50 / p95, 10 ms histogram | 1,520 / 1,750 ms |
| Slow synthetic attempts | 2,080 |
| Initially uncertain attempts | 960 |
| Ledger reconciliation polls | 2,080 |
| Scheduled retries | 1,200 |
| Completed immediately or after retry | 79,280 |
| Completed through reconciliation | 400 |
| Terminal synthetic failures | 160 |
| Ambiguous outcomes, without retry | 160 |

All four tenants started 20,000 trials and each stayed within its 20-trial active limit. The separate [capture delivery benchmark](capture.md) exercises actual queue pressure at 1,600 and 3,200 events per second. Neither benchmark establishes paid-provider throughput, production tail latency, durable distributed scheduling, or an external provider's reconciliation semantics. [Acceptance requirements](requirements.md)

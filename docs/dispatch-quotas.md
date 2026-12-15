# PostgreSQL dispatch quotas

The PostgreSQL dispatch authority can enforce shared ceilings across campaigns before granting a provider permit. Quotas are optional. An authority with an empty quota catalog preserves campaign accounting and accepts existing reservation commands. The SQLite authority uses its existing campaign budgets.

## Provision or upgrade

Use PostgreSQL 15 or later. Fresh provisioning with [dispatch-postgres.sql](../scripts/dispatch-postgres.sql) creates schema v2. For an existing v1 authority, stop its dispatch writers and run the following as the provisioning owner. Take a consistent backup first and preserve any independent witness.

```sh
psql -X -h /private/dispatch-socket -p 5432 -d dispatch_db -U dispatch_owner \
  -v runtime_role=dispatch_worker -v region=us-east-1 \
  -f scripts/dispatch-quotas.sql
```

The optional `region` argument works with fresh provisioning and the v1 upgrade. Its default is `local`. The authority owns this value and locks it when the first campaign or quota is created. The upgrade retains campaigns, attempts, signed reconciliation history, authority identity and witnessed checkpoints. The upgraded executable requires schema v2. A v1 executable rejects schema v2, so deploy the matching executable to all writers before resuming dispatch. Upgrade an authority once. The migration does not add any quota rules.

## Install quota rules

During an owner maintenance window, finish pending attempts and reconcile uncertain attempts. Stop all dispatch clients and wait at least 61 seconds after the last command on any campaign with an attempt. The database rejects new quota rules while a pending or uncertain attempt exists, or the recorded campaign clock may still overlap the first quota window. This drain matters when installing the first rules and when adding rules to an existing catalog. Install rules before enabling writers on a new authority.

The provisioning role inserts the rules. Each nullable selector matches any value when omitted and otherwise compares the exact, case-sensitive name. Campaign selectors use the trusted campaign policy. The region comes from the authority. A row needs at least one ceiling. Omit a ceiling to leave that dimension unrestricted for the row, or set zero to deny admissions on that dimension. Each selector combination can appear once.

```sql
INSERT INTO contextplay_dispatch.quotas
    (provider, model, region, requests_per_minute, tokens_per_minute, bytes_per_minute)
VALUES
    ('openai-compatible', 'test-model', 'us-east-1', 120, 100000, 4000000);

INSERT INTO contextplay_dispatch.quotas
    (provider, tenant, project, workflow, campaign, max_concurrency)
VALUES
    ('openai-compatible', 'team-a', 'slides', 'outline', 'evaluation', 4);
```

The two rows can apply to the same reservation. Every matching row must admit it. Quota rows cannot be edited or removed in place. Use a separately provisioned authority and a controlled cutover to replace installed rules. Keep only one active writer for a dispatch scope during a cutover.

An operator can set `postgres.quota_sha256` in the private campaign policy to bind the authority region and quota catalog at campaign initialization. Initialize pinned campaigns after installing the complete catalog. The first pinned campaign freezes the catalog, including an empty one. A later rule addition requires a fresh authority and a controlled cutover. A campaign migrated from v1 retains its original policy and cannot be pinned in place. Use independent restore evidence for those campaigns. See [PostgreSQL accounting](dispatch-postgres.md) for digest retrieval and the independent registered policy pin.

## Reservation and release

* Each permit reserves one request, the sum of maximum input and output tokens, and the exact UTF-8 byte length of the JSON request body. Request, token and byte counts hold for a full rolling 60 seconds from admission, including after completion or a signed absence. The ledger retains the body length as metadata.
* Trusted SDK hosts supply the body byte length. If any matching rule has a byte ceiling, a reservation without it returns `INVALID_REQUEST`. The PostgreSQL authority binds a supplied, quota-metered body length to the same operation after a signed absence.
* Concurrency counts pending and uncertain attempts. Completing an attempt or resolving it through signed reconciliation frees its slot. Lease expiry alone leaves the slot occupied.
* A matching quota over its ceiling returns `RATE_LIMITED`. A denial creates no intent, run or usage charge and provides no provider permit. There is no automatic wait or retry. Campaign budget and replay safety checks still apply.

The authority locks the campaign, then only the matching quota scopes in a common order. It samples database time at microsecond resolution after obtaining those locks and checks each scope's recorded high-water mark. Clock regression fails closed. The reservation, campaign accounting and matching quota charges commit together. An optional witness still has to commit before the permit is returned. Scope rows share limits across all campaigns on this authority that match them.

## Recovery and verification

Keep quota clocks and admission rows with the campaign data in a consistent backup. The per-campaign witness detects diverging witnessed history for the campaign being accessed. Shared quota accounting depends on continuity across the whole authority. Before resuming after a restore, stop dispatch, fence the previous writer and verify current evidence for all affected campaigns. Reconcile unresolved operations and wait out the entire rate window since the last possible admission before restoring full traffic. A partial restore, stale primary, or concurrent writers on independent databases can lose a shared charge even when individual policy pins match. Follow the [PostgreSQL recovery procedure](dispatch-postgres.md#restore-a-witnessed-campaign).

The ledger retains admission rows for audit and reconciliation. The recent window and active counts use separate indexes. Plan storage for append-only admissions per matched rule.

Build with `cargo build --locked --bin contextplay-dispatch` and run `node tests/dispatch-postgres.mjs`. The suite uses disposable databases and synthetic loopback fixtures.

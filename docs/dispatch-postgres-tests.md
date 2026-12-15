# PostgreSQL dispatch verification

After the repository's [locked installs](verification.md#reproduce-the-checks), run the suite from the repository root with `initdb`, `pg_ctl`, `psql` and `pg_dump` available on PATH. Run as an unprivileged OS user so PostgreSQL can initialize its cluster.

```sh
cargo build --locked --workspace
npm run build --prefix sdk/typescript
node tests/dispatch-postgres.mjs
```

The suite starts a disposable PostgreSQL cluster on a private Unix socket and provisions it with [the dispatch schema](../scripts/dispatch-postgres.sql). It starts an HTTP fixture on loopback that records each synthetic send and returns fixed token counts. The Rust dispatch CLI and the Python and TypeScript SDKs use that fixture and a freshly generated reconciliation key. The suite stops PostgreSQL and removes its temporary files after the checks.

| Check | Expected evidence |
|---|---|
| Provisioning and policy binding | The authority refuses commands before provisioning or campaign initialization. An incorrect authority identifier, changed policy, missing runtime grants or mixed storage configuration fails before admission. A PostgreSQL template clone with the same authority UUID still fails its database identity check. The raw CLI and both SDKs refuse a replacement policy from another initialized campaign when a SHA-256 pin is supplied. |
| Shared authority | Independent processes contend for one visit and each budget type. Each race admits one reservation. Uncertainty keeps its reservation charged against the cap. A second tenant can use the same run identifier without reading or spending the first tenant's records. |
| Quota schema and policy pin | A disposable schema v1 upgrades in place with its authority and campaign row intact. A second upgrade is refused. A stale catalog digest fails initialization. A campaign initialized with the current digest freezes the quota catalog before its first attempt. Both the runtime and owner face restrictions on edits to installed rules. On an unfrozen authority, installation requires all pending work to settle and a one-minute quiet window. |
| Shared quota admission | Concurrent reservations in distinct campaigns intersect provider, model, region, tenant and scoped request rules. Refusals leave neither run metadata nor usage charges. Completion releases concurrency but keeps the original request and maximum-token charges in the rolling minute. Pending and uncertain attempts hold their slots until verified settlement. |
| UTF-8 byte budget | Both SDKs send a synthetic Unicode request through the byte budget. The authority records the exact UTF-8 count for each request. Missing, nonpositive and over-budget lengths fail before dispatch. An exhausted budget prevents both SDKs from sending. |
| Settlement parity | The PostgreSQL and SQLite CLIs produce equivalent status, filtering, pagination and counters for the same stream of operations. The suite covers stale fences, signed completion and absence, tampered signatures, evidence reuse and explicit retry after verified absence. A PostgreSQL settlement waiting on a row lock before lease expiry must refuse the fence once it obtains the lock after expiry. The pending attempt retains its full reservation. |
| Outage and local restore | Both SDKs refuse a new send while PostgreSQL is stopped. If PostgreSQL stops after the provider replies, the SDK withholds the reply and the reservation survives restart. An outstanding intent expires across restart and retains its budget. A local policy copy made before dispatch cannot resend the completed visit after restart. A fresh visit can proceed after recovery. |
| Payload privacy | The PostgreSQL data dump and status replies exclude the raw prompt, response, reconciliation evidence identifiers and reusable fences. The runtime role cannot replace the authority identifier or remove the schema. |

The parity check ignores generated intent identifiers and expiry timestamps when comparing status rows. Separate assertions exercise the real intent identifiers at the provider boundary and wait for the reported expiry during the restart drill. This drill restarts the same PostgreSQL data directory. Recovery from restoring or promoting a PostgreSQL copy with older accounting history requires independent evidence. See the [ledger operator guide](dispatch-ledger.md) for operating requirements.

The suite ages synthetic admissions by 61 seconds to verify that rolling charges expire while uncertain attempts still occupy a slot. Moving the stored quota clock ahead of PostgreSQL's clock makes a new reservation fail without creating an attempt or charge.

# Durable model dispatch ledger

The opt-in dispatch ledger shares a campaign's call, token, and charge budgets across ContextPlay processes on one Unix host. It records one intent in SQLite before an instrumented adapter receives permission to call its configured provider. The default offline workflows run independently of this ledger.

For accounting independent of restored application files, see the [PostgreSQL authority](dispatch-postgres.md). Its optional external checkpoint can detect a stale database restore. Select one backend per campaign. The following setup uses SQLite.

## Provision an isolated campaign

Build the local authority with `cargo build --locked --bin contextplay-dispatch`. Copy the [example policy](../sdk/dispatch.example.yaml) and place the operator YAML and its database in directories with mode `0700`, and set the YAML file mode to `0600`. Set the YAML's key environment variable to the standard base64 encoding of the reconciliation authority's raw, 32-byte Ed25519 **public** key. Keep the signing key with the reconciliation operator.

Initialize the database explicitly.

```sh
printf '%s\n' '{"op":"init"}' | target/debug/contextplay-dispatch --config /path/to/private/campaign.yaml
```

The database path can be absolute or relative to the YAML file. Keep the campaign policy directory outside any directory that is routinely restored as a unit with the ledger. Initialization creates a private SQLite checkpoint file named `.contextplay-dispatch-<scope digest>.sqlite3` beside the YAML. Its filename follows the tenant, project, workflow, and campaign identity. Renaming the ledger leaves this checkpoint in place. Provisioning refuses to run when either file already exists.

The ledger and its checkpoint must share one local filesystem with durable writes and SQLite locking. Each mutation checkpoints both files in one immediate transaction. The authority checks that both files use rollback journals in `DELETE` mode and uses extra synchronization. [SQLite attached databases](https://sqlite.org/lang_attach.html), [SQLite multi-file commits](https://sqlite.org/atomiccommit.html#multi_file_commit), [SQLite synchronous modes](https://sqlite.org/pragma.html#pragma_synchronous)

The authority opens only existing files for normal commands and compares their checkpoints before reading campaign state. A missing file reports `LEDGER_MISSING`. Divergent checkpoints and unsupported journal settings report `STORAGE_ERROR`. A restore of either file on its own fails once a newer transaction has advanced the campaign. Joint rollback of both files remains outside this control. Preserve continuity of the policy directory, checkpoint, ledger, and SQLite recovery files. Stop the campaign on a storage error or an interrupted initialization. An earlier single-file ledger requires a separate migration that preserves dispatch accounting. A replacement campaign requires a fresh identity and an independent review of outstanding provider work.

Configuration pins the tenant, project, workflow, campaign, destination, budgets, rates, lease length, and reconciliation public key. The first initialization binds the database to that policy. Budget amounts and token counts are integers through 9,007,199,254,740,991. The lease allows one through 86,400 whole seconds. The charge reservation is the sum of each token limit multiplied by its configured input or output price in integer minor units.

## Dispatch and settlement

An instrumented worker sends one bounded JSON object over standard input for each command. It receives a single JSON object over standard output. Successful commands return `ok: true` with exit code 0. Refusals return `ok: false` with a stable error code and exit code 2. The authority handles control metadata only. Provider requests, responses, credentials, and worker error details stay outside the ledger.

- **Reserve.** Supply a stable run ID, scope, arm, step, visit, run digest, request digest, exact destination, and maximum input and output tokens. The run digest pins the plan within its registered scope. The request digest pins the provider request bytes for that arm, step, and visit. SQLite commits an intent and debits the budget before returning an intent ID, a secret fence, and a Unix expiry time. Treat a missing acknowledgement as a potential reservation.
- **Complete.** Supply the intent, live fence, and measured input and output tokens. The ledger charges that usage and releases the unused portion of the reservation. Exceeding the declared usage limits moves the attempt to uncertain. The worker releases the result only after successful settlement.
- **Report uncertainty.** Supply the intent and live fence following a timeout or another ambiguous outcome. An expired lease also becomes uncertain when the ledger next opens. The attempt retains its maximum budget. The old fence cannot complete it.
- **Reconcile.** An uncertain attempt takes one independently signed decision. Verified completion settles the recorded usage. Verified absence releases the entire reservation and permits an explicit new reservation for the same request and ceilings. Each intent permanently consumes one campaign call allowance. Prevent the old worker from sending before signing absence, and verify provider evidence for the exact intent. Leave the spend held when the provider cannot confirm the outcome.

The authority blocks simultaneous and repeated reservations for the same logical visit. A transport retry with the same JSON cannot retrieve the original permit. The public contract cannot make network dispatch exactly once. Workload owners must use the authority on every covered attempt and avoid automatic provider retries. Accurate caps depend on enforceable provider token ceilings and reliable usage or independent reconciliation. The single-host control assumes trusted operator files and workers, a usable host clock, and continuous history for its independent checkpoint and ledger.

## Inspect and reconcile an uncertain attempt

```sh
printf '%s\n' '{"op":"status","state":"uncertain","limit":25}' |
  target/debug/contextplay-dispatch --config /path/to/private/campaign.yaml
```

The optional `run_id` and `state` filters apply to the attempt list. Pass the numeric `next` value as `after` with the same filters to advance. A null cursor marks the end. Each page is current as of its own transaction. Restart a filtered scan from the first page to find newly uncertain attempts with earlier sequence numbers.

The totals cover the whole campaign. `reserved_tokens` and `reserved_units` cover live leases. `pending_tokens` and `pending_units` cover uncertainty. `consumed_tokens` and `consumed_units` cover settled usage. `released_tokens` and `released_units` count the unused portions returned through completion or confirmed absence. `attempts` counts all admitted intents. The charge and token ceilings consider live reservations, uncertainty, and consumed usage together. Lifetime counters also stay in the safe integer range.

Submit an operator decision using `op: reconcile`, a `proof` object, and the standard-base64 Ed25519 `signature` over the RFC 8785 canonical proof. The proof carries `format: contextplay.dispatch-reconciliation.v1`, the exact `tenant`, `project`, `workflow`, `campaign`, `intent`, an opaque `evidence` ID, an `outcome` of `completed` or `absent`, and integer `input_tokens` and `output_tokens`. Absence requires both usage values to be zero. The ledger records the evidence ID as a digest and rejects its reuse, even with a new valid signature for another intent. Status and ledger files contain no reusable fences.

Verify the local authority with `cargo test --locked --test dispatch-ledger`. The tests use synthetic metadata and independent processes to cover concurrent budget enforcement, lease expiry, stale settlement, reconciliation, proof replay, independent file rollback, and accidental reinitialization. Provider billing, power-loss behavior on a particular filesystem, and recovery from a joint rollback require separate evidence.

## Request size

`reserve` accepts `request_bytes`, a positive safe integer counting the UTF-8 bytes of the canonical JSON provider request. The registered worker, standalone Python loopback profile and Node ledger measure that representation. Custom Python hosts must pass the measured length to `DispatchLedger.reserve` when a byte rule applies. Node callbacks must send the same canonical body unchanged. Headers and response bytes are excluded. The ledger receives only metadata and trusts the adapter to send exactly those bytes. Use the updated executable with the updated clients.

SQLite validates the field when present and enforces its existing lifetime budgets. [PostgreSQL quota rules](dispatch-quotas.md) additionally require the length when any matching rule has a byte ceiling. A missing required length returns `INVALID_REQUEST`. A quota refusal returns `RATE_LIMITED` before provider execution.

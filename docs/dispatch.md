# Meter local experiments

Use one [dispatch ledger](dispatch-ledger.md) to limit model attempts, tokens and integer charges across cooperating local workers. The default project stays offline. The tests below use private, disposable files and synthetic loopback responses. This feature does not enable remote providers, team inference or a production billing account.

## Choose a host

Provision the Rust authority once using the [ledger setup](dispatch-ledger.md#provision-an-isolated-campaign) and [policy template](../sdk/dispatch.example.yaml). Choose the workflow before initialization. Use a separate campaign for each workflow. The sample policy matches the [standalone Python slide profile](adapters.md#durable-loopback-accounting). The browser's scripted Slides Studio remains independent of that profile.

For a registered workflow such as Research, change the private policy's workflow to `research`, match the tenant and project, and configure an operator-controlled copy of [config.yaml](../config.yaml). Retain the other platform settings and use absolute paths or paths relative to the project YAML.

```yaml
platform:
  workflows:
    research: workflows/research.yaml
  allow_ollama: true
  dispatch:
    tenant: sandbox
    executable: target/debug/contextplay-dispatch
    config: .contextplay/private/research.yaml
```

Set `CONTEXTPLAY_RECONCILE_PUBLIC_KEY` in the launching process. The service accepts only that public-key variable for the registered profile. The endpoint must match a numeric loopback Ollama chat URL. Select the workflow's local model explicitly for the calls you intend to meter. Keep the policy, checkpoint and executable under operator control. A single profile is scoped to one trusted workflow. A different catalog workflow cannot inherit its authorization. Team and imported workflows cannot use this opt-in provider.

The [workflow runner](runtime.md) checks the campaign, executable and key when previewing and executing. Previews make zero reservations. A changed profile invalidates the preview. The worker receives ordered arm identities separately from workflow data. It rechecks its parent and inputs before sending and checks the parent again before settlement. A killed host cannot recall an in-flight network operation. After process loss, inspect held reservations before authorizing more work.

### Retry the same operation

Use `--key` on the CLI or `Idempotency-Key` over HTTP. Choose a stable, distinct key for each operation before its first submission. By default the CLI generates a fresh key per invocation.

| Operation | After an interrupted submission |
| --- | --- |
| Run a reviewed plan | Resubmit the identical body with the same key. A committed receipt returns the saved result. Each arm, call and visit remains bound to that plan even under a different key. |
| Run a study | Reuse the key and body. Actor, workflow, project and key identify the run. Case, variant and repeat identify a pair. A retry reconstructs the original arm order. A new key requests a separate study and can spend again. |
| Recover missing output | Inspect status and reconcile usage. Accounting alone cannot recreate a model response, complete a partial run or supply release evidence. |

A denied or uncertain dispatch stops further guarded sends in that batch. An incomplete metered development or selection comparison has no winner, carries `INCOMPLETE_DISPATCH`, and cannot start the next split. Individual finished metrics remain inspectable. An incomplete holdout cannot support promotion. The study's reported call count can be incomplete. Consult the ledger for outstanding reservations. Local model results never qualify as offline release evidence.

### Instrument a Node provider

Import `DispatchLedger` from `@contextplay/sdk/dispatch`. Construct it from trusted absolute `executable` and `config` paths, `reconcileKeyEnv`, `provider`, `model` and `endpoint`. The [cross-client test](../tests/dispatch.mjs) is a runnable example. The equivalent Python client is `contextplay.dispatch.DispatchLedger`.

```ts
const ledger = new DispatchLedger(host)
const output = await ledger.invoke({
  runId, plan, scope: "prompt", arm: "candidate", step: "title",
  visit: 1, maxInputTokens: 2048, maxOutputTokens: 96
}, request, async (body, signal, intent) => {
  const response = await sendOnce(body, {signal, intent})
  return {
    value: response.message.content,
    inputTokens: response.prompt_eval_count,
    outputTokens: response.eval_count
  }
}, cancellationSignal)
```

The host supplies the immutable plan and `sendOnce`. Send the canonical request to the configured model and destination, enforce both limits, propagate cancellation and disable transport retries. Bind the intent to provider evidence where supported. Never forward the settlement fence. The SDK snapshots the request before asynchronous admission and withholds a late or unconfirmed result. It cannot prevent other code from contacting the provider directly.

## Reconcile a held reservation

First [inspect the ledger](dispatch-ledger.md#inspect-and-reconcile-an-uncertain-attempt). A trusted operator separately verifies the provider's terminal record and the intent identity. On the signing host prepare a JSON file with the following fields, substituting actual verified values.

```json
{
  "tenant": "sandbox", "project": "studio", "workflow": "slides",
  "campaign": "local-evidence-1", "intent": "31c183cc-26d0-4329-a277-ab994cfe46c9",
  "evidence": "provider-record-42", "outcome": "completed",
  "input_tokens": 11, "output_tokens": 5
}
```

The [signing helper](../scripts/sign-reconciliation.py) adds the protocol domain. It reads one standard Base64 encoding of the raw 32-byte Ed25519 private seed on standard input. Keep this secret separate from the service and workers. Transfer only the signed command to the ledger operator.

```sh
# Independent signing host
.venv/bin/python scripts/sign-reconciliation.py verified.json < private-seed.b64 > decision.json
# Ledger host with the public key configured
target/debug/contextplay-dispatch --config /path/to/private/campaign.yaml < decision.json
```

For `absent`, stop all possible senders, establish that no current or late provider execution is possible, use zero usage counts and add `--confirm-final-absence` to the signing command. A timeout or missing log entry is insufficient. Absence permits an explicit new reservation for that visit. It never refunds the attempt count. If the outcome cannot be verified, keep the reservation held. Local correlation headers by themselves do not establish a provider guarantee.

## Verify locally

After the [locked installs](verification.md#reproduce-the-checks), run these checks from the repository root.

```sh
cargo build --locked --workspace
npm run build --prefix sdk/typescript
cargo test --locked --test dispatch-ledger
.venv/bin/python -m pytest -q sdk/python/tests/test_dispatch_local.py sdk/python/tests/test_runtime_provider.py
node tests/dispatch.mjs
node tests/dispatch-platform.mjs
```

See the [independent review](acceptance-review.md) for fault injection, process races and recovery boundaries.

For an installed local model, the [optional smoke checks](verification.md#installed-model-checks) verify reported token usage, duplicate suppression, both scope orders and a byte-for-byte replay using the saved outline. Check content quality separately. The explicit prompt input and a newly generated outline may differ even for the same draft.

Keep the independent checkpoint current. Replacing just one file with an older copy blocks the next command. Replacing both with a matching old pair can restore a spent permit. After joint loss, stop the campaign and reconcile against an independent source before resuming provider work.

## Run against a separate accounting database

The optional [PostgreSQL setup](dispatch-postgres.md) preserves the same commands and scope identifiers. Choose a new campaign and configure a separate policy pin. Use an independent local checkpoint if the PostgreSQL database can be restored to a stale snapshot. Both PostgreSQL suites run in `scripts/verify.sh` with temporary clusters and synthetic provider traffic. The optional local-model check is `node tests/dispatch-platform.mjs --postgres --installed-ollama`.

# Render a pinned workflow with the SDKs

The Python and TypeScript SDKs can verify and locally render an immutable version from the ContextPlay team registry. The application keeps its own provider client and workflow orchestration. A run resolves one registry lease, then reuses the exact signed context through nested agents and retries.

The generic SDK uses the manifest from `GET /v1/projects/{project}/platform/workflows/{workflow}` and the signed response from `POST /v1/projects/{project}/platform/workflows/{workflow}/resolve`. Use the team environment's trusted Ed25519 public key from approved configuration. The expected manifest digest comes from the registered release or a locally pinned authority configuration. The local unauthenticated API provides the same resource shapes without attestations.

For named signers pass the same [SigningTrust](signing.md) to every authority and manifest cache governed by that key set. A key withdrawal blocks future renders even inside an existing run.

## Pick a runtime scope

Configure the tenant, project, workflow, manifest digest, environment, and cohort. Use the same cohort key in the POST body and local scope so a canary allocation stays sticky. An application that always runs the stable release can omit the cohort from both.

Resolve the team lease outside inference. The caller's refresh function supplies a fresh idempotency key, application authorization, and the requested scope. Concurrent refresh attempts within an authority share one request. A failed refresh preserves the last verified lease until expiry. A newly installed lease applies to subsequent runs. An already active run keeps its version.

### Python

```python
from contextplay.platform import PlatformAuthority, PlatformScope

scope = PlatformScope(
    tenant="sandbox",
    project="studio",
    workflow="research",
    environment="production",
    workflow_digest=registered_workflow["discovery"]["workflow_digest"],
    cohort_key="group-1",
)
authority = PlatformAuthority(scope, configured_trusted_key)

# resolve_from_team is an application-owned async POST to the resolve route.
await authority.refresh_from(resolve_from_team)

with authority.run() as run:
    request = run.render(
        registered_workflow["manifest"],
        "research",
        "gather",
        entry={"query": "battery storage"},
    )
    result = await model_client.generate(**request.transport)
    envelope_for_child = run.pin.export()
```

Pass upstream agent outputs with `upstream={...}` and preceding call outputs with `internal={...}` where the registered call requires them. Python validates the registered Draft 2020-12 entry and upstream schemas and uses the same assembler as the isolated worker.

### TypeScript

```typescript
import { PlatformAuthority } from "@contextplay/sdk";

const authority = new PlatformAuthority({
  tenant: "sandbox",
  project: "studio",
  workflow: "research",
  environment: "production",
  workflowDigest: registeredWorkflow.discovery.workflow_digest,
  cohortKey: "group-1",
}, configuredTrustedKey);

await authority.refreshFrom(resolveFromTeam);

const result = await authority.run(async (run) => {
  const request = run.render(registeredWorkflow.manifest, "research", "gather", {
    entry: { query: "battery storage" },
  });
  const response = await modelClient.generate(request.transport);
  return { response, envelopeForChild: run.pin.export() };
});
```

TypeScript renders the same ordered messages, model selections, substitutions, lexical retrieval, memory, examples, history, tools, output schema, and context budget. Its local JSON Schema guard supports JSON types, validation combinators, object/array structure, patterns, numeric and string bounds, and exact values. Unsupported validation keywords fail closed. Provider-side output validation remains the caller's responsibility.

The render result includes the provider transport, normalized request, provenance, and conservative input estimate. Provenance includes canonical digests of material inputs, ordered retained and dropped messages, source substitutions, selected retrieval results, and token allocation. Application-defined transport conversion belongs around the provider call. Registry rendering never sends a request or executes a tool.

## Forward and invalidate a lease

For an in-process child, reuse the authority's run context. Python uses `ContextVar` and TypeScript uses `AsyncLocalStorage`. For a child process or service, send the original attestation from `pin.export()` over authenticated application transport. Construct the receiving authority with the same expected scope and trusted key, then start the run from the forwarded envelope.

```python
with receiving_authority.run(forwarded_envelope) as run:
    request = run.render(local_manifest, "research", "gather", entry=approved_entry)
```

```typescript
await receivingAuthority.run(
  (run) => callChild(run.render(localManifest, "research", "gather", { entry: approvedEntry })),
  { envelope: forwardedEnvelope },
);
```

The receiving authority verifies the original signature and lease without a registry request. The process checks workflow digest, environment, partition, and cohort before using the lease. A forward can retain an earlier generation for an existing run. The cache for new runs rejects a stale generation or conflicting selections at the same generation.

When an authorized publisher revokes a version, deliver its signed attestation through your control-plane notification and call `observe_revocation` in Python or `observeRevocation` in TypeScript. A received revocation blocks the matching version even in an in-flight run. If a process misses the notification, the signed expiry bounds offline use. To check an existing lease at the authority, submit its `pin_id` and original environment/cohort to `/resolve` outside inference. A previously cached response cannot renew an expired lease or bypass revocation.

## Refresh from the invalidation feed

For automatic refresh, pass two application-owned transport callbacks to the authority. The notice callback makes an authenticated `GET /v1/projects/{project}/invalidations/{workflow}?cursor={cursor}&limit=50`. The pin callback makes a fresh authenticated `POST /v1/projects/{project}/platform/workflows/{workflow}/resolve` with a new idempotency key and the original environment and cohort. Return parsed JSON from each callback. Use the same trusted registry origin and tenant credentials for both.

```python
import asyncio

stop = asyncio.Event()
await authority.sync_invalidations(fetch_notices, resolve_from_team)
refresh = asyncio.create_task(authority.watch(
    fetch_notices, resolve_from_team, stop=stop, interval_seconds=5,
    renew_within=30, on_error=handle_registry_error,
))
# Shutdown
stop.set()
await refresh
```

```typescript
const controller = new AbortController();
await authority.syncInvalidations(fetchNotices, resolveFromTeam);
const refresh = authority.watch(fetchNotices, resolveFromTeam, {
  signal: controller.signal,
  intervalMs: 5000,
  renewWithin: 30,
  onError: handleRegistryError,
});
// Shutdown
controller.abort();
await refresh;
```

Polling coalesces concurrent calls and advances ordered string cursors only after validating a page. The initial cursor is `"0"`. Notices can prompt refresh after a transition, review, or automatic rollback. A staging review change requires authenticated re-resolution of a cached staging lease. A production canary also requires re-resolution after relevant destination or staging notices. These notices block new cached resolutions during an outage, even when the generation did not advance. An ordinary refresh that started before the notice cannot restore the cache. The authority permits a one-way switch to the stable pin for that generation through this re-resolution path. A replayed lease with the same pin ID cannot satisfy that check.

The SDK verifies signed revocations and refreshed pins. Other notice metadata comes from the authenticated transport. A trusted erasure notice clears the workflow lease and stops the watcher. A known generation change or invalidation blocks an obsolete cached selection for new runs. On an outage without a new invalidation, a cached lease stays usable until its original expiry. Already active runs preserve ordinary deployment pins until expiry, a received signed revocation, or a trusted erasure notice. The application can wire the supplied stop event or abort signal into its HTTP transport to cancel any in-progress fetch.

## Verify evidence and review receipts

Use `verify_platform_attestation` or `verifyPlatformAttestation` with explicit accepted kinds. The verification checks the Ed25519 signature over canonical RFC 8785 JSON, scope, workflow build, and lease. The SDKs accept either a team API response with its `attestation` field or the standalone signed envelope.

| Kind | Record |
| --- | --- |
| `resolve` | One signed version selection and lease for an environment and cohort. |
| `experiments` or `optimize` | Canonical evidence claim covering manifest, baseline, candidate, dataset, holdout, build, policy, and expiry. |
| `reviews` | One environment approval or rejection by the signed identity. |
| `revoke` | One signed version cutoff tied to the environment's new generation. |

Persist and transfer signed envelopes rather than only the outer response, which can include unsigned presentation fields. Keep context and evidence under the application's normal payload access and retention controls.

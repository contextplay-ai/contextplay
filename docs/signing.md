# Rotate release signing keys

The team registry can issue named Ed25519 signatures for Slides Studio manifests, registered workflow leases, review and evaluation receipts and revocations. This is an opt-in protocol for the private pilot. Configure a key identifier and epoch together in the operator-owned [team settings](../team.example.yaml).

```yaml
# This environment variable holds the base64-encoded 32-byte signing seed.
signing_key_env: CONTEXTPLAY_SIGNING_KEY
# Use a new identifier and increase the epoch for each new key.
signing_key_id: pilot_a
signing_epoch: 1
```

Identifiers contain 1 to 64 ASCII letters, digits, hyphens or underscores. Epochs are positive integers through 9007199254740991. Omit both fields to retain the original single-key protocol. Pass a public key string to legacy clients or `SigningTrust` to version 2 clients. The two verification modes reject each other's envelopes. Use a separate rollout for clients that still require the original format.

## Provision the application

Distribute the standard-base64 raw 32-byte **public** keys through the application’s trusted configuration. Keep signing seeds inside the signing service. Never import a key from a registry response or from a tenant manifest. The trust epoch is the highest signer epoch accepted by that process. Share one trust object across all caches that should apply the same retirement policy.

```python
from contextplay import ManifestCache, Scope, SigningTrust
from contextplay.platform import PlatformAuthority

trust = SigningTrust(1, {"pilot_a": public_a})
slides = ManifestCache(Scope("sandbox", "studio"), trust)
research = PlatformAuthority(workflow_scope, trust)

# Provision the next signer before switching the registry.
trust.rotate(2, {"pilot_a": public_a, "pilot_b": public_b})
# Switch the service to pilot_b at epoch 2 and fetch fresh leases.
# Once every client has renewed, retire the previous signer.
trust.rotate(3, {"pilot_b": public_b})
```

```typescript
import {ManifestCache, PlatformAuthority, SigningTrust} from "@contextplay/sdk";

const trust = new SigningTrust(1, {pilot_a: publicA});
const slides = new ManifestCache({tenant: "sandbox", project: "studio", channel: "production"}, trust);
const research = new PlatformAuthority(workflowScope, trust);
trust.rotate(2, {pilot_a: publicA, pilot_b: publicB});
// After switching the registry and obtaining fresh leases
trust.rotate(3, {pilot_b: publicB});
```

The scope and fetch callbacks are defined in the [SDK guide](platform-sdk.md). Change the seed, identifier and epoch together when restarting the registry and any issuing workers. Renew with a **fresh idempotency key**. An exact retry of an older resolution can return the original signature. Stop the rollout if unexpected signers, versions or scopes appear. Record acknowledgements separately for every client.

Trust updates replace the entire allowlist. Each update requires a higher epoch. Validation completes before the change takes effect. An empty mapping removes all keys. Retired identifiers, changed key material under an existing identifier and aliases of known keys are rejected. The cache remembers the highest installed generation and signer epoch even if the signer is removed. A new signer may shorten a lease for the same release. A stale response cannot restore an earlier epoch. Version revocations survive changes to trust.

## Wire format and failures

The outer object contains `payload` and `signature`. The signature covers the UTF-8 bytes of `ContextPlay\0manifest\0v2\0` or `ContextPlay\0platform\0v2\0` followed immediately by the RFC 8785 canonical payload. Each `\0` represents one zero byte. Signed claims include `format: 2`, `key_id`, `epoch`, issuance, expiry and scope. The manifest binds the generation and bundle digest. A registered resolution binds its record, including generation, workflow digest, cohort, policy, worker and version. A revocation is a platform claim of kind `revoke`.

[Optional distribution acknowledgements](distribution-sdk.md) carry a separate `contextplay-distribution-ack-v1` payload. The Ed25519 signature covers `ContextPlay\0distribution-ack\0v1\0` followed by its RFC 8785 canonical JSON. The compact proof preserves the resolve attestation's signer, issuance and expiry. It carries only the claims required to identify and count that installed resolution. Unkeyed deployments sign the same proof shape with null `key_id` and `epoch`. Named clients enforce the active key allowlist and epoch for proof verification, so retirement also blocks new acknowledgements from that signer.

On suspected compromise freeze publication, remove the signer through independent application configuration and reject pinned work until a verified replacement is available. Cached, nested and forwarded pins are checked locally. An invalid clock, a time before signed issuance or a time at or after expiry blocks the lease. SDK retirement blocks subsequent managed dispatches. It cannot retract requests already handed to a provider. Queued work and external systems need independent controls. Standalone receipts require verification at the time of use.

By default the trust history and caches live in process memory. Provision the current allowlist and epoch on each restart. Keep an independent record of retired names and keys. Never reuse them after restart. The private pilot does not supply a managed key service, fleet distribution or an independently protected store of the latest checkpoint digest.

## Optional restart checkpoints

Use [encrypted files](snapshots.md) only where the data owner permits local storage. Both `ManifestCache` and `PlatformAuthority` support checkpoints for live, named, signed leases. Use a new path per checkpoint under a private directory. The application supplies a separate encryption key and keeps the returned digest outside the snapshot directory in authenticated, rollback-protected storage. Scope that record to one application, tenant, project, workflow or channel, environment and cohort. Use serialized updates or compare-and-swap to publish the path and digest together. Retire old digests on any newer generation, key change, revocation, erasure or failed refresh that invalidates the lease.

```python
# Run outside provider dispatch. Persist the returned digest through your trusted configuration.
receipt = await research.save_snapshot(path, encryption_key)
# On startup load path and expected_digest from that independent record.
research = await PlatformAuthority.from_snapshot(
    workflow_scope, trust, path, encryption_key, expected_digest, fetch_notices
)
```

```typescript
const receipt = await research.saveSnapshot(path, encryptionKey);
const recovered = await PlatformAuthority.fromSnapshot(
  workflowScope, trust, path, encryptionKey, expectedDigest, fetchNotices
);
```

The Python and Node files are interchangeable. Reading creates a fresh cache and verifies the external digest, encrypted contents, active trust fingerprint, signed scope and expiration. The platform checkpoint includes its latest processed cursor and revoked versions. Supply an authenticated callback from the [invalidation guide](platform-sdk.md) to catch up from that cursor. Missing notices, a revoked lease or a required new resolution block recovery. Fetch a new authenticated lease when recovery fails. A previously issued checkpoint cannot extend a lease.

For channel manifests use `ManifestCache.from_snapshot(scope, trust, path, key, expected_digest)` or `ManifestCache.fromSnapshot(scope, trust, path, key, expectedDigest)`. Channels lack a separate revocation feed. Only restore from a current authenticated digest with a current operator trust policy. Where every startup requires fresh authorization, fetch a new manifest from the registry instead.

Run `node tests/key-rotation.mjs` after building the Rust and TypeScript projects and installing the Python SDK. The test uses two ephemeral signing seeds and a private PostgreSQL cluster. It verifies both SDKs, including a key withdrawal during mandatory Python capture, cached and nested runs, reissued shorter leases, exact retries, signed revocation and total withdrawal.

# Team encryption key envelopes

Team operators can keep a tenant data encryption key (DEK) wrapped under a separate regional key encryption key (KEK). The service unwraps the DEK at startup and continues to use it with the existing authenticated encryption for objects and job data. A rewrap leaves existing ciphertext and its authenticated metadata intact.

Set a nonempty operator `region` in the team YAML. Under the tenant, supply an `envelope` block in place of the legacy `key_env`.

```yaml
region: local-east
tenants:
  - name: design
    envelope:
      path: ./team-keys/design.json
      key_env: CONTEXTPLAY_DESIGN_KEK
      key_id: v1
      epoch: 1
      sha256: <64 lowercase hexadecimal characters>
```

The file path is relative to the team YAML directory. Use an operator-owned regular file of at most 4,096 bytes. Set the KEK environment variable using the standard padded Base64 encoding of 32 random bytes. Use distinct key material for each tenant and envelope project. PostgreSQL records key purpose, so a signing key cannot become a wrapping or data key and encryption keys remain ineligible for signing after rotation.

## Envelope format

The JSON object contains exactly seven fields.

| Field | Meaning |
| --- | --- |
| `format` | Integer `1` |
| `tenant` | Tenant name from the team YAML |
| `project` | Project ID from the service config |
| `region` | Operator region from the team YAML |
| `key_id` | Version ID containing 1–64 ASCII letters, digits, underscores or hyphens |
| `epoch` | Integer from 1 through 9,007,199,254,740,991 |
| `wrapped_key` | Standard padded Base64 of the 12-byte nonce, 32-byte encrypted DEK and 16-byte authentication tag, concatenated in that order |

Use AES-256-GCM with a fresh cryptographically random nonce. The authenticated data is the UTF-8 encoding of the compact JSON array shown below, with the actual values substituted in the same order. Hash the exact envelope file bytes with SHA-256 and place the lowercase hexadecimal digest in the team YAML.

```json
["contextplay.team-key.v1","design","slides","local-east","v1",1]
```

## Enrollment and concurrency

The operator commands are documented in [Team data keys](team-keys.md). On first enrollment, the service authenticates the existing snapshot when present and samples one queued or completed job and one receipt if available. It verifies every individual artifact again when opened. A PostgreSQL transaction binds the active version and its purpose alongside team identities. Failed startup rolls the transaction back. Reusing a retired wrapping key for signing or a signing key for encryption fails the persisted purpose check.

The API and workers hold shared advisory locks on each configured scope. A changed pin needs an exclusive lock. New database connections take their own shared locks and compare the expected bindings before doing work. Loss of the guard connection requires a restart. Use direct PostgreSQL sessions or session pooling that preserves advisory locks. See [PostgreSQL advisory locks](https://www.postgresql.org/docs/current/explicit-locking.html#ADVISORY-LOCKS).

## Migration and rotation

1. For a new scope generate a random DEK. For an installed scope use its existing 32-byte DEK. Keep the configured tenant and project identifiers unchanged. Migration requires a DEK already unique to the scope. If legacy configurations share that DEK across projects, they can continue operating in legacy mode and require a separate data re-encryption procedure before migration.
2. Drain active jobs and stop every API and worker process for the project. Generate a distinct regional KEK. Publish the envelope and its SHA-256 pin through operator-controlled configuration. For routine rotation use a fresh version ID and increment the epoch by one. Every new version must use a fresh KEK.
3. Start the service and workers on the published configuration. PostgreSQL checks or records each scope's binding during startup. Verify authorized reads of artifacts and jobs written before rotation, and verify a fresh write and read.
4. Retain the current envelope pin and KEK independently of database backups. Retire previous wrapping material according to the backup recovery policy after a verified restart.

An enrolled scope accepts the exact current envelope or a higher epoch with the same DEK and region and a new ID and KEK. This also allows restoring an older database and advancing directly to the current trusted envelope. The service rejects older or changed same-epoch envelopes, recycled IDs and wrapping keys, and a return to raw `key_env` mode after enrollment. The installed binding and version history live in PostgreSQL. To recover from database rollback, independently publish the current trusted pin and use it at startup.

The operator supplies region, keys and trusted configuration on the service host. Coordinating regional key custody, secure distribution of operator secrets and cryptographic replacement of a compromised DEK are operational responsibilities.

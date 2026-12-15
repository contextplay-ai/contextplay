# Team data keys

Each team tenant uses a 256-bit AES data encryption key (DEK) to encrypt its snapshots, job bodies and responses. Team deployments can wrap each tenant and project's DEK with a separate 256-bit key encryption key (KEK). The envelope authenticates the tenant, project, region, key ID and epoch. The team configuration pins the exact file bytes by SHA-256 and names the environment variable supplying the KEK.

Legacy `key_env` remains supported. Each tenant chooses one key source. Configure a nonempty team `region` for envelopes. Keep the envelope and team YAML under operator control and inject each KEK as canonical, padded standard Base64. Provision a distinct KEK for every tenant and project. Use separate keys for encryption, signing, backup authentication and deletion checkpoints.

## Operating boundaries

Use a dedicated PostgreSQL database for each enveloped project. Provision the directory holding the envelope in advance. Keep the team YAML, envelope and wrapping secret in separate operator-controlled locations as appropriate for the installation. The pilot unwraps keys inside the service using environment-supplied secrets. It has no managed regional KMS integration.

Stop all API and worker processes before changing an installed pin. The [startup protocol](key-binding.md) protects active scopes with session locks. If an existing legacy data key is shared across projects, separate those projects and re-encrypt under independent keys before migrating. The rewrap command preserves the existing data key.

## Provision or migrate a tenant

Provision a random KEK through your secret manager as `CONTEXTPLAY_SANDBOX_KEK_V1`. For a new tenant, initialize an envelope in a private directory:

```sh
.venv/bin/python scripts/team_keys.py init \
  --tenant sandbox --project studio --region us-east \
  --key-id sandbox_v1 --key-env CONTEXTPLAY_SANDBOX_KEK_V1 \
  --output private/sandbox-v1.json
```

For an existing tenant, add `--import-key-env CONTEXTPLAY_SANDBOX_KEY` to the same command, with the existing DEK available in that environment variable. This preserves the ability to read existing ciphertext. The command verifies that the file decrypts and publishes it with mode 0600. It refuses an existing output path. Its success response contains `sha256`, `key_id` and `epoch`.

Use the returned values to replace that tenant's `key_env` with the envelope pin in the team YAML. The path is relative to the team YAML. Keep the rest of the team settings and tenant membership in place.

```yaml
region: us-east
tenants:
  - name: sandbox
    envelope:
      path: private/sandbox-v1.json
      key_env: CONTEXTPLAY_SANDBOX_KEK_V1
      key_id: sandbox_v1
      epoch: 1
      sha256: "REPLACE_WITH_RETURNED_SHA256"
```

The API and workers load the same operator pin at startup. Verify both can read existing encrypted artifacts and continue queued work before retiring the legacy DEK environment variable.

## Rotate the wrapping key

Provision a fresh KEK and take the previous SHA-256 from the trusted team configuration. Rewrap the current DEK with the new KEK and a distinct key ID:

```sh
.venv/bin/python scripts/team_keys.py rewrap \
  --input private/sandbox-v1.json --sha256 "$PREVIOUS_ENVELOPE_SHA256" \
  --key-env CONTEXTPLAY_SANDBOX_KEK_V1 \
  --new-key-id sandbox_v2 --new-key-env CONTEXTPLAY_SANDBOX_KEK_V2 \
  --output private/sandbox-v2.json
```

The command increments the epoch by one, preserves the DEK and verifies readback under the new KEK. Update the configured `path`, `key_env`, `key_id`, `epoch` and `sha256` together. Restart API and worker processes with the updated configuration. The registry records the accepted key version and guards against reuse of old key IDs and KEKs. Verify reads and queued work under the new pin before retiring the old envelope and its KEK according to local retention policy.

For [team recovery](operations.md#backup-and-recovery-drill), provide the current team YAML and current KEK through the recovery environment. Use a dedicated PostgreSQL database per enveloped project. Each tenant stanza supplies that tenant's key for the project being recovered. Keep the current configuration, digest and KEK outside database and object backups.

A pre-rotation snapshot remains decryptable because the DEK is unchanged. [Governed recovery](governance-recovery.md) also requires an exact match to the latest continuity checkpoint. Take a fresh snapshot and checkpoint after rotating the governed key binding. Restore still requires the independently anchored current deletion checkpoint and its digest. Keep application credential variable names distinct from PostgreSQL client and host settings such as `PGPASSWORD` or `PATH`. The recovery tools pass only supported libpq connection variables and host settings to their PostgreSQL subprocesses. Rewrapping is KEK rotation. If the DEK itself was exposed, continuing under a new KEK leaves that exposure in place.

## Envelope file format

A format-1 envelope is a UTF-8 JSON object of at most 4096 bytes, with the exact fields `format`, `tenant`, `project`, `region`, `key_id`, `epoch` and `wrapped_key`. The key ID contains 1–64 ASCII letters, digits, hyphens or underscores. The epoch is an integer from 1 through 9007199254740991. The wrapped key field is padded standard Base64 of the 12-byte random nonce, 32-byte encrypted DEK and 16-byte AES-256-GCM authentication tag. The authenticated data is the compact UTF-8 JSON array `["contextplay.team-key.v1",tenant,project,region,key_id,epoch]`.

Run `.venv/bin/python tests/team-keys.py` to check the operator file protocol, rejected pin and key mismatches, and a disposable backup scrub across rewrap.

# Verify governance decision checkpoints offline

An operator can verify a complete registered workflow decision history against
an independently provisioned Ed25519 public key. The verifier checks the
response scope, checkpoint signature, decision count and ordered digest
chain. Supply a previously verified checkpoint to detect a rollback or
divergent history relative to that checkpoint.

Save the complete authenticated `GET /v1/projects/studio/platform/workflows/research/decisions`
response to `decisions.json`. Provision the standard Base64-encoded public key
in `CONTEXTPLAY_GOVERNANCE_VERIFY_KEY` from your trusted release-signing
configuration. Keep this key independent of the response being checked.

```bash
.venv/bin/python scripts/verify_governance.py decisions.json \
  --tenant sandbox --project studio --workflow research \
  --key-env CONTEXTPLAY_GOVERNANCE_VERIFY_KEY \
  > verified-checkpoint.json
```

After successful verification, archive the signed checkpoint in storage
independent of the application database. On future checks, use the
independently archived checkpoint as the prior anchor and write output to a
different file.

```bash
.venv/bin/python scripts/verify_governance.py next-decisions.json \
  --tenant sandbox --project studio --workflow research \
  --key-env CONTEXTPLAY_GOVERNANCE_VERIFY_KEY \
  --previous verified-checkpoint.json \
  > next-verified-checkpoint.json
```

Replace the archived checkpoint after verifying the command exited
successfully. The command writes one signed checkpoint to standard output
on success and an error to standard error on failure. The first check
authenticates the presented history with the trusted key. Detecting earlier
history loss requires an independently retained checkpoint.

The prior and current checkpoint must verify with the same key. For a signing
key rotation, archive the last verified checkpoint under the old key. Verify
the full response with the new trusted key and compare the decision at the
archived checkpoint's signed count with its signed head digest before adopting
the new anchor. For a prior count of zero there is no earlier decision digest.
Retain both public keys with their archival records.

Run the synthetic verification regression checks with
`.venv/bin/python tests/verify-governance.py`.

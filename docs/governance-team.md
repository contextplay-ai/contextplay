# Team release authorities

Enable registered release governance in the trusted team settings and enable
`platform.rollout.enabled` in the project configuration. The Slides Studio
release API keeps its existing approval contract.

```yaml
governance:
  enabled: true
  followup_seconds: 86400
  exception_seconds: 0
  epoch: 1
```

The follow-up window is in seconds, from 1 through 604800. Governance is off
until enabled by the operator. Enabling governance persists a scope binding
for each configured tenant and project in PostgreSQL.

| Duty | Required team roles and assignments |
|---|---|
| Project review | `reviewer` and `payload` |
| Publish | `publisher` |
| Review a shared binding | `binding_owner`, `payload` and its exact `workflow/agent/call` in `owns_bindings` |
| Review source and data changes | `data_owner` and `payload` |
| Review security and isolation | `security_reviewer` and `payload` |
| Review service impact | `service_owner` and `payload` |
| Emergency revocation | `on_call` and `publisher` |
| Request a governance exception | `replay` and `payload` |

Use separate human actors where the release decision requires independent
duties. In federated deployments only active human principals qualify. A
federated signoff, follow-up or exception action requires current human step-up. Static operators
assign each authority to a human using a separately provisioned credential.
An invalid federation trust file or a trust file without active keys yields
an empty roster. Source grants apply to each registered workflow when configured.
An authorized on-call publisher can revoke even after a source grant is withdrawn.

Set `exception_seconds` to a positive maximum lifetime to allow bounded
exceptions. It defaults to zero and accepts up to 86400 seconds.

## Change the authority policy

An enabled scope has a persistent policy digest and epoch in
`cp_governance_scopes`. The digest includes the effective actor assignments,
rollout and evaluation policies, review and exception timing, federation
assurance settings, catalog IDs and configured manifest digests, and worker
admission references. The binding includes digests of the normalized absolute
paths for the catalog, worker references, grants and federation trust. Grant
and identity revocation contents are read live. Mount these sources at the
same paths for every replica. A mount change requires an epoch rotation.

To change the configured policy, obtain each current digest through the
trusted database operator, increase the epoch and set `replaces` in the
governance block to a map from each existing tenant name to its current digest.
Restart the API and workers with the replacement settings. Startup installs
the new pin and writes a corresponding row in `cp_governance_history` in
the same transaction. Requests executing against an older policy fail the
binding check. Governance cannot be disabled by removing the YAML block after
activation. Stop all binaries built before governance support before enabling it.

Queued registered jobs bind to the authority in effect at admission. After
enabling governance or rotating its epoch, submit affected jobs again under the
current policy. An older worker cannot claim more work or renew a registered
job lease across the change. The current worker rejects registered jobs whose
recorded policy differs. Slides jobs retain their existing allowance format.

Back up the current governance binding and the audit history with the project
database. Keep the latest trusted per-scope epoch and digest independently
and verify them before opening a restored database to traffic. Restoring an
older PostgreSQL snapshot can restore an older set of authorization records.

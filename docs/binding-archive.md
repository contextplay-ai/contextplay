# Archive a prompt binding

Archiving permanently closes a canonical agent and call to new adoption in one registered workflow. Use it to retire a prompt while continuing to serve stable versions. When the goal is to stop serving an unsafe release, use [emergency revocation](governance.md) instead. Archiving preserves stored content, including history and private proposal reasons. Use the separate erasure procedure for sensitive data.

## Enable the capability

The feature is off by default. For a fresh disposable team with governance, source grants, operator catalog and [independent assignments](governance-team.md), use the following block in the team YAML.

```yaml
governance:
  enabled: true
  binding_archives: true  # Permanent for each enrolled project and tenant
  epoch: 1               # First enrollment only
```

On an existing governed installation, take a current backup and independent checkpoint. Record current tenant digests, stop old writers and workers, then upgrade every API, worker and recovery tool. Keep the existing settings, enable the capability, increase the epoch and supply [the replacement map](governance-team.md#change-the-authority-policy). Start with the same policy on all nodes and confirm the enrolled digests before routing traffic. Take a new backup and checkpoint. Reissue plans and resubmit affected jobs under current authority. A binary or epoch change may invalidate runtime pins. Drain old leases before the upgrade.

PostgreSQL records the archive-aware policy digest alongside the ordinary governance digest. Enrollment is one way, including before the first archive. An older process using the former policy loses write and claim authority. The database rejects a legacy replacement that changes only the ordinary digest. Future approved policy rotations must keep the capability enabled. The recovery checkpoint covers the enrollment marker when present. Keep the current independent checkpoint outside the backup volume and use it for restore checks.

## Review one call

1. Open **Versions → Binding directory** as a payload-authorized editor. Check the canonical call, generation and every public name. Finish any rename window. Check for an active canary that differs at this call and plan to withdraw it before approval.
2. Select **Propose a binding archive**. Use the active public name. Explain the reason without pasting prompts or personal data.
3. The assigned owner and an independent reviewer each inspect the proposal and its digest. The author cannot fill either seat. Each decision is bound to the same generation, catalog and authority. The second approval takes effect immediately. Rejection closes the proposal.
4. Refresh the directory. Check the new generation and archive record. A previously retired label stays retired. A direct request for any associated name or the canonical prompt now returns HTTP 410 with `BINDING_ARCHIVED`.

For API clients, submit the following body to `POST binding-archives` under the workflow. Substitute the inspected name and generation.

```json
{"name":"source_review/review","reason":"The original review rubric has been withdrawn.","expected_generation":1}
```

Use `contextplay platform submit research binding-archives proposal.json` with the team URL and editor credential. Each approver submits a [binding decision](bindings.md) with a separate credential. Inspect proposal history through `GET binding-archives` or append the proposal ID. Reuse an idempotency key only to retry an identical write. The signed decision log and public directory omit free-text reasons.

## Check operating behavior

Archive approval within an existing epoch leaves environment generations and existing runtime leases unchanged. Stable workflow execution remains available. Fresh canary cohorts whose candidate changes the archived call are refused. Roll back that canary to the incumbent. Promotion is also refused. Unexpired matching pins can still report observations under normal authorization. A generation-zero custom environment can no longer issue new leases. Emergency revocation there requires an existing live default pin and leaves the environment blocked. See [execution and adoption rules](binding-execution.md).

Archive decisions do not trigger removal of revisions. Collection after retention, rollback and in-flight references expire remains separate work. Preserve the archive record permanently so no associated name can be recycled.

## Verify locally

After building the service and SDKs, run the following with the PostgreSQL utilities and Chromium available. The test creates temporary team accounts and a local database.

```sh
CONTEXTPLAY_ARCHIVE_BROWSER=1 node tests/bindings.mjs target/debug/contextplay --archives
```

Set `CONTEXTPLAY_PREARCHIVE_BINARY` to a trusted prior executable for a mixed-version test. Without it, the test runs a second copy with the earlier policy and checks a legacy SQL update separately.

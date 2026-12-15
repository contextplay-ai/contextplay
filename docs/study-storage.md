# Queued study recovery

In the team deployment, registered `experiments` and `optimize` jobs can reuse completed synthetic evaluation pages after a worker dies. PostgreSQL stores the zero-based cursor alongside the job and seals each validated worker page with the tenant key. The authenticated scope includes the project, submitting actor, workflow, job, page identity and operator paging settings. A page and the authenticated cursor advance together on a separate database transaction, conditioned on the current unexpired lease and live source grant. Recovery opens each page against the freshly derived study identity before using its evidence.

Read `GET /v1/projects/{project}/jobs/{id}` with the existing team access and source grants. For studies, `study_pages` counts committed pages and `reused_pages` counts pages loaded by the latest attempt. A new attempt resets the reuse count. The counters contain no trial measurements, outputs, page digests or holdout scores.

`platform.study_checkpoint_bytes` bounds the encrypted page bodies plus the current cursor envelope per job. A missing page, a failed authentication, incompatible paging settings or an invalid cursor fails the attempt. An exceeded byte budget fails the study. An expired fence or withdrawn grant blocks further progress, and the reserved execution budget continues to follow queue admission and reconciliation policy. A page interrupted before commit can be repeated by the next attempt. Provider-metered studies stay under the provider ledger and receive no page journal.

Terminal success, failure and cancellation delete page ciphertext atomically with the job transition and retain numeric progress. Workflow erasure deletes associated jobs and cascades to their pages. Use the existing encrypted database backup and erasure recovery procedure for retained backups. Recovery relies on PostgreSQL durability for the job and its pages. Coordinated rollback of both the job cursor and its pages to an earlier database snapshot requires an independent witness to detect.

## Execution and recovery boundaries

```text
Admit the whole study under its trial and call limits
  -> generate a page of paired inputs in deterministic order
  -> open and verify a matching saved page, or run and verify a fresh page
  -> commit the new encrypted page and cursor under the active job lease
  -> score pairs, then repeat until this split is complete
  -> shortlist on development, optionally select, then freeze one winner
  -> check holdout availability before fetching any holdout pages
  -> commit the result, receipt and holdout use together and erase page bodies
```

The last dimension changes fastest. A page contains up to `platform.study_page_pairs` pairs (1–32, default 32) in variant, case and repeat order. The transport size limit can shorten a page. A pair that needs two worker batches still forms one recovery unit. Page boundaries never cross a dataset split. The engine computes the full grid size before worker dispatch and generates inputs by index. It retains the configured datasets, rankings and report details in memory, so keep the trial and inference caps sized for the machine. The indexing test reads the last of 16,777,216 possible combinations directly. It runs no such workload.

The scheduler leases one study at a time to a worker. Pages are sequential within that lease. On process loss the next attempt uses the original study ID and arm order. It replays scoring from the beginning, including the current holdout budget check. Each page identity covers the prior reports, split, ordered variants and generated worker inputs. The worker and policy fingerprints, workflow, baseline, actor and original request are part of the chain. Rust checks recovered reports against the same preview and execution rules as new replies. An interrupted study publishes no partial experiment. A saved receipt answers an identical request without a second holdout use.

Use matching server and worker builds. Drain older workers before switching versions. Recreate previews and collect fresh evidence for release decisions after the planner or evaluator fingerprints change. Upgrading never promotes a version. Source withdrawal prevents further protected use. Cancellation is cooperative at page boundaries and the final write requires a live matching lease. The configured worker deadline still applies.

## Storage limits and failures

The default checkpoint cap is 67,108,864 bytes per job. Set `platform.study_checkpoint_bytes` from 1 to 2,147,483,647. The service bounds each journal operation by the remaining runtime and one third of the lease duration. Terminal cleanup uses one third of the lease or the configured worker timeout, whichever is smaller. Client and database timeouts bound waits on the checkpoint table. A blocked cleanup rolls back the job transition so operators can resolve contention and retry cancellation or allow lease recovery. Other job types skip the page table.

| Outcome | Operator response |
| --- | --- |
| `INVALID_STUDY_CHECKPOINT` | Check for a missing or altered page, policy drift, a changed build or an incorrect key. Investigate before starting another study. |
| `STUDY_CHECKPOINT_LIMIT` | Reduce the study size or review the encrypted storage budget before submitting a new job. |
| `STORAGE_ERROR` | Check database health and locks. Re-read job state before retrying. |
| `SOURCE_DENIED` or `LEASE_LOST` | Verify the current grant or active attempt. An obsolete attempt cannot publish. |

A retry reconciles the successful attempt to the logical study count, including reused pages. An interrupted attempt retains its full queue reservation for the rolling window. These counts describe queue admission. They are separate from [provider accounting](dispatch.md). There is no parallel execution of partitions within a single job, independent regional witness for study pages, or guarantee of exactly one execution of an interrupted page.

See the [PostgreSQL reproduction](study-tests.md). Run `cargo test --locked --test study_journal` to interrupt the transaction after the last holdout page, change a decrypted preview and verify rejection, then restore it and check that a one-use holdout commits exactly once. Run `cargo test --locked --lib evaluation::pages` to check ordering, invalid axes and overflow.

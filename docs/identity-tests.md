# Team federation acceptance test

From the repository root, run the synthetic federation suite with Node 24 or newer and PostgreSQL 15 or newer. Put `initdb`, `pg_ctl` and `psql` on `PATH` and use an unprivileged account. The suite starts its own PostgreSQL cluster on a private Unix socket and binds the API to loopback. It generates throwaway Ed25519 keys and uses the offline Slides Studio and Research fixtures.

```sh
uv sync --locked
cargo build --locked
node tests/identity.mjs
```

The test covers these paths.

- Valid signed access tokens and rejection for the wrong key, issuer, audience, organization, subject, client, project, scope or validity window. Operator changes to the trust file take effect without a restart. The public login configuration exposes the browser registration, and the browser session route accepts a current human token for that client.
- Two organizations use the same project slug, identity subject and local actor name. Both can reuse the same idempotency key independently. Foreign job reads, event subscriptions and cancellation fail. The test copies encrypted data between the disposable tenants' object files, job results and receipts and checks that each access fails and writes a scoped denial audit entry. A persisted tenant cannot reopen under a different organization, even with a different roster.
- A viewer can read metadata, and a workload identity can resolve a runtime pin. Sensitive operations require recent human authentication. Slides evaluation can run before a revision is saved. Approval becomes available to an independent reviewer after saving, and the draft author, revision author and evaluator remain ineligible. Withdrawing the reviewer blocks the existing staging approval from authorizing promotion.
- Original authors and contributors of identical Slides drafts remain ineligible to review after someone clones the draft and saves the clone. The original author also remains ineligible if the evaluator uses the draft ID and another actor saves using the resulting revision. The regression uses separate passing variants and leaves staging empty for both.
- Research evaluates a candidate on an independent holdout under a separate evaluator. Candidate and experiment authors cannot review that evidence. An independent reviewer and a publisher with recent authentication authorize staging and a synthetic canary. Offboarding the reviewer or withdrawing their Research source grant blocks new staging leases and promotion and sends fresh canary resolutions to stable. Existing staging and canary leases keep their prior expiry and candidate. The test verifies that stable production does not advance.
- An offboarded or expired submitter cannot run queued work. A database barrier pauses a worker before its final receipt write. Revocation then closes an open event stream while the job is still running and prevents the worker from committing the result, snapshot pointer or success receipt. Request retries recheck authorization before returning a cached response.
- A malformed or unavailable trust file denies authenticated access. Missing source policy denies protected reads. Denial audit entries retain local scope, actor and a bounded decision code.

This suite exercises the team API, database and worker. Browser redirect, authorization-code exchange and PKCE use a separate browser test. Production identity-provider configuration, managed workload credentials and multi-host timing require deployment verification.

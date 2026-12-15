# Generic platform API

The generic API registers a declarative workflow, preserves its exact manifest, and applies experimental context versions independently of the execution scope. The browser, CLI, and authenticated team service consume the same resource contract under `/v1/projects/{project}/platform`. The route examples below use the local `studio` project. The slide tutorial remains available through the original studio endpoints.

For detached revisions, see [the scan and collection contract](revision-collection.md) and [team access and recovery](team-retention.md). Collection is disabled by default.

## Start with a registered workflow

Start the local service using the repository setup instructions. Define a catalog entry in `config.yaml` to load an operator-managed YAML workflow automatically. The default catalog includes `research`, a synthetic graph with a join and multiple model calls per agent.

```bash
curl -s http://127.0.0.1:8417/v1/projects/studio/platform/workflows/research
```

The result contains `id`, `name`, `manifest`, `default_version`, and `discovery`. Discovery includes the entry JSON Schema, ordered agent calls, dependencies, model profiles, editable dimensions, and the canonical manifest digest. The default branch is `main` at generation 1. An explicit registration accepts `POST /workflows` with `{ "id": "...", "name": "...", "manifest": { ... }, "context": {} }`. The registered ID must match the manifest's ID. The worker accepts validated JSON declarations and never loads code or paths from an HTTP body. Operator catalog definitions are copied to the registry before first use. A changed manifest needs a new workflow ID. Context versions within that workflow share the immutable definition.

Each `POST` requires `Content-Type: application/json` and `Idempotency-Key`. A successful retry with the same actor, key, route, and canonical request returns the persisted response. Reusing that key for a different request returns `CONFLICT`. The operation and its receipt commit together. The team service also verifies permissions, tenancy and signed runtime pins. Every project-scoped request resolves resources inside the caller's service scope.

```mermaid
flowchart LR
    Manifest[Registered manifest] --> Version[Immutable context version]
    Version --> Plan[Scope preview]
    Plan --> Run[Paired execution]
    Version --> Matrix[Dataset matrix]
    Matrix --> Selection[Selection frontier]
    Selection --> Holdout[Independent holdout]
    Holdout --> Review[Environment review]
    Review --> Stage[Staging]
    Stage --> Canary[Canary allocation]
    Canary --> Release[Stable version]
    Release --> Rollback[New rollback generation]
```

All resource paths in the following sections start at `/workflows/{id}`.

## Version, compare, and run

See the [browser walkthrough](platform-workbench.md) and [terminal examples](platform-cli.md) for full journeys. ContextPlay resolves references in the optional top-level manifest `fragments` map before hashing and validating a workflow. Use `{"$include":"fragment_name"}` as an entire value inside a context. Read the resulting dependency and consumer records in `lock.fragments`. Git imports expose a source identifier in `origin`.

On history collections, request `?limit=25` for newest-first pagination. Use `?limit=25&cursor=LAST_ID` for the next page, using the preceding `next_cursor` verbatim with URL encoding. A null cursor indicates the end. A cursor belongs to one collection and existing project records only. The limit ranges from 1 to 100. Requests without pagination return the full collection.

| Method and path | Body and result |
| --- | --- |
| `POST /branches` | `name` and a starting `version`. Returns a branch head with generation 1. |
| `POST /merge` | Three-way merge with `branch`, `expected_generation`, `base`, `source` and explicit boolean `preview`. Conflicts name the changed dimensions. |
| `POST /observations` | Submit a batch of bounded metadata events. [Observation contracts](integrations.md) describe correlation and the resulting `GET /graphs/{run_id}` projection. |
| `POST /versions` | The full sparse override map in `context`, an optional `parent_version`, and optional `branch` plus `expected_generation`. Returns an immutable version. The optional branch head moves in the same transaction. |
| `POST /diff` | `before`, `after`, and optional `resource` (`versions` or `runs`). Returns `changes` with JSON Pointer paths and add, remove or replace operations. |
| `POST /plans` | `candidate`, `input`, `scope`, optional `baseline`, `target`, `call`, `visit`, `boundary_run` or `direct_upstream`, and `max_calls`. Returns a time-limited immutable preview with the Rust scope decision, model-call allowance, payload and build digests, `plan_digest`, and context changes. |
| `POST /runs` | `plan` ID and optional `expected_plan_digest` from the reviewed preview (`digest` alias). Returns the plan digest, per-arm output, request and origin details, trace, metrics, effects, counts, and the structural diff. |
| `GET /{resource}`, `GET /{resource}/{id}` | Lists or reads versions, branches, plans, runs, datasets, experiments, reviews, environments or audit entries. Collections return `items` in newest-first insertion order. |

Each context map is keyed by agent, call, and editable dimension. Omitted dimensions inherit the declared context. An override replaces the selected dimension as a whole. The version record also exposes `effective_context` for inspection and comparisons.

```json
{
  "branch": "main",
  "expected_generation": 1,
  "context": {
    "analysis": {
      "analyze": {
        "system_prompt": "Assess the evidence and give a concise rationale."
      }
    }
  }
}
```

With a candidate version ID and the default version ID from discovery, preview a full comparison.

```bash
BASE=http://127.0.0.1:8417/v1/projects/studio/platform/workflows/research
curl -s "$BASE/plans" -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: preview-analysis-v1' \
  -d '{"candidate":"CANDIDATE_ID","baseline":"BASE_VERSION_ID","scope":"workflow","input":{"query":"battery storage"},"max_calls":16}'
```

Submit the result's `id` and `plan_digest` to `POST /runs` as `{"plan":"PLAN_ID","expected_plan_digest":"PLAN_DIGEST"}`. The browser forwards both, including for queued execution. The CLI accepts `platform run WORKFLOW PLAN_ID --expected-plan-digest PLAN_DIGEST`. The server verifies the stored digest even when the caller supplies only the plan ID. The supplied paired workflow reserves sixteen model calls. Omit `baseline` to run just the candidate. Use an isolated prompt run on `research/gather` with `"scope":"prompt","target":"research","call":"gather"` and the same direct input. Use `scope: agent` for every selected agent call or `scope: downstream` for the target and descendants. For isolated scopes that depend on upstream results, pass `boundary_run` referencing a previous completed workflow run of the same entry, or specify approved values in a context's `upstream` dimension. Later internal prompt calls and visits may also need verified prior call inputs. Changed upstream context, mismatched entry data, or incomplete captured inputs block replay. The plan fixes both version IDs and the source boundary. The server rechecks the digest, expiry, plan lifetime, immutable input and context identities, worker, workflow and policy before dispatch. Refresh a preview after `STALE_PLAN` (HTTP 409), including for previews created before the digest format or queued work that expires before execution. Operators control preview lifetime with `platform.plan_ttl_seconds` (900 by default). The run report rejects a successful worker reply that contradicts the approved call scope, known previewed requests or staged-effects boundary. No run changes an environment.

`candidate.output` contains the workflow result. Its `calls` expose request, per-message provenance, model response, usage and observed model identity. The `first_divergence` when present identifies the earliest changed call. Run failures preserve successful paired arms and identify failed ones. `call_count_complete: false` means a rejected arm may have consumed calls outside the reported count. A timed-out worker has no complete report. Only successful full-workflow results may be reused as boundaries. Declared write actions produce staged effects without external writes. Local experimental Ollama requests require operator enablement and a trusted catalog workflow. Team execution stays offline.

## Versioned datasets and bounded optimization

Create a dataset with `POST /datasets`. Each case includes an `id`, `input`, optional `group`, and assertions against the output. Save a case from a previously completed full run by supplying `run` in place of `input`. A case can contain `equals` (exact JSON equality), `contains` (substring), `exists` (boolean presence), or `excludes` (a forbidden substring) assertions. A forbidden substring is a hard failure even when a candidate meets an average quality threshold. `excludes` expects the target pointer to resolve to a string. The empty JSON Pointer `""` selects the entire result. A revised input or assertion produces an immutable dataset version.

```json
{
  "name": "research-development",
  "split": "development",
  "cases": [{
    "id": "dev-battery",
    "group": "storage",
    "input": {"query":"battery storage"},
    "checks": [{"path":"/report","contains":"battery storage"}]
  }]
}
```

The `selection` split supports an independent shortlist. A `holdout` split is only evaluated after candidate selection. Dataset versions in different splits cannot share input digests, case IDs, or grouping keys. Holdout responses expose dataset identity and case counts. Inputs, labels, and holdout trial outputs stay in the private store.

Use `POST /experiments` or `POST /optimize`. Both build a bounded Cartesian product, run matching baseline and candidate cases, and persist per-case paired scores, deltas and failures. The engine reserves the whole matrix, repeated arms, all potential selection arms, and the paired holdout within the configured limits before starting. Each development, selection and holdout arm returns compact preview digests alongside its execution evidence in the same worker batch. Contradictions fail the affected arm before scoring and prevent that arm from qualifying for release evidence. The service reconciles token totals with per-call input and output usage, checks configured budgets, and rejects invalid timings or billed costs for the current offline and loopback profiles. Offline usage is independently recomputed from canonical request and response bytes. Quality comes from the case assertions. An unlabeled case has no quality score. A study with a quality objective needs a complete score for every case to rank a candidate. Prompt matrices accept an optional one-based `visit` and report it with the experiment. Later visits need the case to reference a completed workflow run. [Workflow experiment coverage](campaign.md#workflow-experiment-coverage).

The evaluator generates paired inputs by index in pages of up to `platform.study_page_pairs` pairs. Only the authenticated offline queue persists pages across attempts. Follow the [study recovery guide](study-storage.md) for progress fields, policy changes and the encrypted byte limit. Synchronous calls use the same ordering and verification without durable pages.

```json
{
  "baseline": "BASE_VERSION_ID",
  "dataset": "DEVELOPMENT_DATASET_ID",
  "selection": "OPTIONAL_SELECTION_DATASET_ID",
  "holdout": "OPTIONAL_HOLDOUT_DATASET_ID",
  "scope": "workflow",
  "repeats": 2,
  "max_calls": 320,
  "dimensions": [
    {"path":"/analysis/analyze/system_prompt","values":["Assess carefully.","Assess concisely."]},
    {"path":"/analysis/analyze/model","values":[{"id":"offline"},{"id":"compact"}]}
  ],
  "objectives": [
    {"metric":"quality","direction":"maximize","threshold":1.0},
    {"metric":"tokens","direction":"minimize"}
  ]
}
```

Pass only the dataset and selection/holdout IDs that exist. Supported objectives are `quality`, `latency_ms`, `tokens`, and `cost_usd`; each objective may have a directional threshold. Quality is the mean proportion of successful assertions, when available. A candidate is eligible when its paired trials complete and all objective thresholds pass. With a separate selection set, the engine evaluates the development Pareto frontier on that set and reranks its survivors. Objectives, in request order, deterministically break tradeoffs among Pareto candidates. Failure to measure a requested metric makes that candidate ineligible. Uncertainty is a normal approximation on per-case paired means where multiple cases contribute. Grouped results report deltas and metric case counts for development and selection data.

The response includes `variants`, `pareto`, `winner`, `winner_version`, summarized `holdout`, and optional `evidence`. The frozen winner runs once against the holdout for each configured repeat, paired with the baseline. Isolated dataset trials can recreate a case's trusted saved workflow boundary, or take an explicitly approved `direct_upstream` input map. A release evidence claim requires an offline full-workflow run, completed pairs on the independent holdout, satisfied objective thresholds, and passing the configured release-quality gates. The baseline and candidate both need empty effective upstream substitutions and the original registered tool declarations and output schemas. A contract-changing variant remains available for experimentation and reports `release_contract_valid: false`. The result binds baseline and candidate, manifest digest, dataset versions, policy and grader, aggregate metrics and expiry. A failing holdout leaves the original winner visible with no approval-ready evidence.

### Release-quality evidence

The `platform.evaluation` configuration controls the search's allowed edit paths and release evidence requirements. Its values participate in the release policy digest. Changes invalidate prior approvals.

| Setting | Effect |
| --- | --- |
| `max_edit_dimensions` and `allowed_edit_paths` | Limit admissible dimensions before any worker call. Allowlist entries are three-part JSON Pointers such as `/*/*/system_prompt`. An entire segment can be `*`. An empty list allows every valid dimension. |
| `min_independent_groups` | Counts distinct explicit `group` identifiers in the holdout. An unlabeled dataset contributes one unverified group for the one-case tutorial default. Use application-owned identifiers that represent independent units such as customers or conversations. |
| `min_holdout_quality` | Sets the minimum aggregate assertion quality. Failure of a forbidden assertion always rejects that candidate. |
| `required_slices` | Maps each required case `slice` to `min_cases` and `min_quality`. Counts and quality are computed per distinct case, so repeating a case does not satisfy a rare-slice floor. |
| `require_temporal_order` | Requires every case to carry `observed_at` as a Unix timestamp in seconds. The last development case must precede the first selection case, and the last selection case must precede the first holdout case. Without selection, development must precede holdout. |
| `max_holdout_uses_per_case` | Caps committed holdout evaluations for each canonical case input. Renaming the dataset or changing case IDs/labels leaves the count intact. Zero allows unlimited reuse for the tutorial. |

The release report returns `release_decision.status` as `eligible`, `review_required`, or `rejected`, with reason codes. Insufficient groups or slices, inadequate labels, and an unverified timeline leave the final holdout unopened. An exhausted usage cap or incomplete holdout trials also require human review. A presence check that only asserts something exists does not provide a release label. A failed measured threshold or forbidden assertion rejects the release. Human review can choose a revised dataset or candidate and generate fresh evidence. It cannot convert an incomplete report into approval-ready evidence.

Holdout responses keep case IDs, inputs, expected values, trial outputs and individual slice scores private. The evaluator uses declared groups and timestamps, exact canonical input matching, and authored assertions. These enforce the configured split and detect exact reuse. They cannot identify paraphrases, independent lineage across separate projects, or inaccurate labeling. The local pilot performs no model-judged grading.

### Paired quality confidence

Every study records an arm-order seed and the `sha256-paired-order-v1` method. Each pair uses the low bit of the first 64 bits of a SHA-256 digest over the pairing digest, case ID and zero-based repeat. The pairing digest covers the method, study seed, immutable dataset ID and zero-based candidate index. The result remaps arm outcomes to their original roles. Development and selection trial details include which arm ran first. Holdout reports expose aggregate counts and statistics with case identities, group identities and order withheld.

`paired_quality` reports a one-sided 95% percentile confidence bound for candidate minus baseline assertion quality. The estimator gives each declared, independent source group equal weight. It averages complete paired repeats within a case, then averages the case differences within each group. The bootstrap resamples those group means with replacement 4,096 times using the report's deterministic seed and reports the lower fifth percentile. The effective independent count is the number of source groups. Repeating a case does not increase that count. The calculation resamples at most 1,024 source groups. The estimate describes the supplied source groups, and sparse or unrepresentative groups limit the result's usefulness.

Set `platform.evaluation.min_paired_quality_lower_bound` to a value from -1 to 1 to require the holdout lower bound to be **strictly greater** than the configured floor. The default `null` reports the statistics without adding a release gate. Set `min_paired_quality_groups` to the minimum independent count for a confidence estimate. Its default is 5. An incomplete paired case, missing label, missing group, or an out-of-range group count makes the bound unavailable and leaves explicit case and group counts. When a floor is configured, an unavailable or failing bound blocks release evidence. The release record binds the completed holdout report and the operator's policy. Reviews and transitions recheck the current floor before authorizing the evaluated candidate.

## Review and resolve a release

In [governed team mode](governance.md) additional requirements apply. Use the same workflow prefix for `POST /signoffs`, `/exceptions`, `/exception-decisions` and `/followups`. Read these collections, `/incidents` and `/decisions` with a payload viewer. Include the expected generation in every governed review and signoff. Supply the identical plan across all required signers and the final reviewer. Promotion requires a passing monitored canary. Rollback and revocation need an incident and recent health evidence.

Create an approval with `POST /reviews` using `{"experiment":"EXPERIMENT_ID","environment":"staging","decision":"approve","notes":"Reviewed the regression evidence."}`. Repeat for another destination environment. A rejection supersedes an earlier review for the same experiment and destination. Team review enforces separation from the experiment and candidate authors.

Use `POST /transitions` with the environment's `expected_generation`, starting from 0, and a new idempotency key per change.

| Action | Additional fields and checks |
| --- | --- |
| `stage` | `environment: staging`, `review`. Stages the exact reviewed candidate and evidence. |
| `canary` | Other destination environment, its own `review`, and `percent` between 1 and 99. Staging must reference the exact candidate and evidence. An expansion retains the candidate and increases the allocation. |
| `promote` | Destination and `review`. Promotion moves the stable version to the reviewed candidate. If a canary is active, its revision must match the candidate. |
| `rollback` | Destination, optional previously published `version`. Otherwise clears the current canary or restores the previous stable version. Rollback creates a higher generation and preserves earlier resolutions. |

An approval binds the current environment generation and comparison baseline. The same review can continue its own canary through expansion and promotion while valid. A transition at an old generation fails even when rollback restores the same version. Every transition commits with an audit event.

Use `POST /resolve` with `{"environment":"production","cohort_key":"stable-key"}` to pin an immutable release for a new run. The response includes workflow digest, generation, version, context, and whether canary applied. Cohorts are stable across allocation increases. Leave the cohort key absent to resolve the stable version. The authenticated service signs the resolution. Callers should carry the resolved snapshot through every nested call and retry.

## Monitor a canary and revoke a version

Enable `platform.rollout.enabled` in YAML to require concurrent control evidence before expanding an allocation or promoting it to the stable version. The policy sets per-arm minimum samples, maximum canary error rate, allowed latency and cost ratios relative to the control, and a minimum canary quality score. Review evidence binds the exact worker build, package metadata, and rollout policy. A changed worker or policy invalidates existing review evidence.

Each allocation creates a new record in `GET /rollouts`. Assign a stable `cohort_key` when requesting a run pin. A trusted runtime principal submits one final sample per pin to `POST /telemetry`.

```json
{
  "environment": "production",
  "generation": 1,
  "pin_id": "PIN_ID",
  "sample_id": "run-532",
  "cohort_key": "stable-key",
  "metrics": {
    "error": false,
    "latency_ms": 42.1,
    "cost_usd": 0.01,
    "quality": 0.95,
    "violation": false
  }
}
```

The service binds the sample to the exact version and cohort allocation in the resolved pin. Stale generations, expired pins, duplicate samples, or a mismatched cohort are rejected. A new allocation starts a fresh comparison window. A canary policy violation stops the allocation immediately. Other canary thresholds apply after both groups reach the configured minimum. A control policy violation blocks advancement. Automatic rollback clears canary allocation and publishes a fresh generation with the same stable version. The telemetry response gives current `state`, the aggregate `rollout`, and `stopped` to distinguish a committed rollback.

An authorized publisher can issue `POST /revoke` with `{"environment":"production","expected_generation":3,"version":"VERSION_ID","reason":"Incompatible release"}`. Revocation advances the generation, clears the canary, and selects the last compatible nonrevoked stable version when the active stable version is affected. If no compatible fallback exists, resolution fails closed. The immutable record is available under `GET /revocations`. Rechecking a cached or previously issued pin for that version fails with `VERSION_REVOKED`.

Resolution includes `pin_id`, `issued_at`, and `expires_at`. The signed lease lets consumers pin local context for the run. To check the lease against the authority again, use `POST /resolve` with the original `environment` and `cohort_key` plus the returned `pin_id`. Normal operational rollback preserves earlier, unexpired leases. Critical revocation applies to those leases immediately at the authority. An offline SDK can enforce a received revocation signal and its bounded lease expiry.

The local service stores reports in SQLite and executes bounded operations with a worker subprocess. The authenticated service provides scoped jobs, encrypted tenant storage, and signed attestations. Local databases should contain approved synthetic content.

## Preview and erase a workflow

Erasure removes a whole workflow and its descendant revisions, branches, plans, runs, captured observations, datasets and cases, experiments, approvals, release pins, telemetry and audit bodies. Access requires the team `eraser` role in addition to valid tenant authentication. A metadata-only tombstone remains in that tenant and project to record accountability and prevent recreation under the same workflow ID.

1. Submit `POST /erasure-plan` with `{}` and an idempotency key. Review the returned resource counts, fingerprint and expiration. The preview writes a metadata-only plan and changes no workflow assets.
2. Submit `POST /erase` from the same identity with a new idempotency key, the plan's `id` in `plan`, the exact workflow ID in `confirm`, and the preview's `fingerprint` in `expected_digest`. A changed asset, release pin, or team job inventory invalidates the confirmation. Request a fresh preview if the inventory changed.
3. Use `GET /tombstone` to confirm the erasure. Other workflow reads, cached receipts, and new submissions using the erased ID are fenced. Repeating the exact erase key returns the tombstone.

Team erasure removes scoped queued jobs and completed job bodies, deletes tracked response receipts, and replaces the encrypted active snapshot. In the pilot, historical unindexed response receipts are fenced before lookup. Independent backups, exported artifacts, client-side caches, and PostgreSQL/filesystem physical reclamation follow their own retention controls. An offline lease can remain usable until expiry if a client has not received the authority's invalidation. Case or run deletion without erasing its dependent workflow is unavailable.

## What changes invalidate a preview or allocation

Plans bind the registered workflow, worker and policy digests. Execution rechecks those identities and the current inference ceiling before invoking a provider. If a worker update makes a preview stale, create a fresh plan and inspect its costs. Scope and boundary selection still belong to the caller. A dataset case extracted from a full run carries its trusted boundary into prompt, agent and downstream studies.

The optimizer can test alternative tool definitions, output schemas and upstream replacements. Release evidence requires unchanged registered tool and output contracts and no substituted upstream values in either effective arm. The check includes inherited overrides.

A new staging pin needs the current staging review. A new canary assignment needs both the exact current staging approval and the current destination approval. Withdrawal of either makes new cohorts resolve the stable version. An existing lease remains valid until expiry or emergency revocation. A fresh approval permits restaging the same version at an advanced generation and preserves the prior rollback target. Stable production is independent of later staging experiments.

The [team service](team.md) offers a committed change feed, operational counters, role gates and signed authority responses.

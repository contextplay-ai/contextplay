-- PostgreSQL coordinates small projects. Immutable encrypted objects live on a shared volume.
CREATE TABLE IF NOT EXISTS cp_projects (
  scope text PRIMARY KEY, object_id text, generation bigint, revision text
);
-- An intent must commit before its writer creates a file. It deliberately has no
-- foreign key to the project row held by the independent publication transaction.
CREATE TABLE IF NOT EXISTS cp_snapshot_objects (
  object_id text PRIMARY KEY, scope text NOT NULL, has_scratch boolean NOT NULL,
  created timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS cp_snapshot_recovery ON cp_snapshot_objects(scope,created,object_id);
CREATE TABLE IF NOT EXISTS cp_requests (
  scope text REFERENCES cp_projects, actor text, request_key text, digest bytea NOT NULL,
  response bytea NOT NULL, PRIMARY KEY (scope,actor,request_key)
);
CREATE TABLE IF NOT EXISTS cp_reviews (
  scope text REFERENCES cp_projects, evidence text, revision text NOT NULL,
  generation bigint NOT NULL, author text NOT NULL, reviewer text, score jsonb NOT NULL,
  expires timestamptz NOT NULL, PRIMARY KEY (scope,evidence)
);
-- Authority observations commit independently while publication holds the project row.
CREATE TABLE IF NOT EXISTS cp_review_epochs (
  scope text NOT NULL, workflow text NOT NULL, roster_sha256 bytea NOT NULL,
  epoch text NOT NULL, PRIMARY KEY (scope,workflow)
);
ALTER TABLE cp_reviews ADD COLUMN IF NOT EXISTS review_epoch text;
CREATE TABLE IF NOT EXISTS cp_outbox (
  id bigserial PRIMARY KEY, scope text REFERENCES cp_projects, actor text NOT NULL,
  event text NOT NULL, generation bigint, revision text, created timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS cp_jobs (
  scope text REFERENCES cp_projects, id text, actor text NOT NULL, request bytea NOT NULL,
  state text NOT NULL DEFAULT 'queued', fence bigint NOT NULL DEFAULT 0, lease_until timestamptz,
  result bytea, created timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (scope,id)
);
CREATE INDEX IF NOT EXISTS cp_work ON cp_jobs(scope,created) WHERE state IN ('queued','running');
ALTER TABLE cp_jobs ADD COLUMN IF NOT EXISTS last_claimed timestamptz;
CREATE INDEX IF NOT EXISTS cp_fair ON cp_jobs(scope,last_claimed DESC);
CREATE TABLE IF NOT EXISTS cp_staging (
  scope text PRIMARY KEY REFERENCES cp_projects, evidence text NOT NULL, generation bigint NOT NULL,
  FOREIGN KEY (scope,evidence) REFERENCES cp_reviews(scope,evidence)
);

ALTER TABLE cp_requests ADD COLUMN IF NOT EXISTS platform_workflow text;
ALTER TABLE cp_jobs ADD COLUMN IF NOT EXISTS platform_workflow text;
CREATE INDEX IF NOT EXISTS cp_requests_workflow ON cp_requests(scope,platform_workflow) WHERE platform_workflow IS NOT NULL;
CREATE INDEX IF NOT EXISTS cp_jobs_workflow ON cp_jobs(scope,platform_workflow) WHERE platform_workflow IS NOT NULL;
CREATE TABLE IF NOT EXISTS cp_platform_tombstones (
  scope text REFERENCES cp_projects, workflow text, actor text NOT NULL,
  fingerprint text NOT NULL, created timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY(scope,workflow)
);
ALTER TABLE cp_outbox ADD COLUMN IF NOT EXISTS notice jsonb;
CREATE TABLE IF NOT EXISTS cp_counters (
  scope text REFERENCES cp_projects, metric text NOT NULL, label text NOT NULL DEFAULT '',
  total bigint NOT NULL DEFAULT 0, PRIMARY KEY(scope,metric,label)
);
CREATE INDEX IF NOT EXISTS cp_notice ON cp_outbox(scope,(notice->>'workflow'),id) WHERE notice IS NOT NULL;
CREATE TABLE IF NOT EXISTS cp_access (
  id bigserial PRIMARY KEY, scope text REFERENCES cp_projects, actor text NOT NULL,
  workflow text NOT NULL, kind text NOT NULL, created timestamptz NOT NULL DEFAULT now()
);

-- Bound work before dispatch. NULL identifies jobs submitted before this migration.
ALTER TABLE cp_jobs ADD COLUMN IF NOT EXISTS call_ceiling bigint;
ALTER TABLE cp_jobs ADD COLUMN IF NOT EXISTS batch boolean NOT NULL DEFAULT true;
-- An internal cursor for encrypted synthetic study results. NULL identifies non-study jobs.
ALTER TABLE cp_jobs ADD COLUMN IF NOT EXISTS study_pages bigint CHECK(study_pages>=0);
ALTER TABLE cp_jobs ADD COLUMN IF NOT EXISTS reused_pages bigint NOT NULL DEFAULT 0 CHECK(reused_pages>=0);
ALTER TABLE cp_jobs ADD COLUMN IF NOT EXISTS study_checkpoint_bytes bigint NOT NULL DEFAULT 0 CHECK(study_checkpoint_bytes>=0);
ALTER TABLE cp_jobs ADD COLUMN IF NOT EXISTS study_head bytea;
CREATE TABLE IF NOT EXISTS cp_study_pages (
  scope text, job_id text, page bigint CHECK(page>=0), checkpoint bytea NOT NULL,
  PRIMARY KEY(scope,job_id,page),
  FOREIGN KEY(scope,job_id) REFERENCES cp_jobs(scope,id) ON DELETE CASCADE
);
-- Shared lease counts include other cells even when their tenants are absent locally.
CREATE INDEX IF NOT EXISTS cp_live_leases ON cp_jobs(lease_until,scope) WHERE state='running';
-- Serialized worker startup is separate from the hot scheduler row.
CREATE TABLE IF NOT EXISTS cp_worker_policy (
  project text PRIMARY KEY, limits jsonb NOT NULL
);
-- Claim and renewal transactions hold this lock briefly, never across execution.
CREATE TABLE IF NOT EXISTS cp_queue_schedule (
  project text PRIMARY KEY, cursor_scope text NOT NULL DEFAULT '', credits jsonb NOT NULL DEFAULT '{}'
);
-- No input, actor, workflow, job identifier or model output in rate accounting.
CREATE TABLE IF NOT EXISTS cp_queue_charges (
  id text PRIMARY KEY, scope text NOT NULL, reserved bigint NOT NULL CHECK(reserved>0),
  actual bigint CHECK(actual>=0 AND actual<=reserved), created timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX IF NOT EXISTS cp_charge_window ON cp_queue_charges(scope,created);

CREATE TABLE IF NOT EXISTS cp_schema_migrations (
  revision text PRIMARY KEY, applied timestamptz NOT NULL DEFAULT now()
);

-- Federated subjects cannot take over the previous actor's receipts or approvals.
CREATE TABLE IF NOT EXISTS cp_federated_members (
  scope text REFERENCES cp_projects, actor text NOT NULL, project text NOT NULL,
  subject bytea NOT NULL, binding bytea NOT NULL,
  PRIMARY KEY(scope,actor), UNIQUE(project,subject)
);
ALTER TABLE cp_reviews ADD COLUMN IF NOT EXISTS federated boolean NOT NULL DEFAULT false;
-- Independent denial audits must not block on a running study's project row.
CREATE TABLE IF NOT EXISTS cp_denials (
  id bigserial PRIMARY KEY, scope text NOT NULL, actor text NOT NULL,
  action text NOT NULL, code text NOT NULL, created timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE IF NOT EXISTS cp_federated_organizations (
  scope text PRIMARY KEY REFERENCES cp_projects, project text NOT NULL,
  organization bytea NOT NULL, UNIQUE(project,organization)
);
CREATE TABLE IF NOT EXISTS cp_revision_creators (
  scope text REFERENCES cp_projects, revision text NOT NULL, creator text NOT NULL,
  PRIMARY KEY(scope,revision)
);
CREATE TABLE IF NOT EXISTS cp_draft_creators (
  scope text REFERENCES cp_projects, draft text NOT NULL, creator text NOT NULL,
  PRIMARY KEY(scope,draft)
);
ALTER TABLE cp_draft_creators ADD COLUMN IF NOT EXISTS revision text;
CREATE INDEX IF NOT EXISTS cp_draft_revisions ON cp_draft_creators(scope,revision);
ALTER TABLE cp_revision_creators ADD COLUMN IF NOT EXISTS drafters text[] NOT NULL DEFAULT '{}';

-- Key material never enters PostgreSQL. Retain bindings across offboarding.
CREATE TABLE IF NOT EXISTS cp_team_key_bindings (
  scope text PRIMARY KEY REFERENCES cp_projects, key_fingerprint bytea NOT NULL,
  region text, key_id text, epoch bigint, envelope_sha256 text, kek_fingerprint bytea,
  CHECK (num_nonnulls(region,key_id,epoch,envelope_sha256,kek_fingerprint) IN (0,5)),
  CHECK (epoch BETWEEN 1 AND 9007199254740991)
);
CREATE TABLE IF NOT EXISTS cp_team_key_history (
  scope text NOT NULL REFERENCES cp_projects, key_id text NOT NULL, epoch bigint NOT NULL,
  kek_fingerprint bytea NOT NULL, PRIMARY KEY(scope,key_id),
  UNIQUE(scope,epoch), UNIQUE(scope,kek_fingerprint)
);
CREATE TABLE IF NOT EXISTS cp_team_key_material (
  fingerprint bytea PRIMARY KEY, scope text NOT NULL, purpose text NOT NULL
);

-- Older releases duplicated the title recipe in the review index. Keep its
-- sole source of truth in the authenticated project snapshot.
UPDATE cp_reviews SET score=score-'bundle' WHERE score ? 'bundle';
DO $review_index$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid='cp_reviews'::regclass
                 AND conname='cp_review_metadata_only') THEN
    ALTER TABLE cp_reviews ADD CONSTRAINT cp_review_metadata_only CHECK (
      jsonb_typeof(score)='object' AND
      score - ARRAY['policy','dataset_digest','passed','cases','dataset_id'] = '{}'::jsonb
    );
  END IF;
END $review_index$;

-- An enabled scope retains its governance requirement through server restarts.
CREATE TABLE IF NOT EXISTS cp_governance_scopes (
  scope text PRIMARY KEY REFERENCES cp_projects, project text NOT NULL,
  epoch bigint NOT NULL CHECK (epoch BETWEEN 1 AND 9007199254740991),
  policy_sha256 text NOT NULL CHECK (policy_sha256 ~ '^[0-9a-f]{64}$')
);
-- A pre-archive process updates only policy_sha256. It cannot install an
-- archive-unaware replacement once the policy has opted into this capability.
ALTER TABLE cp_governance_scopes ADD COLUMN IF NOT EXISTS archive_policy_sha256 text
  CHECK (archive_policy_sha256 IS NULL OR archive_policy_sha256 = policy_sha256);
-- Collection-capable writers rotate both digests. Legacy writers cannot unpin this enrollment.
ALTER TABLE cp_governance_scopes ADD COLUMN IF NOT EXISTS retention_policy_sha256 text
  CHECK (retention_policy_sha256 IS NULL OR retention_policy_sha256 = policy_sha256);
CREATE TABLE IF NOT EXISTS cp_governance_history (
  scope text NOT NULL REFERENCES cp_governance_scopes,
  epoch bigint NOT NULL, previous_sha256 text, policy_sha256 text NOT NULL,
  changed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (scope,epoch)
);

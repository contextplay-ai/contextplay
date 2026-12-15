-- A null admission marks a legacy job or a job admitted with measurement disabled.
ALTER TABLE cp_jobs ADD COLUMN IF NOT EXISTS sli_admitted_at timestamptz;
ALTER TABLE cp_jobs ADD COLUMN IF NOT EXISTS first_claimed timestamptz;
ALTER TABLE cp_jobs ADD COLUMN IF NOT EXISTS sli_quota_last_seen timestamptz;
ALTER TABLE cp_jobs ADD COLUMN IF NOT EXISTS sli_quota_observations bigint NOT NULL DEFAULT 0;
ALTER TABLE cp_jobs ADD COLUMN IF NOT EXISTS sli_quota_episodes bigint NOT NULL DEFAULT 0;
ALTER TABLE cp_jobs ADD COLUMN IF NOT EXISTS sli_quota_observed_ms bigint NOT NULL DEFAULT 0;
CREATE INDEX IF NOT EXISTS cp_jobs_window_sli ON cp_jobs (scope, (coalesce(sli_admitted_at,created))) WHERE NOT batch;
CREATE INDEX IF NOT EXISTS cp_jobs_active_quota_sli ON cp_jobs (scope) WHERE sli_quota_last_seen IS NOT NULL;

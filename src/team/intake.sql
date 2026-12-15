-- Shared admission is fenced by the matching cp_projects row, including policy changes.
CREATE TABLE IF NOT EXISTS cp_intake_policies (
    scope text PRIMARY KEY REFERENCES cp_projects,
    epoch bigint NOT NULL CHECK (epoch BETWEEN 1 AND 9007199254740991),
    policy_sha256 text NOT NULL CHECK (policy_sha256 ~ '^[0-9a-f]{64}$'),
    batches_per_minute bigint NOT NULL CHECK (batches_per_minute > 0),
    events_per_minute bigint NOT NULL CHECK (events_per_minute > 0),
    bytes_per_minute bigint NOT NULL CHECK (bytes_per_minute > 0),
    snapshot_bytes bigint NOT NULL CHECK (snapshot_bytes > 0)
);
CREATE TABLE IF NOT EXISTS cp_intake_history (
    scope text NOT NULL REFERENCES cp_intake_policies,
    epoch bigint NOT NULL,
    previous_sha256 text CHECK (previous_sha256 ~ '^[0-9a-f]{64}$'),
    policy_sha256 text NOT NULL CHECK (policy_sha256 ~ '^[0-9a-f]{64}$'),
    changed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (scope,epoch)
);
-- One row per occupied second. Keep the trailing edge rounded up to prevent early refunds.
CREATE TABLE IF NOT EXISTS cp_intake_buckets (
    scope text NOT NULL REFERENCES cp_intake_policies,
    bucket_second bigint NOT NULL,
    batches bigint NOT NULL CHECK (batches > 0),
    events bigint NOT NULL CHECK (events >= 0),
    bytes bigint NOT NULL CHECK (bytes > 0),
    PRIMARY KEY (scope,bucket_second)
);

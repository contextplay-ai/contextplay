-- Optional operational measurements. Signals cannot change release state or leases.
CREATE TABLE IF NOT EXISTS cp_distribution_signals (
    scope text NOT NULL REFERENCES cp_projects,
    workflow text NOT NULL,
    environment text NOT NULL,
    region text NOT NULL,
    process bytea NOT NULL CHECK (octet_length(process) = 32),
    pin bytea NOT NULL CHECK (octet_length(pin) = 32),
    generation bigint NOT NULL CHECK (generation >= 0),
    issued_at bigint NOT NULL,
    observed_at timestamptz NOT NULL,
    PRIMARY KEY (scope, workflow, environment, process, pin)
);
CREATE INDEX IF NOT EXISTS cp_distribution_observed
    ON cp_distribution_signals (scope, observed_at);
CREATE INDEX IF NOT EXISTS cp_distribution_series
    ON cp_distribution_signals (scope, workflow, environment, observed_at);
CREATE INDEX IF NOT EXISTS cp_distribution_process
    ON cp_distribution_signals (scope, workflow, environment, process, observed_at DESC);
CREATE INDEX IF NOT EXISTS cp_distribution_ack
    ON cp_distribution_signals (scope, workflow, environment, region, process, generation, observed_at);
CREATE INDEX IF NOT EXISTS cp_distribution_updates
    ON cp_outbox (scope, id DESC) WHERE notice @> '{"distribution": true}'::jsonb;
CREATE TABLE IF NOT EXISTS cp_distribution_pressure (
    scope text PRIMARY KEY REFERENCES cp_projects,
    observed_at timestamptz NOT NULL
);

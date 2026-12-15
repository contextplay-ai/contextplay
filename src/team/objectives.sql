-- Optional operational telemetry. Keys are scope and a hash of operator-owned
-- labels, then the service-minute, a closed metric name and the latency bin.
CREATE TABLE IF NOT EXISTS cp_objective_minutes (
    scope text NOT NULL,
    profile text NOT NULL,
    minute bigint NOT NULL,
    surface text NOT NULL CHECK(surface IN
        ('registry_read','registry_write','plan','capture','queue','summary','observation','trace')),
    outcome text NOT NULL CHECK(outcome IN
        ('ok','error','timeout','overloaded','denied','limited','conflict','invalid','interrupted','duplicate')),
    upper_ms integer NOT NULL CHECK(upper_ms >= 0),
    total bigint NOT NULL CHECK(total>0),
    PRIMARY KEY(scope,profile,minute,surface,outcome,upper_ms)
);
CREATE TABLE IF NOT EXISTS cp_objective_gaps (
    scope text NOT NULL, profile text NOT NULL, last_loss timestamptz NOT NULL,
    PRIMARY KEY(scope,profile)
);
CREATE INDEX IF NOT EXISTS cp_objective_expiry ON cp_objective_minutes(minute);

-- Run as a provisioning role in a dedicated database. runtime_role must already exist.
-- CREATE SCHEMA deliberately fails if this authority was provisioned before.
\set ON_ERROR_STOP on
BEGIN;
SET LOCAL search_path = pg_catalog;
SET LOCAL synchronous_commit = on;

CREATE SCHEMA contextplay_dispatch;
REVOKE ALL ON SCHEMA contextplay_dispatch FROM PUBLIC;

CREATE TABLE contextplay_dispatch.authority (
    singleton boolean PRIMARY KEY CHECK (singleton),
    authority_id uuid NOT NULL CHECK (authority_id::text ~ '^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$'),
    database_oid oid NOT NULL,
    schema_version integer NOT NULL CHECK (schema_version = 1)
);
INSERT INTO contextplay_dispatch.authority
SELECT true, :'authority_id', oid, 1 FROM pg_database WHERE datname = current_database();

CREATE TABLE contextplay_dispatch.campaigns (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant text COLLATE "C" NOT NULL,
    project text COLLATE "C" NOT NULL,
    workflow text COLLATE "C" NOT NULL,
    campaign text COLLATE "C" NOT NULL,
    fingerprint text NOT NULL,
    latest_time bigint NOT NULL CHECK (latest_time BETWEEN 0 AND 9007199254740991),
    calls bigint NOT NULL DEFAULT 0 CHECK (calls BETWEEN 0 AND 9007199254740991),
    admitted_tokens bigint NOT NULL DEFAULT 0 CHECK (admitted_tokens BETWEEN 0 AND 9007199254740991),
    admitted_units bigint NOT NULL DEFAULT 0 CHECK (admitted_units BETWEEN 0 AND 9007199254740991),
    committed_tokens bigint NOT NULL DEFAULT 0 CHECK (committed_tokens BETWEEN 0 AND admitted_tokens),
    committed_units bigint NOT NULL DEFAULT 0 CHECK (committed_units BETWEEN 0 AND admitted_units),
    UNIQUE (tenant, project, workflow, campaign)
);
CREATE TABLE contextplay_dispatch.checkpoints (
    campaign_id bigint NOT NULL REFERENCES contextplay_dispatch.campaigns(id),
    generation bigint NOT NULL CHECK (generation BETWEEN 1 AND 9007199254740991),
    nonce text NOT NULL,
    PRIMARY KEY (campaign_id, generation)
);
CREATE TABLE contextplay_dispatch.runs (
    campaign_id bigint NOT NULL REFERENCES contextplay_dispatch.campaigns(id),
    run_id text COLLATE "C" NOT NULL,
    scope text NOT NULL CHECK (scope IN ('prompt', 'workflow', 'agent', 'downstream')),
    run_digest text NOT NULL,
    PRIMARY KEY (campaign_id, run_id)
);
CREATE TABLE contextplay_dispatch.attempts (
    campaign_id bigint NOT NULL,
    sequence bigint NOT NULL CHECK (sequence BETWEEN 1 AND 9007199254740991),
    intent text COLLATE "C" NOT NULL,
    fence_hash text NOT NULL,
    run_id text COLLATE "C" NOT NULL,
    arm text NOT NULL CHECK (arm IN ('candidate', 'baseline')),
    step text COLLATE "C" NOT NULL,
    visit bigint NOT NULL CHECK (visit BETWEEN 1 AND 9007199254740991),
    request_digest text NOT NULL,
    max_input bigint NOT NULL CHECK (max_input BETWEEN 1 AND 9007199254740991),
    max_output bigint NOT NULL CHECK (max_output BETWEEN 1 AND 9007199254740991),
    units bigint NOT NULL CHECK (units BETWEEN 0 AND 9007199254740991),
    expires_at bigint NOT NULL CHECK (expires_at BETWEEN 0 AND 9007199254740991),
    state text NOT NULL CHECK (state IN ('pending', 'uncertain', 'completed', 'absent')),
    actual_input bigint CHECK (actual_input BETWEEN 0 AND max_input),
    actual_output bigint CHECK (actual_output BETWEEN 0 AND max_output),
    actual_units bigint CHECK (actual_units BETWEEN 0 AND units),
    evidence_digest text,
    PRIMARY KEY (campaign_id, sequence),
    FOREIGN KEY (campaign_id, run_id) REFERENCES contextplay_dispatch.runs(campaign_id, run_id),
    UNIQUE (campaign_id, intent),
    UNIQUE (campaign_id, evidence_digest),
    CHECK (max_input + max_output <= 9007199254740991),
    CHECK (
        (state IN ('pending', 'uncertain') AND actual_input IS NULL AND actual_output IS NULL AND actual_units IS NULL AND evidence_digest IS NULL)
        OR (state IN ('completed', 'absent') AND actual_input IS NOT NULL AND actual_output IS NOT NULL AND actual_units IS NOT NULL)
    ),
    CHECK (state <> 'absent' OR
        (actual_input = 0 AND actual_output = 0 AND actual_units = 0 AND evidence_digest IS NOT NULL))
);

CREATE INDEX binding_attempts ON contextplay_dispatch.attempts(campaign_id, run_id, arm, step, visit, sequence DESC);
CREATE INDEX run_attempts ON contextplay_dispatch.attempts(campaign_id, run_id, sequence);
CREATE INDEX state_attempts ON contextplay_dispatch.attempts(campaign_id, state, sequence);
CREATE INDEX attempt_deadlines ON contextplay_dispatch.attempts(campaign_id, expires_at) WHERE state = 'pending';

REVOKE ALL ON ALL TABLES IN SCHEMA contextplay_dispatch FROM PUBLIC;
GRANT USAGE ON SCHEMA contextplay_dispatch TO :"runtime_role";
GRANT SELECT ON ALL TABLES IN SCHEMA contextplay_dispatch TO :"runtime_role";
GRANT INSERT (tenant, project, workflow, campaign, fingerprint, latest_time),
    UPDATE (latest_time, calls, admitted_tokens, admitted_units, committed_tokens, committed_units)
    ON contextplay_dispatch.campaigns TO :"runtime_role";
GRANT INSERT ON contextplay_dispatch.runs, contextplay_dispatch.attempts, contextplay_dispatch.checkpoints TO :"runtime_role";
GRANT UPDATE (state, actual_input, actual_output, actual_units, evidence_digest)
    ON contextplay_dispatch.attempts TO :"runtime_role";
\set dispatch_provision_transaction true
\ir dispatch-quotas.sql
\unset dispatch_provision_transaction
COMMIT;

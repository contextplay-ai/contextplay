-- Explicit owner-run upgrade from dispatch schema v1 to v2. Requires PostgreSQL 15+.
-- See docs/dispatch-quotas.md before upgrading an existing authority.
\set ON_ERROR_STOP on
\if :{?dispatch_provision_transaction}
\else
BEGIN;
SET LOCAL search_path = pg_catalog;
SET LOCAL synchronous_commit = on;
\endif

LOCK TABLE contextplay_dispatch.authority IN ACCESS EXCLUSIVE MODE;
DO $check$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM contextplay_dispatch.authority WHERE singleton AND schema_version = 1
    ) THEN
        RAISE EXCEPTION 'dispatch quota upgrade requires authority schema v1';
    END IF;
END;
$check$;

ALTER TABLE contextplay_dispatch.authority
    DROP CONSTRAINT authority_schema_version_check,
    ADD COLUMN region text COLLATE "C" NOT NULL DEFAULT 'local'
        CHECK (region ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$');
UPDATE contextplay_dispatch.authority SET schema_version = 2;
\if :{?region}
UPDATE contextplay_dispatch.authority SET region = :'region';
\endif
ALTER TABLE contextplay_dispatch.authority
    ADD CONSTRAINT authority_schema_version_check CHECK (schema_version = 2);

ALTER TABLE contextplay_dispatch.attempts ADD COLUMN request_bytes bigint
    CHECK (request_bytes BETWEEN 1 AND 9007199254740991);
ALTER TABLE contextplay_dispatch.campaigns ADD COLUMN quota_sha256 text
    CHECK (quota_sha256 ~ '^[0-9a-f]{64}$');

CREATE TABLE contextplay_dispatch.quotas (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    provider text COLLATE "C" CHECK (provider <> ''),
    model text COLLATE "C" CHECK (model <> ''),
    region text COLLATE "C" CHECK (region ~ '^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$'),
    tenant text COLLATE "C" CHECK (tenant <> ''),
    project text COLLATE "C" CHECK (project <> ''),
    workflow text COLLATE "C" CHECK (workflow <> ''),
    campaign text COLLATE "C" CHECK (campaign <> ''),
    requests_per_minute bigint CHECK (requests_per_minute BETWEEN 0 AND 9007199254740991),
    tokens_per_minute bigint CHECK (tokens_per_minute BETWEEN 0 AND 9007199254740991),
    bytes_per_minute bigint CHECK (bytes_per_minute BETWEEN 0 AND 9007199254740991),
    max_concurrency bigint CHECK (max_concurrency BETWEEN 0 AND 9007199254740991),
    UNIQUE NULLS NOT DISTINCT (provider, model, region, tenant, project, workflow, campaign),
    CHECK (num_nonnulls(requests_per_minute, tokens_per_minute, bytes_per_minute, max_concurrency) > 0)
);
CREATE TABLE contextplay_dispatch.quota_clocks (
    quota_id bigint PRIMARY KEY REFERENCES contextplay_dispatch.quotas(id),
    latest_time_us bigint NOT NULL DEFAULT 0 CHECK (latest_time_us >= 0)
);
CREATE TABLE contextplay_dispatch.quota_admissions (
    quota_id bigint NOT NULL REFERENCES contextplay_dispatch.quotas(id),
    campaign_id bigint NOT NULL,
    sequence bigint NOT NULL,
    admitted_at bigint NOT NULL CHECK (admitted_at >= 0),
    max_tokens bigint NOT NULL CHECK (max_tokens BETWEEN 1 AND 9007199254740991),
    request_bytes bigint CHECK (request_bytes BETWEEN 1 AND 9007199254740991),
    active boolean NOT NULL DEFAULT true,
    PRIMARY KEY (quota_id, campaign_id, sequence),
    FOREIGN KEY (campaign_id, sequence) REFERENCES contextplay_dispatch.attempts(campaign_id, sequence)
);
CREATE INDEX quota_minute ON contextplay_dispatch.quota_admissions(quota_id, admitted_at)
    INCLUDE (max_tokens, request_bytes);
CREATE INDEX quota_active ON contextplay_dispatch.quota_admissions(quota_id) WHERE active;
CREATE INDEX quota_settle ON contextplay_dispatch.quota_admissions(campaign_id, sequence) WHERE active;

CREATE FUNCTION contextplay_dispatch.check_quota_install() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $function$
BEGIN
    -- At installation only, exclude all ongoing reserve/settle transactions. v1
    -- did not record reserve instants, so latest campaign activity is a safe bound.
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'dispatch quota installation requires read committed isolation';
    END IF;
    LOCK TABLE contextplay_dispatch.quotas IN ACCESS EXCLUSIVE MODE;
    IF EXISTS (SELECT 1 FROM contextplay_dispatch.campaigns WHERE quota_sha256 IS NOT NULL) THEN
        RAISE EXCEPTION 'dispatch quota catalog is pinned by an initialized campaign';
    END IF;
    IF EXISTS (
        SELECT 1 FROM contextplay_dispatch.attempts WHERE state IN ('pending', 'uncertain')
    ) OR EXISTS (
        SELECT 1 FROM contextplay_dispatch.campaigns c
        WHERE c.calls > 0 AND c.latest_time >= floor(extract(epoch FROM clock_timestamp())) - 60
    ) THEN
        RAISE EXCEPTION 'dispatch quota installation requires all campaigns to drain and one minute to elapse';
    END IF;
    RETURN NULL;
END;
$function$;
CREATE TRIGGER check_quota_install BEFORE INSERT ON contextplay_dispatch.quotas
    FOR EACH STATEMENT EXECUTE FUNCTION contextplay_dispatch.check_quota_install();

CREATE FUNCTION contextplay_dispatch.initialize_quota_clock() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $function$
BEGIN
    INSERT INTO contextplay_dispatch.quota_clocks (quota_id) VALUES (NEW.id);
    RETURN NULL;
END;
$function$;
CREATE TRIGGER initialize_quota_clock AFTER INSERT ON contextplay_dispatch.quotas
    FOR EACH ROW EXECUTE FUNCTION contextplay_dispatch.initialize_quota_clock();

CREATE FUNCTION contextplay_dispatch.reject_quota_edit() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $function$
BEGIN
    RAISE EXCEPTION 'installed dispatch quota rules are immutable';
END;
$function$;
CREATE TRIGGER reject_quota_edit BEFORE UPDATE OR DELETE OR TRUNCATE ON contextplay_dispatch.quotas
    FOR EACH STATEMENT EXECUTE FUNCTION contextplay_dispatch.reject_quota_edit();

CREATE FUNCTION contextplay_dispatch.check_region_edit() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $function$
BEGIN
    IF NEW.region <> OLD.region THEN
        IF current_setting('transaction_isolation') <> 'read committed' THEN
            RAISE EXCEPTION 'dispatch region assignment requires read committed isolation';
        END IF;
        LOCK TABLE contextplay_dispatch.quotas IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT 1 FROM contextplay_dispatch.campaigns)
            OR EXISTS (SELECT 1 FROM contextplay_dispatch.quotas) THEN
            RAISE EXCEPTION 'dispatch region must be assigned before quotas or campaigns exist';
        END IF;
    END IF;
    RETURN NEW;
END;
$function$;
CREATE TRIGGER check_region_edit BEFORE UPDATE OF region ON contextplay_dispatch.authority
    FOR EACH ROW EXECUTE FUNCTION contextplay_dispatch.check_region_edit();

REVOKE ALL ON contextplay_dispatch.quotas, contextplay_dispatch.quota_clocks,
    contextplay_dispatch.quota_admissions FROM PUBLIC;
GRANT SELECT ON contextplay_dispatch.quotas, contextplay_dispatch.quota_clocks,
    contextplay_dispatch.quota_admissions TO :"runtime_role";
GRANT INSERT (quota_sha256) ON contextplay_dispatch.campaigns TO :"runtime_role";
GRANT UPDATE (latest_time_us) ON contextplay_dispatch.quota_clocks TO :"runtime_role";
GRANT INSERT (quota_id, campaign_id, sequence, admitted_at, max_tokens, request_bytes),
    UPDATE (active) ON contextplay_dispatch.quota_admissions TO :"runtime_role";

\ir dispatch-quota-pin.sql

\if :{?dispatch_provision_transaction}
\else
COMMIT;
\endif

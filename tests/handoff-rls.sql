-- Test the standalone draft as a non-owner with no RLS bypass privileges.
CREATE ROLE kit_reader NOSUPERUSER NOBYPASSRLS;
GRANT USAGE ON SCHEMA cp TO kit_reader;
GRANT SELECT, INSERT ON cp.revision TO kit_reader;
SET ROLE kit_reader;
BEGIN;
SET LOCAL cp.tenant = '11111111-1111-1111-1111-111111111111';
SET LOCAL cp.project = '22222222-2222-2222-2222-222222222222';
INSERT INTO cp.revision (tenant,project,digest,kind,artifact_id,author)
VALUES (current_setting('cp.tenant')::uuid, current_setting('cp.project')::uuid,
        repeat('a',64), 'manifest', gen_random_uuid(), gen_random_uuid());
DO $$
BEGIN
  IF (SELECT count(*) FROM cp.revision) <> 1 THEN RAISE EXCEPTION 'Missing own revision'; END IF;
  BEGIN
    INSERT INTO cp.revision (tenant,project,digest,kind,artifact_id,author)
    VALUES (gen_random_uuid(), current_setting('cp.project')::uuid,
            repeat('b',64), 'manifest', gen_random_uuid(), gen_random_uuid());
    RAISE EXCEPTION 'Cross-tenant write succeeded';
  EXCEPTION WHEN insufficient_privilege THEN NULL;
  END;
END $$;
COMMIT;
DO $$
BEGIN
  IF EXISTS (SELECT FROM cp.revision) THEN RAISE EXCEPTION 'Scope leaked across transactions'; END IF;
  PERFORM set_config('cp.tenant','11111111-1111-1111-1111-111111111111',true);
  PERFORM set_config('cp.project',gen_random_uuid()::text,true);
  IF EXISTS (SELECT FROM cp.revision) THEN RAISE EXCEPTION 'Cross-project read'; END IF;
  PERFORM set_config('cp.tenant',gen_random_uuid()::text,true);
  PERFORM set_config('cp.project','22222222-2222-2222-2222-222222222222',true);
  IF EXISTS (SELECT FROM cp.revision) THEN RAISE EXCEPTION 'Cross-tenant read'; END IF;
END $$;
\echo PASS draft SQL and revision scope checks

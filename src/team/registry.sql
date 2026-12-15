-- Reconstructible encrypted projections. The canonical state remains in project snapshots.
CREATE UNLOGGED TABLE IF NOT EXISTS cp_workflow_reads (
    scope text NOT NULL REFERENCES cp_projects,
    workflow text NOT NULL,
    policy_sha256 text NOT NULL CHECK (policy_sha256 ~ '^[0-9a-f]{64}$'),
    response bytea NOT NULL,
    PRIMARY KEY (scope,workflow)
);

-- Keep the existing access event and distinguish reads served from encrypted copies.
ALTER TABLE cp_access ADD COLUMN IF NOT EXISTS via_projection boolean NOT NULL DEFAULT false;

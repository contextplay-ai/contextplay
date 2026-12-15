-- Durable signed placement chains. Enrollment can precede creation of cp_projects.
CREATE TABLE IF NOT EXISTS cp_placement_history (
    scope text NOT NULL,
    epoch bigint NOT NULL CHECK (epoch BETWEEN 1 AND 9007199254740991),
    payload_sha256 text NOT NULL CHECK (payload_sha256 ~ '^[0-9a-f]{64}$'),
    payload bytea NOT NULL CHECK (octet_length(payload) BETWEEN 1 AND 65536),
    signature bytea NOT NULL CHECK (octet_length(signature) = 64),
    PRIMARY KEY (scope,epoch)
);
CREATE TABLE IF NOT EXISTS cp_placement_anchors (
    scope text PRIMARY KEY,
    tenant text NOT NULL,
    project text NOT NULL,
    region text NOT NULL,
    authority text NOT NULL,
    public_key bytea NOT NULL CHECK (octet_length(public_key) = 32),
    epoch bigint NOT NULL CHECK (epoch BETWEEN 1 AND 9007199254740991),
    payload_sha256 text NOT NULL CHECK (payload_sha256 ~ '^[0-9a-f]{64}$'),
    UNIQUE (tenant,project),
    FOREIGN KEY (scope,epoch) REFERENCES cp_placement_history(scope,epoch)
);

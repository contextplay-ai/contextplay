-- Include during provisioning. The runtime only reads this owner-defined digest.
-- A consistent, ordered JSON array includes selector nulls and immutable rule IDs.
-- Clocks and usage evolve on every reservation and must stay outside this identity.
CREATE VIEW contextplay_dispatch.quota_pin AS
SELECT encode(sha256(convert_to(json_build_array(
    'contextplay.dispatch-quotas.v1', a.authority_id, a.region,
    (SELECT json_agg(json_build_array(
        q.id, q.provider, q.model, q.region, q.tenant, q.project, q.workflow, q.campaign,
        q.requests_per_minute, q.tokens_per_minute, q.bytes_per_minute, q.max_concurrency
    ) ORDER BY q.id) FROM contextplay_dispatch.quotas q)
)::text, 'UTF8')), 'hex') AS quota_sha256
FROM contextplay_dispatch.authority a WHERE singleton;
GRANT SELECT ON contextplay_dispatch.quota_pin TO :"runtime_role";

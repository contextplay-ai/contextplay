"""PostgreSQL continuity evidence for the governed portion of a team backup.

The expression can be used in a SELECT or inside restore's PL/pgSQL transaction.
It emits only scope names and SHA-256 digests. The table tag and full primary
key are included in each row digest; sorting those digests binds the multiset
of complete rows independently of physical storage order. Ciphertext fields
are hashed directly as bytea. Timestamps use numeric Unix seconds so session
time zone, DateStyle and bytea output settings do not affect the result.
"""

GOVERNANCE = """
(
    SELECT coalesce(
        jsonb_agg(jsonb_build_array(g.scope, continuity.digest) ORDER BY g.scope COLLATE "C"),
        '[]'::jsonb
    )
    FROM cp_governance_scopes g
    CROSS JOIN LATERAL (
        WITH records(value) AS (
            SELECT jsonb_build_array('policy', g.scope, g.project, g.epoch, g.policy_sha256)
            UNION ALL
            SELECT jsonb_build_array('binding-archive-policy',g.scope,to_jsonb(g)->>'archive_policy_sha256')
            WHERE to_jsonb(g)->>'archive_policy_sha256' IS NOT NULL
            UNION ALL
            SELECT jsonb_build_array('revision-retention-policy',g.scope,to_jsonb(g)->>'retention_policy_sha256')
            WHERE to_jsonb(g)->>'retention_policy_sha256' IS NOT NULL
            UNION ALL
            SELECT jsonb_build_array('project', p.scope, p.object_id, p.generation, p.revision)
            FROM cp_projects p WHERE p.scope = g.scope
            UNION ALL
            SELECT jsonb_build_array('epoch', h.scope, h.epoch, h.previous_sha256,
                                     h.policy_sha256, extract(epoch FROM h.changed_at))
            FROM cp_governance_history h WHERE h.scope = g.scope
            UNION ALL
            SELECT jsonb_build_array('receipt', r.scope, r.actor, r.request_key, r.platform_workflow,
                                     encode(sha256(r.digest), 'hex'), encode(sha256(r.response), 'hex'))
            FROM cp_requests r WHERE r.scope = g.scope
            UNION ALL
            SELECT jsonb_build_array('job', j.scope, j.id, j.actor, j.platform_workflow,
                                     encode(sha256(j.request), 'hex'), encode(sha256(j.result), 'hex'),
                                     j.state, j.fence, extract(epoch FROM j.lease_until),
                                     extract(epoch FROM j.created), extract(epoch FROM j.last_claimed),
                                     j.call_ceiling, j.batch, j.study_pages, j.reused_pages,
                                     j.study_checkpoint_bytes, encode(sha256(j.study_head), 'hex'))
            FROM cp_jobs j WHERE j.scope = g.scope
            UNION ALL
            SELECT jsonb_build_array('page', s.scope, s.job_id, s.page,
                                     encode(sha256(s.checkpoint), 'hex'))
            FROM cp_study_pages s WHERE s.scope = g.scope
            UNION ALL
            SELECT jsonb_build_array('review', r.scope, r.evidence, r.revision, r.generation,
                                     r.author, r.reviewer, r.score, extract(epoch FROM r.expires),
                                     r.federated)
            FROM cp_reviews r WHERE r.scope = g.scope
            UNION ALL
            SELECT jsonb_build_array('review-epoch',r.scope,r.evidence,to_jsonb(r)->>'review_epoch')
            FROM cp_reviews r WHERE r.scope = g.scope AND to_jsonb(r)->>'review_epoch' IS NOT NULL
            UNION ALL
            SELECT jsonb_build_array('staging', s.scope, s.evidence, s.generation)
            FROM cp_staging s WHERE s.scope = g.scope
            UNION ALL
            SELECT jsonb_build_array('outbox', o.scope, o.id, o.actor, o.event, o.generation,
                                     o.revision, extract(epoch FROM o.created), o.notice)
            FROM cp_outbox o WHERE o.scope = g.scope
            UNION ALL
            SELECT jsonb_build_array('tombstone', t.scope, t.workflow, t.actor, t.fingerprint,
                                     extract(epoch FROM t.created))
            FROM cp_platform_tombstones t WHERE t.scope = g.scope
            UNION ALL
            SELECT jsonb_build_array('revision-creator', c.scope, c.revision, c.creator, c.drafters)
            FROM cp_revision_creators c WHERE c.scope = g.scope
            UNION ALL
            SELECT jsonb_build_array('draft-creator', c.scope, c.draft, c.creator, c.revision)
            FROM cp_draft_creators c WHERE c.scope = g.scope
            UNION ALL
            SELECT jsonb_build_array('federated-member', m.scope, m.actor, m.project,
                                     encode(m.subject, 'hex'), encode(m.binding, 'hex'))
            FROM cp_federated_members m WHERE m.scope = g.scope
            UNION ALL
            SELECT jsonb_build_array('federated-organization', o.scope, o.project,
                                     encode(o.organization, 'hex'))
            FROM cp_federated_organizations o WHERE o.scope = g.scope
            UNION ALL
            SELECT jsonb_build_array('key-binding', b.scope, encode(b.key_fingerprint, 'hex'),
                                     b.region, b.key_id, b.epoch, b.envelope_sha256,
                                     encode(b.kek_fingerprint, 'hex'))
            FROM cp_team_key_bindings b WHERE b.scope = g.scope
            UNION ALL
            SELECT jsonb_build_array('key-history', h.scope, h.key_id, h.epoch,
                                     encode(h.kek_fingerprint, 'hex'))
            FROM cp_team_key_history h WHERE h.scope = g.scope
            UNION ALL
            SELECT jsonb_build_array('key-material', m.scope, m.purpose,
                                     encode(m.fingerprint, 'hex'))
            FROM cp_team_key_material m WHERE m.scope = g.scope
        ), row_digests AS (
            SELECT encode(sha256(convert_to(value::text, 'UTF8')), 'hex') COLLATE "C" AS digest
            FROM records
        ), numbered AS (
            SELECT digest, (row_number() OVER (ORDER BY digest) - 1) / 4096 AS chunk
            FROM row_digests
        ), chunks AS (
            SELECT chunk, encode(sha256(convert_to(string_agg(digest, '' ORDER BY digest), 'UTF8')), 'hex') AS digest
            FROM numbered GROUP BY chunk
        )
        SELECT encode(sha256(convert_to(
            'contextplay.governance-continuity.v1:' || string_agg(digest, '' ORDER BY chunk),
            'UTF8'
        )), 'hex') AS digest
        FROM chunks
    ) continuity
)
"""

# Keep policy continuity independent of release governance. Bind every
# bucket, even when expired. Wall time alone cannot invalidate a checkpoint.
INTAKE = """
(
    SELECT coalesce(jsonb_agg(jsonb_build_array(p.scope,
        encode(sha256(convert_to(jsonb_build_array(
            'contextplay.intake-continuity.v1', p.scope, p.epoch, p.policy_sha256,
            p.batches_per_minute, p.events_per_minute, p.bytes_per_minute, p.snapshot_bytes,
            (SELECT jsonb_agg(jsonb_build_array(h.epoch,h.previous_sha256,h.policy_sha256,
                    extract(epoch FROM h.changed_at)) ORDER BY h.epoch)
                FROM cp_intake_history h WHERE h.scope=p.scope),
            (SELECT jsonb_agg(jsonb_build_array(b.bucket_second,b.batches,b.events,b.bytes)
                    ORDER BY b.bucket_second)
                FROM cp_intake_buckets b WHERE b.scope=p.scope)
        )::text,'UTF8')),'hex')) ORDER BY p.scope COLLATE "C"), '[]'::jsonb)
    FROM cp_intake_policies p
)
"""

# Include every signed epoch, even if its application project has no object yet.
# A frozen inventory is required to restore. A warm backup alone cannot fence
# a still-live owner on an independent primary.
PLACEMENT = """
(
    SELECT coalesce(jsonb_agg(jsonb_build_array(a.scope,
        encode(sha256(convert_to(jsonb_build_array(
            'contextplay.placement-continuity.v1', a.scope, a.tenant, a.project,
            a.region, a.authority, encode(a.public_key,'hex'), a.epoch, a.payload_sha256,
            (SELECT string_agg(encode(sha256(convert_to(jsonb_build_array(
                h.epoch, h.payload_sha256, encode(sha256(h.payload),'hex'),
                encode(h.signature,'hex'))::text,'UTF8')),'hex'),'' ORDER BY h.epoch)
             FROM cp_placement_history h WHERE h.scope=a.scope)
        )::text,'UTF8')),'hex'),
        CASE WHEN (SELECT count(*) FROM cp_placement_history h WHERE h.scope=a.scope)=a.epoch
                  AND (SELECT max(epoch) FROM cp_placement_history h WHERE h.scope=a.scope)=a.epoch
                  AND c.payload_sha256=a.payload_sha256
                  AND encode(sha256(c.payload),'hex')=a.payload_sha256
             THEN convert_from(c.payload,'UTF8')::jsonb->>'state' END)
        ORDER BY a.scope COLLATE "C"), '[]'::jsonb)
    FROM cp_placement_anchors a
    FULL JOIN (SELECT DISTINCT scope FROM cp_placement_history) known USING(scope)
    LEFT JOIN cp_placement_history c ON c.scope=a.scope AND c.epoch=a.epoch
)
"""

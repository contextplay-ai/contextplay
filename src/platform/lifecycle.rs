//! Workflow erasure fences all descendant assets and retained responses atomically.

use super::*;
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;

const PLAN_RESOURCE: &str = "erasure_plans";
const TOMBSTONE: &str = "tombstones";
const SUBJECT_PROOF: &str = "__team_subject_lineage";

pub(super) fn tombstone(db: &Connection, project: &str, workflow: &str) -> Result<Option<Value>> {
    get_optional(db, project, "", TOMBSTONE, workflow)
}

pub(super) fn refuse_erased(db: &Connection, project: &str, workflow: &str) -> Result<()> {
    if tombstone(db, project, workflow)?.is_some() {
        return Err(Error::new(
            "WORKFLOW_ERASED",
            "This workflow was permanently erased",
        ));
    }
    Ok(())
}

pub(super) fn plan(store: &Store, input: Value) -> Result<Value> {
    let (fingerprint, counts, subject_expiry) = inventory(store, &input)?;
    let at = now();
    let expires = at
        .saturating_add(store.service.config.platform.review_seconds.min(600))
        .min(subject_expiry.unwrap_or(u64::MAX));
    if subject_expiry.is_some() {
        store.service.require_plan_until_commit(expires);
    }
    let plan = json!({"id":new_id(),"workflow":store.id,"fingerprint":fingerprint,"inventory":counts,
        "actor":store.actor,"issued_at":at,"expires_at":expires});
    store.put(PLAN_RESOURCE, &plan)?;
    Ok(plan)
}

pub(super) fn erase(store: &Store, input: Value) -> Result<Value> {
    let plan = store.get(PLAN_RESOURCE, required_str(&input, "plan")?)?;
    if input["confirm"] != store.id
        || input["expected_digest"] != plan["fingerprint"]
        || plan["actor"] != store.actor
        || plan["expires_at"].as_u64().unwrap_or(0) <= now()
    {
        return Err(Error::new(
            "POLICY_DENIED",
            "A current erasure plan, its digest and matching workflow confirmation are required",
        ));
    }
    let (fingerprint, counts, subject_expiry) = inventory(store, &input)?;
    if plan["fingerprint"] != fingerprint {
        return Err(Error::new(
            "STALE_PLAN",
            "Workflow contents or job lineage changed after the erasure preview",
        ));
    }
    if let Some(expires) = subject_expiry {
        store.service.require_plan_until_commit(
            expires.min(
                plan["expires_at"]
                    .as_u64()
                    .expect("validated approval expiry"),
            ),
        );
    }
    store.db.execute(
        "DELETE FROM platform_objects WHERE project=?1 AND (workflow=?2 OR (workflow='' AND resource='workflows' AND id=?2))",
        params![store.project,store.id],
    )?;
    store.db.execute(
        "DELETE FROM platform_receipts WHERE project=?1 AND workflow=?2",
        params![store.project, store.id],
    )?;
    // A legacy receipt written before workflow tracking cannot safely be classified.
    // Retain its idempotency fence while discarding the response body.
    store.db.execute(
        "UPDATE platform_receipts SET response='null' WHERE project=?1 AND workflow IS NULL",
        params![store.project],
    )?;
    let tombstone = json!({"id":store.id,"workflow":store.id,"status":"erased","actor":store.actor,
        "plan":plan["id"],"inventory":counts,"fingerprint":fingerprint,"erased_at":now()});
    put(store.db, store.project, "", TOMBSTONE, store.id, &tombstone)?;
    Ok(tombstone)
}

fn inventory(store: &Store, input: &Value) -> Result<(String, Value, Option<u64>)> {
    let mut summary = BTreeMap::new();
    let mut hash = Sha256::new();
    hash.update(digest(&store.workflow));
    let mut rows = store.db.prepare(
        "SELECT resource,id,value FROM platform_objects WHERE project=?1 AND workflow=?2 AND resource!=?3 ORDER BY resource,id",
    )?;
    let mut rows = rows.query(params![store.project, store.id, PLAN_RESOURCE])?;
    while let Some(row) = rows.next()? {
        let resource = row.get::<_, String>(0)?;
        let id = row.get::<_, String>(1)?;
        let value = row.get::<_, String>(2)?;
        *summary.entry(resource.clone()).or_insert(0u64) += 1;
        hash.update(digest(&json!([resource, id, value])));
    }
    if store.team {
        let lineage = input
            .get("__team_lineage")
            .filter(|value| value.is_array())
            .ok_or_else(|| {
                Error::new(
                    "POLICY_DENIED",
                    "The team authority must attest erasure job lineage",
                )
            })?;
        hash.update(digest(lineage));
        summary.insert(
            "team_jobs".into(),
            lineage.as_array().expect("checked lineage").len() as u64,
        );
    }
    let fingerprint = format!("{:x}", hash.finalize());
    if input.get("subject").is_none() && input.get(SUBJECT_PROOF).is_none() {
        return Ok((fingerprint, json!(summary), None));
    }
    let proof = &input[SUBJECT_PROOF];
    let Some(expires) = proof["expires_at"]
        .as_u64()
        .filter(|expires| *expires > now())
        .filter(|_| {
            store.team && input["subject"].is_string() && proof["scope_digest"].is_string()
        })
    else {
        return Err(Error::new(
            "POLICY_DENIED",
            "Subject withdrawal requires the team authority",
        ));
    };
    if proof["inventory"] != fingerprint {
        return Err(Error::new(
            "STALE_PLAN",
            "The trusted subject inventory changed",
        ));
    }
    Ok((
        digest(&json!([
            "exclusive-subject-withdrawal-v1",
            fingerprint,
            proof
        ])),
        json!(summary),
        Some(expires),
    ))
}

//! Optional encrypted projections of immutable registered workflow reads.
use super::*;
use serde::Serialize;

const ENVELOPE_BYTES: usize = 28;
const MAX_PROJECTED_ROW_BYTES: i64 = 2 * 1024 * 1024;

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Projection<S, R> {
    scope: S,
    tenant: S,
    record: R,
}

fn record_matches(record: &Value, workflow: &str) -> bool {
    record["id"] == workflow && record["format"].as_u64() == Some(1)
}

fn purpose(workflow: &str, policy_sha256: &str) -> String {
    json!(["workflow-read-v1", workflow, policy_sha256]).to_string()
}

fn plaintext(a: &Access, record: &Value) -> Result<Vec<u8>> {
    Ok(serde_json::to_vec(&Projection {
        scope: a.scope.as_str(),
        tenant: a.tenant.as_str(),
        record,
    })?)
}

fn decode(a: &Access, workflow: &str, policy_sha256: &str, bytes: &[u8]) -> Option<Value> {
    let opened = a.open(&purpose(workflow, policy_sha256), bytes).ok()?;
    let value: Projection<String, Value> = serde_json::from_slice(&opened).ok()?;
    (value.scope == a.scope && value.tenant == a.tenant && record_matches(&value.record, workflow))
        .then_some(value.record)
}

fn enabled(team: &Team, a: &Access) -> bool {
    let expected_scope = json!([a.tenant, team.config.project]).to_string();
    team.settings.collector.enabled && a.scope == expected_scope
}

fn row_limit(scope_limit: i64) -> i64 {
    scope_limit.min(MAX_PROJECTED_ROW_BYTES)
}

/// Load a derived read only under the caller's authorized, current intake transaction.
pub(super) async fn lookup(
    team: &Team,
    tx: &Transaction<'_>,
    a: &Access,
    workflow: &str,
) -> Result<Option<Value>> {
    if !enabled(team, a) {
        return Ok(None);
    }
    let limit = row_limit(team.settings.collector.snapshot_bytes);
    let row = tx
        .query_opt(
            "SELECT r.policy_sha256,r.response FROM cp_workflow_reads r
         JOIN cp_intake_policies p USING(scope)
         WHERE r.scope=$1 AND r.workflow=$2 AND r.policy_sha256=p.policy_sha256
             AND octet_length(r.response) BETWEEN 28 AND least(p.snapshot_bytes,$3::bigint)",
            &[&a.scope, &workflow, &limit],
        )
        .await?;
    Ok(row.and_then(|row| decode(a, workflow, row.get(0), row.get(1))))
}

/// Fill one row from the canonical registration. The caller holds the project row lock.
pub(super) async fn store(
    team: &Team,
    tx: &Transaction<'_>,
    a: &Access,
    workflow: &str,
    record: &Value,
) -> Result<()> {
    if !enabled(team, a) || !record_matches(record, workflow) {
        return Ok(());
    }
    let Some(policy) = tx
        .query_opt(
            "SELECT policy_sha256,snapshot_bytes FROM cp_intake_policies WHERE scope=$1",
            &[&a.scope],
        )
        .await?
    else {
        return Ok(());
    };
    let digest: &str = policy.get(0);
    let limit = policy
        .get::<_, i64>(1)
        .min(team.settings.collector.snapshot_bytes);
    let bytes = plaintext(a, record)?;
    let length = i64::try_from(bytes.len().saturating_add(ENVELOPE_BYTES))?;
    if length > row_limit(limit) {
        return Ok(());
    }
    let used: i64 = tx
        .query_one(
            "SELECT coalesce(sum(octet_length(response)),0)::bigint
         FROM cp_workflow_reads WHERE scope=$1 AND workflow<>$2",
            &[&a.scope, &workflow],
        )
        .await?
        .get(0);
    if used > limit - length {
        return Ok(());
    }
    let sealed = a.seal(&purpose(workflow, digest), &bytes)?;
    ensure!(
        sealed.len() == length as usize,
        "Unexpected workflow projection encryption overhead"
    );
    tx.execute(
        "INSERT INTO cp_workflow_reads(scope,workflow,policy_sha256,response) VALUES ($1,$2,$3,$4)
         ON CONFLICT(scope,workflow) DO UPDATE SET policy_sha256=excluded.policy_sha256,
           response=excluded.response",
        &[&a.scope, &workflow, &digest, &sealed],
    )
    .await?;
    Ok(())
}

/// Erase the optional encrypted copy along with the canonical workflow's data.
pub(super) async fn remove(tx: &Transaction<'_>, scope: &str, workflow: &str) -> Result<()> {
    tx.execute(
        "DELETE FROM cp_workflow_reads WHERE scope=$1 AND workflow=$2",
        &[&scope, &workflow],
    )
    .await?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use aes_gcm::KeyInit;

    fn actor(tenant: &str) -> Access {
        Access {
            tenant: tenant.into(),
            scope: json!([tenant, "studio"]).to_string(),
            actor: "test".into(),
            roles: Vec::new(),
            owns_bindings: Vec::new(),
            token: None,
            identity: None,
            session: None,
            cipher: Aes256Gcm::new_from_slice(&[3; 32]).unwrap(),
        }
    }

    #[test]
    fn scope_workflow_and_policy_control_projection_reuse() {
        let a = actor("tenant-a");
        let record = json!({"id":"research","format":1,"manifest":{"name":"synthetic"}});
        let plaintext = plaintext(&a, &record).unwrap();
        let sealed = a
            .seal(&purpose("research", "policy-a"), &plaintext)
            .unwrap();
        assert_eq!(sealed.len(), plaintext.len() + ENVELOPE_BYTES);
        assert_eq!(decode(&a, "research", "policy-a", &sealed), Some(record));
        assert!(decode(&a, "different", "policy-a", &sealed).is_none());
        assert!(decode(&a, "research", "policy-b", &sealed).is_none());
        assert!(decode(&actor("tenant-b"), "research", "policy-a", &sealed).is_none());
        let mut tampered = sealed;
        tampered[12] ^= 1;
        assert!(decode(&a, "research", "policy-a", &tampered).is_none());
        assert!(decode(&a, "research", "policy-a", &tampered[..27]).is_none());
    }

    #[test]
    fn even_authenticated_malformed_projections_are_misses() {
        let a = actor("tenant-a");
        let purpose = purpose("research", "policy-a");
        let values = [
            b"not json".to_vec(),
            serde_json::to_vec(&json!({"scope":a.scope,"tenant":"tenant-b",
                "record":{"id":"research","format":1}}))
            .unwrap(),
            serde_json::to_vec(&json!({"scope":"wrong","tenant":a.tenant,
                "record":{"id":"research","format":1}}))
            .unwrap(),
            plaintext(&a, &json!({"id":"wrong","format":1})).unwrap(),
            plaintext(&a, &json!({"id":"research","format":2})).unwrap(),
            plaintext(&a, &json!({"id":"research","format":"1"})).unwrap(),
            plaintext(&a, &json!({"id":"research"})).unwrap(),
        ];
        for value in values {
            let sealed = a.seal(&purpose, &value).unwrap();
            assert!(decode(&a, "research", "policy-a", &sealed).is_none());
        }
    }

    #[test]
    fn each_projection_is_limited_separately_from_scope_storage() {
        assert_eq!(row_limit(8192), 8192);
        assert_eq!(row_limit(2 * 1024 * 1024), 2 * 1024 * 1024);
        assert_eq!(row_limit(64 * 1024 * 1024), 2 * 1024 * 1024);
    }
}

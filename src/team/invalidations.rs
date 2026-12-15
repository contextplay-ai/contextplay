//! Public cache hints from the committed outbox. Only signed records change trusted state.
use super::*;

/// Retain only the identity needed to invalidate a cache. Never copy reasons, prompts or cohorts.
pub(super) fn notice(path: &str, result: &Value) -> Option<Value> {
    let parts: Vec<_> = path.split('/').collect();
    let ["platform", "workflows", workflow, op] = parts.as_slice() else {
        return None;
    };
    let op = if *op == "subject-erase" { "erase" } else { *op };
    let (env, generation) = match op {
        "transitions" => (&result["id"], &result["generation"]),
        "reviews" => (&result["environment"], &result["expected_generation"]),
        "revoke" => (&result["environment"], &result["generation"]),
        "telemetry" if result["stopped"] == true => (&result["environment"], &result["generation"]),
        "erase" => (&Value::Null, &Value::Null),
        _ => return None,
    };
    let mut value =
        json!({"workflow":workflow,"kind":op,"environment":env,"generation":generation});
    if op == "revoke" {
        value["record"] = json!({"environment":env,"generation":generation,"workflow_digest":result["workflow_digest"],
            "version":result["version"],"actor":result["actor"],"state":{"id":env,"generation":generation}});
    }
    Some(value)
}

impl Team {
    /// Project mutations serialize before inserting a notice. Cursor order is commit order within this project.
    pub(super) async fn invalidations(
        &self,
        a: &Access,
        workflow: &str,
        page: &Value,
    ) -> Result<Reply> {
        let cursor = page["cursor"].as_str().unwrap_or("0").parse::<i64>();
        let limit = page["limit"].as_i64().unwrap_or(50);
        let Ok(cursor) = cursor else {
            return Ok(rejected("INVALID_CURSOR", "Use the last returned cursor"));
        };
        if cursor < 0
            || !(1..=100).contains(&limit)
            || workflow.is_empty()
            || workflow.contains('/')
        {
            return Ok(rejected(
                "INVALID_INPUT",
                "Supply a workflow, a nonnegative cursor and a limit from 1 to 100",
            ));
        }
        let db = self.scoped(&a.scope).await?;
        let rows = db
            .query(
                "SELECT id,notice FROM cp_outbox WHERE scope=$1 AND notice->>'workflow'=$2
            AND id>$3 ORDER BY id LIMIT $4",
                &[&a.scope, &workflow, &cursor, &(limit + 1)],
            )
            .await?;
        let mut items = Vec::new();
        let mut last = cursor;
        let now = SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs();
        for row in rows.iter().take(limit as usize) {
            last = row.get(0);
            let mut item: Value = row.get(1);
            item["cursor"] = json!(last.to_string());
            if item["kind"] == "revoke" {
                let record = item
                    .as_object_mut()
                    .context("Invalid notice")?
                    .remove("record")
                    .context("Missing revocation")?;
                let payload = json!({"format":1,"tenant":a.tenant,"project":self.config.project,"workflow":workflow,
                    "kind":"revoke","actor":record["actor"],"issued_at":now,
                    "expires_at":now+u64::from(self.settings.manifest_seconds),"record":record,"cohort_key":null});
                item["attestation"] = self.signed_claims(payload, None)?;
            }
            items.push(item);
        }
        Ok((
            StatusCode::OK,
            json!({"items":items,"next_cursor":last.to_string(),"more":rows.len()>limit as usize}),
        ))
    }
}

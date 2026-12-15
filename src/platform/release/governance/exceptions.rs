//! A narrow exception to the study edit allowlist. Never override runtime,
//! isolation, data access, tool, budget, evaluation or promotion checks.
use super::*;

fn refused() -> Error {
    denied(
        "This study requires a current independent exception for its exact owner, baseline, destination and prompt edit",
    )
}

fn policy<'a>(store: &'a Store) -> Result<&'a GovernanceRoster> {
    let roster = authority(store)?;
    if roster.exception_seconds == 0 {
        return Err(refused());
    }
    bootstrap(store)?;
    Ok(roster)
}

pub(in crate::platform) fn request(store: &Store, input: Value) -> Result<Value> {
    let roster = policy(store)?;
    let expiry = input["expires_at"].as_u64().ok_or_else(refused)?;
    let at = now();
    if !permits(roster, "replay", store.actor)
        || input["owner"] != store.actor
        || !(at < expiry && expiry <= at + roster.exception_seconds)
        || ["reason", "controls", "exposure"].iter().any(|key| {
            input[key]
                .as_str()
                .is_none_or(|s| s.trim().is_empty() || s.len() > 1024)
        })
        || input.as_object().is_none_or(|fields| fields.len() != 8)
    {
        return Err(refused());
    }
    let env = identifier(required_str(&input, "environment")?)?;
    if input["baseline"] != environment_state(store, env)?["version"] {
        return Err(refused());
    }
    let baseline = store.get("versions", required_str(&input, "baseline")?)?;
    let dimension = &input["dimension"];
    let path = required_str(dimension, "path")?;
    let parts = path.split('/').collect::<Vec<_>>();
    let ["", agent, call, field @ ("system_prompt" | "user_prompt")] = parts.as_slice() else {
        return Err(refused());
    };
    let original = &baseline["effective_context"][agent][call][field];
    let allowed = &store.service.config.platform.evaluation.allowed_edit_paths;
    if !original.is_string()
        || dimension.as_object().is_none_or(|d| d.len() != 2)
        || allowed.is_empty()
        || allowed.iter().any(|rule| {
            rule.split('/')
                .zip(&parts)
                .all(|(a, b)| a == "*" || a == *b)
        })
        || dimension["values"].as_array().is_none_or(|values| {
            values.is_empty()
                || values.len() > store.service.config.platform.max_trials
                || values.iter().any(|v| {
                    v.as_str().is_none_or(|s| s.trim().is_empty())
                        || template_reads(original) != template_reads(v)
                })
        })
    {
        return Err(refused());
    }
    let (policy, worker) = evidence_build(store)?;
    let mut document = input;
    document["id"] = json!(new_id());
    document["actor"] = json!(store.actor);
    document["created_at"] = json!(at);
    document["policy_digest"] = json!(policy);
    document["worker_digest"] = json!(worker);
    store.service.require_current_until_commit(expiry);
    store.put("exceptions", &document)?;
    Ok(document)
}

pub(in crate::platform) fn decide(store: &Store, input: Value) -> Result<Value> {
    let roster = policy(store)?;
    let exception = store.get("exceptions", required_str(&input, "exception")?)?;
    let action = required_str(&input, "decision")?;
    if !matches!(action, "approve" | "reject")
        || exception["actor"] == store.actor
        || !permits(roster, "security_reviewer", store.actor)
    {
        return Err(refused());
    }
    if action == "approve" {
        let (policy, worker) = evidence_build(store)?;
        let expiry = exception["expires_at"].as_u64().ok_or_else(refused)?;
        if expiry <= now()
            || exception["policy_digest"] != policy
            || exception["worker_digest"] != worker
            || !permits(roster, "replay", required_str(&exception, "actor")?)
        {
            return Err(refused());
        }
        store.service.require_current_until_commit(expiry);
    }
    let row = json!({"id":new_id(),"actor":store.actor,"exception":exception["id"],"request_digest":digest(&exception),
        "environment":exception["environment"],"expires_at":exception["expires_at"],"decision":action,"created_at":now()});
    store.put("exception-decisions", &row)?;
    Ok(row)
}

fn active(store: &Store, id: &str, owner: &str) -> Result<Value> {
    let roster = policy(store)?;
    let decision = store.get("exception-decisions", id)?;
    let exception = store.get("exceptions", required_str(&decision, "exception")?)?;
    let reviewer = required_str(&decision, "actor")?;
    let latest = store
        .items("exception-decisions")?
        .into_iter()
        .find(|d| d["exception"] == exception["id"]);
    let (policy, worker) = evidence_build(store)?;
    let expiry = exception["expires_at"].as_u64().ok_or_else(refused)?;
    if expiry <= now()
        || decision["decision"] != "approve"
        || latest.is_none_or(|d| d["id"] != id)
        || !permits(roster, "security_reviewer", reviewer)
        || reviewer == owner
        || exception["actor"] != owner
        || !permits(roster, "replay", owner)
        || decision["request_digest"] != digest(&exception)
        || exception["policy_digest"] != policy
        || exception["worker_digest"] != worker
    {
        return Err(refused());
    }
    store.service.require_current_until_commit(expiry);
    Ok(exception)
}

pub(in crate::platform) fn admit(store: &Store, input: &Value) -> Result<Option<Value>> {
    if input.get("exception").is_none() {
        return Ok(None);
    }
    let id = required_str(input, "exception")?;
    let exception = active(store, id, store.actor)?;
    if input["scope"] != "workflow"
        || exception["baseline"] != input["baseline"]
        || input["dimensions"] != json!([exception["dimension"]])
        || environment_state(store, required_str(&exception, "environment")?)?["version"]
            != input["baseline"]
    {
        return Err(refused());
    }
    Ok(Some(
        json!({"decision":id,"request":exception["id"],"environment":exception["environment"],
        "expires_at":exception["expires_at"],"dimension_digest":digest(&exception["dimension"])}),
    ))
}

pub(super) fn verify(store: &Store, experiment: &Value, env: &str) -> Result<()> {
    let grant = &experiment["evidence"]["claim"]["exception"];
    if experiment["exception"] != *grant {
        return Err(refused());
    }
    if grant.is_null() {
        return Ok(());
    }
    let exception = active(
        store,
        required_str(grant, "decision")?,
        required_str(experiment, "actor")?,
    )?;
    if (env != "staging" && exception["environment"] != env)
        || grant["request"] != exception["id"]
        || experiment["baseline"] != exception["baseline"]
        || experiment["dimensions"] != json!([exception["dimension"]])
        || grant["dimension_digest"] != digest(&exception["dimension"])
        || grant["expires_at"] != exception["expires_at"]
    {
        return Err(refused());
    }
    Ok(())
}

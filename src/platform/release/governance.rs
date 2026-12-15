//! Team-only approval chains, accountable reversals and release decision records.
use super::*;
pub(in crate::platform) mod exceptions;
use crate::GovernanceRoster;
use std::collections::BTreeMap;

const SPECIALISTS: [&str; 3] = ["data_owner", "security_reviewer", "service_owner"];
const PLAN_FIELDS: [&str; 7] = [
    "compatibility_plan",
    "purpose",
    "data_flow",
    "destination",
    "permissions",
    "isolation_test",
    "rollback_test",
];

fn denied(message: &str) -> Error {
    Error::new("POLICY_DENIED", message)
}

fn authority<'a>(store: &'a Store) -> Result<&'a GovernanceRoster> {
    store
        .service
        .governance
        .as_deref()
        .filter(|_| store.team)
        .ok_or_else(|| denied("A governed team is required"))
}

fn permits(roster: &GovernanceRoster, duty: &str, actor: &str) -> bool {
    roster
        .duties
        .get(duty)
        .is_some_and(|names| names.contains(actor))
}

/// Compare the bytes actually being parsed to the catalog bound in the policy transaction.
pub(in crate::platform) fn check_catalog(
    service: &crate::Service,
    id: &str,
    bytes: &[u8],
) -> Result<()> {
    use sha2::{Digest, Sha256};
    if let Some(authority) = &service.governance
        && authority.catalog.get(id) != Some(&format!("{:x}", Sha256::digest(bytes)))
    {
        return Err(denied(
            "The catalog differs from the bound governance policy",
        ));
    }
    Ok(())
}

/// An editor cannot make an imported application the production default by
/// choosing its ID or by providing a different context at registration.
pub(in crate::platform) fn bootstrap(store: &Store) -> Result<()> {
    if store.service.governance.is_none() {
        return Ok(());
    }
    if !store.team || !store.service.config.platform.rollout.enabled {
        return Err(denied("A governed release requires team rollout"));
    }
    verify_registration(store)
}

/// Bind retention and release operations to the current locked catalog document.
pub(in crate::platform) fn verify_registration(store: &Store) -> Result<()> {
    let failure =
        || denied("This operation requires the current operator catalog and registered default");
    let file = store
        .service
        .config
        .platform
        .workflows
        .get(store.id)
        .ok_or_else(failure)?;
    let raw = fs::read(file).map_err(|_| failure())?;
    check_catalog(store.service, store.id, &raw)?;
    let (manifest, lock) = authoring::lock(crate::decode_platform_document(&raw)?)?;
    let version = version_id(&json!(digest(&manifest)), &json!({}), None);
    if store.workflow["trusted_catalog"] != true
        || store.workflow["default_version"] != version
        || store.workflow["manifest"] != manifest
        || store.workflow["lock"] != lock
    {
        return Err(failure());
    }
    Ok(())
}

#[derive(Debug, serde::Serialize)]
struct Impact {
    change_class: &'static str,
    bindings: BTreeMap<String, Vec<String>>,
    downstream_agents: BTreeSet<String>,
    /// Catalog identities whose declared dimensions intersect the evaluated diff.
    /// Preserve historical decisions when no shared component is touched.
    #[serde(skip_serializing_if = "BTreeMap::is_empty")]
    registered_components: BTreeMap<String, String>,
}

fn template_reads(text: &Value) -> Vec<&str> {
    text.as_str()
        .unwrap_or_default()
        .split("{{")
        .skip(1)
        .map(|s| {
            s.split_once("}}")
                .map_or(s, |(reference, _)| reference)
                .trim()
        })
        .collect()
}

fn classify(before: &Value, after: &Value, edges: &Value, lock: &Value) -> Result<Impact> {
    let invalid_shape = || denied("Cannot reconstruct the release impact");
    let mut bindings = BTreeMap::new();
    let mut downstream_agents = BTreeSet::new();
    let mut data = false;
    let mut shared = false;
    for (agent, calls) in after.as_object().ok_or_else(invalid_shape)? {
        for (call, context) in calls.as_object().ok_or_else(invalid_shape)? {
            let base = &before[agent][call];
            let mut changed = Vec::new();
            for (field, value) in context.as_object().ok_or_else(invalid_shape)? {
                if base[field] == *value {
                    continue;
                }
                match field.as_str() {
                    "system_prompt" | "user_prompt" => {
                        data |= template_reads(&base[field]) != template_reads(value)
                    }
                    "few_shot" => {
                        shared = true;
                        // Example turns are templates too. Inserting, removing
                        // or moving a source between roles needs data review.
                        data |= [&base[field], value].iter().any(|turns| {
                            turns.as_array().is_none_or(|examples| {
                                examples.iter().any(|turn| {
                                    ["user", "assistant"]
                                        .iter()
                                        .any(|role| !template_reads(&turn[role]).is_empty())
                                })
                            })
                        });
                    }
                    "context_window" => shared = true,
                    _ => data = true,
                }
                changed.push(field.clone());
            }
            if !changed.is_empty() {
                downstream_agents.insert(agent.clone());
                bindings.insert(format!("{agent}/{call}"), changed);
            }
        }
    }
    if bindings.is_empty() {
        return Err(denied("The winning version has no effective change"));
    }
    // Use the trusted registration, never a proposal label. A manual override or
    // optimizer can affect the same component without a component revision record.
    let mut registered_components = BTreeMap::new();
    if let Some(entries) = lock.get("components") {
        for (component, entry) in entries.as_object().ok_or_else(invalid_shape)? {
            let uses = entry["bindings"].as_object().ok_or_else(invalid_shape)?;
            for (binding, dimensions) in uses {
                let dimensions = dimensions.as_array().ok_or_else(invalid_shape)?;
                if let Some(changes) = bindings.get(binding)
                    && changes
                        .iter()
                        .any(|field| dimensions.iter().any(|d| d == field))
                {
                    registered_components.insert(
                        component.clone(),
                        required_str(entry, "revision")?.to_owned(),
                    );
                    break;
                }
            }
        }
    }
    loop {
        let previous = downstream_agents.len();
        for edge in edges.as_array().ok_or_else(invalid_shape)? {
            if downstream_agents.contains(required_str(edge, "from")?) {
                downstream_agents.insert(required_str(edge, "to")?.to_owned());
            }
        }
        if previous == downstream_agents.len() {
            break;
        }
    }
    let change_class = if data {
        "data"
    } else if shared || bindings.len() > 1 || !registered_components.is_empty() {
        "shared"
    } else {
        "routine"
    };
    Ok(Impact {
        change_class,
        bindings,
        downstream_agents,
        registered_components,
    })
}

fn impact(store: &Store, experiment: &Value, actor: &str) -> Result<Impact> {
    let baseline = store.get("versions", required_str(experiment, "baseline")?)?;
    let candidate = store.get("versions", required_str(experiment, "winner_version")?)?;
    if experiment["actor"] == actor || candidate["actor"] == actor {
        return Err(denied("A release author cannot approve their own change"));
    }
    for version in [&baseline, &candidate] {
        if version["workflow_digest"] != store.workflow["discovery"]["workflow_digest"]
            || version["id"]
                != version_id(
                    &version["workflow_digest"],
                    &version["context"],
                    version["parent_version"].as_str(),
                )
            || version["effective_context"] != effective_context(store, &version["context"])
        {
            return Err(denied(
                "Version does not match its registered release context",
            ));
        }
    }
    classify(
        &baseline["effective_context"],
        &candidate["effective_context"],
        &store.workflow["discovery"]["edges"],
        &store.workflow["lock"],
    )
}

fn plan_hash(class: &str, plan: &Value) -> Result<String> {
    let required = match class {
        "shared" => 1,
        "data" => 7,
        _ => 0,
    };
    if required == 0 && plan.is_null() {
        return Ok(digest(plan));
    }
    if plan
        .as_object()
        .is_none_or(|fields| fields.len() != required)
        || PLAN_FIELDS[..required].iter().any(|field| {
            plan[*field]
                .as_str()
                .is_none_or(|s| s.trim().is_empty() || s.len() > 1024)
        })
    {
        return Err(denied(
            "Supply the exact compatibility and control evidence for the change class",
        ));
    }
    Ok(digest(plan))
}

fn owned(roster: &GovernanceRoster, actor: &str, binding: &str) -> bool {
    roster
        .owners
        .get(binding)
        .is_some_and(|owners| owners.contains(actor))
}

pub(in crate::platform) fn signoff(store: &Store, input: Value) -> Result<Value> {
    let roster = authority(store)?;
    bootstrap(store)?;
    let env = identifier(required_str(&input, "environment")?)?;
    let generation = require_generation(&input, &environment_state(store, env)?)?;
    let experiment = store.get("experiments", required_str(&input, "experiment")?)?;
    let claim = verify_evidence(store, &experiment)?;
    exceptions::verify(store, &experiment, env)?;
    let impact = impact(store, &experiment, store.actor)?;
    let duty = required_str(&input, "duty")?;
    let decision = required_str(&input, "decision")?;
    if !matches!(decision, "approve" | "reject") {
        return Err(invalid("Unknown signoff decision"));
    }
    let bindings: Vec<_> = impact
        .bindings
        .keys()
        .filter(|key| owned(roster, store.actor, key))
        .collect();
    let allowed = if duty == "binding_owner" {
        impact.change_class != "routine" && !bindings.is_empty()
    } else {
        SPECIALISTS.contains(&duty) && impact.change_class == "data"
    };
    if !allowed || !permits(roster, duty, store.actor) {
        return Err(denied("Signoff authority is missing for this change"));
    }
    let plan_digest = plan_hash(impact.change_class, &input["plan"])?;
    store
        .service
        .require_current_until_commit(claim["expires_at"].as_u64().unwrap_or_default());
    let record = json!({"id":new_id(),"environment":env,"expected_generation":generation,
        "experiment":experiment["id"],"evidence":experiment["evidence"]["digest"],"version":claim["candidate"],
        "change_class":impact.change_class,"impact":impact,"plan":input["plan"],"plan_digest":plan_digest,
        "policy_digest":claim["policy_digest"],"worker_digest":claim["worker_digest"],"workflow_digest":claim["workflow_digest"],
        "duty":duty,"decision":decision,"actor":store.actor,"bindings":bindings,"expires_at":claim["expires_at"],"created_at":now()});
    store.put("signoffs", &record)?;
    Ok(record)
}

// Select the latest decision for every required seat before checking its
// authority. A withdrawal or removal never reveals an older approval.
fn approvals(store: &Store, review: &Value, impact: &Impact) -> Result<Vec<String>> {
    let roster = authority(store)?;
    let reviewer = required_str(review, "reviewer")?;
    if !permits(roster, "reviewer", reviewer) {
        return Err(denied("Reviewer authority is no longer current"));
    }
    if impact.change_class == "routine" {
        return Ok(vec![]);
    }
    let rows = store.items("signoffs")?;
    let mut seats = impact
        .bindings
        .keys()
        .map(|name| ("binding_owner", Some(name)))
        .collect::<Vec<_>>();
    if impact.change_class == "data" {
        seats.extend(SPECIALISTS.iter().map(|s| (*s, None)));
    }
    let mut principals = BTreeMap::from([(reviewer, "reviewer")]);
    let mut ids = BTreeSet::new();
    for (duty, binding) in seats {
        let failure = || {
            denied(
                "Each affected binding and required specialist needs independent current approval of this plan",
            )
        };
        let row = rows
            .iter()
            .find(|row| {
                row["duty"] == duty
                    && ["environment", "experiment"]
                        .iter()
                        .all(|key| row[key] == review[key])
                    && binding.is_none_or(|key| {
                        row["bindings"]
                            .as_array()
                            .is_some_and(|list| list.iter().any(|b| b == key))
                    })
            })
            .ok_or_else(failure)?;
        let actor = required_str(row, "actor")?;
        if row["decision"] != "approve"
            || row["expected_generation"] != review["expected_generation"]
            || !permits(roster, duty, actor)
            || binding.is_some_and(|b| !owned(roster, actor, b))
            || principals
                .insert(actor, duty)
                .is_some_and(|other| other != duty)
            || [
                "version",
                "evidence",
                "workflow_digest",
                "worker_digest",
                "policy_digest",
                "expires_at",
                "change_class",
                "impact",
                "plan_digest",
            ]
            .iter()
            .any(|k| row[k] != review[k])
        {
            return Err(failure());
        }
        ids.insert(required_str(row, "id")?.to_owned());
    }
    Ok(ids.into_iter().collect())
}

pub(super) fn authorize_review(
    store: &Store,
    input: &Value,
    experiment: &Value,
    state: &Value,
    review: &mut Value,
) -> Result<()> {
    if store.service.governance.is_none() {
        return Ok(());
    }
    bootstrap(store)?;
    require_generation(input, state)?;
    if !permits(authority(store)?, "reviewer", store.actor) {
        return Err(denied("A current human release reviewer is required"));
    }
    if review["decision"] != "approve" {
        return Ok(());
    }
    exceptions::verify(store, experiment, required_str(review, "environment")?)?;
    let impact = impact(store, experiment, store.actor)?;
    review["change_class"] = json!(impact.change_class);
    review["impact"] = json!(impact);
    review["plan_digest"] = json!(plan_hash(impact.change_class, &input["plan"])?);
    review["signoffs"] = json!(approvals(store, review, &impact)?);
    store
        .service
        .require_current_until_commit(review["expires_at"].as_u64().unwrap_or_default());
    Ok(())
}

pub(super) fn current(store: &Store, review: &Value) -> Result<bool> {
    if store.service.governance.is_none() {
        return Ok(true);
    }
    let experiment = store.get("experiments", required_str(review, "experiment")?)?;
    if let Err(error) = exceptions::verify(store, &experiment, required_str(review, "environment")?)
    {
        if error.code == "POLICY_DENIED" {
            return Ok(false);
        }
        return Err(error);
    }
    let impact = impact(store, &experiment, required_str(review, "reviewer")?)?;
    if review["change_class"] != impact.change_class || review["impact"] != json!(impact) {
        return Ok(false);
    }
    match approvals(store, review, &impact) {
        Ok(ids) => Ok(review["signoffs"] == json!(ids)),
        Err(error) if error.code == "POLICY_DENIED" => Ok(false),
        Err(error) => Err(error),
    }
}

pub(super) fn authorize_activation(
    store: &Store,
    review: &Value,
    state: &Value,
    action: &str,
) -> Result<()> {
    if store.service.governance.is_none() {
        return Ok(());
    }
    bootstrap(store)?;
    if !permits(authority(store)?, "publisher", store.actor) || !current(store, review)? {
        return Err(denied("The release approval chain has changed"));
    }
    if store.items("environments")?.iter().any(has_pending) {
        return Err(denied(
            "An independent incident follow-up is required before the next release",
        ));
    }
    if (action == "promote" || state["canary"].is_object() && action == "canary")
        && (state["canary"]["review"] != review["id"]
            || state["canary"]["evidence"] != review["evidence"])
    {
        return Err(denied(
            "Use the exact review and evidence that opened the monitored canary",
        ));
    }
    store
        .service
        .require_current_until_commit(review["expires_at"].as_u64().unwrap_or_default());
    Ok(())
}

fn has_pending(state: &Value) -> bool {
    state["pending_followups"]
        .as_array()
        .is_some_and(|items| !items.is_empty())
}

pub(super) fn rollback_target(
    store: &Store,
    environment: &str,
    target: &str,
    source: Option<&Value>,
) -> Result<()> {
    if store.service.governance.is_none() {
        return Ok(());
    }
    bootstrap(store)?;
    if store.workflow["default_version"] == target {
        return Ok(());
    }
    // A temporary exception never grants standing emergency restoration authority.
    let source = source.ok_or_else(|| denied("Missing stable release"))?;
    let review = store.get("reviews", required_str(source, "review")?)?;
    let experiment = store.get("experiments", required_str(&review, "experiment")?)?;
    let evidence = &experiment["evidence"];
    if source["governed"] != true
        || source["version"] != target
        || review["version"] != target
        || review["decision"] != "approve"
        || review["environment"] != environment
        || experiment["winner_version"] != target
        || !experiment["exception"].is_null()
        || !evidence["claim"]["exception"].is_null()
        || evidence["digest"] != digest(&evidence["claim"])
        || review["evidence"] != evidence["digest"]
        || source["evidence"] != review["evidence"]
        || review["workflow_digest"] != store.workflow["discovery"]["workflow_digest"]
    {
        return Err(denied("Rollback requires ordinary governed evidence"));
    }
    let published = store.items("audit")?.into_iter().any(|event| {
        event["environment"] == environment
            && event["state"]["version"] == target
            && event["action"]
                == if environment == "staging" {
                    "stage"
                } else {
                    "promote"
                }
            && event["state"]["governed"] == true
            && event["review"] == source["review"]
            && event["evidence"] == source["evidence"]
    });
    if !published {
        return Err(denied(
            "Rollback requires a previously governed stable version",
        ));
    }
    Ok(())
}

/// Stable allocations survive review expiry. Reject pre-policy history on opt-in.
pub(super) fn stable(store: &Store, state: &Value) -> Result<()> {
    if store.service.governance.is_some()
        && state["version"] != store.workflow["default_version"]
        && state["version"].is_string()
        && state["governed"] != true
    {
        return Err(denied(
            "The active stable release has no governed publication",
        ));
    }
    Ok(())
}

pub(super) fn emergency(
    store: &Store,
    input: &Value,
    previous: &Value,
    next: &mut Value,
    action: &str,
) -> Result<()> {
    if store.service.governance.is_none() {
        return Ok(());
    }
    let roster = authority(store)?;
    let duty = if action == "revoke" {
        "emergency"
    } else {
        "on_call"
    };
    let health = &input["health"];
    let at = now();
    if !permits(roster, duty, store.actor)
        || input["incident"]
            .as_str()
            .is_none_or(|v| identifier(v).is_err())
        || health.as_object().is_none_or(|v| v.len() != 3)
        || health["observed_at"]
            .as_u64()
            .is_none_or(|t| t > at || at - t > 300)
        || health["error_rate"]
            .as_f64()
            .is_none_or(|v| !(0.0..=1.0).contains(&v))
        || health["latency_ms"]
            .as_f64()
            .is_none_or(|v| !(0.0..=86_400_000.0).contains(&v))
    {
        return Err(denied(
            "An on-call publisher, incident reference and recent health observation are required",
        ));
    }
    let id = new_id();
    let mut pending = previous["pending_followups"]
        .as_array()
        .cloned()
        .unwrap_or_default();
    pending.push(json!(id));
    next["pending_followups"] = json!(pending);
    if action == "rollback" || previous["version"] != next["version"] {
        next["governed"] = json!(true);
    }
    let incident = json!({"id":id,"incident":input["incident"],"health":health,"action":action,"actor":store.actor,
        "environment":previous["id"],"generation":next["generation"],"before":previous["version"],"after":next["version"],
        "policy_digest":monitoring::policy_digest(store),"created_at":at,"due_at":at+roster.followup_seconds});
    store.put("incidents", &incident)
}

pub(in crate::platform) fn followup(store: &Store, input: Value) -> Result<Value> {
    let roster = authority(store)?;
    let incident = store.get("incidents", required_str(&input, "incident_id")?)?;
    if !permits(roster, "reviewer", store.actor) || incident["actor"] == store.actor {
        return Err(denied(
            "Incident follow-up requires an independent reviewer",
        ));
    }
    if required_str(&input, "notes")?.len() > 2048 {
        return Err(invalid("Follow-up notes exceed 2048 bytes"));
    }
    let mut state = environment_state(store, required_str(&incident, "environment")?)?;
    let mut pending = state["pending_followups"]
        .as_array()
        .cloned()
        .unwrap_or_default();
    let count = pending.len();
    pending.retain(|item| item != &incident["id"]);
    if count == pending.len() {
        return Err(Error::new("CONFLICT", "The incident is already closed"));
    }
    state["pending_followups"] = json!(pending);
    store.replace("environments", &state)?;
    let at = now();
    let record = json!({"id":incident["id"],"environment":incident["environment"],"incident_id":incident["id"],
        "actor":store.actor,"notes":input["notes"],"late":incident["due_at"].as_u64().unwrap_or_default()<at,"created_at":at});
    store.put("followups", &record)?;
    Ok(record)
}

/// Keep a chained, payload-free index separate from telemetry and private plans.
pub(in crate::platform) fn record(
    store: &Store,
    endpoint: &str,
    key: &str,
    response: &Value,
) -> Result<()> {
    if store.service.governance.is_none()
        || !(matches!(
            endpoint,
            "exceptions"
                | "binding-renames"
                | "binding-archives"
                | "revision-scan"
                | "revision-collect"
                | "binding-decisions"
                | "exception-decisions"
                | "signoffs"
                | "reviews"
                | "transitions"
                | "revoke"
                | "followups"
        ) || endpoint == "telemetry" && response["stopped"] == true)
    {
        return Ok(());
    }
    // A directory decision shares the workflow chain but has no release environment.
    let directory = matches!(
        endpoint,
        "binding-renames"
            | "binding-archives"
            | "binding-decisions"
            | "revision-scan"
            | "revision-collect"
    );
    let env = match endpoint {
        "transitions" => required_str(response, "id")?,
        _ if directory => "",
        _ => required_str(response, "environment")?,
    };
    let state = if matches!(endpoint, "revision-scan" | "revision-collect") {
        json!({"generation":0})
    } else if directory {
        json!({"generation":response["generation"]})
    } else {
        environment_state(store, env)?
    };
    let event = if matches!(endpoint, "transitions" | "revoke" | "telemetry") {
        store.get("audit", &format!("{}-{}", env, state["generation"]))?
    } else {
        Value::Null
    };
    let prior:Option<Value>=store.db.query_row(
        "SELECT value FROM platform_objects WHERE project=?1 AND workflow=?2 AND resource='decisions' ORDER BY rowid DESC LIMIT 1",
        params![store.project,store.id], |row|row.get::<_,String>(0)
    ).optional()?.map(|s|decode(&s)).transpose()?;
    let ordinal = match &prior {
        None => 1,
        Some(row) => row["ordinal"]
            .as_u64()
            .and_then(|v| v.checked_add(1))
            .ok_or_else(|| Error::new("STORAGE_ERROR", "Invalid prior governance decision"))?,
    };
    let action = event["action"].as_str().unwrap_or(endpoint);
    let duty = match action {
        "revoke" | "rollback" => "on_call",
        "reviews" | "followups" => "reviewer",
        "exceptions" => "replay",
        "exception-decisions" => "security_reviewer",
        "binding-renames" | "binding-archives" => "editor",
        "revision-scan" | "revision-collect" => "eraser",
        "signoffs" | "binding-decisions" => required_str(response, "duty")?,
        "automatic_rollback" => "runtime",
        _ => "publisher",
    };
    let mut entry = json!({"id":new_id(),"project":store.project,"workflow":store.id,"environment":env,"actor":store.actor,
        "request_digest":digest(&key),"generation":state["generation"],"record":response["id"],"operation":endpoint,
        "ordinal":ordinal,"action":action,"authority":duty,"epoch":authority(store)?.epoch,
        "before":event["previous"].get("version").unwrap_or(&state["version"]),"after":state["version"],"record_digest":digest(response),
        "policy_digest":monitoring::policy_digest(store),"evidence":if event.is_object(){&event["evidence"]}else{&response["evidence"]},
        "decision":response.get("decision").cloned().unwrap_or_else(||json!("accepted")),"outcome":"committed",
        "parent":prior.as_ref().map(|entry|&entry["digest"]),"created_at":now()});
    if directory {
        entry["environment"] = Value::Null;
        entry["proposal_digest"] = response["proposal_digest"].clone();
        entry["status"] = response["status"].clone();
    } else {
        entry["before_state_digest"] = json!(digest(event.get("previous").unwrap_or(&state)));
        entry["after_state_digest"] = json!(digest(&state));
    }
    if event.is_object() {
        entry["review"] = event["review"]
            .as_str()
            .map_or_else(|| state["review"].clone(), |id| json!(id));
        if entry["evidence"].is_null() {
            entry["evidence"] = state["evidence"].clone();
        }
    }
    entry["digest"] = json!(digest(&entry));
    store.put("decisions", &entry)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn example_turn_reads_require_data_approval() {
        let original = json!({"worker":{"first":{"few_shot":[]}}});
        for (text, expected) in [("synthetic", "shared"), ("{{ entry.query }}", "data")] {
            let after =
                json!({"worker":{"first":{"few_shot":[{"user":"Example","assistant":text}]}}});
            assert_eq!(
                classify(&original, &after, &json!([]), &json!({}))
                    .unwrap()
                    .change_class,
                expected
            );
            assert_eq!(
                classify(&after, &original, &json!([]), &json!({}))
                    .unwrap()
                    .change_class,
                expected
            );
        }
    }

    #[test]
    fn effective_read_changes_and_transitive_consumers_are_in_scope() {
        let base = json!({"a":{"title":{"system_prompt":"Summarize {{ entry.query }}"}}});
        let changed = json!({"a":{"title":{"system_prompt":"Describe {{ upstream.reader }}"}}});
        let edges = json!([{"from":"b","to":"c"},{"from":"a","to":"b"}]);
        let result = classify(&base, &changed, &edges, &json!({})).unwrap();
        assert_eq!(result.change_class, "data");
        assert_eq!(
            result.downstream_agents.into_iter().collect::<Vec<_>>(),
            ["a", "b", "c"]
        );
        assert!(classify(&base, &base, &edges, &json!({})).is_err());
    }

    #[test]
    fn declared_component_ownership_applies_to_equivalent_manual_edits() {
        let lock = json!({"components":{"style":{"revision":"r1","bindings":{"a/title":["system_prompt"]}}}});
        let base = json!({"a":{"title":{"system_prompt":"Concise","user_prompt":"Explain"}}});
        for (field, value, class) in [
            ("system_prompt", "Be brief", "shared"),
            ("system_prompt", "Use {{ entry.source }}", "data"),
            ("user_prompt", "Demonstrate", "routine"),
        ] {
            let mut candidate = base.clone();
            candidate["a"]["title"][field] = json!(value);
            let result = classify(&base, &candidate, &json!([]), &lock).unwrap();
            assert_eq!(result.change_class, class);
            let report = json!(result);
            if class == "routine" {
                assert!(report.get("registered_components").is_none());
            } else {
                assert_eq!(report["registered_components"], json!({"style":"r1"}));
                assert!(plan_hash(class, &Value::Null).is_err());
            }
        }
    }
}

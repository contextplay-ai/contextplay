//! Immutable evidence review and compare-and-swap environment resolution.

use super::*;

pub(super) mod governance;
mod monitoring;

pub(super) fn telemetry(store: &Store, input: Value) -> Result<Value> {
    monitoring::record_sample(store, input)
}

pub(super) fn revoke(store: &Store, input: Value) -> Result<Value> {
    monitoring::revoke_version(store, input)
}

pub(super) fn validate_receipt(store: &Store, response: &Value) -> Result<()> {
    governance::bootstrap(store)?;
    monitoring::verify_pin(
        store,
        required_str(response, "environment")?,
        required_str(response, "pin_id")?,
    )?;
    Ok(())
}

pub(super) fn evidence_build(store: &Store) -> Result<(String, String)> {
    Ok((
        monitoring::policy_digest(store),
        monitoring::worker_digest(store)?,
    ))
}

const POLICY: &str = "platform-release-v1";

pub(super) fn review(store: &Store, input: Value) -> Result<Value> {
    let environment = identifier(required_str(&input, "environment")?)?;
    let experiment = store.get("experiments", required_str(&input, "experiment")?)?;
    let decision = required_str(&input, "decision")?;
    if !matches!(decision, "approve" | "reject") {
        return Err(invalid("decision must be approve or reject"));
    }
    if store.team && experiment["actor"] == store.actor {
        return Err(Error::new(
            "POLICY_DENIED",
            "The experiment author cannot approve or reject their own release evidence",
        ));
    }
    let evidence = if decision == "approve" {
        Some(verify_evidence(store, &experiment)?)
    } else {
        None
    };
    if let Some(evidence) = evidence
        && store.team
    {
        let version = store.get("versions", required_str(evidence, "candidate")?)?;
        if version["actor"] == store.actor {
            return Err(Error::new(
                "POLICY_DENIED",
                "The candidate author cannot approve their own release evidence",
            ));
        }
    }
    let current = environment_state(store, environment)?;
    let mut review = json!({"id":new_id(),"experiment":experiment["id"],"environment":environment,"decision":decision,
        "version":experiment["winner_version"],"evidence":experiment["evidence"]["digest"],
        "expected_generation":current["generation"],"reviewer":store.actor,"notes":input["notes"],
        "workflow_digest":store.workflow["discovery"]["workflow_digest"],
        "policy_digest":evidence.map(|claim| &claim["policy_digest"]),"worker_digest":evidence.map(|claim| &claim["worker_digest"]),
        "expires_at":evidence.map(|claim| &claim["expires_at"]),"created_at":now()});
    if store
        .service
        .team_reviewers
        .as_ref()
        .is_some_and(|(_, federated)| *federated)
    {
        review["federated"] = json!(true);
    }
    if let Some(epoch) = &store.service.team_review_epoch {
        review["review_epoch"] = json!(epoch);
    }
    governance::authorize_review(store, &input, &experiment, &current, &mut review)?;
    store.put("reviews", &review)?;
    Ok(review)
}

fn verify_evidence<'a>(store: &Store, experiment: &'a Value) -> Result<&'a Value> {
    let evidence = &experiment["evidence"];
    let claim = &evidence["claim"];
    let (policy, worker) = evidence_build(store)?;
    if !claim.is_object()
        || evidence["digest"] != digest(claim)
        || claim["workflow_digest"] != store.workflow["discovery"]["workflow_digest"]
        || claim["policy"] != POLICY
        || claim["policy_digest"] != policy
        || claim["worker_digest"] != worker
        || claim["scope"] != "workflow"
        || claim["execution"] != "offline"
        || claim["grader"] != "assertions-v1"
        || claim["experiment"] != experiment["id"]
        || claim["baseline"] != experiment["baseline"]
        || claim["candidate"] != experiment["winner_version"]
        || claim["dataset"] != experiment["dataset"]
        || claim["selection"] != experiment["selection_dataset"]
        || claim["holdout"] != experiment["holdout_dataset"]
        || claim["results"] != experiment["holdout"]
        || claim["pairing"] != experiment["pairing"]
        || claim["pairing"]["seed"] != experiment["id"]
        || claim["pairing"]["method"] != super::evaluation::statistics::ORDER_METHOD
        || claim["paired_quality"] != claim["results"]["paired_quality"]
        || !super::evaluation::statistics::satisfies_floor(
            &claim["paired_quality"],
            &store.service.config.platform.evaluation,
        )
        || claim["results"]["eligible"] != true
        || claim["results"]["completed_pairs"].as_u64().unwrap_or(0) == 0
        || claim["expires_at"].as_u64().unwrap_or(0) <= now()
    {
        return Err(Error::new(
            "POLICY_DENIED",
            "A complete, matching and current independent holdout is required",
        ));
    }
    store.get("versions", required_str(claim, "candidate")?)?;
    Ok(claim)
}

fn environment_state(store: &Store, environment: &str) -> Result<Value> {
    Ok(store.optional("environments",environment)?.unwrap_or_else(||
        json!({"id":environment,"generation":0,"version":store.workflow["default_version"],"previous":null,"canary":null})
    ))
}

fn reviewer_current(store: &Store, review: &Value) -> bool {
    if let Some(epoch) = &store.service.team_review_epoch
        && review["review_epoch"].as_str() != Some(epoch.as_str())
    {
        return false;
    }
    match &store.service.team_reviewers {
        Some((names, federated)) => {
            (review["federated"] == true) == *federated
                && review["reviewer"]
                    .as_str()
                    .is_some_and(|actor| names.contains(actor))
        }
        None => review["federated"] != true,
    }
}

/// Only the exact current approval may authorize a provisional allocation.
/// A stable production release keeps serving after its review window closes.
fn allocation_expiry(
    store: &Store,
    environment: &str,
    allocation: &Value,
    policy: &str,
    build: &str,
) -> Result<Option<u64>> {
    let Some(id) = allocation["review"].as_str() else {
        return Ok(None);
    };
    let review = store.get("reviews", id)?;
    let expires = review["expires_at"].as_u64().unwrap_or_default();
    if !reviewer_current(store, &review)
        || review["environment"] != environment
        || review["decision"] != "approve"
        || review["version"] != allocation["version"]
        || review["evidence"] != allocation["evidence"]
        || review["policy_digest"] != policy
        || review["worker_digest"] != build
        || expires <= now()
        || review["workflow_digest"] != store.workflow["discovery"]["workflow_digest"]
    {
        return Ok(None);
    }
    let latest = store.items("reviews")?.into_iter().find(|item| {
        item["environment"] == environment && item["experiment"] == review["experiment"]
    });
    if latest.is_none_or(|item| item["id"] != id) || !governance::current(store, &review)? {
        return Ok(None);
    }
    store.service.require_current_until_commit(expires);
    Ok(Some(expires))
}

fn stage_expiry(
    store: &Store,
    candidate: &Value,
    policy: &str,
    build: &str,
) -> Result<Option<u64>> {
    let staged = environment_state(store, "staging")?;
    if staged["version"] != candidate["version"] || staged["evidence"] != candidate["evidence"] {
        return Ok(None);
    }
    allocation_expiry(store, "staging", &staged, policy, build)
}

fn approve_transition(
    store: &Store,
    input: &Value,
    current: &Value,
    environment: &str,
    action: &str,
) -> Result<(Value, Value)> {
    let approval = store.get("reviews", required_str(input, "review")?)?;
    if !reviewer_current(store, &approval)
        || approval["environment"] != environment
        || approval["decision"] != "approve"
        || approval["expires_at"].as_u64().unwrap_or(0) <= now()
    {
        return Err(Error::new(
            "POLICY_DENIED",
            "This action requires a current approval for the destination environment",
        ));
    }
    if let Some(latest) = store.items("reviews")?.into_iter().find(|review| {
        review["environment"] == environment && review["experiment"] == approval["experiment"]
    }) && latest["id"] != approval["id"]
    {
        return Err(Error::new(
            "POLICY_DENIED",
            "A newer review supersedes this approval",
        ));
    }
    let continuation =
        current["canary"]["review"] == approval["id"] && matches!(action, "canary" | "promote");
    if !continuation && approval["expected_generation"] != current["generation"] {
        return Err(Error::new(
            "STALE_GENERATION",
            "Review was issued for a different environment generation",
        ));
    }
    let experiment = store.get("experiments", required_str(&approval, "experiment")?)?;
    let claim = verify_evidence(store, &experiment)?;
    governance::authorize_activation(store, &approval, current, action)?;
    let archives = adoption::Fence::load(store)?;
    if !archives.is_empty() {
        let version = store.get("versions", required_str(&approval, "version")?)?;
        archives.release(store, current, &version)?;
    }
    if approval["evidence"] != experiment["evidence"]["digest"]
        || approval["policy_digest"] != claim["policy_digest"]
        || approval["worker_digest"] != claim["worker_digest"]
        || approval["version"] != claim["candidate"]
        || (claim["baseline"] != current["version"]
            && !(action == "stage"
                && claim["baseline"] == environment_state(store, "production")?["version"]))
    {
        return Err(Error::new(
            "POLICY_DENIED",
            "Evidence must compare the approved candidate with the active stable version",
        ));
    }
    if matches!(action, "canary" | "promote")
        && environment != "staging"
        && stage_expiry(
            store,
            &approval,
            required_str(claim, "policy_digest")?,
            required_str(claim, "worker_digest")?,
        )?
        .is_none()
    {
        return Err(Error::new(
            "POLICY_DENIED",
            "Stage the exact candidate and evidence before promotion or canary rollout",
        ));
    }
    monitoring::ensure_not_revoked(store, environment, required_str(&approval, "version")?)?;
    if let Some(version) = input["version"].as_str()
        && approval["version"] != version
    {
        return Err(Error::new(
            "POLICY_DENIED",
            "Requested version differs from the reviewed candidate",
        ));
    }
    Ok((approval, experiment["evidence"].clone()))
}

pub(super) fn transition(store: &Store, input: Value) -> Result<Value> {
    known_fields(
        &input,
        "transition request",
        &[
            "environment",
            "action",
            "expected_generation",
            "review",
            "version",
            "percent",
            "incident",
            "health",
        ],
    )?;
    let environment = identifier(required_str(&input, "environment")?)?;
    let action = required_str(&input, "action")?;
    if !matches!(action, "stage" | "canary" | "promote" | "rollback") {
        return Err(invalid("action must be stage, canary, promote or rollback"));
    }
    if (action == "stage" && environment != "staging")
        || (action == "canary" && environment == "staging")
    {
        return Err(invalid(
            "Stage targets staging; canary targets a release environment",
        ));
    }
    let current = environment_state(store, environment)?;
    let generation = require_generation(&input, &current)?;
    let mut next = advance_state(store, &current)?;
    let mut approval = Value::Null;
    let mut evidence = Value::Null;
    match action {
        "rollback" => {
            if generation == 0 {
                return Err(Error::new(
                    "POLICY_DENIED",
                    "Environment has no transition to roll back",
                ));
            }
            let target = input["version"]
                .as_str()
                .or_else(|| {
                    if current["canary"].is_object() {
                        current["version"].as_str()
                    } else {
                        current["previous"].as_str()
                    }
                })
                .ok_or_else(|| invalid("Choose a previously approved stable version"))?;
            let default = required_str(&store.workflow, "default_version")?;
            let prior = store.items("audit")?.into_iter().find(|event| {
                event["environment"] == environment
                    && event["state"]["version"] == target
                    && event["state"]["canary"].is_null()
            });
            if target != default && prior.is_none() {
                return Err(Error::new(
                    "POLICY_DENIED",
                    "Rollback requires a previously published version in this environment",
                ));
            }
            if current["canary"].is_null() && current["version"] == target {
                return Err(Error::new(
                    "CONFLICT",
                    "The selected rollback version is already active",
                ));
            }
            if current["version"] == target {
                // Removing a canary must not change the incumbent stable approval.
                governance::stable(store, &current)?;
            } else {
                governance::rollback_target(
                    store,
                    environment,
                    target,
                    prior.as_ref().map(|event| &event["state"]),
                )?;
            }
            monitoring::ensure_not_revoked(store, environment, target)?;
            let version = store.get("versions", target)?;
            if version["workflow_digest"] != store.workflow["discovery"]["workflow_digest"] {
                return Err(Error::new(
                    "POLICY_DENIED",
                    "Rollback version is incompatible with this workflow",
                ));
            }
            if current["version"] != target {
                next["previous"] = current["version"].clone();
            }
            next["version"] = json!(target);
            next["canary"] = Value::Null;
            monitoring::finish_window(store, &current, "rolled_back")?;
            if current["version"] != target {
                next["review"] = prior
                    .as_ref()
                    .map_or(Value::Null, |event| event["state"]["review"].clone());
                next["evidence"] = prior
                    .as_ref()
                    .map_or(Value::Null, |event| event["state"]["evidence"].clone());
            }
            governance::emergency(store, &input, &current, &mut next, "rollback")?;
        }
        "canary" => {
            let (review, verified) =
                approve_transition(store, &input, &current, environment, action)?;
            let percent = input["percent"]
                .as_u64()
                .filter(|p| (1..=99).contains(p))
                .ok_or_else(|| invalid("Canary percentage must be an integer from 1 to 99"))?;
            if let Some(existing_pct) = current["canary"]["percent"].as_u64()
                && (current["canary"]["version"] != review["version"] || percent <= existing_pct)
            {
                return Err(Error::new(
                    "POLICY_DENIED",
                    "Canary expansion must retain the candidate and increase its allocation",
                ));
            }
            if current["canary"].is_object() {
                monitoring::require_current_window(store, &current)?;
                monitoring::finish_window(store, &current, "expanded")?;
            }
            next["canary"] = json!({"version":review["version"],"percent":percent,"review":review["id"],
                "evidence":verified["digest"]});
            monitoring::start_window(store, &mut next, &review)?;
            approval = review;
            evidence = verified;
        }
        _ => {
            let (review, verified) =
                approve_transition(store, &input, &current, environment, action)?;
            if current["version"] == review["version"]
                && (action != "stage" || current["review"] == review["id"])
            {
                return Err(Error::new(
                    "CONFLICT",
                    "The reviewed version is already active",
                ));
            }
            if !current["canary"].is_null() && current["canary"]["version"] != review["version"] {
                return Err(Error::new(
                    "POLICY_DENIED",
                    "Resolve or roll back the current canary before promoting another candidate",
                ));
            }
            if action == "promote" && environment != "staging" {
                monitoring::require_current_window(store, &current)?;
                monitoring::finish_window(store, &current, "promoted")?;
            }
            if current["version"] != review["version"] {
                next["previous"] = current["version"].clone();
            }
            if store.service.governance.is_some() {
                next["governed"] = json!(true);
            }
            next["version"] = review["version"].clone();
            next["review"] = review["id"].clone();
            next["evidence"] = verified["digest"].clone();
            next["canary"] = Value::Null;
            approval = review;
            evidence = verified;
        }
    }
    publish_state(
        store,
        &current,
        &next,
        action,
        &approval["id"],
        &evidence["digest"],
    )?;
    Ok(next)
}

fn advance_state(store: &Store, current: &Value) -> Result<Value> {
    let mut next = current.clone();
    let generation = current["generation"]
        .as_u64()
        .unwrap_or(0)
        .checked_add(1)
        .ok_or_else(|| Error::new("CONFLICT", "Environment generation capacity exhausted"))?;
    next["generation"] = json!(generation);
    next["updated_at"] = json!(now());
    next["actor"] = json!(store.actor);
    Ok(next)
}

fn publish_state(
    store: &Store,
    current: &Value,
    next: &Value,
    action: &str,
    review: &Value,
    evidence: &Value,
) -> Result<()> {
    let environment = required_str(next, "id")?;
    let generation = next["generation"].as_u64().expect("advanced generation");
    if generation == 1 {
        store.put("environments", next)?;
    } else {
        store.replace("environments", next)?;
    }
    store.put("audit",&json!({"id":format!("{environment}-{generation}"),"workflow":store.id,"environment":environment,
        "actor":store.actor,"action":action,"generation":generation,"previous":current,"state":next,
        "review":review,"evidence":evidence,"created_at":now()}))
}

pub(super) fn resolve(store: &Store, input: Value) -> Result<Value> {
    known_fields(
        &input,
        "resolution request",
        &["environment", "cohort_key", "pin_id"],
    )?;
    let environment = identifier(required_str(&input, "environment")?)?;
    if let Some(id) = input["pin_id"].as_str() {
        governance::bootstrap(store)?;
        let pin = monitoring::verify_pin(store, environment, id)?;
        monitoring::verify_request_cohort(store, &pin, &input)?;
        return monitoring::pin_response(store, pin);
    }
    let current = environment_state(store, environment)?;
    governance::bootstrap(store)?;
    governance::stable(store, &current)?;
    monitoring::new_pin(store, environment, &current, &input)
}

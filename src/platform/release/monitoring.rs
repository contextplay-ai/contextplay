//! Group attribution, rollout limits, and revocable runtime leases.

use super::*;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::{fs, path::PathBuf};

#[derive(Debug, Default, Deserialize, Serialize)]
struct Group {
    samples: u64,
    errors: u64,
    violations: u64,
    latency_total_ms: f64,
    cost_total_usd: f64,
    quality_total: f64,
}

impl Group {
    fn observe(&mut self, metrics: &Value) -> Result<()> {
        if metrics.as_object().is_none_or(|object| {
            object.keys().any(|field| {
                !matches!(
                    field.as_str(),
                    "error" | "violation" | "latency_ms" | "cost_usd" | "quality"
                )
            })
        }) {
            return Err(invalid("Only rollout metric fields are accepted"));
        }
        let error = metrics["error"]
            .as_bool()
            .ok_or_else(|| invalid("metrics.error must be boolean"))?;
        let violation = metrics["violation"]
            .as_bool()
            .ok_or_else(|| invalid("metrics.violation must be boolean"))?;
        let latency = observation(metrics, "latency_ms", 1e9)?;
        let cost = observation(metrics, "cost_usd", 1e9)?;
        let quality = if metrics["quality"].is_null() && error {
            0.0
        } else {
            observation(metrics, "quality", 1.0)?
        };
        self.samples += 1;
        self.errors += u64::from(error);
        self.violations += u64::from(violation);
        self.latency_total_ms += latency;
        self.cost_total_usd += cost;
        self.quality_total += quality;
        Ok(())
    }

    fn mean(&self, total: f64) -> f64 {
        total / self.samples as f64
    }
}

fn observation(metrics: &Value, field: &str, maximum: f64) -> Result<f64> {
    metrics[field]
        .as_f64()
        .filter(|n| (0.0..=maximum).contains(n))
        .ok_or_else(|| invalid(format!("metrics.{field} must be between 0 and {maximum}")))
}

pub(super) fn policy_digest(store: &Store) -> String {
    let config = &store.service.config;
    let rollout = &config.platform.rollout;
    digest(&json!({
        "version": POLICY, "rollout": {"enabled":rollout.enabled,"min_samples":rollout.min_samples,
            "max_error_rate":rollout.max_error_rate,"max_latency_ratio":rollout.max_latency_ratio,
            "max_cost_ratio":rollout.max_cost_ratio,"min_quality":rollout.min_quality,"pin_seconds":rollout.pin_seconds},
        "evaluation":config.platform.evaluation,"allow_ollama":config.platform.allow_ollama,"review_seconds":config.platform.review_seconds,
        "max_trials":config.platform.max_trials,"max_cases":config.platform.max_cases,
        "max_inferences":config.worker.max_inferences,"timeout_ms":config.worker.timeout_ms,
        "release_code":source_digest(include_bytes!("../release.rs")),
        "adoption_code":source_digest(include_bytes!("../adoption.rs")),
        "evaluation_code":source_digest(include_bytes!("../evaluation.rs")),
        "study_pages_code":source_digest(include_bytes!("../evaluation/pages.rs")),
        "study_page_pairs":config.platform.study_page_pairs,
        "quality_code":source_digest(include_bytes!("../evaluation/quality.rs")),
        "statistics_code":source_digest(include_bytes!("../evaluation/statistics.rs")),
        "monitoring_code":source_digest(include_bytes!("monitoring.rs")),
        "governance_code":source_digest(include_bytes!("governance.rs")),
        "exception_code":source_digest(include_bytes!("governance/exceptions.rs")),
        "governance":store.service.governance.as_deref().map(|g| (g.epoch,g.followup_seconds,g.exception_seconds,&g.policy_sha256)),
    }))
}

fn source_digest(bytes: &[u8]) -> String {
    format!("{:x}", Sha256::digest(bytes))
}

pub(super) fn worker_digest(store: &Store) -> Result<String> {
    let worker = &store.service.config.worker;
    if let Some(trust) = crate::worker_auth::admitted(worker)? {
        return Ok(trust.digest.clone());
    }
    let pkg = worker.pythonpath.join("contextplay");
    let failure = |_| {
        Error::new(
            "WORKER_ERROR",
            "Cannot fingerprint the configured workflow worker",
        )
    };
    let mut sources = vec![("interpreter".to_owned(), worker.executable.clone())];
    for group in ["", "runtime"] {
        let directory = pkg.join(group);
        for entry in fs::read_dir(&directory).map_err(failure)? {
            let path = entry.map_err(failure)?.path();
            if path.extension().is_some_and(|ext| ext == "py") {
                let name = path
                    .file_name()
                    .and_then(|name| name.to_str())
                    .ok_or_else(|| invalid("Worker source name must be UTF-8"))?;
                sources.push((format!("{group}/{name}"), path));
            }
        }
    }
    append_package_versions(&worker.executable, &mut sources)?;
    sources.sort_by(|left, right| left.0.cmp(&right.0));
    let fingerprints = sources
        .iter()
        .map(|(name, path)| {
            let bytes = fs::read(path).map_err(failure)?;
            Ok((name, source_digest(&bytes)))
        })
        .collect::<Result<Vec<_>>>()?;
    Ok(digest(&json!(fingerprints)))
}

fn append_package_versions(
    executable: &std::path::Path,
    sources: &mut Vec<(String, PathBuf)>,
) -> Result<()> {
    let Some(root) = executable.parent().and_then(std::path::Path::parent) else {
        return Ok(());
    };
    let lib = root.join("lib");
    if !lib.is_dir() {
        return Ok(());
    }
    let failure = |_| {
        Error::new(
            "WORKER_ERROR",
            "Cannot fingerprint workflow worker package versions",
        )
    };
    for entry in fs::read_dir(lib).map_err(failure)? {
        let versions = entry.map_err(failure)?.path().join("site-packages");
        if !versions.is_dir() {
            continue;
        }
        for entry in fs::read_dir(versions).map_err(failure)? {
            let path = entry.map_err(failure)?.path();
            if path.extension().is_some_and(|ext| ext == "dist-info") {
                let metadata = path.join("METADATA");
                if metadata.is_file() {
                    let name = path
                        .file_name()
                        .and_then(|name| name.to_str())
                        .ok_or_else(|| invalid("Package name must be UTF-8"))?;
                    sources.push((format!("packages/{name}"), metadata));
                }
            }
        }
    }
    Ok(())
}

pub(super) fn ensure_not_revoked(store: &Store, environment: &str, version: &str) -> Result<()> {
    if is_revoked(store, environment, version)? {
        return Err(Error::new(
            "VERSION_REVOKED",
            "This version was revoked in the requested environment",
        ));
    }
    Ok(())
}

fn is_revoked(store: &Store, environment: &str, version: &str) -> Result<bool> {
    Ok(store
        .optional("revocations", &digest(&json!([environment, version])))?
        .is_some())
}

pub(super) fn require_current_window(store: &Store, state: &Value) -> Result<()> {
    if state["canary"]["rollout"].is_null() && !store.service.config.platform.rollout.enabled {
        return Ok(());
    }
    let rollout = state["canary"]["rollout"].as_str().ok_or_else(|| {
        Error::new(
            "POLICY_DENIED",
            "Begin a monitored canary before promoting this release",
        )
    })?;
    let window = store.get("rollouts", rollout)?;
    if window["policy_digest"] != policy_digest(store)
        || window["worker_digest"] != worker_digest(store)?
        || window["status"] != "passing"
        || window["generation"] != state["generation"]
        || window["candidate_version"] != state["canary"]["version"]
        || window["control_version"] != state["version"]
        || window["evidence"] != state["canary"]["evidence"]
    {
        return Err(Error::new(
            "POLICY_DENIED",
            "This canary must pass the current concurrent-control policy before allocation can advance",
        ));
    }
    Ok(())
}

pub(super) fn start_window(store: &Store, state: &mut Value, review: &Value) -> Result<()> {
    if !store.service.config.platform.rollout.enabled {
        return Ok(());
    }
    let environment = required_str(state, "id")?;
    let generation = state["generation"]
        .as_u64()
        .expect("environment generation");
    let id = format!("{environment}-{generation}");
    let base = required_str(state, "version")?;
    let window = json!({"id":id,"environment":environment,"generation":generation,"control_version":base,
        "candidate_version":state["canary"]["version"],"percent":state["canary"]["percent"],
        "control":Group::default(),"canary":Group::default(),"status":"collecting","reasons":[],
        "policy_digest":review["policy_digest"],"worker_digest":review["worker_digest"],
        "evidence":review["evidence"],"expires_at":review["expires_at"],"created_at":now()});
    store.put("rollouts", &window)?;
    state["canary"]["rollout"] = json!(id);
    Ok(())
}

pub(super) fn finish_window(store: &Store, state: &Value, action: &str) -> Result<()> {
    if let Some(id) = state["canary"]["rollout"].as_str() {
        let mut window = store.get("rollouts", id)?;
        window["status"] = json!(action);
        window["finished_at"] = json!(now());
        store.replace("rollouts", &window)?;
    }
    Ok(())
}

fn cohort_fingerprint(store: &Store, environment: &str, cohort: &str) -> String {
    digest(&json!([store.project, store.id, environment, cohort]))
}

fn selected_canary(store: &Store, state: &Value, environment: &str, cohort: &str) -> Result<bool> {
    let canary = &state["canary"];
    let Some(percent) = canary["percent"].as_u64() else {
        return Ok(false);
    };
    let hash = digest(&json!([
        store.project,
        store.id,
        environment,
        canary["version"],
        cohort
    ]));
    let bucket = u64::from_str_radix(&hash[..12], 16)
        .map_err(|_| Error::new("STORAGE_ERROR", "Invalid cohort digest"))?
        % 10_000;
    Ok(bucket < 100 * percent)
}

fn required_cohort(input: &Value) -> Result<&str> {
    required_str(input, "cohort_key").and_then(|value| {
        if value.len() > 256 {
            return Err(invalid("cohort_key exceeds 256 bytes"));
        }
        Ok(value)
    })
}

pub(super) fn verify_pin(store: &Store, environment: &str, id: &str) -> Result<Value> {
    let pin = store.get("platform_pins", identifier(id)?)?;
    if pin["environment"] != environment {
        return Err(missing());
    }
    if pin["expires_at"].as_u64().unwrap_or(0) <= now() {
        return Err(Error::new("STALE_PIN", "The run pin lease expired"));
    }
    ensure_not_revoked(store, environment, required_str(&pin, "version")?)?;
    if pin["workflow_digest"] != store.workflow["discovery"]["workflow_digest"]
        || pin["policy_digest"] != policy_digest(store)
        || pin["worker_digest"] != worker_digest(store)?
    {
        return Err(Error::new(
            "STALE_PIN",
            "The pinned workflow is incompatible",
        ));
    }
    Ok(pin)
}

pub(super) fn verify_request_cohort(store: &Store, pin: &Value, input: &Value) -> Result<()> {
    let cohort = match input.get("cohort_key") {
        None | Some(Value::Null) => None,
        Some(_) => Some(required_cohort(input)?),
    };
    let environment = required_str(pin, "environment")?;
    if pin["cohort_fingerprint"]
        != json!(cohort.map(|key| cohort_fingerprint(store, environment, key)))
    {
        return Err(Error::new(
            "POLICY_DENIED",
            "Pin cohort does not match the original resolution",
        ));
    }
    Ok(())
}

pub(super) fn pin_response(store: &Store, mut pin: Value) -> Result<Value> {
    let resolved = store.get("versions", required_str(&pin, "version")?)?;
    pin["pin_id"] = pin["id"].clone();
    pin["id"] = pin["environment"].clone();
    pin["context"] = resolved["context"].clone();
    pin.as_object_mut()
        .expect("pin object")
        .remove("cohort_fingerprint");
    Ok(pin)
}

pub(super) fn new_pin(
    store: &Store,
    environment: &str,
    state: &Value,
    input: &Value,
) -> Result<Value> {
    let archives = adoption::Fence::load(store)?;
    archives.environment(state)?;
    let cohort = input
        .get("cohort_key")
        .map(|_| required_cohort(input))
        .transpose()?;
    let build = worker_digest(store)?;
    let policy = policy_digest(store);
    let canary = &state["canary"];
    let started = now();
    let mut expires = started.saturating_add(store.service.config.platform.rollout.pin_seconds);
    if let Some((_, until)) = store.service.config.worker_pin() {
        expires = expires.min(until);
    }
    if environment == "staging"
        && state["version"] != store.workflow["default_version"]
        && state["version"].is_string()
    {
        let until = allocation_expiry(store, environment, state, &policy, &build)?
            .ok_or_else(|| Error::new("POLICY_DENIED","Staging requires current approval for this build. Review and stage the candidate again."))?;
        expires = expires.min(until);
    }
    let mut in_canary = false;
    if let Some(cohort) = cohort
        && selected_canary(store, state, environment, cohort)?
        && let Some(until) = allocation_expiry(store, environment, canary, &policy, &build)?
        && let Some(staged_until) = stage_expiry(store, canary, &policy, &build)?
    {
        in_canary = true;
        expires = expires.min(until).min(staged_until);
    }
    let version = if in_canary {
        &canary["version"]
    } else {
        &state["version"]
    };
    let version = version.as_str().ok_or_else(|| {
        Error::new(
            "VERSION_REVOKED",
            "No compatible version remains available in this environment",
        )
    })?;
    if in_canary && !archives.is_empty() {
        let candidate = store.get("versions", version)?;
        archives.release(store, state, &candidate)?;
    }
    ensure_not_revoked(store, environment, version)?;
    let pin = json!({"id":new_id(),"environment":environment,"generation":state["generation"],"version":version,
        "cohort_fingerprint":cohort.map(|key| cohort_fingerprint(store,environment,key)),
        "workflow_digest":store.workflow["discovery"]["workflow_digest"],"canary":in_canary,
        "evidence":if in_canary { &canary["evidence"] } else { &state["evidence"] },
        "policy_digest":policy,"worker_digest":build,"issued_at":started,"expires_at":expires});
    store.put("platform_pins", &pin)?;
    pin_response(store, pin)
}

pub(super) fn record_sample(store: &Store, input: Value) -> Result<Value> {
    let environment = identifier(required_str(&input, "environment")?)?;
    let sample = identifier(required_str(&input, "sample_id")?)?;
    let current = environment_state(store, environment)?;
    let generation = input["generation"]
        .as_u64()
        .ok_or_else(|| invalid("generation must be an integer"))?;
    if current["generation"] != generation || current["canary"].is_null() {
        return Err(Error::new(
            "STALE_GENERATION",
            "Samples must belong to the active canary generation",
        ));
    }
    let rollout = required_str(&current["canary"], "rollout")?;
    let mut window = store.get("rollouts", rollout)?;
    let pin = verify_pin(store, environment, required_str(&input, "pin_id")?)?;
    let cohort = required_cohort(&input)?;
    if pin["generation"] != generation
        || pin["cohort_fingerprint"] != cohort_fingerprint(store, environment, cohort)
        || !pin["canary"].is_boolean()
        || (pin["canary"] == true) != selected_canary(store, &current, environment, cohort)?
        || &pin["version"]
            != if pin["canary"] == true {
                &window["candidate_version"]
            } else {
                &window["control_version"]
            }
    {
        return Err(Error::new(
            "POLICY_DENIED",
            "Sample does not match the pinned version and cohort for this canary",
        ));
    }
    if window["expires_at"].as_u64().unwrap_or(0) <= now()
        || window["policy_digest"] != pin["policy_digest"]
        || window["worker_digest"] != pin["worker_digest"]
    {
        return Err(Error::new(
            "STALE_PIN",
            "Canary policy, worker, or evidence has changed or expired",
        ));
    }
    let record_id = digest(&json!([environment, generation, sample]));
    let pin_id = required_str(&pin, "id")?;
    let group = if pin["canary"] == true {
        "canary"
    } else {
        "control"
    };
    let mut control: Group = serde_json::from_value(window["control"].clone())
        .map_err(|_| invalid("Invalid stored control summary"))?;
    let mut candidate: Group = serde_json::from_value(window["canary"].clone())
        .map_err(|_| invalid("Invalid stored canary summary"))?;
    let observed = if group == "canary" {
        &mut candidate
    } else {
        &mut control
    };
    observed.observe(&input["metrics"])?;
    store.put(
        "platform_observed_pins",
        &json!({"id":pin_id,"sample":record_id}),
    )?;
    store.put("platform_samples",&json!({"id":record_id,"sample_id":sample,"pin_id":pin_id,"environment":environment,
        "generation":generation,"group":group,"metrics":input["metrics"],"actor":store.actor,"observed_at":now()}))?;
    let (status, reasons) = verdict(store, &control, &candidate);
    let stopped = status == "stopped";
    window["canary"] = json!(candidate);
    window["control"] = json!(control);
    window["status"] = json!(status);
    window["reasons"] = json!(reasons);
    if stopped {
        window["finished_at"] = json!(now());
    }
    store.replace("rollouts", &window)?;
    let state = if stopped {
        let mut next = advance_state(store, &current)?;
        next["canary"] = Value::Null;
        next["stopped_rollout"] = json!(rollout);
        publish_state(
            store,
            &current,
            &next,
            "automatic_rollback",
            &Value::Null,
            &window["evidence"],
        )?;
        next
    } else {
        current
    };
    Ok(
        json!({"id":sample,"environment":environment,"generation":state["generation"],"rollout":window,"stopped":stopped,"state":state}),
    )
}

fn verdict(store: &Store, control: &Group, candidate: &Group) -> (&'static str, Vec<&'static str>) {
    let policy = &store.service.config.platform.rollout;
    if candidate.violations > 0 {
        return ("stopped", vec!["CANARY_POLICY_VIOLATION"]);
    }
    let minimum = policy.min_samples as u64;
    if control.samples < minimum || candidate.samples < minimum {
        return ("collecting", vec!["INSUFFICIENT_SAMPLES"]);
    }
    let mut reasons = Vec::new();
    if candidate.mean(candidate.errors as f64) > policy.max_error_rate {
        reasons.push("CANARY_ERROR_RATE");
    }
    if candidate.mean(candidate.latency_total_ms)
        > control.mean(control.latency_total_ms) * policy.max_latency_ratio
    {
        reasons.push("CANARY_LATENCY");
    }
    if candidate.mean(candidate.cost_total_usd)
        > control.mean(control.cost_total_usd) * policy.max_cost_ratio
    {
        reasons.push("CANARY_COST");
    }
    if candidate.mean(candidate.quality_total) < policy.min_quality {
        reasons.push("CANARY_QUALITY");
    }
    if !reasons.is_empty() {
        return ("stopped", reasons);
    }
    if control.violations > 0 {
        return ("blocked", vec!["CONTROL_POLICY_VIOLATION"]);
    }
    ("passing", reasons)
}

pub(super) fn revoke_version(store: &Store, input: Value) -> Result<Value> {
    let environment = identifier(required_str(&input, "environment")?)?;
    let version = required_str(&input, "version")?;
    store.get("versions", version)?;
    let reason = required_str(&input, "reason")?;
    if reason.len() > 500 {
        return Err(invalid("Revocation reason exceeds 500 bytes"));
    }
    let current = environment_state(store, environment)?;
    let archives = adoption::Fence::load(store)?;
    let restricted = archives.implicit_custom(&current);
    require_generation(&input, &current)?;
    if restricted {
        let pin_id = input["pin_id"].as_str().unwrap_or_default();
        if pin_id.is_empty() || current["version"] != version {
            archives.environment(&current)?;
        }
        let pin = verify_pin(store, environment, pin_id)?;
        if pin["generation"] != 0 || pin["canary"] != false || pin["version"] != version {
            archives.environment(&current)?;
        }
        store
            .service
            .require_current_until_commit(pin["expires_at"].as_u64().unwrap_or_default());
    }
    let mut next = advance_state(store, &current)?;
    let id = digest(&json!([environment, version]));
    if current["version"] == version {
        let fallback = if restricted {
            None
        } else {
            compatible_fallback(store, environment, version)?
        };
        next["blocked_version"] = json!(version);
        next["previous"] = json!(version);
        next["version"] = fallback
            .as_ref()
            .map_or(Value::Null, |state| state["version"].clone());
        next["review"] = fallback
            .as_ref()
            .map_or(Value::Null, |state| state["review"].clone());
        next["evidence"] = fallback
            .as_ref()
            .map_or(Value::Null, |state| state["evidence"].clone());
    }
    // Every revocation advances the environment generation. An active monitoring window cannot
    // continue without its complete cohort samples for the new generation, so remove allocation.
    finish_window(store, &current, "revoked")?;
    next["canary"] = Value::Null;
    next["last_revocation"] = json!(id);
    governance::emergency(store, &input, &current, &mut next, "revoke")?;
    let record = json!({"id":id,"environment":environment,"version":version,"reason":reason,"state":next,
        "generation":next["generation"],"workflow_digest":store.workflow["discovery"]["workflow_digest"],
        "created_at":now(),"actor":store.actor});
    store.put("revocations", &record)?;
    publish_state(store, &current, &next, "revoke", &Value::Null, &Value::Null)?;
    Ok(record)
}

fn compatible_fallback(store: &Store, environment: &str, revoked: &str) -> Result<Option<Value>> {
    for event in store.items("audit")? {
        let state = &event["state"];
        if event["environment"] != environment || !state["canary"].is_null() {
            continue;
        }
        if let Some(version) = state["version"].as_str()
            && version != revoked
            && governance::rollback_target(store, environment, version, Some(state)).is_ok()
            && !is_revoked(store, environment, version)?
        {
            return Ok(Some(state.clone()));
        }
    }
    let default = required_str(&store.workflow, "default_version")?;
    if default == revoked
        || is_revoked(store, environment, default)?
        || governance::rollback_target(store, environment, default, None).is_err()
    {
        return Ok(None);
    }
    Ok(Some(json!({"version":default})))
}

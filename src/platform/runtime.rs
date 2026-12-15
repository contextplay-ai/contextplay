//! Bounded execution of validated declarations by the pinned Python worker.

use super::*;
pub(super) mod accounting;
mod admission;
pub(super) mod binding;
pub(super) mod discovery;
mod messages;
mod sources;
mod tool_evidence;
mod visit;
use contextplay_plan::registered::Decision;
use sha2::{Digest, Sha256};
use std::{
    io::{Read, Write},
    process::{Command, Stdio},
    time::Duration,
};
pub(super) use visit::normalized as normalized_context;
use wait_timeout::ChildExt;

pub(super) const MAX_REQUEST: usize = 2 * 1024 * 1024;
const MAX_RESPONSE: usize = 8 * 1024 * 1024;
const BATCH_ARMS: usize = 64;

pub(super) fn invoke(service: &Service, input: &Value) -> Result<Value> {
    invoke_for(
        service,
        input,
        Duration::from_millis(service.config.worker.timeout_ms),
        None,
        u64::MAX,
    )
}

fn invoke_for(
    service: &Service,
    input: &Value,
    remaining: Duration,
    dispatch: Option<(&accounting::Host, Vec<Value>)>,
    binding_deadline: u64,
) -> Result<Value> {
    if remaining.is_zero() {
        return Err(Error::new(
            "BUDGET_EXCEEDED",
            "Workflow worker exceeded the configured runtime limit",
        ));
    }
    let worker = &service.config.worker;
    crate::worker_auth::verify(worker)?;
    let directory = tempfile::tempdir().map_err(worker_failure)?;
    let mut stdin = tempfile::tempfile().map_err(worker_failure)?;
    let bytes = serde_json::to_vec(input).map_err(worker_failure)?;
    if bytes.len() > MAX_REQUEST {
        return Err(Error::new(
            "BUDGET_EXCEEDED",
            "The worker input exceeds the configured transport capacity",
        ));
    }
    stdin.write_all(&bytes).map_err(worker_failure)?;
    std::io::Seek::rewind(&mut stdin).map_err(worker_failure)?;
    let stdout = tempfile::tempfile().map_err(worker_failure)?;
    let mut readback = stdout.try_clone().map_err(worker_failure)?;
    let mut command = Command::new(&worker.executable);
    command.env_clear();
    if let Some((host, arms)) = dispatch {
        host.configure(&mut command, arms);
    }
    crate::worker_auth::configure(
        worker,
        &mut command,
        directory.path(),
        crate::worker_auth::Entry::Registered,
    );
    if service.governance_deadline() <= now() {
        return Err(Error::new(
            "POLICY_DENIED",
            "Study exception expired before dispatch",
        ));
    }
    if binding_deadline <= now() {
        return Err(binding::stale());
    }
    let mut child = command
        .stdin(Stdio::from(stdin))
        .stdout(Stdio::from(stdout))
        .stderr(Stdio::null())
        .spawn()
        .map_err(worker_failure)?;

    let status = match child.wait_timeout(remaining) {
        Ok(Some(status)) => status,
        waited => {
            let _ = child.kill();
            let _ = child.wait();
            return match waited {
                Ok(None) => Err(Error::new(
                    "BUDGET_EXCEEDED",
                    "Workflow worker exceeded the configured runtime limit",
                )),
                Err(error) => Err(worker_failure(error)),
                Ok(Some(_)) => unreachable!(),
            };
        }
    };
    crate::worker_auth::admitted(worker)?;
    std::io::Seek::rewind(&mut readback).map_err(worker_failure)?;
    let mut bytes = Vec::new();
    readback
        .take((MAX_RESPONSE + 1) as u64)
        .read_to_end(&mut bytes)
        .map_err(worker_failure)?;
    if bytes.len() > MAX_RESPONSE {
        return Err(Error::new(
            "BUDGET_EXCEEDED",
            "Workflow worker output exceeds the transport capacity",
        ));
    }
    let response: Value =
        contextplay_plan::render::decode_unique(&bytes).map_err(worker_failure)?;
    let result = worker_result(&response)?;
    if !status.success() {
        return Err(worker_failure("unexpected child exit status"));
    }
    Ok(result.clone())
}

fn worker_failure(error: impl std::fmt::Display) -> Error {
    Error::new("WORKER_ERROR", format!("Workflow worker failed: {error}"))
}

fn worker_result(response: &Value) -> Result<&Value> {
    if response["ok"] == true {
        return response
            .get("result")
            .ok_or_else(|| worker_failure("result is missing"));
    }
    let code = match response["code"].as_str() {
        Some("FIXTURE_MISS") => "FIXTURE_MISS",
        Some("FIXTURE_AMBIGUOUS") => "FIXTURE_AMBIGUOUS",
        Some("FIXTURE_EXPIRED") => "FIXTURE_EXPIRED",
        Some("BUDGET_EXCEEDED") => "BUDGET_EXCEEDED",
        Some("POLICY_DENIED") => "POLICY_DENIED",
        Some("INCOMPLETE_BOUNDARY") => "INCOMPLETE_BOUNDARY",
        Some("INCOMPLETE_INPUT") => "INCOMPLETE_INPUT",
        Some("RECONSTRUCTION_MISMATCH") => "RECONSTRUCTION_MISMATCH",
        Some("WORKER_ERROR") => "WORKER_ERROR",
        Some("BOUNDARY_REQUIRED") => "BOUNDARY_REQUIRED",
        Some("STALE_BOUNDARY") => "STALE_BOUNDARY",
        Some("INVALID_HISTORY") => "INVALID_HISTORY",
        Some("INVALID_TEMPLATE") => "INVALID_TEMPLATE",
        Some("INVALID_MEDIA") => "INVALID_MEDIA",
        Some("PROVIDER_UNSUPPORTED") => "PROVIDER_UNSUPPORTED",
        Some("SOURCE_MISSING") => "SOURCE_MISSING",
        Some("UNKNOWN_TARGET") => "UNKNOWN_TARGET",
        Some("UNKNOWN_MODEL") => "UNKNOWN_MODEL",
        Some("ENTRY_SCHEMA") => "ENTRY_SCHEMA",
        Some("OUTPUT_SCHEMA" | "AGENT_OUTPUT_SCHEMA") => "OUTPUT_SCHEMA",
        Some("INVALID_SCOPE") => "INVALID_SCOPE",
        Some("DISPATCH_BLOCKED") => "DISPATCH_BLOCKED",
        Some("DISPATCH_UNCERTAIN") => "DISPATCH_UNCERTAIN",
        Some("PROVIDER_DISABLED") => "PROVIDER_DISABLED",
        Some("PROVIDER_ERROR" | "PROVIDER_INCOMPLETE" | "PROVIDER_LIMIT" | "PROVIDER_URL") => {
            "PROVIDER_ERROR"
        }
        Some(
            "MODEL_BUDGET" | "TIME_BUDGET" | "TOKEN_BUDGET" | "TOOL_BUDGET" | "REPORT_LIMIT"
            | "CONTEXT_LIMIT" | "OUTPUT_LIMIT",
        ) => "BUDGET_EXCEEDED",
        _ => "INVALID_INPUT",
    };
    Err(Error::new(
        code,
        response["message"]
            .as_str()
            .unwrap_or("Workflow worker rejected the request"),
    ))
}

pub(super) fn validate_context(store: &Store, context: &Value) -> Result<()> {
    if !context.is_object() {
        return Err(invalid("context must be an object keyed by agent and call"));
    }
    if !context.as_object().expect("checked context").is_empty() {
        invoke(
            store.service,
            &json!({"op":"validate","workflow":store.workflow["manifest"],"context":context}),
        )?;
    }
    Ok(())
}

pub(super) fn scope_details(
    store: &Store,
    input: &Value,
    resolution: Option<&Value>,
) -> Result<(String, Option<String>, Option<String>)> {
    let scope = required_str(input, "scope")?;
    if !matches!(scope, "prompt" | "agent" | "downstream" | "workflow") {
        return Err(invalid(
            "Scope must be prompt, agent, downstream or workflow",
        ));
    }
    let selection = resolution.unwrap_or(input);
    let target = selection["target"].as_str().map(str::to_owned);
    let call = selection["call"].as_str().map(str::to_owned);
    if scope != "workflow" && target.is_none() {
        return Err(invalid("This scope requires a target agent"));
    }
    if let Some(target) = &target {
        let agent = discovery_agents(store)?
            .iter()
            .find(|agent| agent["id"] == *target)
            .ok_or_else(|| invalid("Target is not a registered agent"))?;
        if let Some(call) = &call
            && !agent["calls"]
                .as_array()
                .is_some_and(|calls| calls.iter().any(|item| item["id"] == *call))
        {
            return Err(invalid("Call is not registered on the target agent"));
        }
    } else if call.is_some() {
        return Err(invalid("A call selector requires a target agent"));
    }
    Ok((scope.to_owned(), target, call))
}

pub(super) fn selected_visit(
    store: &Store,
    input: &Value,
    scope: &str,
    target: Option<&str>,
    call: Option<&str>,
) -> Result<u64> {
    let Some(value) = input.get("visit") else {
        return Ok(1);
    };
    if scope != "prompt" {
        return Err(invalid("visit is only selectable in prompt scope"));
    }
    let visit = value
        .as_u64()
        .filter(|visit| (1..=8).contains(visit))
        .ok_or_else(|| invalid("visit must be an integer from 1 to 8"))?;
    let calls = discovery_agents(store)?
        .iter()
        .find(|agent| agent["id"].as_str() == target)
        .and_then(|agent| agent["calls"].as_array())
        .ok_or_else(|| invalid("Select a registered prompt target"))?;
    let binding = match call {
        Some(id) => calls.iter().find(|item| item["id"] == id),
        None => calls.first(),
    };
    if !binding.is_some_and(|item| visit <= item["visits"].as_u64().unwrap_or(1)) {
        return Err(Error::new(
            "UNKNOWN_TARGET",
            "Unknown selected model call visit",
        ));
    }
    Ok(visit)
}

fn discovery_agents<'a>(store: &'a Store) -> Result<&'a Vec<Value>> {
    store.workflow["discovery"]["agents"]
        .as_array()
        .ok_or_else(|| worker_failure("discovery agents are missing"))
}

pub(super) fn scope_agents<'a>(
    store: &'a Store,
    scope: &str,
    target: Option<&str>,
) -> Result<Vec<&'a Value>> {
    let agents = discovery_agents(store)?;
    let mut included = BTreeSet::new();
    if let Some(target) = target {
        included.insert(target);
    }
    if scope == "downstream" {
        // Discover all possible descendants, including conditional branches.
        let edges = store.workflow["discovery"]["edges"]
            .as_array()
            .ok_or_else(|| worker_failure("discovery edges are missing"))?;
        while !edges.is_empty() {
            let len = included.len();
            for edge in edges {
                if let (Some(from), Some(to)) = (edge["from"].as_str(), edge["to"].as_str())
                    && included.contains(from)
                {
                    included.insert(to);
                }
            }
            if len == included.len() {
                break;
            }
        }
    }
    Ok(agents
        .iter()
        .filter(|agent| {
            scope == "workflow" || agent["id"].as_str().is_some_and(|id| included.contains(id))
        })
        .collect())
}

pub(super) fn budget(store: &Store, input: &Value) -> Result<usize> {
    let ceiling = store.service.config.worker.max_inferences;
    let requested = match input.get("max_calls") {
        None => ceiling,
        Some(value) => value
            .as_u64()
            .and_then(|n| usize::try_from(n).ok())
            .ok_or_else(|| invalid("max_calls must be a positive integer"))?,
    };
    if requested == 0 || requested > ceiling {
        return Err(Error::new(
            "BUDGET_EXCEEDED",
            format!("max_calls must be between 1 and {ceiling}"),
        ));
    }
    Ok(requested)
}

pub(super) fn bound(calls: usize, maximum: usize) -> Result<()> {
    if calls > maximum {
        return Err(Error::new(
            "BUDGET_EXCEEDED",
            format!("Operation needs up to {calls} model calls, exceeding its limit of {maximum}"),
        ));
    }
    Ok(())
}

pub(super) fn payload(
    store: &Store,
    selection: &Value,
    entry: &Value,
    context: &Value,
    boundary: Option<&Value>,
) -> Value {
    let allowed = admission::provider_allowed(store);
    let mut run =
        json!({"scope":selection["scope"],"input":entry,"context":context,"allow_ollama":allowed});
    if let Some(target) = selection["target"].as_str() {
        run["target"] = json!(target);
    }
    if selection["scope"] == "prompt" {
        if let Some(call) = selection["call"].as_str() {
            run["call"] = json!(call);
        }
        if let Some(visit) = selection["visit"].as_u64() {
            run["visit"] = json!(visit);
        }
    }
    if let Some(boundary) = boundary {
        run["boundary"] = boundary.clone();
    }
    if selection["direct_upstream"].is_object() {
        run["direct_upstream"] = selection["direct_upstream"].clone();
    }
    run
}

fn single(store: &Store, op: &str, mut run: Value, resolved: Option<&Value>) -> Result<Value> {
    let deadline = binding::check(store, &run, resolved)?;
    run["op"] = json!(op);
    run["workflow"] = store.workflow["manifest"].clone();
    invoke_for(store.service, &run, remaining(store), None, deadline)
}

pub(super) fn remaining(store: &Store) -> Duration {
    Duration::from_millis(store.service.config.worker.timeout_ms)
        .saturating_sub(store.started.elapsed())
}

fn batch(
    store: &Store,
    runs: &[Value],
    batch_evidence: bool,
    resolved: Option<&Value>,
    named_approval_expiry: u64,
) -> Result<Vec<Value>> {
    let allowed = runs.iter().any(|run| run["allow_ollama"] == true);
    let host = accounting::Host::load(store)?;
    let manifest_size = store.workflow["manifest"].to_string().len() + 128;
    let mut all = Vec::with_capacity(runs.len());
    let mut offset = 0;
    // Public names have to remain eligible at each arm's actual dispatch.
    // Unnamed requests keep the established batching and evidence behavior.
    let batch_limit = if resolved.is_some() { 1 } else { BATCH_ARMS };
    while offset < runs.len() {
        let mut end = offset;
        let mut size = manifest_size;
        while end < runs.len() && end - offset < batch_limit {
            size += runs[end].to_string().len() + 1;
            if size >= MAX_REQUEST {
                break;
            }
            end += 1;
        }
        if end == offset {
            return Err(Error::new(
                "BUDGET_EXCEEDED",
                "A single arm exceeds the worker transport capacity",
            ));
        }
        let (jobs, arms) = accounting::separate(host.as_ref(), &runs[offset..end])?;
        let mut job = json!({"op":"batch","workflow":store.workflow["manifest"],"runs":jobs,
            "allow_ollama":allowed,"batch_evidence":batch_evidence});
        if host.is_some() {
            // Legacy workers reject unknown fields before touching a provider.
            job["dispatch_required"] = Value::Bool(true);
        }
        let result = invoke_for(
            store.service,
            &job,
            remaining(store),
            host.as_ref().map(|current| (current, arms)),
            binding::check(store, &runs[offset], resolved)?.min(named_approval_expiry),
        )?;
        let results = result["results"]
            .as_array()
            .ok_or_else(|| worker_failure("batch results are missing"))?;
        if results.len() != end - offset {
            return Err(worker_failure("batch returned an inconsistent trial count"));
        }
        all.extend_from_slice(results);
        if host.is_some() && results.iter().any(|result| worker_result(result).is_err()) {
            all.resize_with(runs.len(), || json!({"ok":false,"code":"DISPATCH_BLOCKED","message":"Earlier dispatch failed"}));
            break;
        }
        offset = end;
    }
    Ok(all)
}

pub(super) fn matrix_decision(store: &Store, selection: &Value) -> Result<Decision> {
    admission::decide(
        store,
        selection,
        false,
        store.service.config.worker.max_inferences,
    )
}

pub(super) fn matrix_batch(
    store: &Store,
    runs: &[Value],
    resolved: Option<&Value>,
) -> Result<Value> {
    batch(store, runs, true, resolved, u64::MAX).map(Value::Array)
}

/// Apply the same admission checks to new worker replies and recovered reports.
pub(super) fn check_matrix(
    store: &Store,
    decision: &Decision,
    runs: &[Value],
    reports: &Value,
) -> Result<Vec<Result<Value>>> {
    let replies = reports
        .as_array()
        .filter(|rows| rows.len() == runs.len())
        .ok_or_else(|| worker_failure("incorrect matrix page length"))?;
    Ok(runs
        .iter()
        .zip(replies)
        .map(|(payload, reply)| {
            let report = worker_result(reply)?;
            let preview = &report["preview"];
            if preview["format"] != admission::EVIDENCE_FORMAT {
                return Err(worker_failure("batch evidence is missing"));
            }
            messages::verify_preview(store, decision, payload, preview, true)?;
            admission::validate_arm(store, decision, preview, payload, &report["execution"])?;
            Ok(report["execution"].clone())
        })
        .collect())
}

pub(super) fn create_plan(store: &Store, input: Value) -> Result<Value> {
    let permitted = [
        "candidate",
        "edit_scope",
        "baseline",
        "input",
        "scope",
        "target",
        "call",
        "binding",
        "visit",
        "boundary_run",
        "direct_upstream",
        "max_calls",
    ];
    if input
        .as_object()
        .is_none_or(|body| body.keys().any(|key| !permitted.contains(&key.as_str())))
    {
        return Err(invalid("Unknown plan request field"));
    }

    for field in ["baseline", "target", "call", "boundary_run"] {
        if input.get(field).is_some_and(|value| !value.is_null()) {
            required_str(&input, field)?;
        }
    }
    let resolved = binding::select(store, &input)?;
    let (scope, target, call) = scope_details(store, &input, resolved.as_ref())?;
    if scope == "workflow" && input["boundary_run"].is_string() {
        return Err(invalid(
            "Full workflow requires fresh entry input without a saved boundary",
        ));
    }
    let visit = selected_visit(store, &input, &scope, target.as_deref(), call.as_deref())?;
    let candidate = store.get("versions", required_str(&input, "candidate")?)?;
    let baseline = input["baseline"]
        .as_str()
        .map(|id| store.get("versions", id))
        .transpose()?;
    let entry = input
        .get("input")
        .filter(|entry| entry.is_object())
        .ok_or_else(|| invalid("input must be an object"))?;
    let max_calls = budget(store, &input)?;
    let boundary = lookup_boundary(store, &input)?;
    if let Some(direct) = input.get("direct_upstream")
        && (!direct.is_object() || boundary.is_some() || scope == "workflow")
    {
        return Err(invalid(
            "Use direct_upstream only as a scoped input map without a saved boundary",
        ));
    }
    let mut selection = json!({"scope":scope,"target":target,"call":call,"visit":visit,
        "input":entry,"direct_upstream":input["direct_upstream"]});
    if let Some(edit) = input.get("edit_scope") {
        selection["edit_scope"] = edit.clone();
    }
    adoption::Fence::load(store)?.plan(store, &selection, &candidate, baseline.as_ref())?;
    let decision = admission::decide(store, &selection, baseline.is_some(), max_calls)?;
    let edit = visit::resolve(store, &input, &candidate, &decision)?;
    let preview = |version: &Value, edit: Option<&visit::Edit>| -> Result<Value> {
        admission::validate_providers(store, &decision, &version["context"])?;
        let mut arm = admission::execution_payload(
            store,
            &decision,
            &selection,
            &version["context"],
            boundary.as_ref(),
        );
        if let Some(edit) = edit {
            admission::validate_providers(store, &decision, &edit.base["context"])?;
            arm["edit_scope"] = edit.worker.clone();
        }
        let response = single(store, "plan", arm.clone(), resolved.as_ref())?;
        messages::verify_preview(store, &decision, &arm, &response, false)?;
        Ok(response)
    };
    let candidate_plan = preview(&candidate, edit.as_ref())?;
    let baseline_plan = baseline
        .as_ref()
        .map(|version| preview(version, None))
        .transpose()?;
    let default_version = store.get(
        "versions",
        required_str(&store.workflow, "default_version")?,
    )?;
    let reference = edit
        .as_ref()
        .map(|edit| &edit.base)
        .or(baseline.as_ref())
        .unwrap_or(&default_version);
    let (policy, worker) = release::evidence_build(store)?;
    let now = now();
    let ttl = store.service.config.platform.plan_ttl_seconds;
    let mut plan = json!({"id":new_id(),"candidate":candidate["id"],"baseline":baseline.as_ref().map(|version| &version["id"]),
        "policy_digest":policy,"worker_digest":worker,"planner_digest":planner_digest(),
        "workflow_digest":store.workflow["discovery"]["workflow_digest"],"project":store.project,"workflow":store.id,
        "scope":scope,"target":target,"call":call,"visit":visit,"input":entry,"boundary_run":input["boundary_run"],"direct_upstream":input["direct_upstream"],
        "entry_digest":digest(entry),"boundary_digest":boundary.as_ref().map(digest),
        "candidate_context_digest":digest(&candidate["context"]),
        "baseline_context_digest":baseline.as_ref().map(|version| digest(&version["context"])),
        "allow_ollama":admission::provider_allowed(store),"decision":decision,
        "estimated_calls":decision.total_inferences,"max_calls":max_calls,"preview":{"candidate":candidate_plan,"baseline":baseline_plan},
        "diff":diff(&reference["effective_context"],&candidate["effective_context"]),"actor":store.actor,
        "created_at":now,"expires_at":now.saturating_add(ttl),"plan_ttl_seconds":ttl});
    if let Some(edit) = edit {
        plan["edit_scope"] = input["edit_scope"].clone();
        plan["edit_evidence"] = edit.evidence;
    }
    if let Some(policy) = accounting::identity(store)? {
        plan["dispatch_digest"] = json!(policy);
    }
    if let Some(trust) = store.service.config.worker_trust() {
        plan["worker_admission"] = json!(trust);
        plan["expires_at"] = json!(trust.expires_at.min(now.saturating_add(ttl)));
    }
    if let Some(resolved) = resolved {
        let sunset = binding::check(store, &plan, Some(&resolved))?;
        let expiry = plan["expires_at"].as_u64().expect("plan lifetime");
        plan["expires_at"] = json!(expiry.min(sunset));
        plan["binding_resolution"] = resolved;
        store
            .service
            .require_current_until_commit(expiry.min(sunset));
    }
    plan["plan_digest"] = json!(digest(&plan));
    store.put("plans", &plan)?;
    Ok(plan)
}

fn estimated_calls(preview: &Value) -> Result<usize> {
    preview["estimated_calls"]
        .as_u64()
        .and_then(|n| usize::try_from(n).ok())
        .ok_or_else(|| worker_failure("estimated model count missing"))
}

pub(super) fn lookup_boundary(store: &Store, input: &Value) -> Result<Option<Value>> {
    let Some(run_id) = input["boundary_run"].as_str() else {
        return Ok(None);
    };
    let run = store.get("runs", run_id)?;
    let plan = store.get("plans", required_str(&run, "plan")?)?;
    if plan["scope"] != "workflow" || run["status"] != "completed" {
        return Err(invalid(
            "Boundary fixtures must come from a completed full workflow run",
        ));
    }
    let result = &run["candidate"];
    let tool_evidence = result["trace"].as_array().map(|events| {
        events
            .iter()
            .filter(|event| matches!(event["kind"].as_str(), Some("fixture_read" | "tool_staged")))
            .collect::<Vec<_>>()
    });
    let version = store.get("versions", required_str(&plan, "candidate")?)?;
    let mut boundary = json!({"workflow_digest":result["workflow_digest"],"entry_digest":result["entry_digest"],
        "outputs":result["outputs"],"calls":result["calls"],"context_digest":result["context_digest"],"context":version["context"],
        "tool_evidence":tool_evidence});
    if plan.get("edit_scope").is_some() {
        let decision = admission::decide(store, &plan, plan["baseline"].is_string(), usize::MAX)?;
        let edit = visit::resolve(store, &plan, &version, &decision)?
            .ok_or_else(|| stale_plan("Missing visit edit"))?;
        if edit.evidence != plan["edit_evidence"] {
            return Err(stale_plan("Saved visit context changed"));
        }
        boundary["edit_scope"] = edit.worker;
    }
    if result["context_digest"] != visit::arm_digest(&boundary) {
        return Err(stale_plan(
            "Saved input no longer matches the pinned context",
        ));
    }
    Ok(Some(boundary))
}

pub(super) fn planner_digest() -> String {
    let files: [&[u8]; 20] = [
        include_bytes!("../worker_auth.rs"),
        include_bytes!("../worker_auth/supply.rs"),
        include_bytes!("runtime.rs"),
        include_bytes!("adoption.rs"),
        include_bytes!("bindings.rs"),
        include_bytes!("runtime/binding.rs"),
        include_bytes!("runtime/admission.rs"),
        include_bytes!("runtime/accounting.rs"),
        include_bytes!("runtime/tool_evidence.rs"),
        include_bytes!("runtime/visit.rs"),
        include_bytes!("runtime/sources.rs"),
        include_bytes!("runtime/messages.rs"),
        include_bytes!("runtime/discovery.rs"),
        include_bytes!("../../crates/contextplay-plan/src/registered.rs"),
        include_bytes!("../../crates/contextplay-plan/Cargo.toml"),
        include_bytes!("../../crates/contextplay-plan/src/render.rs"),
        include_bytes!("../../crates/contextplay-plan/src/render/input.rs"),
        include_bytes!("../../crates/contextplay-plan/src/render/history.rs"),
        include_bytes!("../../crates/contextplay-plan/src/render/template.rs"),
        include_bytes!("../../crates/contextplay-plan/src/render/unicode.rs"),
    ];
    digest(&files.map(|file| format!("{:x}", Sha256::digest(file))))
}

fn stale_plan(message: &str) -> Error {
    Error::new("STALE_PLAN", message)
}

fn verify_integrity(store: &Store, plan_id: &str, plan: &Value, input: &Value) -> Result<()> {
    let mut document = plan.clone();
    let claimed = document
        .as_object_mut()
        .and_then(|object| object.remove("plan_digest"));
    if claimed.as_ref().and_then(Value::as_str) != Some(digest(&document).as_str())
        || ["expected_plan_digest", "digest"].iter().any(|key| {
            input
                .get(*key)
                .is_some_and(|expected| Some(expected) != claimed.as_ref())
        })
        || plan["project"] != store.project
        || plan["workflow"] != store.id
        || plan["id"] != plan_id
    {
        return Err(stale_plan(
            "Plan integrity could not be verified. Review a fresh plan.",
        ));
    }
    verify_expiration(store, plan)
}

fn verify_expiration(store: &Store, plan: &Value) -> Result<()> {
    let expires = plan["expires_at"].as_u64();
    let created = plan["created_at"].as_u64();
    let ttl = store.service.config.platform.plan_ttl_seconds;
    let now = now();
    let trust = store.service.config.worker_trust();
    let ceiling = trust
        .map_or(u64::MAX, |t| t.expires_at)
        .min(binding::deadline(plan.get("binding_resolution"))?);
    if plan["worker_admission"] != json!(trust)
        || !matches!((created, expires), (Some(created), Some(expires))
        if created <= now && now < expires && expires == ceiling.min(created.saturating_add(ttl)))
        || plan["plan_ttl_seconds"] != ttl
    {
        return Err(stale_plan(
            "Plan expired or its approval lifetime changed. Review a fresh plan.",
        ));
    }
    Ok(())
}

pub(super) fn execute_plan(store: &Store, input: Value) -> Result<Value> {
    if input.as_object().is_none_or(|body| {
        body.keys()
            .any(|key| !matches!(key.as_str(), "plan" | "expected_plan_digest" | "digest"))
    }) {
        return Err(invalid("Unknown run request field"));
    }

    let id = required_str(&input, "plan")?;
    let plan = store.get("plans", id)?;
    verify_integrity(store, id, &plan, &input)?;
    let resolved = plan.get("binding_resolution");
    binding::check(store, &plan, resolved)?;
    let maximum = budget(store, &plan)?;
    bound(estimated_calls(&plan)?, maximum)?;
    let (policy, worker) = release::evidence_build(store)?;
    if plan["policy_digest"] != policy
        || plan["worker_digest"] != worker
        || plan["planner_digest"] != planner_digest()
        || plan["workflow_digest"] != store.workflow["discovery"]["workflow_digest"]
        || plan["workflow_digest"] != digest(&store.workflow["manifest"])
        || plan["allow_ollama"] != admission::provider_allowed(store)
        || plan["dispatch_digest"] != json!(accounting::identity(store)?)
    {
        return Err(stale_plan(
            "Workflow, policy or worker changed. Review a fresh plan before execution.",
        ));
    }
    let candidate = store.get("versions", required_str(&plan, "candidate")?)?;
    let baseline = plan["baseline"]
        .as_str()
        .map(|id| store.get("versions", id))
        .transpose()?;
    adoption::Fence::load(store)?.plan(store, &plan, &candidate, baseline.as_ref())?;
    let boundary = lookup_boundary(store, &plan)?;
    if plan["entry_digest"] != digest(&plan["input"])
        || plan["boundary_digest"] != json!(boundary.as_ref().map(digest))
        || plan["candidate_context_digest"] != digest(&candidate["context"])
        || plan["baseline_context_digest"]
            != json!(baseline.as_ref().map(|version| digest(&version["context"])))
    {
        return Err(stale_plan(
            "Approved inputs or versions changed. Review a fresh plan.",
        ));
    }
    let decision = admission::decide(store, &plan, baseline.is_some(), maximum)?;
    if plan["decision"] != json!(decision) || plan["estimated_calls"] != decision.total_inferences {
        return Err(stale_plan(
            "Approved execution scope changed. Review a fresh plan.",
        ));
    }
    let mut arms = Vec::with_capacity(1 + usize::from(baseline.is_some()));
    if let Some(version) = &baseline {
        arms.push((version, &plan["preview"]["baseline"]));
    }
    arms.push((&candidate, &plan["preview"]["candidate"]));

    let mut runs = arms
        .iter()
        .map(|(version, _)| {
            admission::validate_providers(store, &decision, &version["context"])?;
            Ok(admission::execution_payload(
                store,
                &decision,
                &plan,
                &version["context"],
                boundary.as_ref(),
            ))
        })
        .collect::<Result<Vec<_>>>()?;
    if let Some(edit) = visit::resolve(store, &plan, &candidate, &decision)? {
        if plan["edit_evidence"] != edit.evidence {
            return Err(stale_plan("Approved visit changed"));
        }
        admission::validate_providers(store, &decision, &edit.base["context"])?;
        runs.last_mut().expect("candidate arm")["edit_scope"] = edit.worker;
    }
    for (run, (_, preview)) in runs.iter().zip(&arms) {
        messages::verify_preview(store, &decision, run, preview, false)?;
    }
    if plan["dispatch_digest"].is_string() {
        for (index, run) in runs.iter_mut().enumerate() {
            let arm = if index == 0 && baseline.is_some() {
                "baseline"
            } else {
                "candidate"
            };
            run["_dispatch"] = json!({"policy":plan["dispatch_digest"], "arm":arm,"pair":"",
                "run_id":format!("plan.{id}"),"run_digest":plan["plan_digest"]});
        }
    }
    verify_expiration(store, &plan)?;
    let named_approval_expiry = resolved.map_or(u64::MAX, |_| {
        plan["expires_at"].as_u64().expect("verified plan expiry")
    });
    let mut results = batch(store, &runs, false, resolved, named_approval_expiry)?
        .into_iter()
        .map(|report| worker_result(&report).cloned())
        .zip(&runs)
        .zip(arms)
        .map(|((result, payload), (_, preview))| {
            report_arm(result.and_then(|result| {
                admission::validate_arm(store, &decision, preview, payload, &result)?;
                Ok(result)
            }))
        })
        .collect::<Vec<_>>();
    let candidate_result = results.pop().expect("matching batch");
    let baseline_result = results.pop();
    let failures = usize::from(candidate_result["status"] != "success")
        + usize::from(
            baseline_result
                .as_ref()
                .is_some_and(|value| value["status"] != "success"),
        );
    let actual = used_calls(&candidate_result)
        .saturating_add(baseline_result.as_ref().map(used_calls).unwrap_or(0));
    bound(actual, maximum)?;
    let changes = baseline_result
        .as_ref()
        .map(|reference| diff(reference, &candidate_result))
        .unwrap_or_default();
    let first_divergence = baseline_result
        .as_ref()
        .and_then(|reference| first_call_change(reference, &candidate_result));
    let mut run = json!({"id":new_id(),"plan":plan["id"],"plan_digest":plan["plan_digest"],
        "candidate_version":candidate["id"],
        "baseline_version":baseline.as_ref().map(|version| &version["id"]),"candidate":candidate_result,
        "baseline":baseline_result,"diff":changes,"first_divergence":first_divergence,
        "status":if failures == 0 { "completed" } else { "failed" },"failed_arms":failures,
        "actual_calls":actual,"call_count_complete":failures == 0,"actor":store.actor,"created_at":now()});
    if let Some(resolved) = resolved {
        run["binding_resolution"] = resolved.clone();
    }
    store.put("runs", &run)?;
    Ok(run)
}

fn report_arm(result: Result<Value>) -> Value {
    match result {
        Ok(value) => normalize(value),
        Err(error) => {
            json!({"status":"failed","error":{"code":error.code,"message":error.message}})
        }
    }
}

fn first_call_change(before: &Value, after: &Value) -> Option<Value> {
    let left = before["calls"].as_array()?;
    let right = after["calls"].as_array()?;
    for index in 0..left.len().max(right.len()) {
        let before = left.get(index);
        let after = right.get(index);
        let identity = |value: Option<&Value>| {
            value.map(|value| {
                json!([
                    value["agent"],
                    value["call"],
                    value["visit"],
                    value["request"],
                    value["response"]["output"],
                    value["response"]["observed_model"]
                ])
            })
        };
        if identity(before) != identity(after) {
            let call = after.or(before).expect("at least one call");
            return Some(
                json!({"agent":call["agent"],"call":call["call"],"visit":call["visit"],"index":index}),
            );
        }
    }
    None
}

pub(super) fn normalize(mut value: Value) -> Value {
    if value.get("result").is_none() && value.get("output").is_some() {
        value["result"] = value["output"].clone();
    }
    if value.get("output").is_none() && value.get("result").is_some() {
        value["output"] = value["result"].clone();
    }
    if value.get("status").is_none() {
        value["status"] = json!("success");
    }
    value
}

pub(super) fn used_calls(value: &Value) -> usize {
    value["counts"]["model"]
        .as_u64()
        .and_then(|n| usize::try_from(n).ok())
        .unwrap_or_else(|| value["calls"].as_array().map_or(0, Vec::len))
}

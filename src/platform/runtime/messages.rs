//! Reconstruct every entry preview and every completed model request from approved inputs.
use super::sources::mismatch;
use super::*;
use contextplay_plan::registered::{Action, Occurrence};
use std::collections::{BTreeMap, BTreeSet, VecDeque};

/// The worker never selects the provider profile or whether tools are enabled.
pub(super) fn render(
    store: &Store,
    occurrence: &Occurrence,
    context: &Value,
    sources: &Value,
) -> Result<Value> {
    let manifest = &store.workflow["manifest"];
    let call = manifest["agents"]
        .as_array()
        .and_then(|agents| agents.iter().find(|agent| agent["id"] == occurrence.agent))
        .and_then(|agent| agent["calls"].as_array())
        .and_then(|calls| calls.iter().find(|call| call["id"] == occurrence.call))
        .ok_or_else(mismatch)?;
    let model = required_str(&context["model"], "id")?;
    let rendered = contextplay_plan::render::render(&json!({
        "format":"contextplay-render-v1","context":context,
        "provider":manifest["models"][model],
        "tool_choice":call["tool_choice"].as_str().unwrap_or("auto"),
        "sources":sources
    }));
    if rendered["ok"] != true {
        return Err(mismatch());
    }
    Ok(rendered)
}

// Resolve the full graph before restricting to the selected scope. Preserve registration
// order for the initial ready set, then each completed node's successor insertion order.
fn ordered_agents<'a>(store: &'a Store, selected: &BTreeSet<&str>) -> Result<Vec<&'a Value>> {
    let mut nodes = BTreeMap::new();
    let mut order = Vec::new();
    let mut remaining = BTreeMap::new();
    let mut successors: BTreeMap<&str, Vec<&str>> = BTreeMap::new();
    let mut seen = BTreeSet::new();
    for agent in discovery_agents(store)? {
        let name = required_str(agent, "id")?;
        let dependencies = agent["depends_on"].as_array().ok_or_else(mismatch)?;
        nodes.insert(name, agent);
        remaining.insert(name, dependencies.len());
        for id in std::iter::once(name).chain(dependencies.iter().filter_map(Value::as_str)) {
            if seen.insert(id) {
                order.push(id);
            }
        }
        for dependency in dependencies {
            successors
                .entry(dependency.as_str().ok_or_else(mismatch)?)
                .or_default()
                .push(name);
        }
    }
    let mut queue: VecDeque<_> = order
        .into_iter()
        .filter(|id| remaining.get(id) == Some(&0))
        .collect();
    let mut result = Vec::new();
    while let Some(id) = queue.pop_front() {
        if selected.contains(id) {
            result.push(nodes[id]);
        }
        for child in successors.get(id).into_iter().flatten() {
            let degree = remaining.get_mut(child).ok_or_else(mismatch)?;
            *degree = degree.checked_sub(1).ok_or_else(mismatch)?;
            if *degree == 0 {
                queue.push_back(*child);
            }
        }
    }
    if result.len() != selected.len() {
        return Err(mismatch());
    }
    Ok(result)
}

/// Rebuild the complete set of previewable boundaries. A missing dependent value
/// defers rendering only when this arm will actually compute it.
pub(super) fn verify_preview(
    store: &Store,
    decision: &Decision,
    payload: &Value,
    preview: &Value,
    compact: bool,
) -> Result<()> {
    let selected = decision
        .occurrences
        .iter()
        .map(|o| o.agent.as_str())
        .collect::<BTreeSet<_>>();
    let candidate = visit::normalized(store, &payload["context"]);
    let edit = &payload["edit_scope"];
    let base = edit
        .is_object()
        .then(|| visit::normalized(store, &edit["base_context"]));
    let mut steps = Vec::new();
    let mut requests = Vec::new();
    for agent in ordered_agents(store, &selected)? {
        let name = required_str(agent, "id")?;
        steps.push(name);
        let first = agent["calls"]
            .as_array()
            .and_then(|calls| calls.first())
            .ok_or_else(mismatch)?;
        let occurrence = match &decision.action {
            Action::InferOne { occurrence } => occurrence.clone(),
            _ => Occurrence {
                agent: name.into(),
                call: required_str(first, "id")?.into(),
                visit: 1,
            },
        };
        if !decision.occurrences.contains(&occurrence) {
            return Err(mismatch());
        }
        let contexts = base
            .as_ref()
            .filter(|_| !visit::matches(edit, &occurrence))
            .unwrap_or(&candidate);
        let context = &contexts[name][&occurrence.call];
        let mut upstream = json!({});
        let mut origins = json!({});
        let mut ready = true;
        for dependency in agent["depends_on"].as_array().ok_or_else(mismatch)? {
            let key = dependency.as_str().ok_or_else(mismatch)?;
            let (value, origin) = if let Some(value) = context["upstream"].get(key) {
                (value, "explicit_substitution")
            } else if selected.contains(key) {
                ready = false;
                continue;
            } else if let Some(value) = payload["direct_upstream"].get(key) {
                (value, "direct_input")
            } else {
                (
                    payload["boundary"]["outputs"]
                        .get(key)
                        .ok_or_else(mismatch)?,
                    "verified_boundary",
                )
            };
            upstream[key] = value.clone();
            origins[key] = json!(origin);
        }
        if !ready {
            continue;
        }
        let internal = sources::initial_internal(payload, first, &occurrence)?;
        let inputs = json!({"entry":payload["input"],"upstream":upstream,
            "upstream_origins":origins,"internal":internal});
        let request = render(store, &occurrence, context, &inputs)?;
        requests.push(if compact {
            json!({"agent":name,"call":occurrence.call,"request_digest":digest(&request["normalized"]),
                "transport_digest":digest(&request["transport"]),"provenance_digest":digest(&request["provenance"])})
        } else {
            json!({"agent":name,"call":occurrence.call,"request":request["normalized"],
                "transport":request["transport"],"provenance":request["provenance"]})
        });
    }
    let mut expected =
        json!({"steps":steps,"requests":requests,"estimated_calls":decision.arm_inferences});
    if compact {
        expected["format"] = json!(admission::EVIDENCE_FORMAT);
    }
    if requests.is_empty() || digest(preview) != digest(&expected) {
        return Err(worker_failure(
            "preview differs from the approved call inputs",
        ));
    }
    Ok(())
}

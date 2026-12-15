//! Bind the worker protocol to the host's registered scope decision and evidence.

use super::tool_evidence::expected_events;
use super::*;
use contextplay_plan::registered::{self, Action, Binding, Decision, Occurrence};
use std::collections::{BTreeMap, BTreeSet, VecDeque};

pub(super) const EVIDENCE_FORMAT: &str = "registered-evidence-v2";

pub(super) fn decide(
    store: &Store,
    selection: &Value,
    compare: bool,
    max_calls: usize,
) -> Result<Decision> {
    let scope = required_str(selection, "scope")?;
    let target = selection["target"].as_str();
    let mut bindings = Vec::new();
    for agent in scope_agents(store, scope, target)? {
        let name = required_str(agent, "id")?;
        let calls = agent["calls"]
            .as_array()
            .ok_or_else(|| worker_failure("registered calls are missing"))?;
        for call in calls {
            bindings.push(Binding {
                agent: name.into(),
                call: required_str(call, "id")?.into(),
                visits: occurrence_number(&call["visits"])
                    .ok_or_else(|| worker_failure("registered visit count is invalid"))?,
            });
        }
    }
    let action = match scope {
        "prompt" => {
            let call = selection["call"]
                .as_str()
                .or_else(|| bindings.first().map(|binding| binding.call.as_str()))
                .ok_or_else(|| invalid("Select a registered prompt call"))?;
            Action::InferOne {
                occurrence: Occurrence {
                    agent: required_str(selection, "target")?.into(),
                    call: call.into(),
                    visit: occurrence_number(&selection["visit"])
                        .ok_or_else(|| invalid("Select a valid prompt visit"))?,
                },
            }
        }
        "agent" => Action::RunAgent {
            target: required_str(selection, "target")?.into(),
        },
        "downstream" => Action::RunDownstream {
            target: required_str(selection, "target")?.into(),
        },
        "workflow" => Action::RunRoot,
        _ => return Err(invalid("Unknown execution scope")),
    };
    let workflow_limit = store.workflow["manifest"]["limits"]["model_calls"]
        .as_u64()
        .unwrap_or(32);
    let workflow_limit = u32::try_from(workflow_limit).unwrap_or(u32::MAX);
    let requested = u32::try_from(max_calls).unwrap_or(u32::MAX);
    let limit = requested.min(workflow_limit.saturating_mul(if compare { 2 } else { 1 }));
    registered::decide(action, &bindings, compare, limit).map_err(|error| match error {
        contextplay_plan::Error::BudgetExceeded => Error::new(
            "BUDGET_EXCEEDED",
            "Selected scope exceeds a model call limit",
        ),
        contextplay_plan::Error::WrongTarget => {
            Error::new("UNKNOWN_TARGET", "Unknown selected model call visit")
        }
        _ => worker_failure("registered binding map failed validation"),
    })
}

fn occurrence_number(value: &Value) -> Option<u32> {
    value.as_u64().and_then(|n| n.try_into().ok())
}

pub(super) fn provider_allowed(store: &Store) -> bool {
    store.service.config.platform.allow_ollama
        && store.workflow["trusted_catalog"] == true
        && !store.team
}

fn model<'a>(store: &'a Store, context: &Value, occurrence: &Occurrence) -> Result<&'a Value> {
    let name = required_str(&context[&occurrence.agent][&occurrence.call]["model"], "id")?;
    let model = store.workflow["manifest"]["models"]
        .get(name)
        .ok_or_else(|| worker_failure("registered model is missing"))?;
    match model["provider"].as_str() {
        Some("offline") => Ok(model),
        Some("ollama") if provider_allowed(store) => Ok(model),
        _ => Err(Error::new(
            "PROVIDER_DISABLED",
            "Model provider is outside the registered execution policy",
        )),
    }
}

pub(super) fn validate_providers(
    store: &Store,
    decision: &Decision,
    overrides: &Value,
) -> Result<()> {
    let context = effective_context(store, overrides);
    for occurrence in &decision.occurrences {
        model(store, &context, occurrence)?;
    }
    Ok(())
}

pub(super) fn validate_arm(
    store: &Store,
    decision: &Decision,
    preview: &Value,
    payload: &Value,
    response: &Value,
) -> Result<()> {
    let mismatch = || worker_failure("successful arm contradicts its approved plan");
    let calls = response["calls"].as_array().ok_or_else(mismatch)?;
    let trace = response["trace"].as_array().ok_or_else(mismatch)?;
    let effects = response["effects"].as_array().ok_or_else(mismatch)?;
    let outputs = response["outputs"].as_object().ok_or_else(mismatch)?;
    let output_agents = outputs.keys().map(String::as_str).collect::<BTreeSet<_>>();
    let planned_agents = decision
        .occurrences
        .iter()
        .map(|item| item.agent.as_str())
        .collect::<BTreeSet<_>>();
    let terminal = store.workflow["manifest"]["output_agent"]
        .as_str()
        .filter(|agent| outputs.contains_key(*agent))
        .or_else(|| {
            preview["steps"]
                .as_array()
                .and_then(|steps| steps.last())
                .and_then(Value::as_str)
        });
    if response["status"] != "success"
        || response["steps"] != preview["steps"]
        || response["workflow_digest"] != store.workflow["discovery"]["workflow_digest"]
        || response["entry_digest"] != digest(&payload["input"])
        || response["context_digest"] != visit::arm_digest(payload)
        || response["counts"]["model"] != decision.arm_inferences
        || response["counts"]["write"] != 0
        || planned_agents != output_agents
        || terminal.and_then(|agent| outputs.get(agent)) != response.get("output")
    {
        return Err(mismatch());
    }

    let metrics = response["metrics"].as_object().ok_or_else(mismatch)?;
    let latency = metrics
        .get("latency_ms")
        .and_then(nonnegative)
        .ok_or_else(mismatch)?;
    if metrics.len() != 3
        || metrics.get("cost_usd").and_then(nonnegative) != Some(0.0)
        || latency > store.service.config.worker.timeout_ms as f64
    {
        return Err(mismatch());
    }
    let token_limit = store.workflow["manifest"]["limits"]["total_tokens"]
        .as_u64()
        .unwrap_or(262_144);
    let candidate = visit::normalized(store, &payload["context"]);
    let edit = &payload["edit_scope"];
    let base = edit
        .is_object()
        .then(|| visit::normalized(store, &edit["base_context"]));
    let mut sources = sources::Sources::default();
    if (base.is_some() && response["target_attempts"] != 1)
        || (base.is_none() && response.get("target_attempts").is_some())
    {
        return Err(mismatch());
    }
    let mut tokens = 0u64;
    let mut observed = Vec::with_capacity(calls.len());
    let mut transports = BTreeMap::new();
    let mut ready_tools = BTreeMap::new();
    let prompt = matches!(decision.action, Action::InferOne { .. });
    for call in calls {
        let occurrence = Occurrence {
            agent: required_str(call, "agent").map_err(|_| mismatch())?.into(),
            call: required_str(call, "call").map_err(|_| mismatch())?.into(),
            visit: occurrence_number(&call["visit"]).ok_or_else(mismatch)?,
        };
        if !decision.occurrences.contains(&occurrence) {
            return Err(mismatch());
        }
        let targeted = visit::matches(edit, &occurrence);
        if call.get("targeted").cloned() != base.as_ref().map(|_| json!(targeted)) {
            return Err(mismatch());
        }
        let context = base.as_ref().filter(|_| !targeted).unwrap_or(&candidate);
        let model = model(store, context, &occurrence)?;
        let offline = model["provider"] == "offline";
        let transport = digest(&call["transport"]);
        let invocation = format!(
            "{}/{}:{}",
            occurrence.agent, occurrence.call, occurrence.visit
        );
        if call["id"] != invocation
            || call["status"] != "complete"
            || call["attempt"] != 1
            || !call["request"].is_object()
            || !call["transport"].is_object()
            || call["provenance"]["request_digest"] != transport
            || call["provenance"]["boundary"]
                != if offline {
                    "offline_model"
                } else {
                    "ollama_chat"
                }
            || !call["response"]["observed_model"]
                .as_str()
                .is_some_and(|name| !name.is_empty())
            || (offline && call["response"]["observed_model"] != model["name"])
            || (!offline
                && payload["_dispatch"].is_object()
                && (call["transport"]["model"] != model["name"]
                    || call["response"]["observed_model"] != model["name"]))
            || call["response"].get("output").is_none()
        {
            return Err(mismatch());
        }
        let used = validated_usage(
            call,
            &context[&occurrence.agent][&occurrence.call],
            offline,
            token_limit,
        )
        .ok_or_else(mismatch)?;
        tokens = tokens
            .checked_add(used)
            .filter(|total| *total <= token_limit)
            .ok_or_else(mismatch)?;
        if call
            .get("latency_ms")
            .and_then(nonnegative)
            .is_none_or(|call_ms| call_ms > latency)
        {
            return Err(mismatch());
        }
        let call_context = &context[&occurrence.agent][&occurrence.call];
        let events = expected_events(store, response, call_context, call, prompt)?;
        sources.check(store, payload, response, &occurrence, call, call_context)?;
        sources.record(&occurrence, call, &events);
        ready_tools.insert(invocation.clone(), events);
        transports.insert(invocation, (call, transport));
        observed.push(occurrence);
    }
    if response["metrics"]["tokens"].as_u64() != Some(tokens) || !decision.verifies(observed) {
        return Err(mismatch());
    }

    let mut started = BTreeSet::new();
    let mut finished = BTreeSet::new();
    let mut fixture_reads = 0;
    let mut matched_effects = Vec::new();
    let mut active_calls = BTreeMap::new();
    let mut ordered_calls = expected_agent_calls(store, decision)?;
    let mut started_agents = BTreeSet::new();
    let mut ended_agents = BTreeSet::new();
    let mut last_outputs = BTreeMap::new();
    for (index, event) in trace.iter().enumerate() {
        if event["sequence"] != index + 1 {
            return Err(mismatch());
        }
        match event["kind"].as_str() {
            Some("agent_start") => {
                let agent = required_str(event, "agent").map_err(|_| mismatch())?;
                if !planned_agents.contains(agent) || !started_agents.insert(agent) {
                    return Err(mismatch());
                }
            }
            Some("agent_end") => {
                let agent = required_str(event, "agent").map_err(|_| mismatch())?;
                let output = outputs.get(agent).ok_or_else(mismatch)?;
                let last = active_calls.remove(agent).ok_or_else(mismatch)?;
                if !finished.contains(last)
                    || !ready_tools[last].is_empty()
                    || last_outputs.get(agent) != Some(&output)
                    || !ended_agents.insert(agent)
                    || (prompt && event["boundary"] != "prompt")
                    || (!prompt && event["output_digest"] != digest(output))
                {
                    return Err(mismatch());
                }
            }
            Some("model_start") => {
                let id = required_str(event, "invocation").map_err(|_| mismatch())?;
                let agent = required_str(event, "agent").map_err(|_| mismatch())?;
                if transports.get(id).is_none_or(|(call, hash)| {
                    event["request_digest"] != *hash || !same_binding(event, call)
                }) || !started.insert(id)
                    || !started_agents.contains(agent)
                    || ended_agents.contains(agent)
                    || ordered_calls
                        .get_mut(agent)
                        .and_then(VecDeque::pop_front)
                        .as_deref()
                        != Some(id)
                    || active_calls.insert(agent, id).is_some_and(|previous| {
                        !finished.contains(previous) || !ready_tools[previous].is_empty()
                    })
                {
                    return Err(mismatch());
                }
            }
            Some("model_end") => {
                let id = required_str(event, "invocation").map_err(|_| mismatch())?;
                let agent = required_str(event, "agent").map_err(|_| mismatch())?;
                let (call, _) = transports.get(id).ok_or_else(mismatch)?;
                if !same_binding(event, call)
                    || event["latency_ms"] != call["latency_ms"]
                    || !started.contains(id)
                    || !finished.insert(id)
                    || ended_agents.contains(agent)
                    || active_calls.get(agent) != Some(&id)
                {
                    return Err(mismatch());
                }
                last_outputs.insert(agent, &call["response"]["output"]);
            }
            Some("fixture_read" | "tool_staged") if !prompt => {
                let agent = required_str(event, "agent").map_err(|_| mismatch())?;
                let id = required_str(event, "invocation").map_err(|_| mismatch())?;
                if !finished.contains(id) || active_calls.get(agent) != Some(&id) {
                    return Err(mismatch());
                }
                let mut expected = ready_tools
                    .get_mut(id)
                    .and_then(|tools| tools.pop_front())
                    .ok_or_else(mismatch)?;
                expected.trace["sequence"] = json!(index + 1);
                if expected.trace != *event {
                    return Err(mismatch());
                }
                if let Some(effect) = expected.effect {
                    matched_effects.push(effect);
                } else {
                    fixture_reads += 1;
                }
            }
            _ => return Err(mismatch()),
        }
    }
    let tool_count = fixture_reads + matched_effects.len();
    let tool_limit = store.workflow["manifest"]["limits"]["tool_calls"]
        .as_u64()
        .unwrap_or(32);
    if started.len() != calls.len()
        || finished.len() != calls.len()
        || response["counts"]["fixture_read"] != fixture_reads
        || ended_agents != planned_agents
        || response["counts"]["tool"] != tool_count
        || tool_count as u64 > tool_limit
        || effects != &matched_effects
    {
        return Err(mismatch());
    }
    let requests = preview["requests"].as_array().ok_or_else(mismatch)?;
    let visit = match &decision.action {
        Action::InferOne { occurrence } if requests.len() == 1 => occurrence.visit,
        Action::InferOne { .. } => return Err(mismatch()),
        _ => 1,
    };
    for request in requests {
        let agent = required_str(request, "agent").map_err(|_| mismatch())?;
        let call = required_str(request, "call").map_err(|_| mismatch())?;
        let invocation = format!("{agent}/{call}:{visit}");
        if transports
            .get(&invocation)
            .is_none_or(|(actual, transport_digest)| {
                if preview["format"] == EVIDENCE_FORMAT {
                    request["request_digest"] != digest(&actual["request"])
                        || request["transport_digest"] != *transport_digest
                        || request["provenance_digest"] != digest(&actual["provenance"])
                } else {
                    digest(&actual["request"]) != digest(&request["request"])
                        || digest(&actual["transport"]) != digest(&request["transport"])
                        || digest(&actual["provenance"]) != digest(&request["provenance"])
                }
            })
        {
            return Err(mismatch());
        }
    }
    Ok(())
}

fn expected_agent_calls(
    store: &Store,
    decision: &Decision,
) -> Result<BTreeMap<String, VecDeque<String>>> {
    let mut order = BTreeMap::new();
    for agent in discovery_agents(store)? {
        let name = required_str(agent, "id")?;
        let calls = agent["calls"]
            .as_array()
            .ok_or_else(|| worker_failure("registered calls are missing"))?;
        let mut expected = VecDeque::new();
        for call in calls {
            let id = required_str(call, "id")?;
            for occurrence in decision
                .occurrences
                .iter()
                .filter(|occurrence| occurrence.agent == name && occurrence.call == id)
            {
                expected.push_back(format!("{name}/{id}:{}", occurrence.visit));
            }
        }
        order.insert(name.into(), expected);
    }
    Ok(order)
}

fn nonnegative(value: &Value) -> Option<f64> {
    value
        .as_f64()
        .filter(|number| number.is_finite() && *number >= 0.0)
}

fn validated_usage(call: &Value, context: &Value, offline: bool, token_limit: u64) -> Option<u64> {
    let usage = &call["response"]["usage"];
    let input = usage["input"].as_u64()?;
    let output = usage["output"].as_u64()?;
    // These defaults mirror ModelSelection and ContextWindow in the installed worker schema.
    let max_output = context["model"]["max_output_tokens"]
        .as_u64()
        .unwrap_or(128);
    let context_limit = context["context_window"]["max_tokens"]
        .as_u64()
        .unwrap_or(16_384);
    let used = input.checked_add(output)?;
    let transport_bytes = serde_json_canonicalizer::to_vec(&call["transport"])
        .ok()?
        .len() as u64;
    let budget = &call["provenance"]["token_budget"];
    if !usage.as_object().is_some_and(|fields| fields.len() == 3)
        || usage["source"] != if offline { "estimate" } else { "provider" }
        || output > max_output
        || used > context_limit
        || transport_bytes.checked_add(max_output)? > context_limit.min(token_limit)
        || budget["estimator"] != "canonical_utf8_bytes"
        || budget["estimated_input"] != transport_bytes
        || budget["reserved_output"] != max_output
        || budget["limit"] != context_limit
    {
        return None;
    }
    if offline {
        let response = &call["response"];
        if !response["proposed_tools"].is_array() {
            return None;
        }
        let output_bytes = serde_json_canonicalizer::to_vec(&json!({
            "output":response["output"],"tools":response["proposed_tools"],
        }))
        .ok()?
        .len() as u64;
        if input != transport_bytes || output != output_bytes {
            return None;
        }
    }
    Some(used)
}

fn same_binding(event: &Value, call: &Value) -> bool {
    event["agent"] == call["agent"] && event["call"] == call["call"]
}

pub(super) fn execution_payload(
    store: &Store,
    decision: &Decision,
    plan: &Value,
    context: &Value,
    boundary: Option<&Value>,
) -> Value {
    let mut selection = match &decision.action {
        Action::InferOne { occurrence } => json!({
            "scope":"prompt","target":occurrence.agent,"call":occurrence.call,"visit":occurrence.visit,
        }),
        Action::RunAgent { target } => json!({"scope":"agent","target":target}),
        Action::RunDownstream { target } => json!({"scope":"downstream","target":target}),
        Action::RunRoot => json!({"scope":"workflow"}),
    };
    selection["direct_upstream"] = plan["direct_upstream"].clone();
    payload(store, &selection, &plan["input"], context, boundary)
}

//! Independently reconcile expected tool events against a registered arm.

use super::*;
use std::collections::{BTreeMap, VecDeque};

pub(super) struct ToolEvent {
    pub trace: Value,
    pub result: Value,
    pub effect: Option<Value>,
}

fn invalid_evidence() -> Error {
    worker_failure("successful arm contradicts its approved tool policy")
}

fn scope(value: &Value) -> Value {
    json!({
        "connector_version":value["connector_version"].as_str().unwrap_or("inline-v1"),
        "source_snapshot":value["source_snapshot"].as_str().unwrap_or("manifest-v1"),
        "namespace":value["namespace"].as_str().unwrap_or("synthetic"),
        "argument_codec":value["argument_codec"].as_str().unwrap_or("canonical-json-v1"),
    })
}

fn current(value: &Value, now: u64) -> bool {
    value["expires_at"]
        .as_u64()
        .is_none_or(|expiry| now < expiry)
}

fn verify_declarations(call: &Value, context: &Value, auto: bool) -> Result<()> {
    let definitions = context["tools"].as_array().ok_or_else(invalid_evidence)?;
    let expected = Value::Array(
        definitions
            .iter()
            .map(|tool| json!({"type":"function","function":tool}))
            .collect(),
    );
    let expected_transport = (auto && !definitions.is_empty()).then_some(&expected);
    if digest(&call["request"]["tools"]) != digest(&expected)
        || call["request"]["tool_choice"] != if auto { "auto" } else { "none" }
        || call["transport"].get("tools").map(digest) != expected_transport.map(digest)
    {
        return Err(invalid_evidence());
    }
    Ok(())
}

pub(super) fn expected_events(
    store: &Store,
    arm: &Value,
    context: &Value,
    call: &Value,
    prompt: bool,
) -> Result<VecDeque<ToolEvent>> {
    let agent = required_str(call, "agent").map_err(|_| invalid_evidence())?;
    let call_id = required_str(call, "call").map_err(|_| invalid_evidence())?;
    let manifest = &store.workflow["manifest"];
    let registered_call = manifest["agents"]
        .as_array()
        .and_then(|agents| agents.iter().find(|item| item["id"] == agent))
        .and_then(|item| item["calls"].as_array())
        .and_then(|calls| calls.iter().find(|item| item["id"] == call_id))
        .ok_or_else(invalid_evidence)?;
    let auto = registered_call["tool_choice"] != "none";
    verify_declarations(call, context, auto)?;
    let proposals = call["response"]["proposed_tools"]
        .as_array()
        .ok_or_else(invalid_evidence)?;
    if !auto && !proposals.is_empty() {
        return Err(invalid_evidence());
    }
    let mut expected = VecDeque::with_capacity(proposals.len());
    let mut occurrences = BTreeMap::new();
    let now = now();
    for (index, proposal) in proposals.iter().enumerate() {
        let tool = proposal["name"]
            .as_str()
            .filter(|name| valid_tool_name(name))
            .ok_or_else(invalid_evidence)?;
        if !proposal.as_object().is_some_and(|fields| fields.len() == 2)
            || !proposal["arguments"].is_object()
        {
            return Err(invalid_evidence());
        }
        if prompt {
            continue;
        }
        let binding = &manifest["tool_bindings"][tool];
        let mode = binding
            .as_str()
            .or_else(|| binding["mode"].as_str())
            .ok_or_else(invalid_evidence)?;
        let target = format!("{agent}/{call_id}");
        let authorized = if binding.is_string() {
            tool_definition(&registered_call["context"], tool).is_some()
        } else {
            binding["allowed_calls"]
                .as_array()
                .is_some_and(|calls| calls.iter().any(|item| item == &target))
        };
        if !authorized {
            return Err(invalid_evidence());
        }
        if !current(binding, now) {
            return Err(Error::new(
                "POLICY_DENIED",
                "The tool source authorization expired during execution",
            ));
        }
        let schema = tool_definition(context, tool)
            .and_then(|declaration| declaration.get("parameters"))
            .filter(|schema| schema.is_object())
            .ok_or_else(invalid_evidence)?;
        let arguments = &proposal["arguments"];
        let arguments_digest = digest(arguments);
        let occurrence = occurrences
            .entry((tool, arguments_digest.clone()))
            .or_insert(0);
        *occurrence += 1;
        let tool_scope = scope(binding);
        let mut details = tool_scope.clone();
        details.as_object_mut().expect("object").extend(
            json!({
                "invocation":call["id"],"agent":agent,"call":call_id,"causal_parent":call["id"],"tool":tool,
                "schema_digest":digest(schema),"arguments_digest":arguments_digest,"occurrence":*occurrence,
                "proposal_index":index + 1,
            })
            .as_object()
            .expect("object")
            .clone(),
        );
        let event = match mode {
            "fixture" => fixture_event(manifest, call, details, &tool_scope, now)?,
            "stage" => stage_event(arm, binding, details, arguments, &target),
            _ => return Err(invalid_evidence()),
        };
        expected.push_back(event);
    }
    Ok(expected)
}

fn valid_tool_name(name: &str) -> bool {
    name.len() <= 64
        && name
            .bytes()
            .next()
            .is_some_and(|first| first.is_ascii_alphabetic())
        && name
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'-' | b'_'))
}

fn tool_definition<'a>(context: &'a Value, tool: &str) -> Option<&'a Value> {
    context["tools"]
        .as_array()?
        .iter()
        .find(|item| item["name"] == tool)
}

fn fixture_event(
    manifest: &Value,
    call: &Value,
    mut details: Value,
    tool_scope: &Value,
    now: u64,
) -> Result<ToolEvent> {
    let mut matching = manifest["fixtures"]
        .as_array()
        .ok_or_else(invalid_evidence)?
        .iter()
        .filter(|fixture| {
            details["agent"] == fixture["agent"]
                && details["call"] == fixture["call"]
                && details["tool"] == fixture["name"]
                && details["schema_digest"] == fixture["schema_digest"]
                && details["arguments_digest"] == digest(&fixture["arguments"])
                && details["occurrence"] == fixture["occurrence"].as_u64().unwrap_or(1)
                && call["visit"] == fixture["visit"].as_u64().unwrap_or(1)
                && *tool_scope == scope(fixture)
        });
    let fixture = matching.next().ok_or_else(invalid_evidence)?;
    if matching.next().is_some() {
        return Err(invalid_evidence());
    }
    if !current(fixture, now) {
        return Err(Error::new(
            "FIXTURE_EXPIRED",
            "The matching fixture expired during execution",
        ));
    }
    details["kind"] = json!("fixture_read");
    details["version"] = fixture["version"].clone();
    details["result_digest"] = json!(digest(&fixture["result"]));
    Ok(ToolEvent {
        trace: details,
        result: json!({"status":"fixture","version":fixture["version"],"result":fixture["result"]}),
        effect: None,
    })
}

fn stage_event(
    arm: &Value,
    binding: &Value,
    mut details: Value,
    arguments: &Value,
    target: &str,
) -> ToolEvent {
    let simulation = &binding["simulation"];
    if simulation["call"] == target
        && simulation["schema_digest"] == details["schema_digest"]
        && digest(&simulation["arguments"]) == details["arguments_digest"]
    {
        details["simulation_version"] = simulation["version"].clone();
        details["simulation_response_digest"] = json!(digest(&simulation["response"]));
    }
    let effect_id = json!(digest(&json!([
        "staged-tool-v1",
        arm["workflow_digest"],
        arm["entry_digest"],
        arm["context_digest"],
        details,
    ])));
    let mut effect = details.clone();
    effect["kind"] = json!("tool_mutation");
    effect["status"] = json!("staged");
    effect["id"] = effect_id.clone();
    effect["arguments"] = arguments.clone();
    details["kind"] = json!("tool_staged");
    let mut result = json!({"status":"staged","effect_id":effect_id});
    if details["simulation_version"].is_string() {
        result["simulated"] =
            json!({"version":simulation["version"],"response":simulation["response"]});
    }
    details["effect_id"] = effect_id;
    ToolEvent {
        trace: details,
        effect: Some(effect),
        result,
    }
}

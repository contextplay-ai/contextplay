//! Verify call inputs before accepting them as future prompt replay boundaries.
use super::tool_evidence::ToolEvent;
use super::*;
use contextplay_plan::registered::Occurrence;
use std::collections::{BTreeMap, VecDeque};

pub(super) fn mismatch() -> Error {
    worker_failure("request evidence does not match the approved occurrence")
}

pub(super) fn initial_internal(
    payload: &Value,
    first: &Value,
    occurrence: &Occurrence,
) -> Result<Value> {
    if payload["scope"] != "prompt" || (first["id"] == occurrence.call && occurrence.visit == 1) {
        return Ok(json!({}));
    }
    let id = format!(
        "{}/{}:{}",
        occurrence.agent, occurrence.call, occurrence.visit
    );
    let mut previous = payload["boundary"]["calls"]
        .as_array()
        .ok_or_else(mismatch)?
        .iter()
        .filter(|item| item["id"] == id);
    let internal = &previous.next().ok_or_else(mismatch)?["source_inputs"]["internal"];
    if !internal.is_object() || previous.next().is_some() {
        return Err(mismatch());
    }
    Ok(internal.clone())
}

#[derive(Default)]
pub(super) struct Sources {
    internal: BTreeMap<String, Value>,
}

impl Sources {
    pub(super) fn check(
        &mut self,
        store: &Store,
        payload: &Value,
        response: &Value,
        occurrence: &Occurrence,
        call: &Value,
        context: &Value,
    ) -> Result<()> {
        let agent = discovery_agents(store)?
            .iter()
            .find(|item| item["id"] == occurrence.agent)
            .ok_or_else(mismatch)?;
        let dependencies = agent["depends_on"].as_array().ok_or_else(mismatch)?;
        let mut upstream = json!({});
        let mut origins = json!({});
        for dependency in dependencies {
            let key = dependency.as_str().ok_or_else(mismatch)?;
            let (value, origin) = [
                (&context["upstream"], "explicit_substitution"),
                (&response["outputs"], "graph_output"),
                (&payload["direct_upstream"], "direct_input"),
                (&payload["boundary"]["outputs"], "verified_boundary"),
            ]
            .into_iter()
            .find_map(|(map, origin)| map.get(key).map(|value| (value, origin)))
            .ok_or_else(mismatch)?;
            upstream[key] = value.clone();
            origins[key] = json!(origin);
        }
        let internal = self
            .internal
            .entry(occurrence.agent.clone())
            .or_insert_with(|| json!({}));
        if payload["scope"] == "prompt" {
            let first = agent["calls"]
                .as_array()
                .and_then(|calls| calls.first())
                .ok_or_else(mismatch)?;
            *internal = initial_internal(payload, first, occurrence)?;
        }
        let expected = json!({"entry":payload["input"],"upstream":upstream,"upstream_origins":origins,"internal":internal});
        if !internal.is_object() || expected != call["source_inputs"] {
            return Err(mismatch());
        }
        let rendered = messages::render(store, occurrence, context, &expected)?;
        if digest(&call["request"]) != digest(&rendered["normalized"])
            || digest(&call["transport"]) != digest(&rendered["transport"])
            || digest(&call["provenance"]) != digest(&rendered["provenance"])
        {
            return Err(mismatch());
        }
        Ok(())
    }

    pub(super) fn record(
        &mut self,
        occurrence: &Occurrence,
        call: &Value,
        events: &VecDeque<ToolEvent>,
    ) {
        let mut tools = json!({});
        let mut results = Vec::new();
        for event in events {
            let name = event.trace["tool"].as_str().expect("validated tool");
            tools[name] = event.result.clone();
            let mut result = event.result.clone();
            result["name"] = json!(name);
            results.push(result);
        }
        let internal = self
            .internal
            .get_mut(&occurrence.agent)
            .expect("checked inputs");
        internal[&occurrence.call] = json!({"output":call["response"]["output"],"visit":occurrence.visit,
            "tools":tools,"tool_results":results});
    }
}

//! Verify the worker's expanded registration against the immutable, resolved manifest.

use super::*;

pub(in crate::platform) const DIMENSIONS: [&str; 11] = [
    "system_prompt",
    "user_prompt",
    "few_shot",
    "rag",
    "memory",
    "tools",
    "history",
    "model",
    "upstream",
    "output_schema",
    "context_window",
];

fn mismatch() -> Error {
    worker_failure("discovery contradicts the registered manifest")
}

/// Apply defaults only inside replaced dimensions. Do not fill missing values
/// from older versions when a whole nested dimension has changed.
pub(super) fn complete(context: &mut Value) {
    let defaults = json!({
        "model":{"temperature":0,"top_p":1,"seed":0,"max_output_tokens":128},
        "rag":{"query":"","top_k":0,"min_score":0,"chunks":[]},
        "context_window":{"max_tokens":16384,"truncate":"drop","drop_order":["rag","memory","history","few_shot"]}
    });
    for (key, default) in defaults.as_object().unwrap() {
        if let Some(fields) = context.get_mut(key).and_then(Value::as_object_mut) {
            for (field, value) in default.as_object().unwrap() {
                fields.entry(field).or_insert_with(|| value.clone());
            }
        }
    }
    if let Some(history) = context.get_mut("history").and_then(Value::as_array_mut) {
        for entry in history.iter_mut().filter_map(Value::as_object_mut) {
            for key in ["name", "tool_call_id", "tool_calls"] {
                entry.entry(key).or_insert(Value::Null);
            }
        }
    }
}

pub(in crate::platform) fn verify(manifest: &Value, discovery: &Value) -> Result<()> {
    let mut models = manifest["models"].clone();
    for model in models.as_object_mut().ok_or_else(mismatch)?.values_mut() {
        model
            .as_object_mut()
            .ok_or_else(mismatch)?
            .entry("style")
            .or_insert(json!("standard"));
    }
    let defaults = json!({"system_prompt":"","few_shot":[],"rag":{},"memory":[],"tools":[],
                          "history":[],"upstream":{},"output_schema":null,"context_window":{}});
    let mut agents = Vec::new();
    let mut edges = Vec::new();
    for agent in manifest["agents"].as_array().ok_or_else(mismatch)? {
        let dependencies = agent
            .get("depends_on")
            .cloned()
            .unwrap_or_else(|| json!([]));
        for source in dependencies.as_array().ok_or_else(mismatch)? {
            edges.push(json!({"from":source,"to":agent["id"]}));
        }
        let mut calls = Vec::new();
        for call in agent["calls"].as_array().ok_or_else(mismatch)? {
            let mut context = defaults.clone();
            context
                .as_object_mut()
                .unwrap()
                .extend(call["context"].as_object().ok_or_else(mismatch)?.clone());
            complete(&mut context);
            calls.push(json!({"id":call["id"],"context":context,"visits":call.get("visits").cloned().unwrap_or(json!(1))}));
        }
        agents.push(json!({"id":agent["id"],"calls":calls,"depends_on":dependencies}));
    }
    let predicted = json!({"workflow_id":manifest["id"],"workflow_digest":digest(manifest),
        "entry_schema":manifest["entry_schema"],"output_agent":manifest["output_agent"],
        "agents":agents,"edges":edges,"models":models,"dimensions":DIMENSIONS});
    if digest(discovery) != digest(&predicted) {
        return Err(mismatch());
    }
    Ok(())
}

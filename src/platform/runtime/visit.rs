//! Pin a run-local override to one occurrence without modifying version semantics.
use super::*;
use contextplay_plan::registered::Occurrence;

pub(super) struct Edit {
    pub base: Value,
    pub worker: Value,
    pub evidence: Value,
}

pub(super) fn matches(edit: &Value, occurrence: &Occurrence) -> bool {
    edit["agent"] == occurrence.agent
        && edit["call"] == occurrence.call
        && edit["visit"] == occurrence.visit
}

pub(super) fn arm_digest(payload: &Value) -> String {
    if payload["edit_scope"].is_object() {
        digest(&json!({"context":payload["context"],"edit_scope":payload["edit_scope"]}))
    } else {
        digest(&payload["context"])
    }
}

// Discovery is fully expanded. Version edits replace whole dimensions, so a
// partial replacement must use schema defaults, never the previous dimension.
pub(in crate::platform) fn normalized(store: &Store, overrides: &Value) -> Value {
    let mut all = effective_context(store, overrides);
    for agent in all.as_object_mut().into_iter().flat_map(|a| a.values_mut()) {
        for call in agent
            .as_object_mut()
            .into_iter()
            .flat_map(|c| c.values_mut())
        {
            discovery::complete(call);
        }
    }
    all
}

pub(super) fn resolve(
    store: &Store,
    input: &Value,
    candidate: &Value,
    decision: &Decision,
) -> Result<Option<Edit>> {
    let Some(selector) = input.get("edit_scope") else {
        return Ok(None);
    };
    if selector.as_object().is_none_or(|fields| fields.len() != 4) {
        return Err(invalid(
            "edit_scope requires exactly base, agent, call and visit",
        ));
    }
    let id = required_str(selector, "base")?;
    let agent = required_str(selector, "agent")?;
    let call = required_str(selector, "call")?;
    if !decision
        .occurrences
        .iter()
        .any(|item| matches(selector, item))
    {
        return Err(Error::new(
            "UNKNOWN_TARGET",
            "Edit occurrence is outside this execution scope",
        ));
    }
    if input["baseline"].as_str().is_some_and(|other| other != id) {
        return Err(invalid(
            "A paired visit edit requires its exact base as baseline",
        ));
    }
    let base = store.get("versions", id)?;
    for version in [&base, candidate] {
        let raw_id = version_id(
            &store.workflow["discovery"]["workflow_digest"],
            &version["context"],
            version["parent_version"].as_str(),
        );
        let expected = if let Some(source) = version.get("merge_parent") {
            let merge = store.get("merges", required_str(version, "id")?)?;
            digest(&json!({"kind":"merge","version":raw_id,"source":source,"base":merge["base"]}))
        } else {
            raw_id
        };
        if version["id"] != expected {
            return Err(stale_plan("Visit version integrity check failed"));
        }
    }
    let before = normalized(store, &base["context"]);
    let mut after = normalized(store, &candidate["context"]);
    let selected = &after[agent][call];
    let changes = selected
        .as_object()
        .ok_or_else(|| invalid("Missing binding context"))?
        .iter()
        .filter(|(key, value)| digest(*value) != digest(&before[agent][call][key]))
        .map(|(key, _)| key.clone())
        .collect::<Vec<_>>();
    let evidence = json!({"base_context_digest":digest(&base["context"]),"before":digest(&before[agent][call]),"after":digest(selected),"dimensions":changes});
    after[agent][call] = before[agent][call].clone();
    if changes.is_empty() || digest(&before) != digest(&after) {
        return Err(invalid(
            "A visit edit must change exactly the selected binding",
        ));
    }
    let worker =
        json!({"agent":agent,"call":call,"visit":selector["visit"],"base_context":base["context"]});
    Ok(Some(Edit {
        base,
        worker,
        evidence,
    }))
}

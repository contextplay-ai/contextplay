//! Reject new adoption of archived calls without rewriting existing pins.

use super::*;

/// The canonical archive inventory for one registered workflow operation.
pub(super) struct Fence(BTreeSet<String>);

impl Fence {
    pub(super) fn load(store: &Store) -> Result<Self> {
        Ok(Self(bindings::archived(store)?))
    }

    pub(super) fn is_empty(&self) -> bool {
        self.0.is_empty()
    }

    pub(super) fn call(&self, agent: &str, call: &str) -> Result<()> {
        if self.0.contains(&format!("{agent}/{call}")) {
            return Err(archived());
        }
        Ok(())
    }

    /// Compare typed effective context. Missing overrides can reset a dimension,
    /// so checking only fields present in the incoming patch would be insufficient.
    pub(super) fn edit(
        &self,
        store: &Store,
        incumbent: &Value,
        candidate_overrides: &Value,
    ) -> Result<()> {
        if self.is_empty() {
            return Ok(());
        }
        let old = runtime::normalized_context(store, &incumbent["context"]);
        let proposed = runtime::normalized_context(store, candidate_overrides);
        if self.changed(&old, &proposed) {
            return Err(archived());
        }
        Ok(())
    }

    fn changed(&self, old: &Value, proposed: &Value) -> bool {
        self.0.iter().any(|binding| {
            binding.split_once('/').is_none_or(|(agent, call)| {
                digest(&old[agent][call]) != digest(&proposed[agent][call])
            })
        })
    }

    /// A shared-fragment proposal changes its locked source before it becomes
    /// an override. Check the compiled consumers independently of override conflicts.
    pub(super) fn shared(
        &self,
        before: &std::collections::BTreeMap<String, Value>,
        after: &std::collections::BTreeMap<String, Value>,
    ) -> Result<()> {
        if self
            .0
            .iter()
            .any(|name| before.get(name) != after.get(name))
        {
            return Err(archived());
        }
        Ok(())
    }

    /// A detached edit or new branch cannot copy an archived value from an
    /// old candidate, even when that candidate is staged elsewhere.
    pub(super) fn detached(&self, store: &Store, candidate: &Value) -> Result<()> {
        if !self.is_empty() {
            let production = store.optional("environments", "production")?;
            let version = match production.as_ref().map(|state| &state["version"]) {
                Some(Value::String(version)) => version,
                None | Some(Value::Null) => required_str(&store.workflow, "default_version")?,
                Some(_) => return Err(invalid("Invalid incumbent production version")),
            };
            self.edit(store, &store.get("versions", version)?, candidate)?;
        }
        Ok(())
    }

    /// Explicit scoped execution may not target archived calls. Whole-workflow
    /// execution is governed by the version context instead of its call list.
    pub(super) fn selection(
        &self,
        store: &Store,
        scope: &str,
        target: Option<&str>,
        call: Option<&str>,
    ) -> Result<()> {
        if self.is_empty() || scope == "workflow" {
            return Ok(());
        }
        for agent in runtime::scope_agents(store, scope, target)? {
            let target = required_str(agent, "id")?;
            let mut calls = agent["calls"]
                .as_array()
                .ok_or_else(|| invalid("Missing registered calls"))?
                .iter();
            if scope == "prompt" {
                let selected = call
                    .or_else(|| calls.next().and_then(|entry| entry["id"].as_str()))
                    .ok_or_else(|| invalid("Select a registered prompt call"))?;
                self.call(target, selected)?;
            } else {
                for entry in calls {
                    self.call(target, required_str(entry, "id")?)?;
                }
            }
        }
        Ok(())
    }

    /// A stable deployed workflow remains executable. A newly selected
    /// detached version has to preserve the incumbent archived bindings.
    fn execution_version(&self, store: &Store, version: &Value, scope: &str) -> Result<()> {
        if self.is_empty() {
            return Ok(());
        }
        if scope == "workflow"
            && store
                .items("environments")?
                .iter()
                .any(|state| state["version"].is_string() && state["version"] == version["id"])
        {
            return Ok(());
        }
        self.detached(store, &version["context"])
    }

    pub(super) fn plan(
        &self,
        store: &Store,
        request: &Value,
        candidate: &Value,
        baseline: Option<&Value>,
    ) -> Result<()> {
        if self.is_empty() {
            return Ok(());
        }
        let scope = required_str(request, "scope")?;
        self.selection(
            store,
            scope,
            request["target"].as_str(),
            request["call"].as_str(),
        )?;
        if let Some(edit) = request.get("edit_scope") {
            self.call(required_str(edit, "agent")?, required_str(edit, "call")?)?;
            let base = store.get("versions", required_str(edit, "base")?)?;
            self.execution_version(store, &base, scope)?;
        }
        self.execution_version(store, candidate, scope)?;
        if let Some(baseline) = baseline {
            self.execution_version(store, baseline, scope)?;
        }
        Ok(())
    }

    /// Prevent an implicit arbitrary environment from adopting a default after archive.
    pub(super) fn environment(&self, destination: &Value) -> Result<()> {
        if self.implicit_custom(destination) {
            return Err(archived());
        }
        Ok(())
    }

    /// Identify an unregistered destination restricted by an archive.
    pub(super) fn implicit_custom(&self, destination: &Value) -> bool {
        !self.is_empty()
            && destination["generation"] == 0
            && !matches!(destination["id"].as_str(), Some("production" | "staging"))
    }

    /// New release allocations must preserve the destination's stable incumbent.
    pub(super) fn release(
        &self,
        store: &Store,
        destination: &Value,
        candidate: &Value,
    ) -> Result<()> {
        self.environment(destination)?;
        if self.is_empty() {
            return Ok(());
        }
        let previous = store.get("versions", required_str(destination, "version")?)?;
        self.edit(store, &previous, &candidate["context"])
    }
}

fn archived() -> Error {
    Error::new(
        "BINDING_ARCHIVED",
        "The operation would adopt an archived binding",
    )
}

pub(super) fn check_edit(
    store: &Store,
    incumbent_version: &Value,
    candidate_overrides: &Value,
) -> Result<()> {
    Fence::load(store)?.edit(store, incumbent_version, candidate_overrides)
}

pub(super) fn check_detached(store: &Store, candidate_overrides: &Value) -> Result<()> {
    Fence::load(store)?.detached(store, candidate_overrides)
}

pub(super) fn check_new_branch(store: &Store, version: &Value) -> Result<()> {
    check_detached(store, &version["context"])
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn archived_call_edit_or_reset_is_distinct_from_other_edits() {
        let fence = Fence(BTreeSet::from(["writer/title".to_owned()]));
        let old = json!({"writer":{"title":{"system_prompt":"pinned"},"caption":{"system_prompt":"original"}}});
        let kept = json!({"writer":{"title":{"system_prompt":"pinned"},"caption":{"system_prompt":"edited"}}});
        assert!(!fence.changed(&old, &kept));
        assert!(fence.changed(
            &old,
            &json!({"writer":{"title":{"system_prompt":"default"}}})
        ));
        assert_eq!(
            fence.call("writer", "title").unwrap_err().code,
            "BINDING_ARCHIVED"
        );
        assert!(fence.call("writer", "caption").is_ok());
    }

    #[test]
    fn compiled_shared_source_cannot_change_an_archived_consumer() {
        let fence = Fence(BTreeSet::from(["writer/title".to_owned()]));
        let mut previous = std::collections::BTreeMap::from([
            ("writer/title".into(), json!({"system_prompt":"pinned"})),
            ("writer/caption".into(), json!({"system_prompt":"original"})),
        ]);
        let mut next = previous.clone();
        next.insert("writer/caption".into(), json!({"system_prompt":"edited"}));
        assert!(fence.shared(&previous, &next).is_ok());
        previous.insert("writer/title".into(), json!({"system_prompt":"edited"}));
        assert_eq!(
            fence.shared(&previous, &next).unwrap_err().code,
            "BINDING_ARCHIVED"
        );
    }
}

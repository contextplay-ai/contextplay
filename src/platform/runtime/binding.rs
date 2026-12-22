//! Scoped public-name selection and revalidation for registered prompt execution.

use super::*;

pub(in crate::platform) fn select(store: &Store, input: &Value) -> Result<Option<Value>> {
    let Some(name) = input.get("binding") else {
        return Ok(None);
    };
    if input["scope"] != "prompt" || input.get("target").is_some() || input.get("call").is_some() {
        return Err(invalid(
            "Use a binding only in prompt scope instead of explicit target and call",
        ));
    }
    let name = name
        .as_str()
        .ok_or_else(|| invalid("Expected a public binding name"))?;
    let resolved = crate::platform::bindings::resolve(store, name)?;
    deadline(Some(&resolved))?;
    Ok(Some(resolved))
}

pub(in crate::platform) fn deadline(resolution: Option<&Value>) -> Result<u64> {
    let Some(resolution) = resolution else {
        return Ok(u64::MAX);
    };
    match resolution.get("sunset_at") {
        Some(Value::Null) => Ok(u64::MAX),
        Some(value) => value.as_u64().filter(|at| *at > 0).ok_or_else(stale),
        None => Err(stale()),
    }
}

pub(in crate::platform) fn stale() -> Error {
    Error::new(
        "STALE_PLAN",
        "The approved public binding changed or retired. Review a fresh operation.",
    )
}

fn scope_error(error: Error) -> Error {
    if error.code == "BINDING_ARCHIVED" {
        error
    } else {
        stale()
    }
}

/// Keep the immutable admission identity separate from the time-varying display status.
pub(in crate::platform) fn identity(resolution: &Value) -> Value {
    Value::Object(
        [
            "name",
            "target",
            "call",
            "generation",
            "proposal",
            "proposal_digest",
            "activate_at",
            "sunset_at",
        ]
        .into_iter()
        .filter_map(|field| {
            resolution
                .get(field)
                .map(|value| (field.to_owned(), value.clone()))
        })
        .collect(),
    )
}

fn same(left: &Value, right: &Value) -> bool {
    identity(left) == identity(right)
}

pub(in crate::platform) fn check(
    store: &Store,
    selection: &Value,
    pinned: Option<&Value>,
) -> Result<u64> {
    let Some(pinned) = pinned else {
        return Ok(u64::MAX);
    };
    let name = required_str(pinned, "name").map_err(|_| stale())?;
    let expires = deadline(Some(pinned))?;
    if selection["scope"] != "prompt"
        || selection["target"] != pinned["target"]
        || selection["call"] != pinned["call"]
        || expires <= now()
    {
        return Err(stale());
    }
    let current = crate::platform::bindings::resolve(store, name).map_err(scope_error)?;
    if !same(pinned, &current) || expires <= now() {
        return Err(stale());
    }
    Ok(expires)
}

impl Service {
    fn with_execution_workflow<T>(
        &self,
        workflow: &str,
        check: impl FnOnce(&Store<'_>) -> Result<T>,
    ) -> Result<T> {
        let workflow = identifier(workflow)?;
        let db = self.db()?;
        let project = &self.config.project;
        let record = get(&db, project, "", "workflows", workflow)?;
        check(&Store {
            db: &db,
            project,
            id: workflow,
            workflow: record,
            service: self,
            actor: "",
            team: true,
            started: Instant::now(),
        })
    }

    /// Check a study before the team queue seals it, and pin its current public name.
    pub fn resolve_execution_binding(
        &self,
        workflow: &str,
        input: &Value,
    ) -> Result<Option<Value>> {
        evaluation::check_study_fields(input)?;
        let pinned = self.with_execution_workflow(workflow, |store| {
            let pinned = select(store, input)?;
            evaluation::check_study_adoption(store, input, pinned.as_ref())?;
            Ok(pinned)
        })?;
        let expires = deadline(pinned.as_ref())?;
        if expires <= now() {
            return Err(stale());
        }
        self.require_current_until_commit(expires);
        Ok(pinned)
    }

    /// Compare a claimed study with its sealed admission identity.
    pub fn check_execution_binding(
        &self,
        workflow: &str,
        input: &Value,
        pinned: Option<&Value>,
    ) -> Result<()> {
        self.with_execution_workflow(workflow, |store| {
            let current = select(store, input).map_err(scope_error)?;
            match (pinned, current.as_ref()) {
                (None, None) => (),
                (Some(pinned), Some(current))
                    if same(pinned, current) && deadline(Some(pinned))? > now() => {}
                _ => return Err(stale()),
            }
            evaluation::check_study_adoption(store, input, current.as_ref())
        })
    }

    /// Revalidate and bound admission for a queued execution of an immutable plan.
    pub fn check_plan_binding(&self, workflow: &str, plan: &Value) -> Result<()> {
        let expires = self.with_execution_workflow(workflow, |store| {
            let archives = adoption::Fence::load(store)?;
            if !archives.is_empty() {
                let candidate = store.get("versions", required_str(plan, "candidate")?)?;
                let baseline = plan["baseline"]
                    .as_str()
                    .map(|id| store.get("versions", id))
                    .transpose()?;
                archives.plan(store, plan, &candidate, baseline.as_ref())?;
            }
            if let Some(pinned) = plan.get("binding_resolution") {
                super::verify_expiration(store, plan)?;
                let approval = plan["expires_at"].as_u64().ok_or_else(stale)?;
                check(store, plan, Some(pinned)).map(|sunset| sunset.min(approval))
            } else {
                Ok(u64::MAX)
            }
        })?;
        self.require_current_until_commit(expires);
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn status_change_preserves_identity_but_rename_or_generation_drift_does_not() {
        let original = json!({"name":"title","target":"writer","call":"title","generation":1,
            "status":"active","activate_at":5,"sunset_at":10});
        let mut later = original.clone();
        later["status"] = json!("deprecated");
        assert!(same(&original, &later));
        assert_eq!(digest(&identity(&original)), digest(&identity(&later)));
        assert_ne!(digest(&original), digest(&later));
        later["generation"] = json!(2);
        assert!(!same(&original, &later));
        later = original.clone();
        later["call"] = json!("other");
        assert!(!same(&original, &later));
        later = original.clone();
        later["sunset_at"] = Value::Null;
        assert!(!same(&original, &later));
        later = original.clone();
        later["proposal_digest"] = json!("recovered-different-approval");
        assert!(!same(&original, &later));
        assert_eq!(deadline(Some(&original)).unwrap(), 10);
        assert_eq!(deadline(None).unwrap(), u64::MAX);
        assert_eq!(deadline(Some(&json!({}))).unwrap_err().code, "STALE_PLAN");
    }
}

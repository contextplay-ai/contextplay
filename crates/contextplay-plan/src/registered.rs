//! Scope decisions for a host-verified registered workflow.

use crate::Error;
use serde::Serialize;
use std::collections::BTreeSet;

/// The exact registered call and its declared number of occurrences.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Binding {
    pub agent: String,
    pub call: String,
    pub visits: u32,
}

/// One observation of a registered binding.
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Serialize)]
pub struct Occurrence {
    pub agent: String,
    pub call: String,
    pub visit: u32,
}

/// Distinct application boundaries exposed by the registered worker.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum Action {
    InferOne { occurrence: Occurrence },
    RunAgent { target: String },
    RunDownstream { target: String },
    RunRoot,
}

/// An approved static call set and total inference limit across selected arms.
#[derive(Debug, PartialEq, Eq, Serialize)]
pub struct Decision {
    pub action: Action,
    pub occurrences: BTreeSet<Occurrence>,
    pub arm_inferences: u32,
    pub total_inferences: u32,
}

impl Decision {
    /// Require each selected call occurrence exactly once in a successful static arm.
    pub fn verifies(&self, observed: impl IntoIterator<Item = Occurrence>) -> bool {
        let mut seen = BTreeSet::new();
        for occurrence in observed {
            if !self.occurrences.contains(&occurrence) || !seen.insert(occurrence) {
                return false;
            }
        }
        seen == self.occurrences
    }
}

/// Admit a host-selected scope over the supplied registered bindings without execution.
pub fn decide(
    action: Action,
    bindings: &[Binding],
    compare: bool,
    max_inferences: u32,
) -> Result<Decision, Error> {
    let mut occurrences = BTreeSet::new();
    let mut inference_count = 0u32;
    let mut seen = BTreeSet::new();
    for binding in bindings {
        if binding.agent.is_empty() || binding.call.is_empty() || !(1..=8).contains(&binding.visits)
        {
            return Err(Error::InvalidInput);
        }
        if !seen.insert((&binding.agent, &binding.call)) {
            return Err(Error::Ambiguous);
        }
        if let Action::InferOne { occurrence } = &action {
            if binding.agent == occurrence.agent && binding.call == occurrence.call {
                if !(1..=binding.visits).contains(&occurrence.visit) {
                    return Err(Error::WrongTarget);
                }
                occurrences.insert(occurrence.clone());
                inference_count = 1;
            }
            continue;
        }
        if let Action::RunAgent { target } = &action
            && target != &binding.agent
        {
            return Err(Error::WrongTarget);
        }
        inference_count = inference_count
            .checked_add(binding.visits)
            .filter(|count| *count <= max_inferences)
            .ok_or(Error::BudgetExceeded)?;
        for visit in 1..=binding.visits {
            occurrences.insert(Occurrence {
                agent: binding.agent.clone(),
                call: binding.call.clone(),
                visit,
            });
        }
    }
    if occurrences.is_empty()
        || matches!(&action, Action::RunDownstream { target } if
            !bindings.iter().any(|binding| &binding.agent == target))
    {
        return Err(Error::WrongTarget);
    }
    let total = inference_count
        .checked_mul(if compare { 2 } else { 1 })
        .filter(|total| *total <= max_inferences)
        .ok_or(Error::BudgetExceeded)?;
    Ok(Decision {
        action,
        occurrences,
        arm_inferences: inference_count,
        total_inferences: total,
    })
}

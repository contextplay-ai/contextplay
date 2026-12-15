#![forbid(unsafe_code)]
//! Pure scope admission over a trusted host's verified binding and effect policy.

use serde::{Deserialize, Serialize};

pub mod registered;
pub mod render;
mod wire;
pub use wire::decide_json;

/// Version of the serialized conformance envelope.
pub const FORMAT: &str = "contextplay-plan-v1";
/// Maximum bytes accepted by the conformance CLI.
pub const MAX_DOCUMENT_BYTES: u64 = 262_144;

/// Source inputs for a host's replay fingerprint.
pub const FINGERPRINT_INPUTS: &[&[u8]] = &[
    env!("CARGO_PKG_VERSION").as_bytes(),
    include_bytes!(concat!(env!("OUT_DIR"), "/planner-manifest.toml")),
    include_bytes!("../build.rs"),
    include_bytes!("lib.rs"),
    include_bytes!("wire.rs"),
    include_bytes!("registered.rs"),
    include_bytes!("render.rs"),
    include_bytes!("render/input.rs"),
    include_bytes!("render/history.rs"),
    include_bytes!("render/template.rs"),
    include_bytes!("render/unicode.rs"),
];

/// Replay input selected by the caller. The host verifies saved artifacts and entry data.
#[derive(Debug, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub enum Input {
    Captured { binding: String, complete: bool },
    Direct { binding: String },
    Workflow { build: String },
}

/// The scoped change and the exact previously verified slot token.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Patch {
    pub binding: String,
    pub slot: String,
    pub expected: String,
    pub value: String,
}

/// A binding and its verified current token.
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Binding {
    pub binding: String,
    pub slot: String,
    pub current: String,
}

/// The caller's typed execution request and maximum inference budget.
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Request {
    pub input: Input,
    pub patch: Patch,
    #[serde(default)]
    pub compare: bool,
    pub max_inferences: u32,
}

/// Capability and input facts supplied by the trusted host after authorization.
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Environment {
    pub bindings: Vec<Binding>,
    pub build: String,
    pub inert_provider: bool,
    pub isolated_root: bool,
    pub root_inferences: u32,
}

/// One execution arm. Root entry is only representable for workflow input.
#[derive(Debug, PartialEq, Eq, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum Action {
    InferOne { patch: Option<Patch> },
    RunRoot { build: String, patch: Option<Patch> },
}

impl Action {
    /// Whether this action runs the base arm of a comparison.
    pub fn is_baseline(&self) -> bool {
        match self {
            Self::InferOne { patch } | Self::RunRoot { patch, .. } => patch.is_none(),
        }
    }
}

/// Ordered actions and a total inference ceiling across all arms.
#[derive(Debug, PartialEq, Eq, Serialize)]
pub struct Plan {
    pub actions: Vec<Action>,
    pub inferences: u32,
}

/// Stable diagnostic codes that avoid exposing input contents.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum Error {
    NotFound,
    Ambiguous,
    Stale,
    WrongTarget,
    MissingInput,
    EffectRisk,
    WrongBuild,
    BudgetExceeded,
    InvalidInput,
}

/// Validate one scoped patch and select the execution arms without invoking a runner.
pub fn plan(request: &Request, environment: &Environment) -> Result<Plan, Error> {
    let patch = &request.patch;
    if [
        patch.binding.as_str(),
        patch.slot.as_str(),
        patch.expected.as_str(),
    ]
    .iter()
    .any(|value| value.trim().is_empty())
    {
        return Err(Error::InvalidInput);
    }
    let mut matches = environment
        .bindings
        .iter()
        .filter(|slot| slot.binding == patch.binding && slot.slot == patch.slot);
    let slot = matches.next().ok_or(Error::NotFound)?;
    if matches.next().is_some() {
        return Err(Error::Ambiguous);
    }
    if slot.current != patch.expected {
        return Err(Error::Stale);
    }
    if !environment.inert_provider {
        return Err(Error::EffectRisk);
    }
    let (build, per_arm) = match &request.input {
        Input::Captured {
            complete: false, ..
        } => return Err(Error::MissingInput),
        Input::Captured { binding, .. } | Input::Direct { binding } => {
            if *binding != patch.binding {
                return Err(Error::WrongTarget);
            }
            (None, 1)
        }
        Input::Workflow { build } => {
            if build.trim().is_empty() || *build != environment.build {
                return Err(Error::WrongBuild);
            }
            if !environment.isolated_root {
                return Err(Error::EffectRisk);
            }
            if environment.root_inferences == 0 {
                return Err(Error::MissingInput);
            }
            (Some(build), environment.root_inferences)
        }
    };
    let arms = if request.compare { 2 } else { 1 };
    let inferences = per_arm
        .checked_mul(arms)
        .filter(|total| *total <= request.max_inferences)
        .ok_or(Error::BudgetExceeded)?;
    let action = |patch| match build {
        Some(build) => Action::RunRoot {
            build: build.clone(),
            patch,
        },
        None => Action::InferOne { patch },
    };
    let mut actions = Vec::with_capacity(arms as usize);
    if request.compare {
        actions.push(action(None));
    }
    actions.push(action(Some(patch.clone())));
    Ok(Plan {
        actions,
        inferences,
    })
}

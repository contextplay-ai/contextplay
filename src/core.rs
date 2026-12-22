//! Typed studio configuration and the pure renderer for approved synthetic requests.
use crate::{Error, Result};
use serde::{Deserialize, Serialize, de::DeserializeOwned};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeMap, BTreeSet, HashSet},
    fs,
    path::{Path, PathBuf},
};

pub const PATH: &str = "slides/title";
pub const SLOT: &str = "title.instruction";
pub const TARGET: &str = "slides/title#title.instruction";
pub const POINTER: &str = "/messages/0/content";
pub const MODEL: &str = "offline";
pub const DESCRIPTIVE: &str = "Write a descriptive title.";
pub const SHORT: &str = "Write a short title.";
pub const QUESTION: &str = "Write a question.";
pub const MAX_TITLE_VISITS: usize = 8;

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Config {
    #[serde(default)]
    pub platform: Platform,
    pub project: String,
    pub listen: String,
    pub database: PathBuf,
    pub web_dir: PathBuf,
    pub worker: Worker,
    /// Create the tutorial capture once when initializing a new Slides project.
    #[serde(default = "seed_tutorial")]
    pub seed_demo_invocation: bool,
    pub baseline: Bundle,
    pub draft_prompt: String,
    pub available_prompts: Vec<String>,
    pub layout_limit: usize,
    pub entry: Entry,
    pub datasets: Vec<Dataset>,
}

fn seed_tutorial() -> bool {
    true
}

/// Operator-owned constraints. Uploaded workflow manifests cannot raise these limits.
#[derive(Debug, Clone, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Platform {
    /// Optional operator authorization for two-pass collection of detached versions.
    pub revision_retention: Option<RevisionRetention>,
    pub rollout: Rollout,
    pub evaluation: EvaluationPolicy,
    pub workflows: BTreeMap<String, PathBuf>,
    pub allow_ollama: bool,
    pub dispatch: Option<DispatchSettings>,
    pub max_trials: usize,
    pub max_cases: usize,
    pub study_page_pairs: usize,
    pub study_checkpoint_bytes: usize,
    pub review_seconds: u64,
    pub plan_ttl_seconds: u64,
    /// Maximum active private Slides previews in one team project.
    pub kit_max_plans: usize,
    pub trace_grace_seconds: u64,
}

/// Limits and protected version identifiers for scoped configuration collection.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RevisionRetention {
    pub workflows: BTreeSet<String>,
    pub minimum_age_seconds: u64,
    pub grace_seconds: u64,
    pub max_scan_bytes: usize,
    pub holds: BTreeSet<String>,
}

/// Local, operator-selected authority. The external policy binds the endpoint and budget.
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DispatchSettings {
    pub tenant: String,
    pub executable: PathBuf,
    pub config: PathBuf,
    /// Pin the independently provisioned dispatch policy, required for PostgreSQL.
    pub config_sha256: Option<String>,
}

/// Synthetic rollout policy. A minimum group size applies independently to each arm.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Rollout {
    pub enabled: bool,
    pub min_samples: usize,
    pub max_error_rate: f64,
    pub max_latency_ratio: f64,
    pub max_cost_ratio: f64,
    pub min_quality: f64,
    pub pin_seconds: u64,
}

impl Default for Rollout {
    fn default() -> Self {
        Self {
            enabled: false,
            min_samples: 20,
            max_error_rate: 0.05,
            max_latency_ratio: 1.5,
            max_cost_ratio: 1.2,
            min_quality: 0.95,
            pin_seconds: 120,
        }
    }
}

/// Operator constraints for candidate search and release-quality evaluation.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct EvaluationPolicy {
    pub min_independent_groups: usize,
    pub min_holdout_quality: f64,
    pub min_paired_quality_lower_bound: Option<f64>,
    pub min_paired_quality_groups: usize,
    pub require_temporal_order: bool,
    pub max_edit_dimensions: usize,
    pub allowed_edit_paths: Vec<String>,
    pub max_holdout_uses_per_case: usize,
    pub required_slices: BTreeMap<String, SlicePolicy>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SlicePolicy {
    pub min_cases: usize,
    pub min_quality: f64,
}

impl Default for EvaluationPolicy {
    fn default() -> Self {
        Self {
            min_independent_groups: 1,
            min_holdout_quality: 1.0,
            min_paired_quality_lower_bound: None,
            min_paired_quality_groups: 5,
            require_temporal_order: false,
            max_edit_dimensions: 16,
            allowed_edit_paths: Vec::new(),
            max_holdout_uses_per_case: 0,
            required_slices: BTreeMap::new(),
        }
    }
}

impl Default for Platform {
    fn default() -> Self {
        Self {
            revision_retention: None,
            rollout: Rollout::default(),
            evaluation: EvaluationPolicy::default(),
            workflows: BTreeMap::new(),
            allow_ollama: false,
            dispatch: None,
            max_trials: 128,
            max_cases: 64,
            study_page_pairs: 32,
            study_checkpoint_bytes: 64 * 1024 * 1024,
            review_seconds: 3600,
            plan_ttl_seconds: 900,
            kit_max_plans: 128,
            trace_grace_seconds: 300,
        }
    }
}

impl Config {
    /// Read studio settings and resolve local paths relative to the configuration directory.
    pub fn load(path: &Path) -> Result<Self> {
        let fail = |message: String| Error::new("CONFIG_ERROR", message);
        let bytes = fs::read(path).map_err(|e| fail(e.to_string()))?;
        let mut config: Self = serde_yaml::from_slice(&bytes).map_err(|e| fail(e.to_string()))?;
        let path = path.canonicalize().map_err(|e| fail(e.to_string()))?;
        let root = path.parent().unwrap_or(Path::new("."));
        for filename in config.platform.workflows.values_mut() {
            *filename = root.join(&*filename);
        }
        if let Some(settings) = &mut config.platform.dispatch {
            settings.config = root.join(&settings.config);
            settings.executable = root.join(&settings.executable);
        }
        config.database = root.join(config.database);
        config.web_dir = root.join(config.web_dir);
        config.worker.executable = root.join(config.worker.executable);
        config.worker.pythonpath = root.join(config.worker.pythonpath);
        if let Some(file) = config.worker.attestation.as_mut() {
            *file = root.join(&*file);
        }
        if config.worker.attestation.is_some() != config.worker.verify_key_env.is_some() {
            return Err(fail(
                "Set both worker attestation and verify_key_env or omit both".into(),
            ));
        }
        if let Some(policy) = &mut config.worker.admission {
            for file in [
                &mut policy.site_packages,
                &mut policy.lockfile,
                &mut policy.review,
                &mut policy.revocations,
            ] {
                if file.as_os_str().is_empty() {
                    return Err(fail("Empty worker admission path".into()));
                }
                *file = root.join(&*file);
            }
            let builder = config.worker.verify_key_env.as_deref().unwrap_or_default();
            if builder.is_empty()
                || policy.review_key_env.is_empty()
                || builder == policy.review_key_env
            {
                return Err(fail(
                    "Admission requires independent build and review keys".into(),
                ));
            }
            crate::worker_auth::pin(&mut config.worker)?;
        }
        config.validate()?;
        Ok(config)
    }

    pub(crate) fn worker_trust(&self) -> Option<&crate::worker_auth::Trust> {
        self.worker.admission.as_ref()?.pinned.as_ref()
    }

    /// Stable process pin for encrypted queue allowances and lease ceilings.
    /// Execution additionally requires a successful live verification.
    pub fn worker_pin(&self) -> Option<(&str, u64)> {
        let pin = self.worker_trust()?;
        Some((&pin.digest, pin.expires_at))
    }

    /// Validate that the selected runtime and datasets belong to the synthetic local profile.
    pub fn validate(&self) -> Result<()> {
        if self
            .worker
            .admission
            .as_ref()
            .is_some_and(|p| p.pinned.is_none())
        {
            return Err(Error::new(
                "CONFIG_ERROR",
                "Load worker admission through Config::load",
            ));
        }
        if self.worker.admission.is_some()
            && (self.platform.allow_ollama || self.platform.dispatch.is_some())
        {
            return Err(Error::new(
                "CONFIG_ERROR",
                "Worker admission is restricted to the offline tier",
            ));
        }
        let evaluation = &self.platform.evaluation;
        if evaluation.min_independent_groups == 0
            || !(0.0..=1.0).contains(&evaluation.min_holdout_quality)
            || !(2..=1024).contains(&evaluation.min_paired_quality_groups)
            || evaluation
                .min_paired_quality_lower_bound
                .is_some_and(|floor| !(-1.0..=1.0).contains(&floor))
            || evaluation.max_edit_dimensions == 0
            || evaluation.max_edit_dimensions > 16
            || evaluation.required_slices.iter().any(|(slice, quality)| {
                slice.is_empty()
                    || quality.min_cases == 0
                    || !(0.0..=1.0).contains(&quality.min_quality)
            })
            || evaluation.allowed_edit_paths.iter().any(|path| {
                path.strip_prefix('/').is_none_or(|path| {
                    path.split('/').count() != 3 || path.split('/').any(str::is_empty)
                })
            })
        {
            return Err(Error::new(
                "CONFIG_ERROR",
                "Invalid independent-group, edit-scope or slice policy",
            ));
        }
        let rollout = &self.platform.rollout;
        if rollout.min_samples == 0
            || rollout.pin_seconds == 0
            || !(0.0..=1.0).contains(&rollout.max_error_rate)
            || !(0.0..=1.0).contains(&rollout.min_quality)
            || ![rollout.max_latency_ratio, rollout.max_cost_ratio]
                .iter()
                .all(|v| v.is_finite() && *v > 0.0)
        {
            return Err(Error::new(
                "CONFIG_ERROR",
                "Invalid rollout samples, limits, ratios or pin expiry",
            ));
        }
        if self.platform.trace_grace_seconds > 86400 {
            return Err(Error::new(
                "CONFIG_ERROR",
                "platform.trace_grace_seconds must be between 0 and 86400 seconds",
            ));
        }
        if !(1..=4096).contains(&self.platform.kit_max_plans) {
            return Err(Error::new(
                "CONFIG_ERROR",
                "platform.kit_max_plans must be between 1 and 4096",
            ));
        }
        if !(1..=86400).contains(&self.platform.plan_ttl_seconds) {
            return Err(Error::new(
                "CONFIG_ERROR",
                "platform.plan_ttl_seconds must be between 1 and 86400 seconds",
            ));
        }
        if !(1..=3).contains(&self.worker.slides_max_attempts) {
            return Err(Error::new(
                "CONFIG_ERROR",
                "worker.slides_max_attempts must be between 1 and 3",
            ));
        }
        if !(1..=32).contains(&self.platform.study_page_pairs)
            || !(1..=2_147_483_647).contains(&self.platform.study_checkpoint_bytes)
        {
            return Err(Error::new(
                "CONFIG_ERROR",
                "Study pages require 1 to 32 pairs and a positive checkpoint byte limit up to 2147483647",
            ));
        }
        if let Some(policy) = &self.platform.revision_retention
            && (policy
                .workflows
                .iter()
                .any(|name| !self.platform.workflows.contains_key(name))
                || !(1..=2_147_483_647).contains(&policy.grace_seconds)
                || !(1..=2_147_483_647).contains(&policy.minimum_age_seconds)
                || !(1..=2_147_483_647).contains(&policy.max_scan_bytes)
                || policy.holds.iter().any(|v| {
                    v.len() != 64
                        || !v
                            .bytes()
                            .all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c))
                }))
        {
            return Err(Error::new(
                "CONFIG_ERROR",
                "Revision retention requires catalog workflows, positive age, grace and scan limits and lowercase SHA-256 holds",
            ));
        }
        if self.platform.max_cases == 0
            || self.platform.max_trials == 0
            || self.platform.review_seconds == 0
            || self.platform.workflows.keys().any(|id| {
                id.is_empty()
                    || id.len() > 80
                    || !id
                        .bytes()
                        .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-'))
            })
        {
            return Err(Error::new(
                "CONFIG_ERROR",
                "Provide valid workflow IDs and positive platform limits",
            ));
        }
        let holdouts = self
            .datasets
            .iter()
            .filter(|d| d.split == "holdout")
            .count();
        let datasets = self.datasets.iter().map(|d| &d.id).collect::<HashSet<_>>();
        if self.project.is_empty()
            || holdouts != 1
            || datasets.len() != self.datasets.len()
            || self.layout_limit == 0
            || self.worker.max_inferences == 0
            || self.worker.timeout_ms == 0
            || self.worker.max_parallel == 0
            || self.available_prompts.is_empty()
            || self
                .available_prompts
                .iter()
                .any(|p| ![DESCRIPTIVE, SHORT, QUESTION].contains(&p.as_str()))
            || !self.available_prompts.contains(&self.draft_prompt)
        {
            return Err(Error::new(
                "CONFIG_ERROR",
                "Configure unique datasets, one holdout, approved instructions, and positive local limits",
            ));
        }
        self.baseline.validate(self)?;
        self.entry.validate()?;
        for dataset in &self.datasets {
            let ids = dataset
                .cases
                .iter()
                .map(|case| &case.id)
                .collect::<HashSet<_>>();
            if dataset.cases.is_empty()
                || dataset.id.is_empty()
                || dataset.version == 0
                || ids.len() != dataset.cases.len()
                || !matches!(dataset.split.as_str(), "development" | "holdout")
            {
                return Err(Error::new(
                    "CONFIG_ERROR",
                    "Each dataset needs unique cases and a valid split",
                ));
            }
            for case in &dataset.cases {
                case.entry.validate()?;
            }
        }
        Ok(())
    }
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct WorkerAdmission {
    pub site_packages: PathBuf,
    pub lockfile: PathBuf,
    pub review: PathBuf,
    pub review_key_env: String,
    pub revocations: PathBuf,
    #[serde(skip)]
    pub(crate) used: std::sync::Arc<std::sync::atomic::AtomicBool>,
    #[serde(skip)]
    pub(crate) pinned: Option<crate::worker_auth::Trust>,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Worker {
    pub admission: Option<WorkerAdmission>,
    pub attestation: Option<PathBuf>,
    pub verify_key_env: Option<String>,
    pub executable: PathBuf,
    pub pythonpath: PathBuf,
    pub timeout_ms: u64,
    pub max_inferences: usize,
    pub max_parallel: usize,
    #[serde(default = "one")]
    pub slides_max_attempts: usize,
}

fn one() -> usize {
    1
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Bundle {
    pub outline: Outline,
    pub title: Title,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Outline {
    pub instruction: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Title {
    pub instruction: String,
    pub include_audience: bool,
}

impl Bundle {
    pub fn validate(&self, config: &Config) -> Result<()> {
        if self.outline.instruction != "Extract the topic."
            || !config.available_prompts.contains(&self.title.instruction)
        {
            return Err(Error::new(
                "UNSUPPORTED_PROMPT",
                "Select an approved local instruction for the title binding",
            ));
        }
        Ok(())
    }

    pub fn patched(&self, instruction: Option<String>, include_audience: Option<bool>) -> Self {
        Self {
            outline: self.outline.clone(),
            title: Title {
                instruction: instruction.unwrap_or_else(|| self.title.instruction.clone()),
                include_audience: include_audience.unwrap_or(self.title.include_audience),
            },
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Entry {
    pub brief: String,
    pub audience: String,
    #[serde(default, skip_serializing_if = "is_false")]
    pub skip_title: bool,
    #[serde(default = "one", skip_serializing_if = "is_one")]
    pub title_visits: usize,
}

fn is_false(value: &bool) -> bool {
    !*value
}
fn is_one(value: &usize) -> bool {
    *value == 1
}

impl Entry {
    pub fn validate(&self) -> Result<()> {
        bounded(&self.brief, 512)?;
        bounded(&self.audience, 128)?;
        bounded(self.topic(), 256)?;
        if !(1..=MAX_TITLE_VISITS).contains(&self.title_visits) {
            return Err(Error::new(
                "INVALID_INPUT",
                "Title visits must be between one and eight",
            ));
        }
        Ok(())
    }

    pub fn topic(&self) -> &str {
        self.brief.split(':').next().unwrap_or_default()
    }

    pub fn inputs(&self) -> Value {
        json!({"topic": self.topic(), "audience": self.audience})
    }

    pub fn inferences(&self) -> usize {
        1 + if self.skip_title {
            0
        } else {
            self.title_visits
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Case {
    pub id: String,
    pub entry: Entry,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub label: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub invocation_id: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Dataset {
    pub id: String,
    pub split: String,
    pub cases: Vec<Case>,
    #[serde(default = "first_version")]
    pub version: u64,
}

fn first_version() -> u64 {
    1
}

pub fn bounded(value: &str, max: usize) -> Result<()> {
    if value.trim().is_empty() || value.chars().count() > max {
        return Err(Error::new(
            "INVALID_INPUT",
            format!("Expected nonempty text of at most {max} characters"),
        ));
    }
    Ok(())
}

pub fn parse<T: DeserializeOwned>(value: Value) -> Result<T> {
    serde_json::from_value(value).map_err(|error| Error::new("INVALID_INPUT", error.to_string()))
}

pub fn digest(value: &impl Serialize) -> String {
    let bytes = serde_json_canonicalizer::to_vec(&json!(value)).expect("valid JSON value");
    format!("{:x}", Sha256::digest(bytes))
}

pub fn render(bundle: &Bundle, step: &str, inputs: &Value) -> Result<Value> {
    let text = |field: &str, max| -> Result<&str> {
        let value = inputs[field].as_str().ok_or_else(|| {
            Error::new(
                "FIXTURE_MISS",
                format!("Supply the authorized {field} input"),
            )
        })?;
        bounded(value, max)?;
        Ok(value)
    };
    let (instruction, content) = match step {
        "outline" => (&bundle.outline.instruction, text("brief", 512)?),
        "title" => (&bundle.title.instruction, text("topic", 256)?),
        _ => {
            return Err(Error::new(
                "UNKNOWN_BINDING",
                "Select the outline or title step",
            ));
        }
    };
    let mut messages = vec![json!({"role":"system","content":instruction})];
    if step == "title" && bundle.title.include_audience {
        messages
            .push(json!({"role":"user","content":format!("Audience: {}", text("audience", 128)?)}));
    }
    messages.push(json!({"role":"user","content":content}));
    Ok(json!({"model":MODEL,"messages":messages}))
}

/// Validate a captured fixture without generating a provider response.
pub fn validate_request(step: &str, request: &Value) -> Result<()> {
    request_fields(step, request).map(|_| ())
}

fn request_fields<'a>(step: &str, request: &'a Value) -> Result<(&'a str, &'a str, &'a str)> {
    let valid_shape =
        request.as_object().is_some_and(|obj| obj.len() == 2) && request["model"] == MODEL;
    let messages = request["messages"]
        .as_array()
        .filter(|m| (2..=3).contains(&m.len()))
        .filter(|m| {
            m.iter().enumerate().all(|(i, value)| {
                value.as_object().is_some_and(|obj| obj.len() == 2)
                    && value["role"] == if i == 0 { "system" } else { "user" }
                    && value["content"]
                        .as_str()
                        .is_some_and(|s| bounded(s, 512).is_ok())
            })
        });
    let Some(messages) = messages.filter(|_| valid_shape) else {
        return Err(Error::new(
            "UNSAFE_REQUEST",
            "Replay requires a self-contained offline message request",
        ));
    };
    let values: Vec<&str> = messages
        .iter()
        .map(|m| m["content"].as_str().expect("validated"))
        .collect();
    let last = *values.last().expect("validated");
    if step == "outline" && values.len() == 2 && values[0] == "Extract the topic." {
        return Ok((values[0], last, ""));
    }
    if step != "title" || !matches!(values[0], DESCRIPTIVE | SHORT | QUESTION) {
        return Err(Error::new(
            "UNSUPPORTED_PROMPT",
            "Select an approved instruction for this step",
        ));
    }
    let audience = if values.len() == 3 {
        values[1]
            .strip_prefix("Audience: ")
            .ok_or_else(|| Error::new("UNSAFE_REQUEST", "Expected an audience message"))?
    } else {
        ""
    };
    Ok((values[0], last, audience))
}

/// Generate one synthetic response at an authorized offline inference boundary.
pub fn infer(step: &str, request: &Value) -> Result<String> {
    let (instruction, last, audience) = request_fields(step, request)?;
    let topic = match instruction {
        "Extract the topic." => return Ok(last.split(':').next().unwrap_or_default().to_owned()),
        DESCRIPTIVE => format!("A practical introduction to {}", last.to_lowercase()),
        SHORT => last.to_owned(),
        QUESTION => format!("How do you use {}", last.to_lowercase()),
        _ => unreachable!("validated instruction"),
    };
    let suffix = if audience.is_empty() {
        String::new()
    } else {
        format!(" for {audience}")
    };
    let punctuation = if instruction == QUESTION { "?" } else { "" };
    Ok(format!("{topic}{suffix}{punctuation}"))
}

pub fn layout(title: &str, limit: usize) -> Value {
    let characters = title.chars().count();
    json!({"title":title,"characters":characters,"layout":if characters <= limit {"single line"} else {"wrap"}})
}

pub fn slots(request: &Value) -> Value {
    let content = &request["messages"][0]["content"];
    json!([{"id":SLOT,"pointer":POINTER,"hash":digest(content)}])
}

pub fn changes(before: &Value, after: &Value) -> Vec<Value> {
    fn walk(before: Option<&Value>, after: Option<&Value>, pointer: String, out: &mut Vec<Value>) {
        match (before, after) {
            (Some(a), Some(b)) if a == b => {},
            (Some(Value::Object(a)), Some(Value::Object(b))) => {
                let keys: std::collections::BTreeSet<_> = a.keys().chain(b.keys()).collect();
                for key in keys {
                    walk(a.get(key), b.get(key), format!("{pointer}/{}", key.replace('~', "~0").replace('/', "~1")), out);
                }
            },
            (Some(Value::Array(a)), Some(Value::Array(b))) => {
                for index in 0..a.len().max(b.len()) {
                    walk(a.get(index), b.get(index), format!("{pointer}/{index}"), out);
                }
            },
            _ => out.push(json!({"pointer":pointer,"before":before,"after":after,
                "op": if before.is_none() {"add"} else if after.is_none() {"remove"} else {"replace"}})),
        }
    }
    let mut out = Vec::new();
    walk(Some(before), Some(after), String::new(), &mut out);
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn dataset_cases_reject_misspelled_fields() {
        // A misspelled label would silently drop the exact-title requirement from a release gate.
        let case = "{id: h1, lable: Exact, entry: {brief: 'Text: Tips', audience: all}}";
        assert!(serde_yaml::from_str::<Case>(case).is_err());
        let dataset = "{id: d, split: holdout, cases: [], extra: 1}";
        assert!(serde_yaml::from_str::<Dataset>(dataset).is_err());
        let valid = "{id: h1, label: Exact, entry: {brief: 'Text: Tips', audience: all}}";
        assert_eq!(
            serde_yaml::from_str::<Case>(valid)
                .unwrap()
                .label
                .as_deref(),
            Some("Exact")
        );
    }

    #[test]
    fn portable_digest_preserves_ordered_arrays_and_unicode_keys() {
        let value = json!({"\u{e000}":null,"😀":[1.0,0.0000001,0.0],"a":"ñ"});
        let canonical = r#"{"a":"ñ","😀":[1,1e-7,0],"":null}"#;
        assert_eq!(
            digest(&value),
            format!("{:x}", Sha256::digest(canonical.as_bytes()))
        );
        assert_ne!(
            digest(&value),
            digest(&json!({"😀":[0.0,1.0,0.0000001],"a":"ñ"}))
        );
    }
}

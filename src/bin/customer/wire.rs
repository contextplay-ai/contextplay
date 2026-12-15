//! Customer worker v1 transports fixed-shape metadata, never execution bodies.
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;

pub fn digest<T: Serialize>(value: &T) -> anyhow::Result<String> {
    let encoded = serde_json_canonicalizer::to_vec(value)?;
    Ok(format!("{:x}", Sha256::digest(encoded)))
}

pub fn is_digest(value: &str) -> bool {
    value.len() == 64
        && value
            .bytes()
            .all(|b| b.is_ascii_digit() || matches!(b, b'a'..=b'f'))
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Inventory {
    pub application: String,
    pub cli: String,
    pub framework: String,
    pub codec: String,
    pub cpu: u32,
    pub memory_mb: u32,
    pub slots: u32,
}

impl Inventory {
    pub fn supports(&self, task: &Task) -> bool {
        self.application == task.application
            && self.cli == task.cli
            && self.framework == task.framework
            && self.codec == task.codec
            && self.cpu >= task.cpu
            && self.memory_mb >= task.memory_mb
            && self.slots > 0
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Task {
    pub application: String,
    pub cli: String,
    pub framework: String,
    pub codec: String,
    pub cpu: u32,
    pub memory_mb: u32,
    pub artifact: String,
    pub policy: String,
    pub policy_expires_at: i64,
    pub scope: String,
    pub compare: bool,
    pub max_calls: u32,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Policy {
    pub tenant: String,
    pub project: String,
    pub region: String,
    pub workers: BTreeMap<String, Inventory>,
    pub tasks: Vec<Task>,
    pub heartbeat_seconds: u32,
    pub lease_seconds: u32,
    pub max_attempts: u32,
    pub max_running: u32,
    pub max_jobs: u32,
    pub authority: String,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Grant {
    pub audience: String,
    pub session: String,
    pub job_id: String,
    pub attempt_id: String,
    pub attempt: u32,
    pub issued_at: i64,
    pub expires_at: i64,
    pub task: Task,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Outcome {
    pub request_sha256: String,
    pub response_sha256: String,
    pub policy: String,
    pub calls: u32,
    pub tools: u32,
    pub writes: u32,
}

//! Local registry, deterministic replay service, and HTTP interface.

mod api;
mod core;
mod platform;
pub use platform::HistoryQuery;
pub use platform::dispatch as dispatch_platform;
pub use platform::normalize_component_revision;
mod replay;
mod store;
mod worker_auth;

pub use api::router;
pub use core::Config;
pub use store::{GovernanceRoster, Service};

/// Trusted host storage for a single leased, offline team study.
/// Calls run on the blocking evaluation thread. Pages are zero-based and ordered.
pub trait StudyJournal: Send + Sync {
    /// Read an authenticated page, or return None only at the current append position.
    fn load(&self, page: usize, identity: &str) -> Result<Option<serde_json::Value>>;
    /// Commit one page and advance the cursor while the lease remains current.
    fn save(&self, page: usize, identity: &str, report: &serde_json::Value) -> Result<()>;
    /// Require exact consumption of the prefix, including any resumed holdout pages.
    fn finish(&self, pages: usize) -> Result<()>;
}

use axum::{
    Json,
    http::StatusCode,
    response::{IntoResponse, Response},
};
use serde::Serialize;

#[derive(Debug, Serialize)]
pub struct Error {
    pub code: &'static str,
    pub message: String,
}

impl Error {
    pub(crate) fn new(code: &'static str, message: impl Into<String>) -> Self {
        Self {
            code,
            message: message.into(),
        }
    }
}

impl std::fmt::Display for Error {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{}: {}", self.code, self.message)
    }
}

impl std::error::Error for Error {}

impl IntoResponse for Error {
    fn into_response(self) -> Response {
        let status = match self.code {
            "NOT_FOUND" => StatusCode::NOT_FOUND,
            "REVISION_RETIRED" | "RECEIPT_RETIRED" | "BINDING_ARCHIVED" | "BINDING_RETIRED" => {
                StatusCode::GONE
            }
            "REVISION_IN_USE" | "RETENTION_PENDING" | "BINDING_NOT_ACTIVE" => StatusCode::CONFLICT,
            "CONFLICT" | "STALE_GENERATION" | "STALE_PLAN" | "STALE_SLOT" | "EVENT_CONFLICT"
            | "LEASE_LOST" => StatusCode::CONFLICT,
            "PRECONDITION_REQUIRED" => StatusCode::PRECONDITION_REQUIRED,
            "POLICY_DENIED" | "SOURCE_DENIED" => StatusCode::FORBIDDEN,
            "STORAGE_ERROR" | "WORKER_ERROR" => StatusCode::INTERNAL_SERVER_ERROR,
            _ => StatusCode::UNPROCESSABLE_ENTITY,
        };
        (status, Json(serde_json::json!({"code":self.code,"message":self.message,"trace_id":uuid::Uuid::new_v4()}))).into_response()
    }
}

impl From<rusqlite::Error> for Error {
    fn from(error: rusqlite::Error) -> Self {
        Self::new("STORAGE_ERROR", error.to_string())
    }
}

pub type Result<T> = std::result::Result<T, Error>;

/// Read a workflow document, keeping JSON escapes and duplicate checks intact.
pub fn decode_platform_document(bytes: &[u8]) -> Result<serde_json::Value> {
    // Preserve YAML flow mappings, but never reinterpret valid JSON as YAML on a policy error.
    if serde_json::from_slice::<serde::de::IgnoredAny>(bytes).is_ok() {
        contextplay_plan::render::decode_unique(bytes)
            .map_err(|error| Error::new("INVALID_INPUT", error.to_string()))
    } else {
        serde_yaml::from_slice(bytes)
            .map_err(|error| Error::new("INVALID_INPUT", error.to_string()))
    }
}

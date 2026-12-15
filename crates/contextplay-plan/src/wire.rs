//! Versioned JSON boundary shared by the standalone binary and optional native hosts.

use crate::{Environment, Error, FORMAT, MAX_DOCUMENT_BYTES, Plan, Request};
use serde::{Deserialize, Serialize};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Envelope {
    format: String,
    request: Request,
    environment: Environment,
}

#[derive(Serialize)]
#[serde(untagged)]
enum Decision {
    Accepted {
        format: &'static str,
        ok: bool,
        #[serde(flatten)]
        plan: Plan,
    },
    Rejected {
        format: &'static str,
        ok: bool,
        code: Error,
    },
}

fn decide(document: &[u8]) -> Result<Plan, Error> {
    if document.len() as u64 > MAX_DOCUMENT_BYTES {
        return Err(Error::InvalidInput);
    }
    let envelope: Envelope = serde_json::from_slice(document).map_err(|_| Error::InvalidInput)?;
    if envelope.format != FORMAT {
        return Err(Error::InvalidInput);
    }
    crate::plan(&envelope.request, &envelope.environment)
}

/// Decide one length-bounded versioned UTF-8 document, returning owned JSON bytes.
pub fn decide_json(document: &[u8]) -> Result<Vec<u8>, serde_json::Error> {
    let decision = match decide(document) {
        Ok(plan) => Decision::Accepted {
            format: FORMAT,
            ok: true,
            plan,
        },
        Err(code) => Decision::Rejected {
            format: FORMAT,
            ok: false,
            code,
        },
    };
    serde_json::to_vec(&decision)
}

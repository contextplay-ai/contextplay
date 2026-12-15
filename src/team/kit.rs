//! Authenticated, explicitly selected wire contract for the engineering kit.
//! Keep the durable queue, release authority, and encrypted receipts in storage.
use super::*;

const HEADER: &str = "x-contextplay-contract";
const PROFILE: &str = "kit-v1";

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(super) enum Operation {
    Inputs,
    Preview,
    Submit,
    Status,
    Cancel,
    Events,
    Channel,
    Transition,
}

fn invalid() -> Response {
    error(
        StatusCode::BAD_REQUEST,
        "INVALID_INPUT",
        "Invalid contract request",
    )
}

/// Never sniff the request body to choose between the synchronous and queued POST.
#[allow(clippy::result_large_err)]
pub(super) fn select(
    headers: &HeaderMap,
    post: bool,
    path: &str,
) -> Result<Option<Operation>, Response> {
    let Some(value) = headers.get(HEADER) else {
        return Ok(None);
    };
    if value != PROFILE || headers.get_all(HEADER).iter().count() != 1 {
        return Err(error(
            StatusCode::BAD_REQUEST,
            "UNSUPPORTED_CONTRACT",
            "Unknown contract",
        ));
    }
    for header in [
        "authorization",
        "idempotency-key",
        "if-match",
        "last-event-id",
    ] {
        if headers.get_all(header).iter().count() > 1 {
            return Err(invalid());
        }
    }
    if post
        && headers
            .get("idempotency-key")
            .is_some_and(|key| !key.as_bytes().iter().all(u8::is_ascii_graphic))
    {
        return Err(invalid());
    }
    let parts = path.split('/').collect::<Vec<_>>();
    let valid = |id: &str| Uuid::parse_str(id).is_ok_and(|v| v.to_string() == id);
    Ok(Some(match (post, parts.as_slice()) {
        (false, ["plan-inputs"]) => Operation::Inputs,
        (true, ["plans"]) => Operation::Preview,
        (true, ["experiments"]) => Operation::Submit,
        (false, ["experiments", id]) if valid(id) => Operation::Status,
        (true, ["experiments", id, "cancel"]) if valid(id) => Operation::Cancel,
        (false, ["experiments", id, "events"]) if valid(id) => Operation::Events,
        (false, ["channels", "production"]) => Operation::Channel,
        (true, ["channels", "production", "transitions"]) => Operation::Transition,
        _ => {
            return Err(error(
                StatusCode::NOT_FOUND,
                "NOT_FOUND",
                "Unknown kit resource",
            ));
        }
    }))
}

/// Translate only a complete, strongly conditional transition, before receipt hashing.
#[allow(clippy::result_large_err)]
pub(super) fn transition(headers: &HeaderMap, value: Value) -> Result<Value, Response> {
    #[derive(Deserialize)]
    #[serde(deny_unknown_fields)]
    struct Move {
        operation: String,
        manifest: String,
        evidence_id: String,
    }
    let Some(tag) = headers.get("if-match") else {
        return Err(error(
            StatusCode::PRECONDITION_REQUIRED,
            "GENERATION_REQUIRED",
            "Use a channel ETag",
        ));
    };
    let Some(n) = tag
        .to_str()
        .ok()
        .and_then(|s| s.strip_prefix("\"generation-"))
        .and_then(|s| s.strip_suffix('"'))
        .and_then(|s| s.parse::<u64>().ok())
        .filter(|n| *n > 0 && tag.as_bytes() == format!("\"generation-{n}\"").as_bytes())
    else {
        return Err(error(
            StatusCode::PRECONDITION_FAILED,
            "STALE_GENERATION",
            "Use a current generation",
        ));
    };
    let m: Move = serde_json::from_value(value).map_err(|_| invalid())?;
    if !matches!(m.operation.as_str(), "promote" | "rollback")
        || m.manifest.len() != 64
        || !m
            .manifest
            .bytes()
            .all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase())
        || m.evidence_id.len() > 128
        || !m
            .evidence_id
            .as_bytes()
            .first()
            .is_some_and(u8::is_ascii_alphanumeric)
        || !m
            .evidence_id
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || b"._/-".contains(&c))
    {
        return Err(invalid());
    }
    Ok(
        json!({"action":m.operation,"revision":m.manifest,"evidence_id":m.evidence_id,"expected_generation":n}),
    )
}

pub(super) fn stale() -> Reply {
    (
        StatusCode::PRECONDITION_FAILED,
        json!({"code":"STALE_GENERATION"}),
    )
}

/// Preserve status and authentication hints. Never return internal diagnostic strings.
pub(super) async fn finish(mut response: Response) -> Response {
    let status = response.status();
    if status.is_client_error() || status.is_server_error() {
        let bytes = to_bytes(std::mem::take(response.body_mut()), 65536)
            .await
            .unwrap_or_default();
        let original: Value = serde_json::from_slice(&bytes).unwrap_or_default();
        let code = original["code"]
            .as_str()
            .filter(|s| {
                !s.is_empty()
                    && s.len() <= 128
                    && s.bytes()
                        .all(|c| c.is_ascii_uppercase() || c.is_ascii_digit() || c == b'_')
            })
            .unwrap_or("REQUEST_FAILED");
        let retryable = matches!(status.as_u16(), 429 | 503);
        let remedy = match status.as_u16() {
            401 => "authenticate",
            403 => "check_access",
            409 | 412 | 428 => "refresh_and_review",
            429 | 503 => "retry_same_key",
            _ => "check_request",
        };
        let value = json!({"code":code,"trace_id":Uuid::new_v4(),"retryable":retryable,
            "detail":status.canonical_reason().unwrap_or("Request failed"),"remedy":remedy});
        *response.body_mut() = Body::from(value.to_string());
        response.headers_mut().remove("content-length");
        response
            .headers_mut()
            .insert("content-type", "application/json".parse().unwrap());
    }
    response
        .headers_mut()
        .insert(HEADER, PROFILE.parse().unwrap());
    response
        .headers_mut()
        .insert("cache-control", "private, no-store".parse().unwrap());
    response
}

/// The stable index has its own domain. A renewable delivery lease has a different ETag.
pub(super) fn channel(
    team: &Team,
    a: &Access,
    headers: &HeaderMap,
    index: &Value,
    post: bool,
) -> Response {
    let etag = format!("\"generation-{}\"", index["generation"]);
    let unchanged = !post
        && headers.get_all("if-none-match").iter().any(|h| {
            h.to_str().is_ok_and(|s| {
                s.split(',')
                    .any(|item| item.trim() == etag || item.trim() == "*")
            })
        });
    let mut response = if unchanged {
        StatusCode::NOT_MODIFIED.into_response()
    } else {
        (
            [("content-type", "application/json")],
            serde_json_canonicalizer::to_vec(index).expect("valid index"),
        )
            .into_response()
    };
    let mut message = b"ContextPlay\0kit-channel\0v1\0".to_vec();
    message.extend(
        serde_json_canonicalizer::to_vec(&json!([a.tenant, team.config.project, index]))
            .expect("valid index"),
    );
    let signature = STANDARD.encode(team.signer.sign(&message).to_bytes());
    response
        .headers_mut()
        .insert("x-contextplay-signature", signature.parse().unwrap());
    response.headers_mut().insert("etag", etag.parse().unwrap());
    response
}

pub(super) fn index(channel: &Value) -> Value {
    json!({"channel":"production","generation":channel["generation"],"manifest":channel["revision"]})
}

pub(super) fn principal(a: &Access) -> String {
    json!([a.scope, a.actor]).to_string()
}

pub(super) fn failure(err: contextplay::Error) -> Reply {
    let status = match err.code {
        "NOT_FOUND" => StatusCode::NOT_FOUND,
        "STALE_SLOT" | "STALE_PLAN" | "ROLLBACK_UNAVAILABLE" => StatusCode::CONFLICT,
        "STORAGE_ERROR" | "WORKER_ERROR" => StatusCode::INTERNAL_SERVER_ERROR,
        "PLAN_CAPACITY" => StatusCode::TOO_MANY_REQUESTS,
        "POLICY_DENIED" | "SOURCE_DENIED" => StatusCode::FORBIDDEN,
        _ => StatusCode::UNPROCESSABLE_ENTITY,
    };
    (status, json!({"code":err.code}))
}

pub(super) fn belongs(a: &Access, id: &str, request: &[u8]) -> Result<bool> {
    let value: Value = serde_json::from_slice(&a.open(&format!("job:{id}"), request)?)?;
    Ok(value["kit_v1"]["principal"] == principal(a))
}

/// Read only the sealed request identity and state. A project-wide lookup also returns results.
pub(super) async fn status(
    team: &Team,
    tx: &Transaction<'_>,
    a: &Access,
    path: &str,
) -> Result<Reply> {
    let id = path.trim_start_matches("experiments/");
    let row=tx.query_opt("SELECT state,request FROM cp_jobs WHERE scope=$1 AND id=$2 AND actor=$3 AND platform_workflow=$4",
        &[&a.scope,&id,&a.actor,&grants::SLIDES]).await?;
    if !team.current(a, false).await {
        return Ok(authorization::revoked());
    }
    if !team.permitted(a, grants::SLIDES).await {
        return Ok(grants::denied());
    }
    if let Some(row) = row
        && belongs(a, id, row.get(1))?
    {
        let state: &str = row.get(0);
        return Ok((StatusCode::OK, json!({"id":id,"state":state_name(state)})));
    }
    Ok((StatusCode::NOT_FOUND, json!({"code":"NOT_FOUND"})))
}

pub(super) fn state_name(state: &str) -> &str {
    if state == "complete" {
        "completed"
    } else {
        state
    }
}

pub(super) async fn preview(
    service: Service,
    a: &Access,
    op: Operation,
    body: &Value,
) -> Result<Reply> {
    let owner = principal(a);
    let body = body.clone();
    let value = tokio::task::spawn_blocking(move || {
        if op == Operation::Inputs {
            service.kit_inputs()
        } else {
            service.kit_preview(&owner, &body)
        }
    })
    .await?;
    Ok(match value {
        Ok(value) => (StatusCode::OK, value),
        Err(err) => failure(err),
    })
}

/// Resolve the sealed plan on both sides of the queue. Old workers cannot execute
/// it because the job deliberately omits the legacy executable input.
pub(super) struct Resolved {
    pub(super) input: Value,
    pub(super) plan: Value,
    pub(super) build: Option<String>,
}

pub(super) async fn resolve(
    service: Service,
    a: &Access,
    submit: &Value,
) -> Result<Result<Resolved, Reply>> {
    let submit = submit.clone();
    let owner = principal(a);
    Ok(
        tokio::task::spawn_blocking(move || service.kit_resolve(&owner, &submit))
            .await?
            .map(|(input, plan, _, build)| Resolved { input, plan, build })
            .map_err(failure),
    )
}

pub(super) async fn enqueue(
    team: &Team,
    tx: &Transaction<'_>,
    a: &Access,
    submit: &Value,
    plan: &Value,
) -> Result<Reply> {
    let calls = plan["max_attempts"]
        .as_i64()
        .context("missing attempt ceiling")?;
    let payload = json!({"kit_v1":{"principal":principal(a),"submit":submit},
        "generation":plan["baseline_generation"],"plan":plan});
    let (code, mut value) = team
        .enqueue(tx, a, Some(grants::SLIDES), payload, calls, false)
        .await?;
    if code.is_success() {
        value = json!({"id":value["id"],"state":value["state"]});
    }
    Ok((code, value))
}

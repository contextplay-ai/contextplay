//! The local versioned HTTP contract shared by the browser, CLI, and SDKs.
use crate::{Error, Result, Service};
use axum::{
    Json, Router,
    extract::{DefaultBodyLimit, FromRequest, Path, Request, State},
    http::{HeaderMap, HeaderValue, header},
    response::{IntoResponse, Response},
    routing::get,
};
use serde_json::{Value, json};
use tower_http::services::ServeDir;

/// Build the local API and optional static workspace with a bounded request body.
pub fn router(service: Service) -> Router {
    let web = ServeDir::new(&service.config.web_dir);
    Router::new()
        .route(
            "/v1/auth/config",
            get(|| async { Json(json!({"browser":null})) }),
        )
        .route("/health", get(|| async { Json(json!({"status":"ok"})) }))
        .route("/v1/projects/{project}/{*endpoint}", get(read).post(write))
        .fallback_service(web)
        .layer(DefaultBodyLimit::max(1_048_576))
        .with_state(service)
}

fn project(service: &Service, name: &str) -> Result<()> {
    if name != service.config.project {
        return Err(missing());
    }
    Ok(())
}

fn require_local_contract(headers: &HeaderMap) -> Result<()> {
    if headers.contains_key("x-contextplay-contract") {
        return Err(Error::new(
            "UNSUPPORTED_CONTRACT",
            "Explicit contracts require the authenticated team service",
        ));
    }
    Ok(())
}

fn missing() -> Error {
    Error::new("NOT_FOUND", "The requested project resource does not exist")
}

fn manifest(value: Value) -> Response {
    let tag = format!(
        "\"{}\"",
        value["generation"].as_u64().expect("channel generation")
    );
    let mut response = Json(value).into_response();
    response
        .headers_mut()
        .insert(header::ETAG, HeaderValue::from_str(&tag).expect("etag"));
    response
        .headers_mut()
        .insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
    response
}

/// Resolve only resources scoped to the configured local project.
async fn read(
    State(service): State<Service>,
    Path((name, endpoint)): Path<(String, String)>,
    headers: HeaderMap,
    axum::extract::Query(page): axum::extract::Query<crate::HistoryQuery>,
) -> Result<Response> {
    require_local_contract(&headers)?;
    project(&service, &name)?;
    if let Some(path) = endpoint.strip_prefix("platform/") {
        let value =
            crate::dispatch_platform(service, "GET", path, json!(page), "local", "", false).await?;
        // The local workbench can inspect exact versioned source and context values.
        return Ok(([(header::CACHE_CONTROL, "private, no-store")], Json(value)).into_response());
    }
    let parts: Vec<_> = endpoint.split('/').collect();
    let value = match parts.as_slice() {
        ["workspace"] => service.workspace()?,
        ["channel"] | ["channels", "production", "manifest"] => {
            return Ok(manifest(service.channel()?));
        }
        ["runs", run, "calls"] => page.calls(service.run_calls(run)?)?,
        [
            kind @ ("invocations" | "drafts" | "versions" | "experiments" | "evaluations"
            | "search"),
            id,
        ] => service.get(kind, id)?,
        ["revisions", id] => service.get("versions", id)?,
        [
            kind @ ("invocations" | "drafts" | "versions" | "experiments" | "evaluations"
            | "search" | "datasets" | "audit"),
        ] => service.collection(kind)?,
        ["revisions"] => service.collection("versions")?,
        ["datasets", id] => service.dataset_resource(id)?,
        _ => return Err(missing()),
    };
    Ok(Json(value).into_response())
}

/// Accept shared request envelopes and bound work submitted to native graph workers.
async fn write(
    State(service): State<Service>,
    Path((name, endpoint)): Path<(String, String)>,
    headers: HeaderMap,
    request: Request,
) -> Response {
    let strict = endpoint == "platform/workflows"
        || matches!(
            endpoint.split('/').collect::<Vec<_>>().as_slice(),
            [
                "platform",
                "workflows",
                _,
                "component-revisions"
                    | "binding-renames"
                    | "binding-archives"
                    | "revision-scan"
                    | "revision-collect"
                    | "binding-decisions"
                    | "plans"
                    | "experiments"
                    | "optimize"
            ]
        );
    let value = if strict {
        // Axum still enforces the media type and body limit. RawValue keeps the
        // original object members for the same strict parser used on imports.
        let Json(raw) =
            match Json::<Box<serde_json::value::RawValue>>::from_request(request, &service).await {
                Ok(value) => value,
                Err(error) => return error.into_response(),
            };
        match contextplay_plan::render::decode_unique(raw.get().as_bytes()) {
            Ok(value) => value,
            Err(_) => return Error::new(
                "INVALID_INPUT",
                "Provide valid JSON with unique object keys and integers between -9007199254740991 and 9007199254740991",
            ).into_response(),
        }
    } else {
        match Json::<Value>::from_request(request, &service).await {
            Ok(Json(value)) => value,
            Err(error) => return error.into_response(),
        }
    };
    write_value(service, name, endpoint, headers, value)
        .await
        .into_response()
}

async fn write_value(
    service: Service,
    name: String,
    endpoint: String,
    headers: HeaderMap,
    value: Value,
) -> Result<Response> {
    require_local_contract(&headers)?;
    project(&service, &name)?;
    if let Some(path) = endpoint.strip_prefix("platform/") {
        let key = headers
            .get("idempotency-key")
            .and_then(|v| v.to_str().ok())
            .filter(|key| (1..=128).contains(&key.len()))
            .ok_or_else(|| {
                Error::new(
                    "KEY_REQUIRED",
                    "Supply an Idempotency-Key up to 128 characters",
                )
            })?;
        let result =
            crate::dispatch_platform(service, "POST", path, value, "local", key, false).await?;
        return Ok(([(header::CACHE_CONTROL, "private, no-store")], Json(result)).into_response());
    }
    let native = matches!(
        endpoint.as_str(),
        "experiments" | "evaluations" | "search" | "channels/production/transitions"
    );
    let permit = if native {
        Some(
            service
                .work
                .clone()
                .acquire_owned()
                .await
                .map_err(|_| Error::new("WORKER_ERROR", "Workers are unavailable"))?,
        )
    } else {
        None
    };
    let result = tokio::task::spawn_blocking(move || {
        let _permit = permit;
        let result = match endpoint.as_str() {
            "replays:plan" => service.plan(value)?,
            "experiments" => service.experiment(value)?,
            "drafts" => service.draft(value)?,
            "versions" | "revisions" => service.version(value)?,
            "events:batch" => service.capture(value)?,
            "cases" => service.case(value)?,
            "evaluations" => service.evaluate(value)?,
            "search" => service.search(value)?,
            "channels/production/transitions" => {
                let expected = headers
                    .get(header::IF_MATCH)
                    .map(|tag| {
                        tag.to_str()
                            .ok()
                            .and_then(|tag| tag.trim_matches('"').parse().ok())
                            .ok_or_else(|| {
                                Error::new("INVALID_INPUT", "If-Match must contain a generation")
                            })
                    })
                    .transpose()?;
                return Ok(manifest(service.transition(value, expected)?));
            }
            _ => return Err(missing()),
        };
        Ok(Json(result).into_response())
    })
    .await
    .map_err(|_| Error::new("WORKER_ERROR", "The studio operation could not complete"))??;
    Ok(result)
}

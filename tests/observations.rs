//! Metadata ingestion rejects ambiguous identities and retains explicit relationships.

use axum::{
    Router,
    body::{Body, to_bytes},
    http::{Request, StatusCode},
};
use contextplay::{Config, Service, router};
use serde_json::{Value, json};
use std::path::Path;
use tower::ServiceExt;
use uuid::Uuid;

async fn call(app: &Router, path: &str, body: Option<Value>) -> (StatusCode, Value) {
    let mut request = Request::builder().uri(format!(
        "/v1/projects/studio/platform/workflows/research/{path}"
    ));
    let body = if let Some(body) = body {
        request = request
            .method("POST")
            .header("content-type", "application/json")
            .header("idempotency-key", Uuid::new_v4().to_string());
        Body::from(body.to_string())
    } else {
        Body::empty()
    };
    let response = app
        .clone()
        .oneshot(request.body(body).unwrap())
        .await
        .unwrap();
    let status = response.status();
    let content = to_bytes(response.into_body(), 512 * 1024).await.unwrap();
    (status, serde_json::from_slice(&content).unwrap())
}

fn metadata(id: &str, invocation: &str, kind: &str) -> Value {
    json!({
        "format":1,"id":id,"run_id":"run-1","invocation_id":invocation,"attempt":0,
        "framework":"langchain","kind":kind,"boundary":"framework_hook","fidelity":"metadata",
        "path":["analysis"],"status":"complete","task_id":"task-1","checkpoint_id":"checkpoint-1"
    })
}

#[tokio::test]
async fn capture_retains_attempts_and_rejects_collision_and_bodies() {
    let temporary = tempfile::tempdir().unwrap();
    let mut config = Config::load(Path::new("config.yaml")).unwrap();
    config.database = temporary.path().join("observations.sqlite3");
    let app = router(Service::open(config).unwrap());

    let mut model = metadata("event-model", "model-1", "model");
    model["messages_digest"] = json!("a".repeat(64));
    let mut tool = metadata("event-tool", "tool-1", "tool");
    tool["parent_id"] = json!("model-1");
    let mut provider = metadata("event-provider", "model-1", "provider");
    provider["boundary"] = json!("client_request");
    provider["framework"] = json!("python");
    provider["attempt"] = json!(1);
    provider["status"] = json!("error");
    provider["messages_digest"] = json!("a".repeat(64));
    let mut retry = provider.clone();
    retry["id"] = json!("event-retry");
    retry["attempt"] = json!(2);
    retry["status"] = json!("complete");
    retry["messages_digest"] = json!("b".repeat(64));

    let batch = json!({"events":[model, tool, provider, retry]});
    let (status, report) = call(&app, "observations", Some(batch.clone())).await;
    assert_eq!(status, StatusCode::OK, "{report}");
    assert_eq!(report["accepted"], 4);
    let (_, duplicate) = call(&app, "observations", Some(batch)).await;
    assert_eq!(duplicate["duplicate"], 4);
    let (status, graph) = call(&app, "graphs/run-1", None).await;
    assert_eq!(status, StatusCode::OK, "{graph}");
    assert_eq!(graph["declared"]["workflow_id"], "research");
    assert_eq!(graph["replay_eligible"], false);
    assert_eq!(graph["edges"], json!([{"from":"model-1","to":"tool-1"}]));
    assert_eq!(graph["nodes"][0]["attempts"].as_array().unwrap().len(), 2);
    assert_eq!(graph["nodes"][0]["correlation"], "explicit");
    assert_eq!(
        graph["nodes"][0]["message_comparison"],
        json!([{"attempt":1,"changed":false},{"attempt":2,"changed":true}])
    );

    let mut collision = model;
    collision["path"] = json!(["changed"]);
    let distinct = metadata("event-uncommitted", "extra", "task");
    let (status, failure) = call(
        &app,
        "observations",
        Some(json!({"events":[distinct,collision]})),
    )
    .await;
    assert_eq!(status, StatusCode::CONFLICT, "{failure}");
    let (status, _) = call(&app, "observations/event-uncommitted", None).await;
    assert_eq!(status, StatusCode::NOT_FOUND);

    let mut duplicate_attempt = provider;
    duplicate_attempt["id"] = json!("event-ambiguous");
    call(
        &app,
        "observations",
        Some(json!({"events":[duplicate_attempt]})),
    )
    .await;
    let (_, ambiguous) = call(&app, "graphs/run-1", None).await;
    assert_eq!(ambiguous["nodes"][0]["correlation"], "ambiguous");
    assert_eq!(
        ambiguous["nodes"][0]["attempts"][0]["events"]
            .as_array()
            .unwrap()
            .len(),
        2
    );

    let mut sensitive = metadata("event-sensitive", "untrusted", "model");
    sensitive["request"] = json!({"authorization":"Bearer secret"});
    let (status, rejection) = call(&app, "observations", Some(json!({"events":[sensitive]}))).await;
    assert!(status.is_client_error(), "{rejection}");
    assert_eq!(rejection["code"], "INVALID_INPUT");
    assert!(!rejection.to_string().contains("Bearer"));
}

#[tokio::test]
async fn framework_start_is_the_comparison_boundary_even_when_completion_changed() {
    let temporary = tempfile::tempdir().unwrap();
    let mut config = Config::load(Path::new("config.yaml")).unwrap();
    config.database = temporary.path().join("crewai.sqlite3");
    let app = router(Service::open(config).unwrap());
    let mut start = metadata("start", "call", "model");
    start["framework"] = json!("crewai");
    start["status"] = json!("attempted");
    start["messages_digest"] = json!("a".repeat(64));
    let mut done = start.clone();
    done["id"] = json!("done");
    done["status"] = json!("unknown");
    done["messages_digest"] = json!("b".repeat(64));
    let mut client = done.clone();
    client["id"] = json!("client");
    client["attempt"] = json!(1);
    client["kind"] = json!("provider");
    client["boundary"] = json!("client_request");
    client["status"] = json!("complete");
    call(
        &app,
        "observations",
        Some(json!({"events":[done,client,start]})),
    )
    .await;
    let (_, graph) = call(&app, "graphs/run-1", None).await;
    assert_eq!(
        graph["nodes"][0]["message_comparison"],
        json!([{"attempt":1,"changed":true}])
    );
    start["id"] = json!("another-start");
    start["messages_digest"] = json!("c".repeat(64));
    call(&app, "observations", Some(json!({"events":[start]}))).await;
    let (_, graph) = call(&app, "graphs/run-1", None).await;
    assert_eq!(graph["nodes"][0]["message_comparison"], json!([]));
}

#[tokio::test]
async fn native_application_attempts_remain_scoped_and_metadata_only() {
    let temporary = tempfile::tempdir().unwrap();
    let mut config = Config::load(Path::new("config.yaml")).unwrap();
    config.database = temporary.path().join("native.sqlite3");
    let app = router(Service::open(config).unwrap());
    for (framework, other) in [("go", "jvm"), ("jvm", "go")] {
        let mut model = metadata(&format!("model-{framework}"), "writer", "model");
        model["framework"] = json!(framework);
        model["run_id"] = json!(framework);
        model["parent_id"] = json!("owner");
        let mut attempt = model.clone();
        attempt["id"] = json!(format!("request-{framework}"));
        attempt["kind"] = json!("provider");
        attempt["attempt"] = json!(1);
        attempt["boundary"] = json!("client_request");
        let path = format!("graphs/{framework}");
        let post = |event: Value| call(&app, "observations", Some(json!({"events":[event]})));
        // An application hook can complete after the provider callback.
        let (status, reply) = post(attempt.clone()).await;
        assert_eq!(status, StatusCode::OK, "{reply}");
        assert_eq!(reply["coverage"][framework], json!([1, 1]));
        assert_eq!(post(model.clone()).await.0, StatusCode::OK);
        let (_, graph) = call(&app, &path, None).await;
        assert_eq!(graph["missing_parents"], json!(["owner"]));
        let node = &graph["nodes"][0];
        assert_eq!(node["correlation"], "explicit");
        assert_eq!(node["replay_eligible"], false);
        assert_eq!(node["message_comparison"], json!([]));
        let mut child = model.clone();
        child["id"] = json!(format!("child-{framework}"));
        child["kind"] = json!("tool");
        child["invocation_id"] = json!("child");
        child["parent_id"] = json!("writer");
        assert_eq!(post(child).await.0, StatusCode::OK);
        assert_eq!(
            call(&app, &path, None).await.1["edges"],
            json!([{"from":"writer","to":"child"}])
        );
        // No cross-runtime inference from coincident IDs.
        attempt["attempt"] = json!(2);
        attempt["framework"] = json!(other);
        attempt["id"] = json!(format!("foreign-{framework}"));
        assert_eq!(post(attempt).await.0, StatusCode::OK);
        let (_, mixed) = call(&app, &path, None).await;
        assert_eq!(mixed["nodes"][1]["correlation"], "ambiguous");
        assert_eq!(mixed["edges"], json!([]));
        for (field, value) in [
            ("framework", json!("unregistered")),
            ("path", json!(["account/SK-private"])),
            ("path", json!(["account-sk-private"])),
            ("path", json!(["label:AIzaSynthetic"])),
            ("prompt", json!("private")),
            ("fidelity", json!("complete")),
            ("attempt", json!(1)),
        ] {
            let mut rejected = model.clone();
            rejected["id"] = json!("unused");
            rejected[field] = value;
            let (status, reply) = post(rejected).await;
            assert!(status.is_client_error(), "{reply}");
            assert_eq!(reply["code"], "INVALID_INPUT");
            assert!(!reply.to_string().contains("private"));
        }
    }
}

#[tokio::test]
async fn ambiguous_recorder_parent_never_depends_on_event_sort_order() {
    let temporary = tempfile::tempdir().unwrap();
    let mut config = Config::load(Path::new("config.yaml")).unwrap();
    config.database = temporary.path().join("parent.sqlite3");
    let app = router(Service::open(config).unwrap());
    for (run, native_id, other_id) in [("one", "a", "z"), ("two", "y", "b")] {
        let mut native = metadata(native_id, "parent", "agent");
        native["run_id"] = json!(run);
        native["framework"] = json!("go");
        let mut other = metadata(other_id, "parent", "agent");
        other["run_id"] = json!(run);
        let mut child = metadata(&format!("child-{run}"), "child", "tool");
        child["parent_id"] = json!("parent");
        child["run_id"] = json!(run);
        let (status, reply) = call(
            &app,
            "observations",
            Some(json!({"events":[native, other, child]})),
        )
        .await;
        assert_eq!(status, StatusCode::OK, "{reply}");
        let (_, graph) = call(&app, &format!("graphs/{run}"), None).await;
        assert_eq!(graph["nodes"][1]["correlation"], "ambiguous");
        assert_eq!(graph["edges"], json!([]));
    }
}

fn stream_event(id: &str, attempt: u16, status: &str) -> Value {
    json!({
        "format":1,"id":id,"run_id":"pull","invocation_id":"writer","attempt":attempt,
        "framework":"go","kind":"provider","boundary":"client_request","fidelity":"metadata",
        "path":["answer"],"status":status,"stream":{
            "chunks":3,"sequence_ok":true,"final_seen":true,"exhausted":true
        }
    })
}

#[tokio::test]
async fn stream_attempts_do_not_inherit_completion_from_retries_or_disputed_ids() {
    let temporary = tempfile::tempdir().unwrap();
    let mut config = Config::load(Path::new("config.yaml")).unwrap();
    config.database = temporary.path().join("pull.sqlite3");
    let app = router(Service::open(config).unwrap());
    let mut early = stream_event("early", 1, "incomplete");
    early["stream"]["exhausted"] = json!(false); // Consumer stopped at the final marker.
    let mut cancelled = stream_event("stopped", 2, "cancelled");
    cancelled["stream"]["chunks"] = json!(0);
    cancelled["stream"]["exhausted"] = json!(false);
    cancelled["stream"]["final_seen"] = json!(false);
    let cleanup_error = stream_event("cleanup", 3, "error");
    let last = stream_event("last", 4, "complete");
    let batch = json!({"events":[last, early, cleanup_error, cancelled]});
    let (status, receipt) = call(&app, "observations", Some(batch.clone())).await;
    assert_eq!(status, StatusCode::OK, "{receipt}");
    assert_eq!(receipt["coverage"], json!({"go":[4,1]}));
    assert_eq!(
        call(&app, "observations", Some(batch)).await.1["duplicate"],
        4
    );
    let graph = call(&app, "graphs/pull", None).await.1;
    let node = &graph["nodes"][0];
    assert_eq!(node["replay_eligible"], false);
    for (index, expected) in [early, cancelled, cleanup_error, last].iter().enumerate() {
        let row = &node["attempts"][index];
        assert_eq!(row["status"], expected["status"]);
        assert_eq!(row["stream"], expected["stream"]);
    }
    let disputed = stream_event("second", 2, "complete");
    let (status, _) = call(&app, "observations", Some(json!({"events":[disputed]}))).await;
    assert_eq!(status, StatusCode::OK);
    let graph = call(&app, "graphs/pull", None).await.1;
    let node = &graph["nodes"][0];
    assert_eq!(node["correlation"], "ambiguous");
    assert!(
        node["attempts"]
            .as_array()
            .unwrap()
            .iter()
            .all(|row| row.get("status").is_none() && row.get("stream").is_none())
    );
}

#[tokio::test]
async fn stream_validation_is_strict_and_batch_atomic() {
    let temporary = tempfile::tempdir().unwrap();
    let mut config = Config::load(Path::new("config.yaml")).unwrap();
    config.database = temporary.path().join("validation.sqlite3");
    let app = router(Service::open(config).unwrap());
    let valid = stream_event("valid", 1, "complete");
    let (status, _) = call(&app, "observations", Some(json!([[valid]]))).await;
    assert_eq!(status, StatusCode::UNPROCESSABLE_ENTITY);
    let mut invalid = vec![json!([
        1,
        "bad",
        "pull",
        "writer",
        2,
        "go",
        "provider",
        "client_request",
        "metadata",
        ["answer"],
        "complete"
    ])];
    for (field, value) in [
        ("chunks", json!(0)),
        ("chunks", json!(1_000_000_001_u64)),
        ("chunks", json!(-1)),
        ("final_seen", json!(false)),
        ("sequence_ok", json!(false)),
        ("exhausted", json!(false)),
        ("chunks", json!("3")),
        ("body", json!("private")),
        ("final_seen", json!(null)),
    ] {
        let mut event = stream_event("bad", 2, "complete");
        event["stream"][field] = value;
        invalid.push(event);
    }
    for (field, value) in [
        ("framework", json!("python")),
        ("status", json!("unknown")),
        ("status", json!("incomplete")),
        ("stream", json!(null)),
        ("stream", json!([3, true, true, true])),
        ("request_digest", json!("b".repeat(64))),
    ] {
        let mut event = stream_event("bad", 2, "complete");
        event[field] = value;
        invalid.push(event);
    }
    let mut hook = metadata("bad", "model", "model");
    hook["framework"] = json!("jvm");
    hook["stream"] = valid["stream"].clone();
    invalid.push(hook.clone());
    hook.as_object_mut().unwrap().remove("stream");
    hook["status"] = json!("incomplete");
    invalid.push(hook);
    for event in invalid {
        let batch = json!({"events":[valid,event]});
        let (status, reply) = call(&app, "observations", Some(batch)).await;
        assert_eq!(status, StatusCode::UNPROCESSABLE_ENTITY, "{event}");
        assert!(!reply.to_string().contains("private"));
        assert_eq!(
            call(&app, "graphs/pull", None).await.0,
            StatusCode::NOT_FOUND
        );
        assert_eq!(
            call(&app, "observations/valid", None).await.0,
            StatusCode::NOT_FOUND
        );
    }
    // The same batch is accepted once its second event is valid, so each refusal above is the event's own.
    let batch = json!({"events":[valid, stream_event("bad", 2, "complete")]});
    let (status, receipt) = call(&app, "observations", Some(batch)).await;
    assert_eq!(status, StatusCode::OK, "{receipt}");
    assert_eq!(call(&app, "graphs/pull", None).await.0, StatusCode::OK);
}

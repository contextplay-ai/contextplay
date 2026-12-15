//! Protocol 1.0 acceptance through the local router with persisted SQLite state.
use axum::{
    Router,
    body::{Body, to_bytes},
    http::Request,
};
use contextplay::{Config, Service, router};
use serde_json::{Value, json};
use std::path::Path;
use tower::ServiceExt;
use uuid::Uuid;

fn fresh(root: &Path) -> Config {
    let mut cfg = Config::load(Path::new("config.yaml")).unwrap();
    cfg.database = root.join("test.sqlite3");
    cfg
}

async fn call(app: &Router, path: &str, input: Option<Value>, status: u16) -> Value {
    let mut builder = Request::builder().uri(format!(
        "/v1/projects/studio/platform/workflows/research/{path}"
    ));
    let body = match input {
        Some(value) => {
            builder = builder
                .method("POST")
                .header("content-type", "application/json")
                .header("idempotency-key", Uuid::new_v4().to_string());
            Body::from(value.to_string())
        }
        None => Body::empty(),
    };
    let response = app
        .clone()
        .oneshot(builder.body(body).unwrap())
        .await
        .unwrap();
    let actual = response.status();
    let bytes = to_bytes(response.into_body(), 1024 * 1024).await.unwrap();
    let value: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(actual.as_u16(), status, "{path} returned {value}");
    value
}

fn event(run: &str, id: &str, seq: u32, kind: &str) -> Value {
    json!({"protocol":"1.0","id":id,"run":run,"invocation":"call_9","attempt":1,"seq":seq,"parents":[],
        "kind":kind,"boundary":"client","fidelity":"complete","policy":"e".repeat(64),"artifact":null})
}

#[tokio::test]
async fn terminal_first_retry_restart_and_gap_correction() {
    let tmp = tempfile::tempdir().unwrap();
    let cfg = fresh(tmp.path());
    let app = router(Service::open(cfg.clone()).unwrap());
    let start = event("run/one", "z", 1, "request");
    let first = json!({"producer":"agent","event_time_ms":900,"events":[event("run/one","a",4,"complete"),start,event("run/one","n",2,"part")]});
    let receipt = call(&app, "events:batch", Some(first.clone()), 200).await;
    assert_eq!(receipt["accepted"], 3);
    let path = "traces?run=run%2Fone";
    let graph = call(&app, path, None, 200).await;
    assert_eq!(graph["revision"], 1);
    assert_eq!(graph["sequence_complete"], false);
    let attempt = &graph["nodes"][0]["attempts"][0];
    assert_eq!(attempt["missing_ranges"], json!([[3, 3]]));
    assert_eq!(attempt["events"], json!(["z", "n", "a"]));
    assert_eq!(attempt["response_complete"], false);
    let page = call(&app, "fragments?run=run%2Fone&limit=2", None, 200).await;
    let token = page["next_cursor"].as_str().unwrap();
    drop(app);
    let app = router(Service::open(cfg).unwrap());
    let repeat = call(&app, "events:batch", Some(first), 200).await;
    assert_eq!(repeat["duplicate"], 3);
    assert_eq!(call(&app, path, None, 200).await, graph);
    let mid = event("run/one", "m", 3, "part");
    call(
        &app,
        "events:batch",
        Some(json!({"producer":"agent","event_time_ms":1,"events":[mid]})),
        200,
    )
    .await;
    let fixed = call(&app, path, None, 200).await;
    assert_eq!(fixed["revision"], 2);
    assert_eq!(fixed["sequence_complete"], true);
    assert_eq!(fixed["replay_eligible"], false);
    assert_eq!(
        fixed["nodes"][0]["attempts"][0]["events"],
        json!(["z", "n", "m", "a"])
    );
    assert_eq!(
        call(&app, &format!("{path}&revision=1"), None, 200).await,
        graph
    );
    let second = call(
        &app,
        &format!("fragments?run=run%2Fone&cursor={token}"),
        None,
        200,
    )
    .await;
    assert_eq!(second["revision"], 1);
    assert_eq!(second["items"].as_array().unwrap().len(), 1);
    assert!(second["next_cursor"].is_null());
    assert_eq!(second["items"][0]["event"]["id"], "n");
    call(
        &app,
        &format!("fragments?run=run%2Fone&cursor={token}X"),
        None,
        422,
    )
    .await;
    call(
        &app,
        "events:batch",
        Some(json!({"events":[event("other","other",1,"request")]})),
        200,
    )
    .await;
    call(
        &app,
        &format!("fragments?run=other&cursor={token}"),
        None,
        422,
    )
    .await;
}

#[tokio::test]
async fn stream_identity_and_invalid_shapes_fail_the_whole_batch() {
    let tmp = tempfile::tempdir().unwrap();
    let app = router(Service::open(fresh(tmp.path())).unwrap());
    let start = event("r", "start", 1, "request");
    let end = event("r", "end", 2, "failed");
    call(
        &app,
        "events:batch",
        Some(json!({"events":[start,end]})),
        200,
    )
    .await;
    for (field, bad) in [
        ("artifact", json!({"message":"secret"})),
        ("seq", json!(0)),
        ("attempt", json!(1_000_000_001)),
        ("protocol", json!("1.1")),
        ("parents", json!(["x", "x"])),
        ("policy", json!("F".repeat(64))),
        ("text", json!("secret")),
    ] {
        let mut invalid = event("r", "new", 3, "part");
        invalid[field] = bad;
        let result = call(&app, "events:batch", Some(json!({"events":[invalid]})), 422).await;
        assert!(!result.to_string().contains("secret"));
    }
    let mut missing = start.clone();
    missing.as_object_mut().unwrap().remove("artifact");
    call(&app, "events:batch", Some(json!({"events":[missing]})), 422).await;
    for conflict in [
        event("r", "start", 1, "part"),
        event("r", "new-id", 2, "failed"),
        event("r", "other-terminal", 3, "complete"),
        event("r", "late", 3, "part"),
    ] {
        call(
            &app,
            "events:batch",
            Some(json!({"events":[event("other","rolled-back",1,"request"),conflict]})),
            409,
        )
        .await;
        call(&app, "traces?run=other", None, 404).await;
    }
    let trace = call(&app, "traces?run=r", None, 200).await;
    assert_eq!(trace["nodes"][0]["attempts"][0]["response_complete"], false);
    assert_eq!(trace["nodes"][0]["attempts"][0]["terminal"], "failed");
}

#[tokio::test]
async fn causal_order_cycles_sparse_attempts_and_no_grace() {
    let tmp = tempfile::tempdir().unwrap();
    let mut cfg = fresh(tmp.path());
    cfg.platform.trace_grace_seconds = 0;
    let app = router(Service::open(cfg).unwrap());
    let mut child = event("r", "first", 1, "request");
    child["parents"] = json!(["upstream"]);
    let mut end = child.clone();
    end["id"] = json!("last");
    end["seq"] = json!(1_000_000_000);
    end["kind"] = json!("cancelled");
    end["attempt"] = json!(1_000_000_000);
    let batch = json!({"events":[child,end]});
    call(&app, "events:batch", Some(batch.clone()), 200).await;
    let trace = call(&app, "traces?run=r", None, 200).await;
    assert_eq!(trace["missing_parents"], json!(["upstream"]));
    let node = &trace["nodes"][0];
    assert_eq!(node["missing_attempts"], json!([[2, 999999999]]));
    assert_eq!(
        node["attempts"][1]["missing_ranges"],
        json!([[1, 999999999]])
    );
    assert_eq!(node["attempts"][1]["response_complete"], false);
    let mut late = end;
    late["id"] = json!("late");
    late["seq"] = json!(1);
    late["kind"] = json!("request");
    let rejected = call(&app, "events:batch", Some(json!({"events":[late]})), 422).await;
    assert_eq!(rejected["code"], "TRACE_WINDOW_CLOSED");
    assert_eq!(
        call(&app, "events:batch", Some(batch), 200).await["duplicate"],
        2
    );
    let mut parent = event("r", "parent", 1, "request");
    parent["invocation"] = json!("upstream");
    parent["parents"] = json!(["call_9"]);
    call(&app, "events:batch", Some(json!({"events":[parent]})), 409).await;
    parent["parents"] = json!([]);
    call(&app, "events:batch", Some(json!({"events":[parent]})), 200).await;
    let view = call(&app, "traces?run=r", None, 200).await;
    assert_eq!(view["nodes"][0]["id"], "upstream");
    assert_eq!(view["edges"], json!([{"from":"upstream","to":"call_9"}]));
    assert_eq!(view["revision"], 2);
}

#[tokio::test]
async fn interrupted_projection_rolls_back_log_then_retries_once() {
    let tmp = tempfile::tempdir().unwrap();
    let cfg = fresh(tmp.path());
    let app = router(Service::open(cfg.clone()).unwrap());
    call(
        &app,
        "events:batch",
        Some(json!({"events":[event("r","start",1,"request")]})),
        200,
    )
    .await;
    let db = rusqlite::Connection::open(&cfg.database).unwrap();
    db.execute_batch("CREATE TRIGGER stop_projection BEFORE UPDATE ON platform_objects WHEN NEW.resource='trace_views'
         BEGIN SELECT RAISE(ABORT, 'simulated stop before projection commit'); END;").unwrap();
    let end = json!({"events":[event("r","last",2,"complete")]});
    call(&app, "events:batch", Some(end.clone()), 500).await;
    drop(app);
    db.execute_batch("DROP TRIGGER stop_projection").unwrap();
    drop(db);
    let app = router(Service::open(cfg).unwrap());
    let previous = call(&app, "fragments?run=r", None, 200).await;
    assert_eq!(previous["revision"], 1);
    assert_eq!(previous["items"].as_array().unwrap().len(), 1);
    let (left, right) = tokio::join!(
        call(&app, "events:batch", Some(end.clone()), 200),
        call(&app, "events:batch", Some(end), 200)
    );
    assert_eq!(
        left["accepted"].as_u64().unwrap() + right["accepted"].as_u64().unwrap(),
        1
    );
    let trace = call(&app, "traces?run=r", None, 200).await;
    assert_eq!(trace["revision"], 2);
    assert_eq!(trace["event_count"], 2);
    assert_eq!(trace["sequence_complete"], true);
}

#[tokio::test]
async fn search_uses_revision_at_watermark_before_filtering() {
    let tmp = tempfile::tempdir().unwrap();
    let app = router(Service::open(fresh(tmp.path())).unwrap());
    let versions = call(&app, "versions", None, 200).await;
    let version = &versions["items"][0]["id"];
    let post = |events: Value| json!({"events":events,"binding":"research/analysis","workflow_version":version});
    for run in ["older", "newer"] {
        call(
            &app,
            "events:batch",
            Some(post(json!([event(run, run, 1, "request")]))),
            200,
        )
        .await;
    }
    let path = "traces?limit=1&outcome=incomplete&binding=research%2Fanalysis";
    let first = call(&app, path, None, 200).await;
    assert_eq!(first["items"][0]["run"], "newer");
    let cursor = first["next_cursor"].as_str().unwrap();
    call(
        &app,
        "events:batch",
        Some(post(json!([
            event("older", "close", 2, "complete"),
            event("latest", "begin", 1, "request")
        ]))),
        200,
    )
    .await;
    let page = call(&app, &format!("{path}&cursor={cursor}"), None, 200).await;
    assert_eq!(page["items"].as_array().unwrap().len(), 1);
    assert_eq!(page["items"][0]["run"], "older");
    assert_eq!(page["items"][0]["revision"], 1);
    assert_eq!(page["items"][0]["outcome"], "incomplete");
    assert!(page["next_cursor"].is_null());
    call(
        &app,
        &format!("traces?outcome=complete&cursor={cursor}"),
        None,
        422,
    )
    .await;
    let complete = call(
        &app,
        &format!(
            "traces?outcome=complete&workflow_version={}",
            version.as_str().unwrap()
        ),
        None,
        200,
    )
    .await;
    assert_eq!(complete["items"][0]["run"], "older");
    assert_eq!(complete["items"][0]["revision"], 2);
    assert_eq!(
        call(&app, "traces?binding=other", None, 200).await["items"],
        json!([])
    );
    assert_eq!(
        call(&app, "traces?since=4000000000", None, 200).await["items"],
        json!([])
    );
    call(&app, "traces?since=100&until=90", None, 422).await;
    let mut stale = post(json!([event("latest", "failed", 2, "failed")]));
    stale["binding"] = json!("changed");
    call(&app, "events:batch", Some(stale), 409).await;
}

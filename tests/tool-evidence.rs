//! Verify the registry rejects incomplete or inconsistent tool evidence.

#![cfg(unix)]

use axum::{
    Router,
    body::{Body, to_bytes},
    http::{Request, StatusCode},
};
use contextplay::{Config, Service, router};
use serde_json::{Value, json};
use std::{fs, os::unix::fs::PermissionsExt, path::Path};
use tower::ServiceExt;
use uuid::Uuid;

async fn request(app: &Router, resource: &str, data: Option<Value>) -> Value {
    let builder = Request::builder().uri(format!(
        "/v1/projects/studio/platform/workflows/research{resource}"
    ));
    let request = match data {
        Some(value) => builder
            .method("POST")
            .header("content-type", "application/json")
            .header("idempotency-key", Uuid::new_v4().to_string())
            .body(Body::from(value.to_string())),
        None => builder.body(Body::empty()),
    };
    let response = app.clone().oneshot(request.unwrap()).await.unwrap();
    let status = response.status();
    let bytes = to_bytes(response.into_body(), 4 * 1024 * 1024)
        .await
        .unwrap();
    let body: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(status, StatusCode::OK, "{body}");
    body
}

#[tokio::test]
async fn proposed_tool_reads_and_mutations_require_complete_ordered_reports() {
    let directory = tempfile::tempdir().unwrap();
    let mut config = Config::load(Path::new("config.yaml")).unwrap();
    config.database = directory.path().join("platform.sqlite3");
    let shim = directory.path().join("shim.py");
    let test_case = directory.path().join("scenario");
    fs::write(
        &shim,
        r#"
import json
from pathlib import Path
import subprocess
import sys

job = json.load(sys.stdin)
response = json.loads(subprocess.run([sys.executable, *sys.argv[1:]], input=json.dumps(job),
                                     capture_output=True, text=True, check=True).stdout)
if job["op"] == "batch":
    arm = response["result"]["results"][-1]["result"]
    events = arm["trace"]
    read = next(event for event in events if event["kind"] == "fixture_read")
    stage = next(event for event in events if event["kind"] == "tool_staged")
    call = next(call for call in arm["calls"] if call["id"] == read["invocation"])
    case = Path(__file__).with_name("scenario").read_text()
    second = next(item for item in arm["calls"] if item["id"] == "source_review/review:2")
    if case == "forged history":
        import hashlib
        import rfc8785
        item = next(item for item in arm["calls"] if item["id"] == "analysis/analyze:1")
        history = next(row for row in item["provenance"]["retained"] if row["dimension"] == "history")
        index = history["messages"][0]
        for request in ("request","transport"):
            original = item[request]["messages"][index]["content"]
            item[request]["messages"][index]["content"] = "x" * len(original)
        history["digest"] = hashlib.sha256(rfc8785.dumps([item["transport"]["messages"][index]])).hexdigest()
        changed = hashlib.sha256(rfc8785.dumps(item["transport"])).hexdigest()
        item["provenance"]["request_digest"] = changed
        start = next(e for e in events if e["kind"]=="model_start" and e["invocation"]==item["id"])
        start["request_digest"] = changed
    elif case == "wrong message":
        second["request"]["messages"][0]["content"] = "A forged message"
    elif case == "wrong dimension":
        second["provenance"]["dimensions"]["system_prompt"] = "0"*64
    elif case == "missing inputs":
        del second["source_inputs"]["internal"]
    elif case == "wrong previous visit":
        second["source_inputs"]["internal"]["review"]["visit"] = 3
    elif case == "wrong tool result":
        item = next(item for item in arm["calls"] if item["id"] == "research/synthesize:1")
        item["source_inputs"]["internal"]["gather"]["tools"]["catalog"]["result"] = "stale"
    elif case == "missing read":
        events.remove(read)
        arm["counts"]["tool"] -= 1
        arm["counts"]["fixture_read"] -= 1
    elif case == "late read":
        events.remove(read)
        end = next(event for event in events if event["kind"] == "agent_end" and event["agent"] == read["agent"])
        events.insert(events.index(end) + 1, read)
    elif case == "different proposal":
        call["response"]["proposed_tools"][0]["arguments"]["topic"] = "battery stortag"
    elif case == "missing staged effect":
        events.remove(stage)
        arm["effects"] = []
        arm["counts"]["tool"] -= 1
    elif case == "wrong causal source":
        read["causal_parent"] = "research/gather:2"
    elif case == "wrong effect id":
        stage["effect_id"] = "another-effect"
        arm["effects"][0]["id"] = "another-effect"
    for sequence, event in enumerate(events, 1):
        event["sequence"] = sequence
print(json.dumps(response))
"#,
    )
    .unwrap();
    let wrapper = directory.path().join("worker");
    fs::write(
        &wrapper,
        format!(
            "#!/bin/sh\nexec {:?} {:?} \"$@\"\n",
            config.worker.executable, shim
        ),
    )
    .unwrap();
    fs::set_permissions(&wrapper, fs::Permissions::from_mode(0o700)).unwrap();
    config.worker.executable = wrapper;
    let app = router(Service::open(config).unwrap());
    let workflow = request(&app, "", None).await;

    // The unchanged control proves that each refusal below comes from its forged field.
    for case in [
        "unchanged",
        "forged history",
        "wrong message",
        "wrong dimension",
        "missing inputs",
        "wrong previous visit",
        "wrong tool result",
        "missing read",
        "late read",
        "different proposal",
        "missing staged effect",
        "wrong causal source",
        "wrong effect id",
    ] {
        fs::write(&test_case, case).unwrap();
        let plan = request(
            &app,
            "/plans",
            Some(json!({
                "scope":"workflow","input":{"query":"battery storage"},
                "candidate":workflow["default_version"],"baseline":workflow["default_version"],
            })),
        )
        .await;
        let run = request(&app, "/runs", Some(json!({"plan":plan["id"]}))).await;
        assert_eq!(run["baseline"]["status"], "success", "{case}");
        if case == "unchanged" {
            assert_eq!(run["candidate"]["status"], "success", "{run}");
            continue;
        }
        assert_eq!(run["candidate"]["error"]["code"], "WORKER_ERROR", "{case}");
        assert_eq!(run["status"], "failed", "{case}");
        assert!(run["candidate"].get("effects").is_none(), "{case}");
    }
}

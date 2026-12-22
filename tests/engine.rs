//! End-to-end local HTTP tests using a fresh SQLite registry and the configured LangGraph worker.
use axum::{
    Router,
    body::{Body, to_bytes},
    http::{Request, StatusCode},
};
use contextplay::{Config, Service, router};
use serde_json::{Value, json};
use std::path::Path;
use tempfile::TempDir;
use tower::ServiceExt;

struct Studio {
    _temp: TempDir,
    config: Config,
    app: Router,
}

impl Studio {
    fn new() -> Self {
        let temp = tempfile::tempdir().unwrap();
        let mut config = Config::load(Path::new("config.yaml")).unwrap();
        config.database = temp.path().join("studio.sqlite3");
        let app = router(Service::open(config.clone()).unwrap());
        Self {
            _temp: temp,
            config,
            app,
        }
    }

    async fn post(&self, path: &str, input: Value) -> Value {
        let (status, result) = request(&self.app, path, Some(input)).await;
        assert_eq!(status, StatusCode::OK, "{result}");
        result
    }

    async fn get(&self, path: &str) -> Value {
        let (status, result) = request(&self.app, path, None).await;
        assert_eq!(status, StatusCode::OK, "{result}");
        result
    }

    async fn rejected(&self, path: &str, input: Value, code: &str) {
        let (status, result) = request(&self.app, path, Some(input)).await;
        assert!(status.is_client_error(), "{status}: {result}");
        assert_eq!(result["code"], code, "{result}");
    }
}

async fn request(app: &Router, path: &str, input: Option<Value>) -> (StatusCode, Value) {
    let mut request = Request::builder().uri(format!("/v1/projects/studio/{path}"));
    let body = if let Some(value) = input {
        request = request
            .method("POST")
            .header("content-type", "application/json");
        Body::from(value.to_string())
    } else {
        Body::empty()
    };
    let response = app
        .clone()
        .oneshot(request.body(body).unwrap())
        .await
        .unwrap();
    let status = response.status();
    let bytes = to_bytes(response.into_body(), 2_097_152).await.unwrap();
    (status, serde_json::from_slice(&bytes).unwrap())
}

#[tokio::test]
async fn filter_a_run_by_boundary_visit_and_attempt() {
    let studio = Studio::new();
    let exact = studio
        .get("runs/demo-slides/calls?path=slides%2Ftitle&turn=1&visit=1&attempt=1&fidelity=exact")
        .await;
    assert_eq!(exact[0]["id"], "demo-title");
    for filter in [
        "path=slides%2Foutline",
        "turn=2",
        "visit=2",
        "attempt=2",
        "fidelity=metadata",
    ] {
        assert_eq!(
            studio
                .get(&format!("runs/demo-slides/calls?{filter}"))
                .await,
            json!([])
        );
    }
    let (code, error) = request(&studio.app, "runs/demo-slides/calls?turn=0", None).await;
    assert!(code.is_client_error());
    assert_eq!(error["code"], "INVALID_INPUT");
}

#[tokio::test]
async fn seed_reports_only_inputs_consumed_by_the_title() {
    let temp = tempfile::tempdir().unwrap();
    let mut config = Config::load(Path::new("config.yaml")).unwrap();
    config.database = temp.path().join("studio.sqlite3");
    config.baseline.title.include_audience = false;
    let app = router(Service::open(config).unwrap());
    let (status, seed) = request(&app, "invocations/demo-title", None).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(seed["inputs"]["audience"], "beginners");
    assert_eq!(
        seed["reads"],
        json!([{"source":"outline.topic","value":"Keyboard shortcuts"}])
    );
}

#[tokio::test]
async fn reference_call_context_and_direct_input() {
    let studio = Studio::new();
    let channel = studio.get("channel").await;
    assert_eq!(
        channel["revision"],
        "93fda5c69e0d3907dcebbe69ef8d4ed471bd6ddd462367e7781cc72787030bb5"
    );
    let plan = studio
        .post("replays:plan", json!({"scope":"call","compare":true}))
        .await;
    assert_eq!(plan["inferences"], 2);
    assert_eq!(plan["changes"].as_array().unwrap().len(), 1);
    assert_eq!(plan["changes"][0]["pointer"], "/messages/0/content");
    let call = studio.post("experiments", json!({"scope":"prompt"})).await;
    assert!(call.get("baseline").is_none());
    assert_eq!(
        call["candidate"]["result"],
        "Keyboard shortcuts for beginners"
    );
    assert_eq!(call["candidate"]["trace"], json!(["title"]));
    assert_eq!(call["candidate"]["counts"]["model"], 1);
    let direct = studio
        .post(
            "experiments",
            json!({"scope":"prompt","inputs":{"topic":"Colors","audience":"artists"}}),
        )
        .await;
    assert_eq!(direct["candidate"]["result"], "Colors for artists");
    assert_eq!(
        direct["candidate"]["calls"][0]["reads"],
        json!([
            {"source":"input.topic","value":"Colors"},{"source":"input.audience","value":"artists"},
        ])
    );
    let direct_plan = studio
        .post(
            "replays:plan",
            json!({
                "scope":"prompt","inputs":{"topic":"Colors","audience":"artists"},
            }),
        )
        .await;
    let expected = &direct_plan["plan_digest"];
    let confirmed = studio
        .post(
            "experiments",
            json!({
                "scope":"prompt","inputs":{"topic":"Colors","audience":"artists"},
                "expected_plan_digest":expected,
            }),
        )
        .await;
    assert_eq!(confirmed["plan"]["plan_digest"], *expected);
    studio
        .rejected(
            "experiments",
            json!({
                "scope":"prompt","inputs":{"topic":"Colors","audience":"designers"},
                "expected_plan_digest":expected,
            }),
            "STALE_PLAN",
        )
        .await;

    let omit = studio
        .post(
            "experiments",
            json!({"scope":"prompt","include_audience":false,"compare":true}),
        )
        .await;
    assert_eq!(
        omit["candidate"]["calls"][0]["request"]["messages"][0],
        omit["baseline"]["calls"][0]["request"]["messages"][0]
    );
    assert_eq!(
        omit["candidate"]["result"],
        "A practical introduction to keyboard shortcuts"
    );
    assert_eq!(
        omit["candidate"]["calls"][0]["reads"],
        json!([
            {"source":"recorded.input.topic","value":"Keyboard shortcuts"},
        ])
    );

    studio
        .rejected(
            "replays:plan",
            json!({"scope":"call","include_audience":false}),
            "REBUILD_REQUIRED",
        )
        .await;
    assert_eq!(studio.get("channel").await, channel);
}

#[tokio::test]
async fn native_boundaries_trace_revisits_and_skips() {
    let studio = Studio::new();
    let pair = studio
        .post("experiments", json!({"scope":"workflow","compare":true}))
        .await;
    assert_eq!(pair["candidate"]["result"]["characters"], 32);
    assert_eq!(pair["baseline"]["result"]["characters"], 60);
    assert_eq!(pair["candidate"]["result"]["layout"], "single line");
    assert_eq!(pair["baseline"]["result"]["layout"], "wrap");
    assert_eq!(
        pair["candidate"]["calls"][0]["request"],
        pair["baseline"]["calls"][0]["request"]
    );
    assert_ne!(pair["candidate"]["run_id"], pair["baseline"]["run_id"]);
    assert_eq!(pair["first_divergence"], "title");
    let node = studio.post("experiments", json!({"scope":"node"})).await;
    assert_eq!(
        node["candidate"]["result"],
        "Keyboard shortcuts for beginners"
    );
    assert_eq!(node["candidate"]["trace"], json!(["title"]));
    let branch = studio.post("experiments", json!({"scope":"branch"})).await;
    assert_eq!(branch["candidate"]["result"]["characters"], 32);
    assert_eq!(branch["candidate"]["trace"], json!(["title", "layout"]));
    let revisit = studio.post("experiments",json!({"scope":"workflow","entry":{"brief":"Colors: Tips","audience":"artists","title_visits":3}})).await;
    assert_eq!(revisit["candidate"]["counts"]["model"], 4);
    assert_eq!(revisit["candidate"]["visits"], 3);
    for call in revisit["candidate"]["calls"]
        .as_array()
        .unwrap()
        .iter()
        .skip(1)
    {
        assert_eq!(call["response"], "Colors for artists");
    }
    let skipped = studio.post("experiments",json!({"scope":"workflow","entry":{"brief":"Colors","audience":"artists","skip_title":true}})).await;
    assert_eq!(skipped["candidate"]["status"], "target_not_reached");
    assert_eq!(skipped["candidate"]["visited"], false);
    assert_eq!(skipped["candidate"]["trace"], json!(["outline"]));
    let run_id = pair["candidate"]["run_id"].as_str().unwrap();
    assert_eq!(
        studio.get(&format!("runs/{run_id}/calls")).await,
        pair["candidate"]["calls"]
    );
}

#[tokio::test]
async fn workflow_visit_binds_approval_and_preserves_saved_recipe_identity() {
    let studio = Studio::new();
    let mut input = json!({
        "scope":"workflow","compare":true,"target_visit":2,"include_audience":false,
        "entry":{"brief":"Colors: Tips","audience":"artists","title_visits":3},
    });
    let plan = studio.post("replays:plan", input.clone()).await;
    assert_eq!(plan["inferences"], 8);
    assert_eq!(plan["max_attempts"], 8);
    assert_eq!(plan["target_visit"], 2);
    input["expected_plan_digest"] = plan["plan_digest"].clone();
    let mut stale = input.clone();
    stale["target_visit"] = json!(3);
    studio.rejected("experiments", stale, "STALE_PLAN").await;
    let report = studio.post("experiments", input.clone()).await;
    let candidate = &report["candidate"];
    let baseline = &report["baseline"];
    assert_eq!(candidate["result"], baseline["result"]);
    assert_eq!(report["first_divergence"], "title");
    for arm in [candidate, baseline] {
        assert_eq!(arm["target_attempts"], 1);
        assert_eq!(arm["visits"], 1);
        assert_eq!(arm["calls"][2]["visit"], 2);
        assert_eq!(arm["calls"][2]["turn"], 3);
        assert_eq!(arm["calls"][2]["attempt"], 1);
    }
    for index in [0, 1, 3] {
        assert_eq!(candidate["calls"][index]["targeted"], false);
        assert_eq!(
            candidate["calls"][index]["request_hash"],
            baseline["calls"][index]["request_hash"]
        );
        assert_eq!(candidate["calls"][index]["release"], baseline["release"]);
    }
    assert_eq!(candidate["calls"][2]["targeted"], true);
    assert_eq!(candidate["calls"][2]["release"], candidate["effective"]);
    assert_ne!(
        candidate["calls"][2]["request_hash"],
        baseline["calls"][2]["request_hash"]
    );

    let reopened = Studio {
        _temp: studio._temp,
        app: router(Service::open(studio.config.clone()).unwrap()),
        config: studio.config,
    };
    for index in [1, 2] {
        let call = &candidate["calls"][index];
        let reused = reopened.post("experiments", json!({
            "scope":"prompt","invocation_id":call["id"],"compare":true,"instruction":"Write a question.",
        })).await;
        assert_eq!(
            reused["baseline"]["calls"][0]["request_hash"],
            call["request_hash"]
        );
        assert_eq!(reused["baseline"]["release"], call["release"]);
        assert_eq!(reused["baseline"]["result"], call["response"]);
        assert_eq!(reused["candidate"]["counts"]["model"], 1);
    }
    let mut absent = input.clone();
    absent
        .as_object_mut()
        .unwrap()
        .remove("expected_plan_digest");
    absent["target_visit"] = json!(4);
    let absent = reopened.post("experiments", absent).await;
    assert_eq!(absent["candidate"]["status"], "target_not_reached");
    assert_eq!(absent["candidate"]["visits"], 0);
    assert_eq!(absent["candidate"]["target_attempts"], 0);
    assert_eq!(absent["candidate"]["result"], baseline["result"]);
    assert_eq!(absent["first_divergence"], Value::Null);
    for invalid in [
        json!(0),
        json!(9),
        json!(true),
        json!(1.5),
        json!({"visit":2}),
    ] {
        reopened
            .rejected(
                "replays:plan",
                json!({"scope":"workflow","target_visit":invalid}),
                "INVALID_INPUT",
            )
            .await;
    }
    reopened
        .rejected(
            "replays:plan",
            json!({"scope":"prompt","target_visit":1}),
            "INVALID_INPUT",
        )
        .await;
}

#[cfg(unix)]
#[tokio::test]
async fn worker_retries_are_scoped_and_inconsistent_evidence_is_rejected() {
    use std::{fs, os::unix::fs::PermissionsExt};

    let mut studio = Studio::new();
    let program = studio._temp.path().join("slides-test-worker.py");
    let source = format!("#!{}\n", studio.config.worker.executable.display())
        + r#"
import asyncio
import json
import sys
from contextplay.render import scripted
from contextplay.worker import Job, RetryablePreDispatchError, execute

failed = False

def provider(step, request):
    global failed
    if step == "title" and request["messages"][0]["content"] == "Write a short title." and not failed:
        failed = True
        raise RetryablePreDispatchError
    return scripted(step, request)

job = Job.model_validate_json(sys.stdin.buffer.read())
output = asyncio.run(execute(job, provider))
print(json.dumps(output))
"#;
    fs::write(&program, &source).unwrap();
    fs::set_permissions(&program, fs::Permissions::from_mode(0o755)).unwrap();
    studio.config.worker.executable = program.clone();
    studio.config.worker.slides_max_attempts = 2;
    studio.app = router(Service::open(studio.config.clone()).unwrap());
    let input = json!({
        "scope":"workflow","target_visit":2,"compare":true,
        "entry":{"brief":"Colors","audience":"artists","title_visits":2},
    });
    let report = studio.post("experiments", input.clone()).await;
    assert_eq!(report["plan"]["inferences"], 6);
    assert_eq!(report["plan"]["max_attempts"], 12);
    assert_eq!(report["baseline"]["target_attempts"], 1);
    let arm = &report["candidate"];
    let calls = &arm["calls"];
    assert_eq!(arm["counts"]["model"], 3);
    assert_eq!(arm["visits"], 1);
    assert_eq!(arm["target_attempts"], 2);
    assert_eq!(arm["result"]["title"], "Colors for artists");
    assert_eq!(calls[2]["status"], "error");
    assert_eq!(calls[2]["dispatch"], "not_dispatched");
    assert_eq!(calls[2]["visit"], calls[3]["visit"]);
    assert_eq!(calls[2]["turn"], calls[3]["turn"]);
    assert_eq!(calls[2]["request_hash"], calls[3]["request_hash"]);
    assert_eq!(calls[2]["parents"], calls[3]["parents"]);
    assert_eq!(calls[2]["attempt"], 1);
    assert_eq!(calls[3]["attempt"], 2);
    let run_id = arm["run_id"].as_str().unwrap();
    assert_eq!(studio.get(&format!("runs/{run_id}/calls")).await, *calls);
    let filtered = studio
        .get(&format!(
            "runs/{run_id}/calls?path=slides%2Ftitle&visit=2&attempt=2"
        ))
        .await;
    assert_eq!(filtered, json!([calls[3]]));
    let invocation_id = &calls[2]["id"];
    studio
        .rejected(
            "experiments",
            json!({"scope":"prompt","invocation_id":invocation_id}),
            "INCOMPLETE_SNAPSHOT",
        )
        .await;
    studio
        .rejected(
            "cases",
            json!({"dataset_id":"titles-dev","invocation_id":invocation_id}),
            "INCOMPLETE_SNAPSHOT",
        )
        .await;
    let saved = studio
        .get(&format!("invocations/{}", invocation_id.as_str().unwrap()))
        .await;
    assert_eq!(saved, calls[2]);

    fs::write(
        &program,
        source.replace(
            "print(json.dumps(output))",
            "output['calls'][2]['visit'] = 1\nprint(json.dumps(output))",
        ),
    )
    .unwrap();
    let before = studio.get("workspace").await;
    let (status, rejected) = request(&studio.app, "experiments", Some(input)).await;
    assert_eq!(status, StatusCode::INTERNAL_SERVER_ERROR);
    assert_eq!(rejected["code"], "WORKER_ERROR");
    let after = studio.get("workspace").await;
    assert_eq!(before["experiments"], after["experiments"]);
    assert_eq!(before["invocations"], after["invocations"]);
    assert_eq!(before["channel"], after["channel"]);
}

#[tokio::test]
async fn capture_idempotency_fidelity_and_reconstruction() {
    let studio = Studio::new();
    let mut captured = studio.get("invocations/demo-title").await;
    let record = captured.as_object_mut().unwrap();
    for key in ["id", "pin", "entry", "reads", "parents", "fixture_policy"] {
        record.remove(key);
    }
    captured["boundary"] = json!("client_request");
    captured["inputs"]["topic"] = json!("Different");
    let event = json!({"events":[{"id":"mismatch","invocation":captured}]});
    assert_eq!(
        studio.post("events:batch", event.clone()).await["accepted"],
        1
    );
    assert_eq!(studio.post("events:batch", event).await["duplicate"], 1);
    studio
        .rejected(
            "replays:plan",
            json!({"scope":"prompt","invocation_id":"mismatch"}),
            "RECONSTRUCTION_MISMATCH",
        )
        .await;
    let mut metadata = json!({"run_id":"observe","path":"slides/title","step":"title","turn":1,"attempt":1,
        "status":"complete","fidelity":"metadata","release":""});
    studio
        .post(
            "events:batch",
            json!({"events":[{"id":"meta","invocation":metadata}]}),
        )
        .await;
    metadata["turn"] = json!(2);
    studio
        .rejected(
            "events:batch",
            json!({"events":[{"id":"meta","invocation":metadata}]}),
            "EVENT_CONFLICT",
        )
        .await;
    let inspect = studio
        .post(
            "experiments",
            json!({"scope":"inspect","invocation_id":"meta"}),
        )
        .await;
    assert_eq!(inspect["candidate"]["status"], "recorded");
    assert_eq!(inspect["candidate"]["counts"]["model"], 0);
    studio
        .rejected(
            "experiments",
            json!({"scope":"prompt","invocation_id":"meta"}),
            "INCOMPLETE_SNAPSHOT",
        )
        .await;
    studio
        .rejected(
            "experiments",
            json!({"scope":"everything"}),
            "UNSUPPORTED_SCOPE",
        )
        .await;
    studio
        .rejected(
            "experiments",
            json!({"scope":"prompt","target":"wrong"}),
            "UNKNOWN_BINDING",
        )
        .await;
}

#[tokio::test]
async fn bounded_grid_and_atomic_release_pins_survive_restart() {
    let studio = Studio::new();
    let channel = studio.get("channel").await;
    let sealed = studio
        .post("versions", json!({"include_audience":false}))
        .await;
    studio
        .rejected(
            "channels/production/transitions",
            json!({"action":"promote","revision":sealed["revision"],"expected_generation":1}),
            "HOLDOUT_FAILED",
        )
        .await;
    let draft = studio.post("drafts", json!({})).await;
    let version = studio
        .post("versions", json!({"draft_id":draft["id"]}))
        .await;
    let evaluation = studio
        .post("evaluations", json!({"revision":version["revision"]}))
        .await;
    assert_eq!(evaluation["passed"], 3);
    let promote = json!({"action":"promote","revision":version["revision"],"evidence_id":evaluation["id"],"expected_generation":1});
    let (first, second) = tokio::join!(
        request(
            &studio.app,
            "channels/production/transitions",
            Some(promote.clone())
        ),
        request(
            &studio.app,
            "channels/production/transitions",
            Some(promote)
        ),
    );
    assert_eq!(
        [first.0, second.0]
            .iter()
            .filter(|code| **code == StatusCode::OK)
            .count(),
        1
    );
    assert_eq!(
        [first.0, second.0]
            .iter()
            .filter(|code| **code == StatusCode::CONFLICT)
            .count(),
        1
    );
    let rollback = studio
        .post(
            "channels/production/transitions",
            json!({"action":"rollback","expected_generation":2}),
        )
        .await;
    assert_eq!(rollback["revision"], channel["revision"]);
    assert_eq!(rollback["generation"], 3);
    studio.rejected("channels/production/transitions",json!({"action":"promote","revision":version["revision"],"evidence_id":evaluation["id"],"expected_generation":3}),"HOLDOUT_FAILED").await;
    let reopened = Service::open(studio.config.clone()).unwrap();
    assert_eq!(reopened.channel().unwrap(), rollback);
    assert_eq!(studio.get("audit").await.as_array().unwrap().len(), 3);

    studio
        .rejected(
            "search",
            json!({"dataset_id":"titles-holdout"}),
            "POLICY_DENIED",
        )
        .await;
    let search = studio.post("search", json!({})).await;
    assert_eq!(search["trials"].as_array().unwrap().len(), 4);
    assert_eq!(search["winner"]["revision"], version["revision"]);
    assert_eq!(search["winner"]["passed"], 3);
    let case = studio.post("cases",json!({"dataset_id":"titles-dev","invocation_id":"demo-title","label":"Keyboard shortcuts for beginners"})).await;
    assert_eq!(case["dataset_version"], 2);
    assert_eq!(
        studio.get("datasets/titles-dev@1").await["cases"]
            .as_array()
            .unwrap()
            .len(),
        3
    );
    assert_eq!(
        studio.get("datasets/titles-dev").await["cases"]
            .as_array()
            .unwrap()
            .len(),
        4
    );
}

#[tokio::test]
async fn either_scope_can_be_first_without_a_seed_or_a_prior_trace() {
    for workflow_first in [true, false] {
        let temp = tempfile::tempdir().unwrap();
        let mut config = Config::load(Path::new("config.yaml")).unwrap();
        config.database = temp.path().join("empty.sqlite3");
        config.seed_demo_invocation = false;
        let app = router(Service::open(config.clone()).unwrap());
        let studio = Studio {
            _temp: temp,
            config,
            app,
        };
        let before = studio.get("workspace").await;
        assert_eq!(before["invocations"], json!([]));
        assert!(before["invocation"].is_null());
        let draft = studio
            .post("drafts", json!({"instruction":"Write a short title."}))
            .await;
        let direct = json!({"scope":"prompt","draft_id":draft["id"],"inputs":{"topic":"Colors","audience":"artists"}});
        let full = json!({"scope":"workflow","draft_id":draft["id"],"entry":{"brief":"Colors: contrasts","audience":"artists"}});
        studio
            .rejected(
                "experiments",
                json!({"scope":"prompt","draft_id":draft["id"]}),
                "FIXTURE_MISS",
            )
            .await;
        let (prompt, workflow) = if workflow_first {
            let report = studio.post("experiments", full).await;
            (studio.post("experiments", direct).await, report)
        } else {
            (
                studio.post("experiments", direct).await,
                studio.post("experiments", full).await,
            )
        };
        assert_eq!(prompt["candidate"]["trace"], json!(["title"]));
        assert_eq!(
            workflow["candidate"]["trace"],
            json!(["outline", "title", "layout"])
        );
        assert_eq!(prompt["candidate"]["result"], "Colors for artists");
        assert_eq!(
            workflow["candidate"]["result"]["title"],
            prompt["candidate"]["result"]
        );
        assert_eq!(
            prompt["candidate"]["calls"][0]["request"],
            workflow["candidate"]["calls"][1]["request"]
        );
        for (report, count) in [(&prompt, 1), (&workflow, 2)] {
            assert!(report.get("baseline").is_none());
            assert_eq!(report["candidate"]["effective"], draft["revision"]);
            assert_eq!(
                report["candidate"]["counts"],
                json!({"model":count,"fixture_read":0,"tool":0,"write":0})
            );
        }
        let app = router(Service::open(studio.config.clone()).unwrap());
        let (status, after) = request(&app, "workspace", None).await;
        assert_eq!(status, StatusCode::OK);
        assert!(after["invocation"].is_null());
        assert_eq!(after["invocations"].as_array().unwrap().len(), 3);
        assert_eq!(after["channel"], before["channel"]);
        assert_eq!(after["audit"], before["audit"]);
    }
}

#[tokio::test]
async fn worker_timeout_preserves_draft_and_allows_prompt_without_partial_publication() {
    let temp = tempfile::tempdir().unwrap();
    let mut config = Config::load(Path::new("config.yaml")).unwrap();
    config.database = temp.path().join("timeout.sqlite3");
    config.worker.timeout_ms = 1;
    config.seed_demo_invocation = false;
    let app = router(Service::open(config.clone()).unwrap());
    let studio = Studio {
        _temp: temp,
        config,
        app,
    };
    let original = studio.get("channel").await;
    let draft = studio
        .post("drafts", json!({"instruction":"Write a short title."}))
        .await;
    studio
        .rejected(
            "experiments",
            json!({"scope":"workflow","draft_id":draft["id"]}),
            "BUDGET_EXCEEDED",
        )
        .await;
    let after = studio.get("workspace").await;
    assert_eq!(after["experiments"], json!([]));
    assert_eq!(after["invocations"], json!([]));
    let recovered = studio
        .post(
            "experiments",
            json!({"scope":"prompt","draft_id":draft["id"],
        "inputs":{"topic":"Colors","audience":"artists"}}),
        )
        .await;
    assert_eq!(recovered["candidate"]["result"], "Colors for artists");
    assert_eq!(recovered["candidate"]["counts"]["model"], 1);
    assert_eq!(studio.get("channel").await, original);
}

#[test]
fn plan_lifetime_must_be_bounded() {
    let mut settings = Config::load(Path::new("config.yaml")).unwrap();
    for (ttl, valid) in [(0, false), (1, true), (86_400, true), (86_401, false)] {
        settings.platform.plan_ttl_seconds = ttl;
        assert_eq!(settings.validate().is_ok(), valid);
    }
}

#[test]
fn slides_attempt_ceiling_must_be_bounded() {
    let mut settings = Config::load(Path::new("config.yaml")).unwrap();
    for (limit, valid) in [(0, false), (1, true), (3, true), (4, false)] {
        settings.worker.slides_max_attempts = limit;
        assert_eq!(settings.validate().is_ok(), valid);
    }
}

#[test]
fn kit_plan_capacity_is_a_configuration_error() {
    let mut settings = Config::load(Path::new("config.yaml")).unwrap();
    for (limit, valid) in [(0, false), (1, true), (4096, true), (4097, false)] {
        settings.platform.kit_max_plans = limit;
        match settings.validate() {
            Ok(()) => assert!(valid),
            Err(error) => assert!(!valid && error.code == "CONFIG_ERROR"),
        }
    }
}

#[tokio::test]
async fn misspelled_evaluation_fields_never_consume_holdout_evidence() {
    let studio = Studio::new();
    for input in [
        json!({"datset_id":"titles-dev"}),
        json!({"dataset_id":"titles-dev","revison":"0"}),
    ] {
        studio.rejected("evaluations", input, "INVALID_INPUT").await;
    }
    assert_eq!(studio.get("evaluations").await, json!([]));
    let input = json!({"dataset_id":"titles-dev","compare":true,"instruction":"Write a short title.",
        "include_audience":false,"target":"slides/title#title.instruction"});
    let report = studio.post("evaluations", input).await;
    assert_eq!(report["dataset_id"], "titles-dev");
    assert_eq!(
        report["bundle"]["title"],
        json!({"instruction":"Write a short title.","include_audience":false})
    );
    assert!(report["baseline_passed"].is_u64());
}

#[tokio::test]
async fn plans_and_execution_share_the_worker_input_limit() {
    let studio = Studio::new();
    // Each control character needs six bytes in the JSON sent to the worker.
    let brief = format!("Tips:{}", "\u{1}".repeat(500));
    let mut limits = Vec::new();
    for compare in [false, true] {
        let input = |audience| {
            json!({"scope":"workflow","compare":compare,"instruction":"Write a short title.",
                "entry":{"brief":brief,"audience":format!("{}{}", "\u{1}".repeat(62), "a".repeat(audience))}})
        };
        let mut limit = 0;
        while limit < 100
            && request(&studio.app, "replays:plan", Some(input(limit + 1)))
                .await
                .0
                == StatusCode::OK
        {
            limit += 1;
        }
        assert!((1..100).contains(&limit), "{limit}");
        for path in ["replays:plan", "experiments"] {
            studio.post(path, input(limit)).await;
            studio
                .rejected(path, input(limit + 1), "INVALID_INPUT")
                .await;
        }
        limits.push(limit);
    }
    // The baseline instruction is six bytes longer and only a comparison sends it as an arm.
    assert_eq!(limits[0], limits[1] + 6);
}

#[test]
fn unknown_configuration_keys_are_rejected() {
    let source = std::fs::read_to_string("config.yaml").unwrap();
    let temp = tempfile::tempdir().unwrap();
    let path = temp.path().join("config.yaml");
    let load = |text: &str| {
        std::fs::write(&path, text).unwrap();
        Config::load(&path)
    };
    assert!(load(&source).is_ok());
    let typo = source.replace("seed_demo_invocation: true", "seed_demo_invocations: false");
    assert_ne!(typo, source);
    let error = load(&typo).unwrap_err();
    assert_eq!(error.code, "CONFIG_ERROR");
    assert!(
        error.message.contains("seed_demo_invocations"),
        "{}",
        error.message
    );
}

//! Public platform contracts exercised with SQLite and the offline Python worker.

use axum::{
    Router,
    body::{Body, to_bytes},
    http::{Request, StatusCode},
};
use contextplay::{Config, Service, StudyJournal, dispatch_platform, router};
use serde_json::{Value, json};
use std::{collections::BTreeMap, path::Path, sync::Arc};
use tempfile::TempDir;
use tower::ServiceExt;
use uuid::Uuid;

struct Platform {
    _directory: TempDir,
    config: Config,
    app: Router,
}

impl Platform {
    fn new() -> Self {
        Self::with_config(|_| {})
    }

    fn with_config(configure: impl FnOnce(&mut Config)) -> Self {
        let directory = tempfile::tempdir().unwrap();
        let mut config = Config::load(Path::new("config.yaml")).unwrap();
        config.database = directory.path().join("platform.sqlite3");
        configure(&mut config);
        let app = router(Service::open(config.clone()).unwrap());
        Self {
            _directory: directory,
            config,
            app,
        }
    }

    async fn get(&self, path: &str) -> Value {
        let (status, body) = self.request(path, None, None).await;
        assert_eq!(status, StatusCode::OK, "{body}");
        body
    }

    async fn post(&self, path: &str, body: Value) -> Value {
        let request_id = Uuid::new_v4().to_string();
        let (status, body) = self.request(path, Some(body), Some(&request_id)).await;
        assert_eq!(status, StatusCode::OK, "{body}");
        body
    }

    async fn rejected(&self, path: &str, body: Value, code: &str) {
        let request_id = Uuid::new_v4().to_string();
        let (status, body) = self.request(path, Some(body), Some(&request_id)).await;
        assert!(status.is_client_error(), "{status}: {body}");
        assert_eq!(body["code"], code, "{body}");
    }

    async fn request(
        &self,
        path: &str,
        body: Option<Value>,
        key: Option<&str>,
    ) -> (StatusCode, Value) {
        request(&self.app, path, body, key).await
    }
}

async fn request(
    app: &Router,
    path: &str,
    body: Option<Value>,
    key: Option<&str>,
) -> (StatusCode, Value) {
    let mut request = Request::builder().uri(format!("/v1/projects/studio/platform/{path}"));
    let body = if let Some(body) = body {
        request = request
            .method("POST")
            .header("content-type", "application/json");
        if let Some(key) = key {
            request = request.header("idempotency-key", key);
        }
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
    let raw = to_bytes(response.into_body(), 16 * 1024 * 1024)
        .await
        .unwrap();
    (status, serde_json::from_slice(&raw).unwrap())
}

fn as_str(value: &Value) -> &str {
    value.as_str().expect("expected resource ID")
}

#[tokio::test]
async fn graph_scopes_keep_the_original_plan_and_require_trusted_boundaries() {
    let platform = Platform::new();
    let workflow = platform.get("workflows/research").await;
    let base = &workflow["default_version"];
    assert_eq!(workflow["discovery"]["agents"].as_array().unwrap().len(), 5);
    assert_eq!(
        workflow["discovery"]["workflow_digest"]
            .as_str()
            .unwrap()
            .len(),
        64
    );
    let source = platform
        .post(
            "workflows/research/plans",
            json!({"candidate":base,"scope":"workflow","input":{"query":"battery storage"}}),
        )
        .await;
    assert_eq!(source["estimated_calls"], 8);
    let prior = platform
        .post("workflows/research/runs", json!({"plan":source["id"]}))
        .await;
    assert_eq!(prior["candidate"]["counts"]["model"], 8);
    assert_eq!(prior["candidate"]["counts"]["write"], 0);
    assert_eq!(prior["candidate"]["effects"].as_array().unwrap().len(), 1);

    let edited = platform
        .post(
            "workflows/research/versions",
            json!({"context":{
        "analysis":{"analyze":{"system_prompt":"Assess evidence and give a concise rationale."}}
    },"branch":"main","expected_generation":1}),
        )
        .await;
    assert_eq!(edited["branch"]["generation"], 2);
    assert_ne!(edited["id"], *base);
    platform
        .rejected(
            "workflows/research/versions",
            json!({"context":{},"branch":"main","expected_generation":1}),
            "STALE_GENERATION",
        )
        .await;

    let scope = json!({"candidate":edited["id"],"baseline":base,"scope":"prompt","target":"analysis","call":"analyze",
        "input":{"query":"battery storage"},"max_calls":2});
    platform
        .rejected(
            "workflows/research/plans",
            scope.clone(),
            "BOUNDARY_REQUIRED",
        )
        .await;
    let mut with_boundary = scope.clone();
    with_boundary["boundary_run"] = prior["id"].clone();
    let plan = platform
        .post("workflows/research/plans", with_boundary.clone())
        .await;
    assert_eq!(plan["estimated_calls"], 2);
    assert_eq!(plan["diff"][0]["path"], "/analysis/analyze/system_prompt");
    assert_eq!(plan["diff"][0]["op"], "replace");
    let replay = platform
        .post("workflows/research/runs", json!({"plan":plan["id"]}))
        .await;
    assert_eq!(replay["status"], "completed");
    assert_eq!(replay["candidate"]["steps"], json!(["analysis"]));
    assert_eq!(replay["candidate"]["counts"]["model"], 1);
    assert_eq!(replay["baseline"]["counts"]["model"], 1);
    assert_eq!(replay["first_divergence"]["agent"], "analysis");
    assert!(replay["candidate"]["calls"][0]["request"].is_object());

    with_boundary["input"] = json!({"query":"different topic"});
    platform
        .rejected(
            "workflows/research/plans",
            with_boundary,
            "BOUNDARY_REQUIRED",
        )
        .await;

    for (scope, count) in [("agent", 2), ("downstream", 4), ("workflow", 8)] {
        let mut input = json!({"candidate":edited["id"],"scope":scope,"target":"analysis","call":"analyze","input":{"query":"battery storage"}});
        if scope != "workflow" {
            input["boundary_run"] = prior["id"].clone();
        }
        let plan = platform.post("workflows/research/plans", input).await;
        assert_eq!(plan["estimated_calls"], count);
        let run = platform
            .post("workflows/research/runs", json!({"plan":plan["id"]}))
            .await;
        assert_eq!(run["status"], "completed", "{run}");
        assert_eq!(run["candidate"]["counts"]["model"], count);
    }

    let direct = platform
        .post(
            "workflows/research/plans",
            json!({"candidate":base,"scope":"prompt","target":"research","call":"gather",
        "input":{"query":"new synthetic topic"}}),
        )
        .await;
    let direct = platform
        .post("workflows/research/runs", json!({"plan":direct["id"]}))
        .await;
    assert_eq!(direct["candidate"]["steps"], json!(["research"]));
    assert!(direct["baseline"].is_null());

    let reopened = router(Service::open(platform.config.clone()).unwrap());
    let (status, persisted) = request(
        &reopened,
        &format!("workflows/research/runs/{}", as_str(&replay["id"])),
        None,
        None,
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(persisted, replay);
}

async fn register(platform: &Platform) -> Value {
    platform.post("workflows",json!({"id":"formatting","name":"Formatting workflow","manifest":{
        "format":1,"id":"formatting","entry_schema":{"type":"object","properties":{"topic":{"type":"string"}},
            "required":["topic"],"additionalProperties":false},"output_agent":"formatter",
        "models":{"standard":{"provider":"offline","name":"offline-standard:1","style":"standard"},
            "compact":{"provider":"offline","name":"offline-compact:1","style":"compact"}},
        "agents":[{"id":"formatter","calls":[{"id":"write","context":{
            "system_prompt":"Format this response.","user_prompt":"default {{ entry.topic }}","model":{"id":"standard"}},
            "offline_output":{"answer":"{{ context.user_prompt }}","model":"{{ context.model }}"}}]}]
    }})).await
}

async fn dataset(platform: &Platform, name: &str, split: &str, topic: &str) -> Value {
    platform.post("workflows/formatting/datasets",json!({"name":name,"split":split,
        "cases":[{"id":name,"input":{"topic":topic},"checks":[{"path":"/answer","contains":"good"}]}]})).await
}

#[tokio::test]
async fn generic_matrix_release_generation_fencing_and_recovery() {
    let platform = Platform::new();
    let workflow = register(&platform).await;
    let base = &workflow["default_version"];
    assert_ne!(
        *base,
        platform.get("workflows/research").await["default_version"]
    );

    let dev = dataset(
        &platform,
        "development-label",
        "development",
        "synthetic dev",
    )
    .await;
    let selection = dataset(
        &platform,
        "selection-label",
        "selection",
        "synthetic selection",
    )
    .await;
    let holdout = dataset(&platform, "private-label", "holdout", "synthetic holdout").await;
    assert!(holdout.get("cases").is_none());
    let loaded = platform
        .get(&format!(
            "workflows/formatting/datasets/{}",
            as_str(&holdout["id"])
        ))
        .await;
    assert!(loaded.get("cases").is_none());
    platform
        .rejected(
            "workflows/formatting/datasets",
            json!({"name":"leak","split":"selection",
        "cases":[{"id":"fresh-id","input":{"topic":"synthetic holdout"}}]}),
            "INVALID_INPUT",
        )
        .await;

    let experiment_input = json!({
        "baseline":base,"dataset":dev["id"],"selection":selection["id"],"holdout":holdout["id"],
        "scope":"workflow","repeats":2,"max_calls":60,
        "dimensions":[
            {"path":"/formatter/write/user_prompt","values":["good {{ entry.topic }}","bad {{ entry.topic }}","{{ entry.missing }}"]},
            {"path":"/formatter/write/model","values":[{"id":"standard"},{"id":"compact"}]}
        ],
        "objectives":[{"metric":"quality","direction":"maximize","threshold":1.0},{"metric":"tokens","direction":"minimize"}]
    });
    let mut under_budget = experiment_input.clone();
    under_budget["max_calls"] = json!(4);
    platform
        .rejected(
            "workflows/formatting/experiments",
            under_budget,
            "BUDGET_EXCEEDED",
        )
        .await;
    let experiment = platform
        .post("workflows/formatting/experiments", experiment_input)
        .await;
    assert_eq!(experiment["estimated_calls"], 52);
    assert_eq!(experiment["variants"].as_array().unwrap().len(), 6);
    assert!(experiment["winner"].is_string(), "{experiment}");
    assert!(
        experiment["variants"]
            .as_array()
            .unwrap()
            .iter()
            .any(|variant| variant["selection"]["eligible"] == true)
    );
    assert_eq!(experiment["holdout"]["attempted_pairs"], 2);
    assert_eq!(experiment["holdout"]["trials"], json!([]));
    let stored = platform
        .get(&format!(
            "workflows/formatting/experiments/{}",
            as_str(&experiment["id"])
        ))
        .await;
    assert_eq!(
        stored["variants"][4]["trials"][0]["error"]["candidate"],
        "SOURCE_MISSING"
    );
    assert_eq!(stored["variants"][4]["failures"], 2);
    assert_eq!(experiment["evidence"]["claim"]["baseline"], *base);
    let winner = &experiment["winner_version"];
    assert_ne!(winner, base);
    let winner_version = platform
        .get(&format!("workflows/formatting/versions/{}", as_str(winner)))
        .await;
    assert!(winner_version["effective_context"]["formatter"]["write"]["system_prompt"].is_string());

    let approve = |environment| json!({"experiment":experiment["id"],"environment":environment,"decision":"approve"});
    // The authenticated team entry point independently enforces two-person review.
    let team_service = Service::open(platform.config.clone()).unwrap();
    let review_error = dispatch_platform(
        team_service,
        "POST",
        "workflows/formatting/reviews",
        approve("staging"),
        "local",
        "self-review",
        true,
    )
    .await
    .unwrap_err();
    assert_eq!(review_error.code, "POLICY_DENIED");

    let staging = platform
        .post("workflows/formatting/reviews", approve("staging"))
        .await;
    let production = platform
        .post("workflows/formatting/reviews", approve("production"))
        .await;
    let stage = json!({"environment":"staging","expected_generation":0,"action":"stage","review":staging["id"]});
    let deploy = |generation, action: &str, percent| {
        json!({"environment":"production","expected_generation":generation,
        "action":action,"review":production["id"],"percent":percent})
    };
    platform
        .rejected(
            "workflows/formatting/transitions",
            deploy(0, "canary", 10),
            "POLICY_DENIED",
        )
        .await;
    let staged = platform
        .post("workflows/formatting/transitions", stage)
        .await;
    assert_eq!(staged["version"], *winner);
    let canary = platform
        .post("workflows/formatting/transitions", deploy(0, "canary", 10))
        .await;
    assert_eq!(canary["version"], *base);
    assert_eq!(canary["canary"]["version"], *winner);

    let [_, (cohort, _)] = cohort_pins(&platform, 1).await;
    let sticky_input = json!({"environment":"production","cohort_key":cohort});
    let (first, second) = tokio::join!(
        platform.request(
            "workflows/formatting/transitions",
            Some(deploy(1, "canary", 30)),
            Some("compete-a")
        ),
        platform.request(
            "workflows/formatting/transitions",
            Some(deploy(1, "canary", 40)),
            Some("compete-b")
        )
    );
    let (win, loss) = if first.0 == StatusCode::OK {
        (first, second)
    } else {
        (second, first)
    };
    assert_eq!(win.1["generation"], 2);
    assert_eq!(loss.1["code"], "STALE_GENERATION");
    let expanded = platform
        .post("workflows/formatting/resolve", sticky_input.clone())
        .await;
    assert_eq!(expanded["canary"], true);

    let promoted = platform
        .post(
            "workflows/formatting/transitions",
            deploy(2, "promote", 100),
        )
        .await;
    assert_eq!(promoted["version"], *winner);
    let mismatched_baseline = platform
        .post("workflows/formatting/reviews", approve("production"))
        .await;
    platform
        .rejected(
            "workflows/formatting/transitions",
            json!({"environment":"production","expected_generation":3,
        "action":"promote","review":mismatched_baseline["id"]}),
            "POLICY_DENIED",
        )
        .await;
    let rolled_back = platform
        .post(
            "workflows/formatting/transitions",
            json!({"environment":"production","expected_generation":3,"action":"rollback"}),
        )
        .await;
    assert_eq!(rolled_back["generation"], 4);
    assert_eq!(rolled_back["version"], *base);
    platform
        .rejected(
            "workflows/formatting/transitions",
            deploy(0, "canary", 10),
            "STALE_GENERATION",
        )
        .await;
    let resolved = platform
        .post("workflows/formatting/resolve", sticky_input)
        .await;
    assert_eq!(resolved["version"], *base);
    let audit = platform.get("workflows/formatting/audit").await;
    assert_eq!(audit["items"].as_array().unwrap().len(), 5);
}

#[tokio::test]
async fn idempotency_receipts_and_failed_paired_arms_survive_restart() {
    let platform = Platform::new();
    let workflow = register(&platform).await;
    let base = &workflow["default_version"];
    let version = platform
        .post(
            "workflows/formatting/versions",
            json!({"context":{
                "formatter":{"write":{"output_schema":{"type":"integer"}}}
            }}),
        )
        .await;
    let select = json!({"scope":"workflow","input":{"topic":"example"},"baseline":base,"candidate":version["id"]});
    let plan = platform.post("workflows/formatting/plans", select).await;
    let submit = json!({"plan":plan["id"]});
    let (status, first) = platform
        .request(
            "workflows/formatting/runs",
            Some(submit.clone()),
            Some("test-paired"),
        )
        .await;
    assert_eq!(status, StatusCode::OK, "{first}");
    assert_eq!(first["status"], "failed");
    assert_eq!(first["baseline"]["status"], "success");
    assert_eq!(first["candidate"]["error"]["code"], "OUTPUT_SCHEMA");
    assert_eq!(first["call_count_complete"], false);

    let reopened = router(Service::open(platform.config.clone()).unwrap());
    let (status, retry) = request(
        &reopened,
        "workflows/formatting/runs",
        Some(submit),
        Some("test-paired"),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(retry, first);
    let (status, body) = request(
        &reopened,
        "workflows/formatting/runs",
        Some(json!({"plan":"different"})),
        Some("test-paired"),
    )
    .await;
    assert_eq!(status, StatusCode::CONFLICT);
    assert_eq!(body["code"], "CONFLICT");
    let (status, body) = request(
        &reopened,
        "workflows/formatting/runs",
        Some(json!({})),
        None,
    )
    .await;
    assert!(status.is_client_error());
    assert_eq!(body["code"], "KEY_REQUIRED");
}

async fn cohort_pins(platform: &Platform, generation: u64) -> [(String, Value); 2] {
    let mut groups = [None, None];
    // The smallest canary here is 10 percent, so leave ample keys to find one.
    for index in 0..1000 {
        let key = format!("cohort-{generation}-{index}");
        let pin = platform
            .post(
                "workflows/formatting/resolve",
                json!({"environment":"production","cohort_key":key}),
            )
            .await;
        assert_eq!(pin["generation"], generation);
        let group = usize::from(pin["canary"] == true);
        groups[group].get_or_insert((key, pin));
        if groups.iter().all(Option::is_some) {
            break;
        }
    }
    groups.map(|pin| pin.expect("a deterministic key for each cohort"))
}

fn sample(generation: u64, label: &str, pin: &(String, Value), bad: bool) -> Value {
    json!({"environment":"production","generation":generation,"pin_id":pin.1["pin_id"],
        "cohort_key":pin.0,"sample_id":label,
        "metrics":{"error":bad,"violation":false,"latency_ms":if bad { 90 } else { 5 },
            "cost_usd": if bad { 0.25 } else { 0.01 },"quality":if bad { 0.2 } else { 1.0 }}})
}

#[tokio::test]
async fn monitored_rollouts_gate_expansion_stop_and_revoke_inflight_pins() {
    let platform = Platform::with_config(|config| {
        config.platform.rollout.enabled = true;
        config.platform.rollout.min_samples = 1;
        config.platform.rollout.max_error_rate = 0.2;
        config.platform.rollout.max_latency_ratio = 2.0;
        config.platform.rollout.max_cost_ratio = 2.0;
        config.platform.rollout.min_quality = 0.8;
    });
    let workflow = register(&platform).await;
    let base = &workflow["default_version"];
    let dev = dataset(&platform, "canary-dev", "development", "dev topic").await;
    let holdout = dataset(&platform, "canary-holdout", "holdout", "fresh topic").await;
    let experiment = platform.post("workflows/formatting/experiments",json!({"baseline":base,"dataset":dev["id"],
        "scope":"workflow","holdout":holdout["id"],"dimensions":[{"path":"/formatter/write/user_prompt",
            "values":["good {{ entry.topic }}"]}]})).await;
    let version = &experiment["winner_version"];
    let approve =
        |env| json!({"experiment":experiment["id"],"environment":env,"decision":"approve"});
    let staging = platform
        .post("workflows/formatting/reviews", approve("staging"))
        .await;
    platform
        .post(
            "workflows/formatting/transitions",
            json!({"environment":"staging","expected_generation":0,
        "action":"stage","review":staging["id"]}),
        )
        .await;
    let production = platform
        .post("workflows/formatting/reviews", approve("production"))
        .await;
    let deploy = |review: &Value, generation: u64, action: &str, percent: u64| {
        json!({"environment":"production",
        "expected_generation":generation,"action":action,"review":review["id"],"percent":percent})
    };
    platform
        .rejected(
            "workflows/formatting/transitions",
            deploy(&production, 0, "promote", 100),
            "POLICY_DENIED",
        )
        .await;
    platform
        .post(
            "workflows/formatting/transitions",
            deploy(&production, 0, "canary", 50),
        )
        .await;
    let [control, canary] = cohort_pins(&platform, 1).await;
    assert_eq!(control.1["version"], *base);
    assert_eq!(canary.1["version"], *version);

    let mut forged = sample(1, "forged-cohort", &canary, false);
    forged["cohort_key"] = json!(control.0);
    platform
        .rejected("workflows/formatting/telemetry", forged, "POLICY_DENIED")
        .await;
    let trend = platform
        .post(
            "workflows/formatting/telemetry",
            sample(1, "control-1", &control, false),
        )
        .await;
    assert_eq!(trend["rollout"]["status"], "collecting");
    platform
        .rejected(
            "workflows/formatting/transitions",
            deploy(&production, 1, "canary", 70),
            "POLICY_DENIED",
        )
        .await;
    let trend = platform
        .post(
            "workflows/formatting/telemetry",
            sample(1, "canary-1", &canary, false),
        )
        .await;
    assert_eq!(trend["rollout"]["status"], "passing");
    platform
        .rejected(
            "workflows/formatting/telemetry",
            sample(1, "same-pin", &canary, false),
            "CONFLICT",
        )
        .await;

    let expanded = platform
        .post(
            "workflows/formatting/transitions",
            deploy(&production, 1, "canary", 70),
        )
        .await;
    assert_eq!(expanded["generation"], 2);
    platform
        .rejected(
            "workflows/formatting/telemetry",
            sample(1, "late", &canary, false),
            "STALE_GENERATION",
        )
        .await;
    let [control2, canary2] = cohort_pins(&platform, 2).await;
    platform
        .post(
            "workflows/formatting/telemetry",
            sample(2, "control-2", &control2, false),
        )
        .await;
    let stop = platform
        .post(
            "workflows/formatting/telemetry",
            sample(2, "candidate-regression", &canary2, true),
        )
        .await;
    assert_eq!(stop["stopped"], true);
    assert_eq!(stop["generation"], 3);
    assert_eq!(stop["state"]["version"], *base);
    assert_eq!(
        stop["rollout"]["reasons"],
        json!([
            "CANARY_ERROR_RATE",
            "CANARY_LATENCY",
            "CANARY_COST",
            "CANARY_QUALITY"
        ])
    );
    assert_eq!(
        platform
            .get("workflows/formatting/rollouts/production-2")
            .await["status"],
        "stopped"
    );
    let old_lease =
        json!({"environment":"production","pin_id":canary2.1["pin_id"],"cohort_key":canary2.0});
    assert_eq!(
        platform
            .post("workflows/formatting/resolve", old_lease.clone())
            .await["version"],
        *version
    );

    // A new decision is needed after an automatic rollback. Critical violations stop an
    // allocation immediately, even before the configured per-group minimum is reached.
    let production = platform
        .post("workflows/formatting/reviews", approve("production"))
        .await;
    platform
        .post(
            "workflows/formatting/transitions",
            deploy(&production, 3, "canary", 50),
        )
        .await;
    let [_, canary3] = cohort_pins(&platform, 4).await;
    let mut violation = sample(4, "candidate-violation", &canary3, false);
    violation["metrics"]["violation"] = json!(true);
    let stop = platform
        .post("workflows/formatting/telemetry", violation)
        .await;
    assert_eq!(
        stop["rollout"]["reasons"],
        json!(["CANARY_POLICY_VIOLATION"])
    );
    assert_eq!(stop["generation"], 5);

    let production = platform
        .post("workflows/formatting/reviews", approve("production"))
        .await;
    platform
        .post(
            "workflows/formatting/transitions",
            deploy(&production, 5, "canary", 50),
        )
        .await;
    let [control4, canary4] = cohort_pins(&platform, 6).await;
    platform
        .post(
            "workflows/formatting/telemetry",
            sample(6, "control-4", &control4, false),
        )
        .await;
    platform
        .post(
            "workflows/formatting/telemetry",
            sample(6, "canary-4", &canary4, false),
        )
        .await;
    let live = platform
        .post(
            "workflows/formatting/transitions",
            deploy(&production, 6, "promote", 100),
        )
        .await;
    assert_eq!(live["generation"], 7);
    assert_eq!(live["version"], *version);

    let stable_request = json!({"environment":"production","cohort_key":"consumer-a"});
    let (_, pin) = platform
        .request(
            "workflows/formatting/resolve",
            Some(stable_request.clone()),
            Some("cached-resolution"),
        )
        .await;
    assert_eq!(pin["version"], *version);
    let (_, verified) = platform
        .request(
            "workflows/formatting/resolve",
            Some(old_lease.clone()),
            Some("verified-once"),
        )
        .await;
    assert_eq!(verified["version"], *version);

    let revoked = platform
        .post(
            "workflows/formatting/revoke",
            json!({"environment":"production",
        "expected_generation":7,"version":version,"reason":"Remove incompatible candidate"}),
        )
        .await;
    assert_eq!(revoked["generation"], 8);
    assert_eq!(revoked["state"]["version"], *base);
    for (key, original) in [
        ("cached-resolution", stable_request),
        ("verified-once", old_lease),
    ] {
        let (_, blocked) = platform
            .request("workflows/formatting/resolve", Some(original), Some(key))
            .await;
        assert_eq!(blocked["code"], "VERSION_REVOKED");
    }
    assert_eq!(
        platform
            .post(
                "workflows/formatting/resolve",
                json!({"environment":"production"})
            )
            .await["version"],
        *base
    );

    let mut changed = platform.config.clone();
    changed.platform.rollout.min_quality = 0.65;
    let service = Service::open(changed).unwrap();
    let under_changed_policy = dispatch_platform(
        service,
        "POST",
        "workflows/formatting/reviews",
        approve("production"),
        "local",
        "changed-policy",
        false,
    )
    .await
    .unwrap_err();
    assert_eq!(under_changed_policy.code, "POLICY_DENIED");
    let mut changed = platform.config.clone();
    changed.worker.executable = "/bin/echo".into();
    let service = Service::open(changed).unwrap();
    let under_changed_worker = dispatch_platform(
        service,
        "POST",
        "workflows/formatting/reviews",
        approve("production"),
        "local",
        "changed-worker",
        false,
    )
    .await
    .unwrap_err();
    assert_eq!(under_changed_worker.code, "POLICY_DENIED");
}

#[tokio::test]
async fn superseded_reviews_freeze_new_staging_and_canary_pins() {
    for env in ["production", "staging"] {
        let platform = Platform::new();
        let workflow = register(&platform).await;
        let base = &workflow["default_version"];
        let dev = dataset(&platform, "dev", "development", "dev topic").await;
        let holdout = dataset(&platform, "unseen", "holdout", "fresh topic").await;
        let experiment = platform.post("workflows/formatting/experiments",json!({"baseline":base,"dataset":dev["id"],
            "scope":"workflow","holdout":holdout["id"],"dimensions":[{"path":"/formatter/write/user_prompt",
                "values":["good {{ entry.topic }}"]}]})).await;
        let decision = |dest, decision| json!({"experiment":experiment["id"],"environment":dest,"decision":decision});
        let mut promotion = Value::Null;
        for (dest, action) in [("staging", "stage"), ("production", "canary")] {
            let review = platform
                .post("workflows/formatting/reviews", decision(dest, "approve"))
                .await;
            let change = json!({"environment":dest,"expected_generation":0,"action":action,"percent":50,"review":review["id"]});
            platform
                .post("workflows/formatting/transitions", change)
                .await;
            promotion = json!({"environment":dest,"expected_generation":1,"action":"promote","review":review["id"]});
        }
        let [_, (cohort, pin)] = cohort_pins(&platform, 1).await;
        platform
            .post("workflows/formatting/reviews", decision(env, "reject"))
            .await;
        if env == "staging" {
            platform
                .rejected(
                    "workflows/formatting/resolve",
                    json!({"environment":"staging"}),
                    "POLICY_DENIED",
                )
                .await;
        }
        let next = platform
            .post(
                "workflows/formatting/resolve",
                json!({"environment":"production","cohort_key":cohort}),
            )
            .await;
        assert_eq!(next["version"], *base);
        platform
            .rejected(
                "workflows/formatting/transitions",
                promotion,
                "POLICY_DENIED",
            )
            .await;
        // Ordinary review decisions leave an existing run pinned until lease expiry.
        let active = platform
            .post(
                "workflows/formatting/resolve",
                json!({"environment":"production","cohort_key":cohort,"pin_id":pin["pin_id"]}),
            )
            .await;
        assert_eq!(active["version"], pin["version"]);
        if env == "staging" {
            let fresh = platform
                .post("workflows/formatting/reviews", decision(env, "approve"))
                .await;
            let staged = platform.post("workflows/formatting/transitions",json!({"environment":env,"expected_generation":1,"action":"stage","review":fresh["id"]})).await;
            assert_eq!(staged["previous"], *base);
            assert_eq!(staged["generation"], 2);
            let restored = platform
                .post("workflows/formatting/resolve", json!({"environment":env}))
                .await;
            assert_eq!(restored["version"], pin["version"]);
        }
    }
}

#[tokio::test]
async fn plan_checks_worker_and_budget_before_invocation() {
    let platform = Platform::new();
    let wf = register(&platform).await;
    let plan = platform
        .post(
            "workflows/formatting/plans",
            json!({
                "candidate":wf["default_version"],"input":{"topic":"fresh topic"},
                "scope":"workflow","max_calls":4
            }),
        )
        .await;
    for (limit, code) in [(1, "BUDGET_EXCEEDED"), (4, "STALE_PLAN")] {
        let mut cfg = platform.config.clone();
        cfg.worker.executable = "/usr/bin/false".into();
        cfg.worker.max_inferences = limit;
        let error = dispatch_platform(
            Service::open(cfg).unwrap(),
            "POST",
            "workflows/formatting/runs",
            json!({"plan":plan["id"]}),
            "local",
            "recheck",
            false,
        )
        .await
        .unwrap_err();
        assert_eq!(error.code, code);
    }
}

#[tokio::test]
async fn studies_require_the_edited_call_to_be_in_scope() {
    let platform = Platform::new();
    let base = platform.get("workflows/research").await["default_version"].clone();
    let dataset = platform.post("workflows/research/datasets", json!({
        "name":"scoped-study", "split":"development",
        "cases":[{"id":"battery","input":{"query":"battery storage"},"checks":[{"path":"","exists":true}]}]
    })).await;
    let request = |scope: &str, target: &str, path: &str| {
        json!({
            "dataset":dataset["id"],"baseline":base,"scope":scope,"target":target,
            "dimensions":[{"path":path,"values":["State the observed evidence."]}]
        })
    };
    for input in [
        request("prompt", "research", "/analysis/analyze/system_prompt"),
        request("prompt", "research", "/research/synthesize/system_prompt"),
        request("agent", "research", "/analysis/analyze/system_prompt"),
        request(
            "downstream",
            "analysis",
            "/source_review/review/system_prompt",
        ),
    ] {
        platform
            .rejected("workflows/research/optimize", input, "INVALID_INPUT")
            .await;
    }
    assert_eq!(
        platform.get("workflows/research/experiments").await["items"],
        json!([])
    );
    let valid = platform
        .post(
            "workflows/research/optimize",
            request("prompt", "research", "/research/gather/system_prompt"),
        )
        .await;
    assert_eq!(valid["actual_calls"], 2);
    assert_eq!(valid["winner"], "variant-1", "{valid}");
    assert!(valid["evidence"].is_null());
}

#[tokio::test]
async fn extracted_cases_can_test_agents_but_modified_contracts_cannot_release() {
    let platform = Platform::new();
    let base = platform.get("workflows/research").await["default_version"].clone();
    let plan = platform
        .post(
            "workflows/research/plans",
            json!({"scope":"workflow","candidate":base,
        "input":{"query":"battery storage"}}),
        )
        .await;
    let run = platform
        .post("workflows/research/runs", json!({"plan":plan["id"]}))
        .await;
    let dev = platform
        .post(
            "workflows/research/datasets",
            json!({"name":"boundary-development","split":"development",
        "cases":[{"id":"from-run","run":run["id"],"checks":[{"path":"","exists":true}]}]}),
        )
        .await;
    let holdout = platform.post("workflows/research/datasets",json!({"name":"boundary-independent","split":"holdout",
        "cases":[{"id":"manual","input":{"query":"heat pumps"},"checks":[{"path":"/model","equals":"offline-standard:1"}]}]})).await;

    let common = json!({"dataset":dev["id"],"baseline":base,"scope":"agent","target":"analysis",
        "dimensions":[{"path":"/analysis/analyze/system_prompt","values":["Use the pinned case inputs."]}]});
    let scoped = platform
        .post("workflows/research/experiments", common.clone())
        .await;
    assert_eq!(scoped["variants"][0]["completed_pairs"], 1, "{scoped}");
    assert_eq!(scoped["actual_calls"], 4);

    let edit = |path: &str, value: Value, base: &Value| {
        json!({"dataset":dev["id"],"holdout":holdout["id"],"baseline":base,
        "scope":"workflow","dimensions":[{"path":path,"values":[value]}]})
    };
    let weakened = platform
        .post(
            "workflows/research/optimize",
            edit(
                "/analysis/analyze/output_schema",
                json!({"type":"object"}),
                &base,
            ),
        )
        .await;
    assert_eq!(weakened["holdout"]["eligible"], true);
    assert_eq!(weakened["release_contract_valid"], false);
    assert!(weakened["evidence"].is_null());
    let inherited = platform
        .post(
            "workflows/research/optimize",
            edit(
                "/analysis/analyze/system_prompt",
                json!("An ordinary prompt edit"),
                &weakened["winner_version"],
            ),
        )
        .await;
    assert_eq!(inherited["release_contract_valid"], false);
    assert!(inherited["evidence"].is_null());

    let substituted = platform.post("workflows/research/optimize",edit("/analysis/analyze/upstream",
        json!({"research":{"finding":"Fixed synthetic finding","evidence":"Fixed synthetic evidence"}}),&base)).await;
    assert_eq!(substituted["holdout"]["eligible"], true);
    assert_eq!(substituted["release_contract_valid"], false);
    assert!(substituted["evidence"].is_null());
}

#[tokio::test]
async fn scoped_erasure_retires_lineage_and_fences_reseeding_and_cached_responses() {
    let platform = Platform::new();
    let other = register(&platform).await;
    let workflow = platform.get("workflows/research").await;
    let resolution = json!({"environment":"production","cohort_key":"erase-test"});
    let (status, pin) = platform
        .request(
            "workflows/research/resolve",
            Some(resolution.clone()),
            Some("resolve-before-erasure"),
        )
        .await;
    assert_eq!(status, StatusCode::OK);
    let plan_request = json!({"candidate":workflow["default_version"],"scope":"workflow","input":{"query":"erase-only-fixture-c7bc"}});
    let plan = platform
        .post("workflows/research/plans", plan_request)
        .await;
    let (status, run) = platform
        .request(
            "workflows/research/runs",
            Some(json!({"plan":plan["id"]})),
            Some("run-before-erasure"),
        )
        .await;
    assert_eq!(status, StatusCode::OK);
    let dry = platform
        .post("workflows/research/erasure-plan", json!({}))
        .await;
    assert_eq!(dry["inventory"]["runs"], 1);
    assert!(dry.get("manifest").is_none());

    let erase = |plan: &Value| json!({"plan":plan["id"],"confirm":"research","expected_digest":plan["fingerprint"]});
    let mut invalid = erase(&dry);
    invalid["confirm"] = json!("wrong");
    platform
        .rejected("workflows/research/erase", invalid, "POLICY_DENIED")
        .await;
    platform
        .post(
            "workflows/research/branches",
            json!({"name":"late-change","version":workflow["default_version"]}),
        )
        .await;
    platform
        .rejected("workflows/research/erase", erase(&dry), "STALE_PLAN")
        .await;
    let current = platform
        .post("workflows/research/erasure-plan", json!({}))
        .await;
    let body = erase(&current);
    let (status, tombstone) = platform
        .request(
            "workflows/research/erase",
            Some(body.clone()),
            Some("erase-one"),
        )
        .await;
    assert_eq!(status, StatusCode::OK, "{tombstone}");
    assert_eq!(tombstone["status"], "erased");
    assert_eq!(tombstone["inventory"]["branches"], 2);
    assert_eq!(
        platform.get("workflows/research/tombstone").await,
        tombstone
    );
    assert_eq!(platform.get("workflows/formatting").await, other);

    let reopened = router(Service::open(platform.config.clone()).unwrap());
    let list = request(&reopened, "workflows", None, None).await.1;
    assert_eq!(list["items"].as_array().unwrap().len(), 1);
    for (path, sent, key) in [
        (
            "workflows/research/runs",
            json!({"plan":plan["id"]}),
            "run-before-erasure",
        ),
        (
            "workflows/research/resolve",
            resolution,
            "resolve-before-erasure",
        ),
        (
            "workflows/research/resolve",
            json!({"environment":"production","cohort_key":"erase-test","pin_id":pin["pin_id"]}),
            "verify-after-erasure",
        ),
        (
            "workflows",
            json!({"id":"research","manifest":workflow["manifest"]}),
            "register-after-erasure",
        ),
    ] {
        let (_, error) = request(&reopened, path, Some(sent), Some(key)).await;
        assert_eq!(error["code"], "WORKFLOW_ERASED");
    }
    let (_, error) = request(
        &reopened,
        &format!("workflows/research/runs/{}", as_str(&run["id"])),
        None,
        None,
    )
    .await;
    assert_eq!(error["code"], "WORKFLOW_ERASED");
    let (status, retried) = request(
        &reopened,
        "workflows/research/erase",
        Some(body),
        Some("erase-one"),
    )
    .await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(retried, tombstone);
    let connection = rusqlite::Connection::open(&platform.config.database).unwrap();
    let remaining: i64 = connection
        .query_row(
            "SELECT count(*) FROM platform_objects WHERE project='studio' AND workflow='research'",
            [],
            |row| row.get(0),
        )
        .unwrap();
    let receipts: i64 = connection
        .query_row(
            "SELECT count(*) FROM platform_receipts WHERE project='studio' AND workflow='research'",
            [],
            |row| row.get(0),
        )
        .unwrap();
    assert_eq!((remaining, receipts), (0, 1));
}

#[tokio::test]
async fn configured_release_quality_fences_groups_slices_time_and_holdout_reuse() {
    let platform = Platform::with_config(|config| {
        let policy = &mut config.platform.evaluation;
        policy.min_independent_groups = 2;
        policy.min_holdout_quality = 0.5;
        policy.max_edit_dimensions = 1;
        policy.require_temporal_order = true;
        policy.allowed_edit_paths = vec!["/*/*/user_prompt".into()];
        policy.max_holdout_uses_per_case = 1;
        policy.required_slices.insert(
            "rare-domain".into(),
            serde_yaml::from_str("min_cases: 1\nmin_quality: 1.0").unwrap(),
        );
    });
    let base = register(&platform).await["default_version"].clone();
    let assertion =
        json!([{"path":"/answer","contains":"good"},{"path":"/answer","excludes":"banned"}]);
    let case = |id: &str, stamp, group: &str, slice: &str, checks: &Value| json!({"id":id,"group":group,"slice":slice,"observed_at":stamp,"input":{"topic":id},"checks":checks});
    let dev = platform
        .post(
            "workflows/formatting/datasets",
            json!({"name":"quality-development",
        "split":"development","cases":[case("train",10,"source-a","frequent",&assertion)]}),
        )
        .await;
    let holdout =
        |name: &str, cases: Vec<Value>| json!({"name":name,"split":"holdout","cases":cases});
    let first = platform
        .post(
            "workflows/formatting/datasets",
            holdout(
                "preflight",
                vec![case("too-early", 5, "source-b", "frequent", &assertion)],
            ),
        )
        .await;
    let experiment = |holdout: &Value| {
        json!({"baseline":base,"dataset":dev["id"],"holdout":holdout["id"],"scope":"workflow",
        "dimensions":[{"path":"/formatter/write/user_prompt","values":["good {{ entry.topic }}","good banned {{ entry.topic }}"]}],
        "objectives":[{"metric":"quality","direction":"maximize"}]})
    };
    let mut denied = experiment(&first);
    denied["dimensions"][0]["path"] = json!("/formatter/write/model");
    platform
        .rejected("workflows/formatting/optimize", denied, "POLICY_DENIED")
        .await;
    let review = platform
        .post("workflows/formatting/optimize", experiment(&first))
        .await;
    assert_eq!(review["release_decision"]["status"], "review_required");
    assert_eq!(
        review["release_decision"]["reasons"],
        json!([
            "INSUFFICIENT_INDEPENDENT_GROUPS",
            "INSUFFICIENT_SLICE_COVERAGE",
            "TEMPORAL_SPLIT_UNVERIFIED"
        ])
    );
    assert!(review["holdout"].is_null());
    assert_eq!(review["variants"][1]["forbidden_failures"], 1);
    assert_eq!(review["variants"][1]["eligible"], false);

    let failing_checks = json!([{"path":"/answer","equals":"expected distinctive rare result"}]);
    let rare_regression = platform
        .post(
            "workflows/formatting/datasets",
            holdout(
                "rare-regression",
                vec![
                    case(
                        "rare-failure",
                        20,
                        "source-b",
                        "rare-domain",
                        &failing_checks,
                    ),
                    case("common-success", 21, "source-c", "frequent", &assertion),
                ],
            ),
        )
        .await;
    let failed = platform
        .post(
            "workflows/formatting/optimize",
            experiment(&rare_regression),
        )
        .await;
    assert_eq!(failed["release_decision"]["status"], "rejected");
    assert_eq!(
        failed["release_decision"]["reasons"],
        json!(["SLICE_QUALITY_FAILED"])
    );
    assert!(failed["evidence"].is_null());
    assert!(failed["holdout"].get("slice_metrics").is_none());

    let labeled_cases = vec![
        case("rare-success", 23, "source-d", "rare-domain", &assertion),
        case("frequent-success", 24, "source-e", "frequent", &assertion),
    ];
    let ready = platform
        .post(
            "workflows/formatting/datasets",
            holdout("ready", labeled_cases.clone()),
        )
        .await;
    let passed = platform
        .post("workflows/formatting/optimize", experiment(&ready))
        .await;
    assert_eq!(passed["release_decision"]["status"], "eligible", "{passed}");
    assert!(passed["evidence"].is_object());

    let alias = platform
        .post(
            "workflows/formatting/datasets",
            holdout("renamed-ready", labeled_cases),
        )
        .await;
    let exhausted = platform
        .post("workflows/formatting/optimize", experiment(&alias))
        .await;
    assert_eq!(
        exhausted["release_decision"],
        json!({"status":"review_required","reasons":["HOLDOUT_USAGE_LIMIT"]})
    );
    assert!(exhausted["holdout"].is_null());

    let weak = json!([{"path":"/answer","exists":true}]);
    let presence_only = platform
        .post(
            "workflows/formatting/datasets",
            holdout(
                "presence-only",
                vec![
                    case("weak-rare", 26, "source-b", "rare-domain", &weak),
                    case("weak-frequent", 27, "source-c", "frequent", &weak),
                ],
            ),
        )
        .await;
    let rejected = platform
        .post("workflows/formatting/optimize", experiment(&presence_only))
        .await;
    assert_eq!(
        rejected["release_decision"],
        json!({"status":"review_required","reasons":["INSUFFICIENT_LABELS"]})
    );
    assert!(rejected["holdout"].is_null());
    assert!(rejected["evidence"].is_null());
}

#[tokio::test]
async fn prompt_matrix_pins_the_selected_visit_in_every_pair() {
    let platform = Platform::new();
    let version = platform
        .post(
            "workflows/research/versions",
            json!({"context":{"source_review":{"review":{"system_prompt":"Check source limitations."}}}}),
        )
        .await;
    let baseline = &version["id"];
    let plan = platform
        .post(
            "workflows/research/plans",
            json!({"scope":"workflow","candidate":baseline,"input":{"query":"battery storage"}}),
        )
        .await;
    let boundary = platform
        .post("workflows/research/runs", json!({"plan":plan["id"]}))
        .await;
    let cases = platform
        .post(
            "workflows/research/datasets",
            json!({"name":"visit-cases","split":"development","cases":[
                {"id":"verified","run":boundary["id"],"checks":[{"path":"","contains":"illustrative"}]},
                {"id":"missing-boundary","input":{"query":"grid storage"}}
            ]}),
        )
        .await;
    let study = json!({
        "baseline":baseline,"scope":"prompt","target":"source_review","visit":2,
        "dataset":cases["id"],"repeats":2,"dimensions":[
            {"path":"/source_review/review/system_prompt",
             "values":["Check source limitations.","Review the second call."]}
        ]
    });
    for (scope, visit, code) in [
        ("prompt", json!(0), "INVALID_INPUT"),
        ("prompt", json!(3), "UNKNOWN_TARGET"),
        ("agent", json!(2), "INVALID_INPUT"),
        ("workflow", json!(1), "INVALID_INPUT"),
    ] {
        let mut invalid = study.clone();
        invalid["scope"] = json!(scope);
        invalid["visit"] = visit;
        platform
            .rejected("workflows/research/experiments", invalid, code)
            .await;
    }
    let result = platform.post("workflows/research/experiments", study).await;
    assert_eq!(result["visit"], 2);
    let stored = platform
        .get(&format!(
            "workflows/research/experiments/{}",
            as_str(&result["id"])
        ))
        .await;
    assert_eq!(stored["visit"], 2);
    assert_eq!(result["winner"], Value::Null);
    let original = &result["variants"][0]["trials"];
    let changed = &result["variants"][1]["trials"];
    for repeat in 0..2 {
        assert!(original[repeat]["error"].is_null(), "{}", original[repeat]);
        assert_eq!(changed[repeat]["error"]["candidate"], "STALE_BOUNDARY");
        assert_eq!(changed[repeat]["error"]["baseline"], "success");
        for trials in [original, changed] {
            assert_eq!(trials[repeat + 2]["error"]["baseline"], "BOUNDARY_REQUIRED");
            assert_eq!(
                trials[repeat + 2]["error"]["candidate"],
                "BOUNDARY_REQUIRED"
            );
        }
    }
}

#[tokio::test]
async fn registered_plans_verify_digest_scope_and_current_lifetime() {
    let platform = Platform::new();
    let workflow = register(&platform).await;
    let request = json!({"candidate":workflow["default_version"],
        "input":{"topic":"fresh topic"},"scope":"workflow"});
    let mut override_lifetime = request.clone();
    override_lifetime["plan_ttl_seconds"] = json!(86_400);
    platform
        .rejected(
            "workflows/formatting/plans",
            override_lifetime,
            "INVALID_INPUT",
        )
        .await;
    let approved = platform.post("workflows/formatting/plans", request).await;
    assert_eq!(approved["decision"]["action"]["kind"], "run_root");
    assert_eq!(
        approved["expires_at"].as_u64().unwrap() - approved["created_at"].as_u64().unwrap(),
        platform.config.platform.plan_ttl_seconds
    );
    for field in ["expected_plan_digest", "digest"] {
        platform
            .rejected(
                "workflows/formatting/runs",
                json!({"plan":approved["id"],field:"different"}),
                "STALE_PLAN",
            )
            .await;
    }
    let run = platform
        .post(
            "workflows/formatting/runs",
            json!({"plan":approved["id"],"digest":approved["plan_digest"]}),
        )
        .await;
    assert_eq!(run["plan_digest"], approved["plan_digest"]);
    assert_eq!(run["status"], "completed");

    let mut shortened = platform.config.clone();
    shortened.platform.plan_ttl_seconds = 1;
    let err = dispatch_platform(
        Service::open(shortened).unwrap(),
        "POST",
        "workflows/formatting/runs",
        json!({"plan":approved["id"]}),
        "local",
        "shortened",
        false,
    )
    .await
    .unwrap_err();
    assert_eq!(err.code, "STALE_PLAN");

    let db = rusqlite::Connection::open(&platform.config.database).unwrap();
    let mut altered = approved.clone();
    altered["input"]["topic"] = json!("different topic");
    for remove_hash in [false, true] {
        if remove_hash {
            altered.as_object_mut().unwrap().remove("plan_digest");
        }
        db.execute(
            "UPDATE platform_objects SET value=?1 WHERE resource='plans' AND id=?2",
            (altered.to_string(), as_str(&approved["id"])),
        )
        .unwrap();
        platform
            .rejected(
                "workflows/formatting/runs",
                json!({"plan":approved["id"]}),
                "STALE_PLAN",
            )
            .await;
    }
}

#[tokio::test]
async fn plan_expires_without_dispatching_even_when_the_id_and_digest_match() {
    let platform = Platform::with_config(|config| config.platform.plan_ttl_seconds = 1);
    let workflow = register(&platform).await;
    let plan = platform
        .post(
            "workflows/formatting/plans",
            json!({"candidate":workflow["default_version"],
            "input":{"topic":"fresh topic"},"scope":"workflow"}),
        )
        .await;
    tokio::time::sleep(std::time::Duration::from_secs(1)).await;
    platform
        .rejected(
            "workflows/formatting/runs",
            json!({"plan":plan["id"],"expected_plan_digest":plan["plan_digest"]}),
            "STALE_PLAN",
        )
        .await;
    assert_eq!(
        platform.get("workflows/formatting/runs").await["items"],
        json!([])
    );
}

#[cfg(unix)]
#[tokio::test]
async fn registered_runtime_rejects_contradictory_worker_evidence() {
    use std::os::unix::fs::PermissionsExt;

    let directory = tempfile::tempdir().unwrap();
    let wrapper = directory.path().join("worker");
    let shim = directory.path().join("shim.py");
    std::fs::write(
        &shim,
        r#"
import json
from pathlib import Path
import subprocess
import sys

job = json.load(sys.stdin)
result = subprocess.run([sys.executable, *sys.argv[1:]], input=json.dumps(job),
                        stdout=subprocess.PIPE, text=True, check=True)
response = json.loads(result.stdout)
if job["op"] == "batch" and job.get("batch_evidence"):
    with Path(__file__).with_name("matrix-batches").open("a") as log:
        print(len(job["runs"]), file=log)
    for request, arm in zip(job["runs"], response["result"]["results"]):
        if request["input"]["topic"].startswith("fault ") and request["context"] and arm["ok"]:
            evidence = arm["result"]
            if request["input"]["topic"] == "fault selection":
                evidence["preview"]["requests"][0]["request_digest"] = "a" * 64
            elif request["input"]["topic"] == "fault development":
                evidence["execution"]["metrics"].update(tokens=-1, latency_ms=-1, cost_usd=-1)
            else:
                evidence["execution"]["output"] = "invented"
                evidence["execution"]["outputs"]["formatter"] = "invented"
elif job["op"] == "batch":
    arm = response["result"]["results"][-1]["result"]
    entry = job["runs"][-1]["input"]
    stimulus = entry.get("topic", entry.get("query"))
    if stimulus == "wrong visit":
        arm["calls"][0]["visit"] = 2
    elif stimulus == "changed preview":
        arm["calls"][0]["request"]["extra"] = "changed"
    elif stimulus == "false write":
        arm["counts"]["write"] = 1
    elif stimulus == "self graded":
        arm["metrics"]["quality"] = 1
    elif stimulus == "false cost":
        arm["metrics"]["cost_usd"] = 0.05
    elif stimulus == "false token total":
        arm["metrics"]["tokens"] = 1
    elif stimulus == "false usage":
        arm["calls"][0]["response"]["usage"].update(input=0, output=0)
        arm["metrics"]["tokens"] = 0
    elif stimulus == "false latency":
        arm["calls"][0]["latency_ms"] = arm["metrics"]["latency_ms"] + 10
    elif stimulus == "malformed usage":
        arm["calls"][0]["response"]["usage"]["input"] = "250"
    elif stimulus == "false trace latency":
        next(event for event in arm["trace"] if event["kind"] == "model_end")["latency_ms"] = -1
    elif stimulus == "battery storage":
        next(event for event in arm["trace"] if event["kind"] == "fixture_read")["result_digest"] = "a" * 64
    elif stimulus == "heat pumps":
        arm["output"] = "invented"
        arm["outputs"][arm["steps"][-1]] = "invented"
print(json.dumps(response))
"#,
    )
    .unwrap();
    let platform = Platform::with_config(|config| {
        let python = &config.worker.executable;
        std::fs::write(
            &wrapper,
            format!("#!/bin/sh\nexec {:?} {:?} \"$@\"\n", python, shim),
        )
        .unwrap();
        std::fs::set_permissions(&wrapper, std::fs::Permissions::from_mode(0o700)).unwrap();
        config.worker.executable = wrapper;
    });
    let formatting = register(&platform).await;
    let research = platform.get("workflows/research").await;
    for (workflow, scope, target, entry) in [
        (
            &formatting,
            "prompt",
            "formatter",
            json!({"topic":"wrong visit"}),
        ),
        (
            &formatting,
            "workflow",
            "formatter",
            json!({"topic":"changed preview"}),
        ),
        (
            &formatting,
            "workflow",
            "formatter",
            json!({"topic":"false write"}),
        ),
        (
            &formatting,
            "prompt",
            "formatter",
            json!({"topic":"self graded"}),
        ),
        (
            &formatting,
            "prompt",
            "formatter",
            json!({"topic":"false cost"}),
        ),
        (
            &formatting,
            "prompt",
            "formatter",
            json!({"topic":"false token total"}),
        ),
        (
            &formatting,
            "prompt",
            "formatter",
            json!({"topic":"false usage"}),
        ),
        (
            &formatting,
            "prompt",
            "formatter",
            json!({"topic":"false latency"}),
        ),
        (
            &formatting,
            "prompt",
            "formatter",
            json!({"topic":"malformed usage"}),
        ),
        (
            &formatting,
            "prompt",
            "formatter",
            json!({"topic":"false trace latency"}),
        ),
        (
            &research,
            "workflow",
            "research",
            json!({"query":"battery storage"}),
        ),
        (
            &research,
            "workflow",
            "research",
            json!({"query":"heat pumps"}),
        ),
    ] {
        let path = format!("workflows/{}", as_str(&workflow["id"]));
        let plan = platform
            .post(
                &format!("{path}/plans"),
                json!({
                    "candidate":workflow["default_version"],"baseline":workflow["default_version"],
                    "target":target,"input":entry,"scope":scope}),
            )
            .await;
        let run = platform
            .post(&format!("{path}/runs"), json!({"plan":plan["id"]}))
            .await;
        assert_eq!(run["baseline"]["status"], "success", "{run}");
        assert_eq!(run["candidate"]["error"]["code"], "WORKER_ERROR", "{run}");
        assert_eq!(run["status"], "failed");
        assert_eq!(run["call_count_complete"], false);
        assert!(run["candidate"].get("output").is_none());
    }

    let mut split_ids = BTreeMap::new();
    for split in ["development", "selection", "holdout"] {
        for fixture in ["healthy", "fault"] {
            let name = format!("{fixture}-{split}");
            let topic = format!("{fixture} {split}");
            let result = dataset(&platform, &name, split, &topic).await;
            split_ids.insert((split, fixture), result["id"].clone());
        }
    }
    for fault in [
        None,
        Some("development"),
        Some("selection"),
        Some("holdout"),
    ] {
        let launches = directory.path().join("matrix-batches");
        std::fs::write(&launches, "").unwrap();
        let split = |name| {
            &split_ids[&(
                name,
                if fault == Some(name) {
                    "fault"
                } else {
                    "healthy"
                },
            )]
        };
        let result = platform.post("workflows/formatting/experiments", json!({
            "baseline":formatting["default_version"],
            "dataset":split("development"),"selection":split("selection"),"holdout":split("holdout"),
            "scope":"workflow","dimensions":[{"path":"/formatter/write/user_prompt",
                                             "values":["good {{ entry.topic }}"]}]
        })).await;
        let actual = std::fs::read_to_string(launches).unwrap();
        let expected_batches = match fault {
            Some("development") => "2\n",
            Some("selection") => "2\n2\n",
            _ => "2\n2\n2\n",
        };
        assert_eq!(actual, expected_batches, "{fault:?}");
        if let Some(fault) = fault {
            assert!(result["evidence"].is_null(), "{result}");
            match fault {
                "development" => {
                    assert_eq!(
                        result["variants"][0]["trials"][0]["error"]["candidate"],
                        "WORKER_ERROR"
                    );
                    assert!(result["winner"].is_null());
                }
                "selection" => {
                    assert_eq!(
                        result["variants"][0]["selection"]["trials"][0]["error"]["candidate"],
                        "WORKER_ERROR"
                    );
                    assert!(result["winner"].is_null());
                }
                "holdout" => {
                    assert_eq!(result["holdout"]["failures"], 1);
                    assert!(!result["holdout"]["call_count_complete"].as_bool().unwrap());
                }
                _ => unreachable!(),
            }
        } else {
            assert_eq!(result["holdout"]["metrics"]["quality"].as_f64(), Some(1.0));
            assert_eq!(result["release_decision"]["status"], "eligible");
            assert!(result["evidence"]["digest"].is_string());
        }
    }
}

#[tokio::test]
async fn registered_prompt_planning_rejects_unapproved_providers_in_either_arm() {
    let platform = Platform::new();
    let workflow = platform.get("workflows/research").await;
    let candidate = platform
        .post(
            "workflows/research/versions",
            json!({
                "context":{"research":{"gather":{"model":{"id":"local"}}}}
            }),
        )
        .await;
    let offline = &workflow["default_version"];
    let request = |candidate, baseline| {
        json!({
            "candidate":candidate,"baseline":baseline,"scope":"prompt",
            "target":"research","call":"gather","input":{"query":"battery storage"},
        })
    };
    for (candidate, baseline) in [(&candidate["id"], offline), (offline, &candidate["id"])] {
        platform
            .rejected(
                "workflows/research/plans",
                request(candidate, baseline),
                "PROVIDER_DISABLED",
            )
            .await;
    }
    assert_eq!(
        platform.get("workflows/research/plans").await["items"],
        json!([])
    );
}

#[tokio::test]
async fn paired_quality_floor_uses_source_groups_and_prevents_invalid_release_evidence() {
    let platform = Platform::with_config(|config| {
        let policy = &mut config.platform.evaluation;
        policy.min_holdout_quality = 0.0;
        policy.min_paired_quality_groups = 2;
        policy.min_paired_quality_lower_bound = Some(0.0);
    });
    let workflow = register(&platform).await;
    let training = dataset(&platform, "training", "development", "train only").await;
    for (fixture, groups, labels, reason, unavailable) in [
        (
            "passing",
            [Some("a"), Some("a"), Some("b")],
            ["good", "good", "good"],
            None,
            None,
        ),
        (
            "unbalanced",
            [Some("a"), Some("a"), Some("b")],
            ["good", "good", "default"],
            Some("PAIRED_QUALITY_FLOOR_FAILED"),
            None,
        ),
        (
            "equality",
            [Some("a"), Some("a"), Some("b")],
            ["common", "common", "common"],
            Some("PAIRED_QUALITY_FLOOR_FAILED"),
            None,
        ),
        (
            "ungrouped",
            [Some("a"), None, Some("b")],
            ["good", "good", "good"],
            Some("PAIRED_QUALITY_UNAVAILABLE"),
            Some("MISSING_SOURCE_GROUPS"),
        ),
        (
            "sparse",
            [Some("a"), Some("a"), Some("a")],
            ["good", "good", "good"],
            Some("PAIRED_QUALITY_UNAVAILABLE"),
            Some("INSUFFICIENT_SOURCE_GROUPS"),
        ),
    ] {
        let cases: Vec<_> = groups
            .into_iter()
            .zip(labels)
            .enumerate()
            .map(|(index, (group, contains))| {
                json!({
                    "id":format!("held-{fixture}-{index}"),
                    "group":group.map(|group| format!("{fixture}-{group}")),
                    "input":{"topic":format!("common {fixture} {index}")},
                    "checks":[{"path":"/answer","contains":contains}],
                })
            })
            .collect();
        let holdout = platform
            .post(
                "workflows/formatting/datasets",
                json!({
                    "name":format!("test-{fixture}"),"split":"holdout","cases":cases,
                }),
            )
            .await;
        let experiment = platform.post("workflows/formatting/experiments", json!({
            "scope":"workflow","baseline":workflow["default_version"],
            "dataset":training["id"],"holdout":holdout["id"],"repeats":3,
            "dimensions":[{"path":"/formatter/write/user_prompt","values":["good {{ entry.topic }}"]}],
        })).await;
        let report = &experiment["holdout"]["paired_quality"];
        assert_eq!(report["case_count"], 3, "{fixture}: {experiment}");
        assert_eq!(report["scored_cases"], 3);
        assert_eq!(experiment["holdout"]["attempted_pairs"], 9);
        assert_eq!(experiment["holdout"]["trials"], json!([]));
        assert_eq!(experiment["holdout"]["group_deltas"], json!({}));
        assert_eq!(report["unavailable_reason"], json!(unavailable));
        assert_eq!(experiment["pairing"]["seed"], experiment["id"]);
        assert_eq!(
            report["independent_groups"],
            if fixture == "sparse" { 1 } else { 2 }
        );
        if fixture == "unbalanced" {
            assert_eq!(report["estimate"].as_f64(), Some(0.0));
            assert_eq!(report["lower_bound"].as_f64(), Some(-1.0));
        }
        if fixture == "equality" {
            assert_eq!(report["lower_bound"].as_f64(), Some(0.0));
        }
        let review =
            json!({"experiment":experiment["id"],"environment":"staging","decision":"approve"});
        if let Some(reason) = reason {
            assert_eq!(report["passes"], false);
            assert!(experiment["evidence"].is_null());
            assert!(
                experiment["release_decision"]["reasons"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .any(|item| item == reason)
            );
            platform
                .rejected("workflows/formatting/reviews", review, "POLICY_DENIED")
                .await;
        } else {
            assert_eq!(report["lower_bound"].as_f64(), Some(1.0));
            assert_eq!(experiment["evidence"]["claim"]["paired_quality"], *report);
            let approval = platform.post("workflows/formatting/reviews", review).await;
            let stage = json!({"action":"stage","environment":"staging","review":approval["id"],"expected_generation":0});
            platform
                .post("workflows/formatting/transitions", stage)
                .await;
            let production = platform.post("workflows/formatting/reviews", json!({
                "experiment":experiment["id"],"environment":"production","decision":"approve",
            })).await;
            let promote = json!({"action":"promote","environment":"production",
                "review":production["id"],"expected_generation":0});
            let mut updated = platform.config.clone();
            updated.platform.evaluation.min_paired_quality_lower_bound = Some(1.0);
            let error = dispatch_platform(
                Service::open(updated).unwrap(),
                "POST",
                "workflows/formatting/transitions",
                promote.clone(),
                "local",
                "new-floor",
                false,
            )
            .await
            .unwrap_err();
            assert_eq!(error.code, "POLICY_DENIED");
            let published = platform
                .post("workflows/formatting/transitions", promote)
                .await;
            assert_eq!(published["version"], experiment["winner_version"]);
        }
    }
}

struct NoCheckpoints;

impl StudyJournal for NoCheckpoints {
    fn load(&self, _: usize, _: &str) -> contextplay::Result<Option<Value>> {
        Ok(None)
    }

    fn save(&self, _: usize, _: &str, _: &Value) -> contextplay::Result<()> {
        Ok(())
    }

    fn finish(&self, _: usize) -> contextplay::Result<()> {
        Ok(())
    }
}

#[tokio::test]
async fn misspelled_study_and_dataset_fields_are_refused_before_anything_is_stored() {
    let platform = Platform::new();
    let flow = "workflows/research";
    let base = platform.get(flow).await["default_version"].clone();
    let prompt = "/analysis/analyze/system_prompt";
    let entry = json!({"query":"battery storage"});
    let plan = platform
        .post(
            &format!("{flow}/plans"),
            json!({"scope":"workflow","candidate":base,"input":{"query":"saved run"}}),
        )
        .await;
    let run = platform
        .post(&format!("{flow}/runs"), json!({"plan":plan["id"]}))
        .await;
    // Together these cases use every documented field.
    let mut dev = json!({"name":"dev","split":"development","cases":[
        {"id":"inline","input":entry,"group":"a","slice":"common","observed_at":10,
            "direct_upstream":{},"checks":[{"path":"/report","contains":"storage"},
            {"path":"/report","excludes":"forbidden"},{"path":"/report","exists":true}]},
        {"id":"saved","run":run["id"],"checks":[{"path":"/missing","equals":1}]}
    ]});
    let datasets = format!("{flow}/datasets");
    for (at, field) in [
        ("", "casez"),
        ("/cases/0", "chekcs"),
        ("/cases/1", "slcie"),
        ("/cases/0/checks/0", "exludes"),
    ] {
        let mut body = dev.clone();
        body.pointer_mut(at).unwrap()[field] = json!(1);
        let (status, error) = platform
            .request(&datasets, Some(body), Some(&Uuid::new_v4().to_string()))
            .await;
        assert_eq!(status, StatusCode::UNPROCESSABLE_ENTITY, "{error}");
        assert_eq!(error["code"], "INVALID_INPUT");
        assert!(as_str(&error["message"]).contains(field), "{error}");
    }
    assert_eq!(platform.get(&datasets).await["items"], json!([]));

    // Direct upstream inputs belong to isolated studies.
    let isolated = platform.post(&datasets, dev.clone()).await;
    dev["name"] = json!("workflow-dev");
    dev["cases"] =
        json!([{"id":"inline","input":entry,"checks":[{"path":"/report","contains":"storage"}]}]);
    let dev = platform.post(&datasets, dev).await;
    let mut splits = json!({});
    for split in ["selection", "holdout"] {
        splits[split] = platform
            .post(
                &datasets,
                json!({"name":split,"split":split,"cases":[{"id":split,"input":{"query":split},
                    "checks":[{"path":"/report","contains":split}]}]}),
            )
            .await["id"]
            .clone();
    }
    let study = json!({"baseline":base,"dataset":dev["id"],"selection":splits["selection"],
        "holdout":splits["holdout"],"scope":"workflow","repeats":1,"max_calls":64,
        "dimensions":[{"path":prompt,"values":["Report the facts."]}],
        "objectives":[{"metric":"quality","direction":"maximize"}]});
    let selected = json!({"baseline":base,"dataset":isolated["id"],"scope":"prompt",
        "target":"source_review","call":"review","visit":1,"max_calls":16,
        "dimensions":[{"path":"/source_review/review/system_prompt","values":["Check the source."]}]});
    let service = Service::open(platform.config.clone()).unwrap();
    let versions = platform.get(&format!("{flow}/versions")).await;
    for (route, field, correct) in [
        ("experiments", "repeets", "repeats"),
        ("experiments", "holdot", "holdout"),
        ("optimize", "max_cals", "max_calls"),
        ("optimize", "visitt", "visit"),
    ] {
        let mut body = study.clone();
        body[field] = json!(1);
        let (status, error) = platform
            .request(
                &format!("{flow}/{route}"),
                Some(body.clone()),
                Some(&Uuid::new_v4().to_string()),
            )
            .await;
        assert_eq!(status, StatusCode::UNPROCESSABLE_ENTITY, "{error}");
        assert_eq!(error["code"], "INVALID_INPUT");
        let message = as_str(&error["message"]);
        assert!(
            message.contains(field) && message.contains(correct),
            "{error}"
        );
        // The team queue admits studies through this check before sealing them.
        let refused = service
            .resolve_execution_binding("research", &body)
            .unwrap_err();
        assert_eq!(refused.code, "INVALID_INPUT");
        assert!(refused.message.contains(field));
    }
    assert_eq!(
        platform.get(&format!("{flow}/experiments")).await["items"],
        json!([])
    );
    assert_eq!(platform.get(&format!("{flow}/versions")).await, versions);

    for (route, body) in [("experiments", study.clone()), ("optimize", selected)] {
        service
            .resolve_execution_binding("research", &body)
            .unwrap();
        platform.post(&format!("{flow}/{route}"), body).await;
    }

    // A job sealed by an earlier release must still run with the body it was admitted with.
    let mut sealed = study;
    sealed["repeets"] = json!(3);
    service
        .check_execution_binding("research", &sealed, None)
        .unwrap();
    let finished = dispatch_platform(
        service.with_study_journal(Arc::new(NoCheckpoints)),
        "POST",
        &format!("{flow}/experiments"),
        sealed,
        "author",
        "sealed-job",
        true,
    )
    .await
    .unwrap();
    assert_eq!(finished["status"], "completed");
}

#[tokio::test]
async fn misspelled_optional_fields_cannot_change_a_version_registration_or_release() {
    let platform = Platform::new();
    let workflow = platform.get("workflows/research").await;
    let mut manifest = workflow["manifest"].clone();
    manifest["id"] = json!("copy");
    let context = json!({"analysis":{"analyze":{"system_prompt":"Be brief."}}});
    for (path, body, field) in [
        (
            "workflows",
            json!({"id":"copy","manifest":manifest,"contxt":context}),
            "contxt",
        ),
        (
            "workflows/research/versions",
            json!({"context":context,"parent_versoin":"x"}),
            "parent_versoin",
        ),
        (
            "workflows/research/transitions",
            json!({"environment":"production","expected_generation":0,"action":"rollback","versoin":"x"}),
            "versoin",
        ),
        (
            "workflows/research/resolve",
            json!({"environment":"production","cohort":"group-1"}),
            "cohort",
        ),
    ] {
        let (status, error) = platform
            .request(path, Some(body), Some(&Uuid::new_v4().to_string()))
            .await;
        assert_eq!(status, StatusCode::UNPROCESSABLE_ENTITY, "{path}: {error}");
        assert_eq!(error["code"], "INVALID_INPUT");
        assert!(
            as_str(&error["message"]).contains(&format!("\"{field}\"")),
            "{error}"
        );
    }
    let versions = platform.get("workflows/research/versions").await;
    assert_eq!(versions["items"].as_array().unwrap().len(), 1);
    platform
        .post(
            "workflows",
            json!({"id":"copy","name":"Copy","manifest":manifest,"context":context,
                "origin":{"kind":"git","commit":"a".repeat(40),"path":"copy.yaml"}}),
        )
        .await;
}

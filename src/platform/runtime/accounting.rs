//! Trusted billing inputs stay outside the portable workflow and worker request schema.
use super::*;
use base64::{Engine, engine::general_purpose::STANDARD};

const PUBLIC_KEY: &str = "CONTEXTPLAY_RECONCILE_PUBLIC_KEY";

fn denied() -> Error {
    Error::new(
        "POLICY_DENIED",
        "The operator dispatch profile is unavailable or out of scope",
    )
}

pub(super) struct Host {
    profile: Value,
    endpoint: String,
    public_key: String,
    pub(super) digest: String,
}

impl Host {
    pub(super) fn load(store: &Store) -> Result<Option<Self>> {
        let Some(settings) = &store.service.config.platform.dispatch else {
            return Ok(None);
        };
        if !admission::provider_allowed(store) {
            return Ok(None);
        }
        let config = fs::File::open(&settings.config).map_err(|_| denied())?;
        let mut bytes = Vec::new();
        config
            .take(16_385)
            .read_to_end(&mut bytes)
            .map_err(|_| denied())?;
        if bytes.len() > 16_384 {
            return Err(denied());
        }
        let policy: Value = serde_yaml::from_slice(&bytes).map_err(|_| denied())?;
        let config_sha256 = format!("{:x}", Sha256::digest(&bytes));
        if settings
            .config_sha256
            .as_ref()
            .is_some_and(|expected| *expected != config_sha256)
            || (policy.get("postgres").is_some() && settings.config_sha256.is_none())
            || (policy.get("postgres").is_some() == policy.get("database").is_some())
        {
            return Err(denied());
        }
        if policy["project"] != store.project
            || policy["workflow"] != store.id
            || policy["tenant"] != settings.tenant
            || policy["provider"] != "ollama-loopback"
            || policy["reconcile_key_env"] != PUBLIC_KEY
        {
            return Err(denied());
        }
        let endpoint = policy["endpoint"].as_str().ok_or_else(denied)?.to_owned();
        let public_key = std::env::var(PUBLIC_KEY).map_err(|_| denied())?;
        if STANDARD.decode(&public_key).map_err(|_| denied())?.len() != 32 {
            return Err(denied());
        }
        let mut binary = fs::File::open(&settings.executable).map_err(|_| denied())?;
        let mut hash = Sha256::new();
        std::io::copy(&mut binary, &mut hash).map_err(|_| denied())?;
        let profile = json!({
            "config": settings.config, "executable": settings.executable,
            "config_sha256":config_sha256,
            "executable_sha256":format!("{:x}",hash.finalize())
        });
        let digest = digest(&json!([
            "contextplay.registered-dispatch.v1",
            profile,
            public_key
        ]));
        Ok(Some(Self {
            profile,
            endpoint,
            public_key,
            digest,
        }))
    }

    pub(super) fn configure(&self, command: &mut Command, arms: Vec<Value>) {
        let mut host = self.profile.clone();
        host["parent_pid"] = json!(std::process::id());
        host["arms"] = Value::Array(arms);
        command
            .env("CONTEXTPLAY_DISPATCH_HOST", host.to_string())
            .env("CONTEXTPLAY_OLLAMA_ENDPOINT", &self.endpoint)
            .env(PUBLIC_KEY, &self.public_key);
    }
}

/// Record only complete local provider attempts admitted by the host.
pub(super) fn provider_evidence(plan: &Value, run: &Value) -> Option<Value> {
    let attempts = ["baseline", "candidate"]
        .into_iter()
        .flat_map(|arm| {
            run[arm]["calls"]
                .as_array()
                .into_iter()
                .flatten()
                .filter(|call| call["provenance"]["boundary"] == "ollama_chat")
                .map(move |call| {
                    json!({"arm":arm,"invocation":call["id"],
                        "request_digest":call["provenance"]["request_digest"],
                        "requested_model":call["transport"]["model"],
                        "observed_model":call["response"]["observed_model"],
                        "usage":call["response"]["usage"]})
                })
        })
        .collect::<Vec<_>>();
    (!attempts.is_empty()).then(|| {
        json!({"format":"contextplay-local-provider-evidence-v1",
            "profile_digest":plan["dispatch_digest"],"worker_digest":plan["worker_digest"],
            "plan_digest":plan["plan_digest"],"release_eligible":false,"attempts":attempts})
    })
}

/// Include campaign and application identity in the immutable study, with a stable retry key.
pub(in crate::platform) fn study(store: &Store, key: &str, input: &Value) -> Result<Value> {
    let Some(host) = Host::load(store)? else {
        return Ok(Value::Null);
    };
    let run_id = digest(&json!([store.actor, store.project, store.id, key]));
    let (_, worker) = release::evidence_build(store)?;
    let run_digest = digest(&json!([
        input,
        store.workflow["discovery"]["workflow_digest"],
        worker,
        host.digest,
        planner_digest()
    ]));
    Ok(json!({"run_id":format!("study.{run_id}"),"run_digest":run_digest,"policy":host.digest}))
}

pub(in crate::platform) fn identity(store: &Store) -> Result<Option<String>> {
    Ok(Host::load(store)?.map(|h| h.digest))
}

/// Strip host-only admission labels before serializing any declared run to Python.
pub(super) fn separate(host: Option<&Host>, runs: &[Value]) -> Result<(Vec<Value>, Vec<Value>)> {
    let mut jobs = runs.to_vec();
    let mut credentials = Vec::new();
    for job in &mut jobs {
        let label = job.as_object_mut().ok_or_else(denied)?.remove("_dispatch");
        match (host, label) {
            (Some(host), Some(mut item)) if item["policy"] == host.digest => {
                item.as_object_mut().ok_or_else(denied)?.remove("policy");
                credentials.push(item);
            }
            (None, None) => {}
            _ => {
                return Err(stale_plan(
                    "Dispatch authorization changed before execution",
                ));
            }
        }
    }
    Ok((jobs, credentials))
}

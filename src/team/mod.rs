//! Authenticated deployment for small, synthetic shared projects.
mod authorization;
mod autoscaling;
mod collector;
mod distribution;
mod governance;
mod grants;
mod identity;
mod intake;
mod invalidations;
mod jobs;
mod key_guard;
mod keys;
mod kit;
mod objectives;
mod placement;
mod placement_guard;
mod platform;
mod queue;
mod queue_sli;
mod registry;
mod registry_read;
mod retention;
mod snapshot_buffer;
mod storage;
mod study;
mod subject_lineage;
use aes_gcm::{
    Aes256Gcm, Nonce,
    aead::{Aead, Payload},
};
use anyhow::{Context, Result, anyhow, ensure};
use axum::{
    Json, Router,
    body::{Body, Bytes, to_bytes},
    extract::{Path as Route, State},
    http::{HeaderMap, Method, Request, StatusCode},
    response::{IntoResponse, Response},
    routing::get,
};
use base64::{Engine, engine::general_purpose::STANDARD};
use contextplay::{Config, Service};
use ed25519_dalek::{Signer, SigningKey};
use serde::Deserialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeMap, HashSet},
    env, fs,
    path::{Path, PathBuf},
    sync::Arc,
    time::{SystemTime, UNIX_EPOCH},
};
use tokio_postgres::{Client, NoTls, Transaction};
use tower::ServiceExt;
use tower_http::services::ServeDir;
use uuid::Uuid;

pub use jobs::worker;

/// Route only through the operator's local allowlist. Signed records never supply URLs.
pub async fn resolve_route(
    file: &Path,
    project: &str,
    post: bool,
    path: &str,
) -> Result<(String, i64, String)> {
    placement::resolve(file, project, collector::is_capture(post, path)).await
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Settings {
    #[serde(default)]
    region: String,
    placement: Option<placement::Policy>,
    federation: Option<identity::Federation>,
    #[serde(default)]
    governance: governance::Policy,
    #[serde(default)]
    objectives: objectives::Policy,
    #[serde(default)]
    collector: collector::Policy,
    source_grants: Option<PathBuf>,
    subject_lineage: Option<PathBuf>,
    database_env: String,
    signing_key_env: String,
    signing_key_id: Option<String>,
    signing_epoch: Option<u64>,
    objects: PathBuf,
    manifest_seconds: u32,
    review_seconds: i32,
    lease_seconds: i32,
    poll_ms: u64,
    #[serde(default)]
    queue: queue::Limits,
    #[serde(default)]
    autoscaling: autoscaling::Policy,
    tenants: Vec<Tenant>,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Tenant {
    name: String,
    key_env: Option<String>,
    envelope: Option<keys::Envelope>,
    #[serde(default = "queue::default_weight")]
    queue_weight: u32,
    members: Vec<Member>,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Member {
    actor: String,
    token_env: Option<String>,
    identity: Option<identity::Principal>,
    roles: Vec<String>,
    #[serde(default)]
    owns_bindings: Vec<String>,
}
#[derive(Clone)]
struct Access {
    tenant: String,
    scope: String,
    actor: String,
    roles: Vec<String>,
    owns_bindings: Vec<String>,
    token: Option<[u8; 32]>,
    identity: Option<identity::Principal>,
    session: Option<identity::Session>,
    cipher: Aes256Gcm,
}
struct Team {
    settings: Settings,
    config: Config,
    database: String,
    signer: SigningKey,
    members: Vec<Access>,
    key_guard: key_guard::Guard,
    placement_epochs: BTreeMap<String, i64>,
    governance_pins: BTreeMap<String, Option<String>>,
    reporter: objectives::Reporter,
    gate: collector::Gate,
    denials: authorization::Denials,
    streams: jobs::Streams,
    catalog_pins: Arc<BTreeMap<String, String>>,
}

fn secret(name: &str) -> Result<[u8; 32]> {
    STANDARD
        .decode(env::var(name).with_context(|| format!("Set {name}"))?)?
        .try_into()
        .map_err(|_| anyhow!("{name} must contain 32 Base64-encoded bytes"))
}

impl Access {
    fn can(&self, role: &str) -> bool {
        self.roles.iter().any(|r| r == role)
    }
    fn seal(&self, purpose: &str, bytes: &[u8]) -> Result<Vec<u8>> {
        let mut nonce = Nonce::default();
        getrandom::fill(&mut nonce).map_err(|_| anyhow!("Nonce generation failed"))?;
        let aad = format!("{}:{purpose}", self.scope);
        let data = self
            .cipher
            .encrypt(
                &nonce,
                Payload {
                    msg: bytes,
                    aad: aad.as_bytes(),
                },
            )
            .map_err(|_| anyhow!("sealing failed"))?;
        Ok([nonce.as_slice(), &data].concat())
    }
    fn open(&self, purpose: &str, data: &[u8]) -> Result<Vec<u8>> {
        ensure!(data.len() >= 28, "truncated artifact");
        let aad = format!("{}:{purpose}", self.scope);
        self.cipher
            .decrypt(
                <&Nonce<_>>::try_from(&data[..12]).map_err(|_| anyhow!("invalid artifact"))?,
                Payload {
                    msg: &data[12..],
                    aad: aad.as_bytes(),
                },
            )
            .map_err(|_| anyhow!("invalid artifact"))
    }
}

struct Prepared {
    settings: Settings,
    database: String,
    members: Vec<Access>,
    signer: SigningKey,
    bindings: BTreeMap<String, keys::Resolved>,
}

/// Apply a signed route set without starting an API, admitting work or
/// changing any of the application's existing identity and policy bindings.
pub async fn install_placement(config: Config, path: &Path) -> Result<Value> {
    let prepared = Prepared::read(&config, path, false)?;
    let mut db = Team::open_database(&prepared.database).await?;
    let tx = Team::migrate(&mut db).await?;
    let result =
        placement::install(&tx, &prepared.settings, &config, &prepared.members, path).await?;
    tx.commit().await?;
    Ok(result)
}

impl Prepared {
    fn read(config: &Config, path: &Path, dedicated: bool) -> Result<Self> {
        let mut settings: Settings = serde_yaml::from_slice(&fs::read(path)?)?;
        settings.governance.validate(config)?;
        settings.collector.validate(dedicated)?;
        settings.objectives.validate(&settings.region)?;
        if let Some(grants) = settings.source_grants.as_mut() {
            ensure!(
                !settings.region.trim().is_empty(),
                "Source grants require an operator region"
            );
            *grants = path
                .canonicalize()?
                .parent()
                .context("Invalid team directory")?
                .join(&*grants);
        }
        if let Some(lineage) = settings.subject_lineage.as_mut() {
            *lineage = path
                .canonicalize()?
                .parent()
                .context("Invalid team directory")?
                .join(&*lineage);
        }
        ensure!(
            settings.poll_ms > 0
                && settings.manifest_seconds > 0
                && settings.review_seconds > 0
                && settings.lease_seconds > 0,
            "Invalid team time limits"
        );
        settings.objects = path
            .canonicalize()?
            .parent()
            .unwrap()
            .join(&settings.objects);
        fs::create_dir_all(&settings.objects)?;
        let database = env::var(&settings.database_env).context("Set the team database URL")?;
        match (&settings.signing_key_id, settings.signing_epoch) {
            (None, None) => (),
            (Some(id), Some(1..=9_007_199_254_740_991))
                if (1..=64).contains(&id.len())
                    && id
                        .bytes()
                        .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_')) => {}
            _ => anyhow::bail!(
                "Configure a valid signing_key_id and positive signing_epoch together"
            ),
        }
        let signing = secret(&settings.signing_key_env)?;
        let signer = SigningKey::from_bytes(&signing);
        if let Some(policy) = &settings.placement {
            policy.validate(&settings.region, signer.verifying_key().to_bytes())?;
        }
        settings.queue.validate(&settings.tenants)?;
        settings.autoscaling.validate(settings.queue.running)?;
        if let Some(f) = settings.federation.as_mut() {
            f.configure(
                path.canonicalize()?
                    .parent()
                    .context("Invalid team directory")?,
                signer.verifying_key().to_bytes(),
            )?;
        }
        let mut members = vec![];
        let mut tokens = HashSet::new();
        let mut keys = HashSet::from([signing]);
        let directory = path.canonicalize()?;
        let directory = directory.parent().context("Invalid team directory")?;
        let mut bindings = std::collections::BTreeMap::new();
        let mut names = HashSet::new();
        for tenant in &settings.tenants {
            let key = keys::resolve(
                tenant,
                &config.project,
                &settings.region,
                directory,
                &mut keys,
            )?;
            ensure!(
                names.insert(&tenant.name) && !tenant.name.is_empty(),
                "Use unique tenant names and keys"
            );
            let mut actors = HashSet::new();
            let mut human_subjects = HashSet::new();
            for m in &tenant.members {
                ensure!(
                    actors.insert(&m.actor) && !m.actor.is_empty(),
                    "Use distinct nonempty actors"
                );
                governance::validate_ownership(m)?;
                if settings.governance.enabled
                    && let Some(principal) = &m.identity
                    && principal.kind == "human"
                {
                    ensure!(
                        human_subjects.insert((&principal.organization, &principal.subject)),
                        "Governance requires a unique actor per human subject"
                    );
                }
                let token = match (&settings.federation, &m.identity, &m.token_env) {
                    (None, None, Some(name)) => {
                        let raw = env::var(name).with_context(|| format!("Set {name}"))?;
                        let hash: [u8; 32] = Sha256::digest(&raw).into();
                        ensure!(
                            raw.len() >= 32 && tokens.insert(hash),
                            "Use unique tokens with at least 32 characters"
                        );
                        Some(hash)
                    }
                    (Some(f), Some(principal), None) => {
                        f.validate(principal)?;
                        None
                    }
                    _ => anyhow::bail!(
                        "Choose federation with identity mappings or static token_env members exclusively"
                    ),
                };
                ensure!(
                    m.roles
                        .iter()
                        .all(|r| governance::DUTIES.contains(&r.as_str())
                            || matches!(
                                r.as_str(),
                                "editor"
                                    | "viewer"
                                    | "reviewer"
                                    | "publisher"
                                    | "runtime"
                                    | "collector"
                                    | "payload"
                                    | "replay"
                                    | "labeler"
                                    | "eraser"
                                    | "operator"
                            )),
                    "Unknown role"
                );
                members.push(Access {
                    tenant: tenant.name.clone(),
                    actor: m.actor.clone(),
                    roles: m.roles.clone(),
                    owns_bindings: m.owns_bindings.clone(),
                    scope: json!([tenant.name, config.project]).to_string(),
                    token,
                    identity: m.identity.clone(),
                    session: None,
                    cipher: key.cipher.clone(),
                });
            }
            if !tenant.members.is_empty() {
                bindings.insert(json!([tenant.name, config.project]).to_string(), key);
            }
        }
        ensure!(!members.is_empty(), "No team members");
        Ok(Self {
            settings,
            database,
            members,
            signer,
            bindings,
        })
    }
}

impl Team {
    async fn migrate(db: &mut Client) -> Result<Transaction<'_>> {
        let migration = db.transaction().await?;
        migration
            .query_one(
                "SELECT pg_advisory_xact_lock(hashtext('contextplay.schema')::bigint)",
                &[],
            )
            .await?;
        let schema = concat!(
            include_str!("schema.sql"),
            "\n",
            include_str!("objectives.sql"),
            "\n",
            include_str!("distribution.sql"),
            "\n",
            include_str!("queue_sli.sql"),
            "\n",
            include_str!("intake.sql"),
            "\n",
            include_str!("registry.sql"),
            "\n",
            include_str!("placement.sql")
        );
        let revision = format!("{:x}", Sha256::digest(schema));
        let exists: bool = migration
            .query_one(
                "SELECT to_regclass('cp_schema_migrations') IS NOT NULL",
                &[],
            )
            .await?
            .get(0);
        if !exists
            || migration
                .query_opt(
                    "SELECT 1 FROM cp_schema_migrations WHERE revision=$1",
                    &[&revision],
                )
                .await?
                .is_none()
        {
            migration.batch_execute(schema).await?;
            migration
                .execute(
                    "INSERT INTO cp_schema_migrations(revision) VALUES ($1)",
                    &[&revision],
                )
                .await?;
        }
        Ok(migration)
    }

    async fn load(config: Config, path: &Path, dedicated: bool) -> Result<Arc<Self>> {
        let Prepared {
            settings,
            database,
            members,
            signer,
            bindings,
        } = Prepared::read(&config, path, dedicated)?;
        let mut db = Self::open_database(&database).await?;
        let migration = Self::migrate(&mut db).await?;
        let placement_epochs = placement::startup(&migration, &settings, &config, &members).await?;
        migration
            .execute(
                "INSERT INTO cp_queue_schedule(project) VALUES ($1) ON CONFLICT DO NOTHING",
                &[&config.project],
            )
            .await?;
        keys::bind_signer(&migration, &signer.to_bytes()).await?;
        key_guard::bind(&migration, &bindings, &members, &settings.objects).await?;
        if settings.placement.is_some() {
            placement::verify_volume(&migration, &settings, &members).await?;
        }
        Self::bind_members(&migration, &settings, &config.project).await?;
        let governance::Bindings {
            governance_pins,
            catalog_pins,
        } = governance::bind(&migration, &settings, &config, &members).await?;
        intake::bind(&migration, &settings, &members).await?;
        if settings.placement.is_some() {
            placement::startup(&migration, &settings, &config, &members).await?;
        }
        migration.commit().await?;
        let gate = collector::Gate::new(&settings.collector, &members, dedicated);
        Ok(Arc::new_cyclic(move |owner| Self {
            reporter: objectives::Reporter::new(&settings, &members, owner.clone()),
            gate,
            denials: Default::default(),
            streams: jobs::streams(&members),
            settings,
            config,
            database,
            signer,
            members,
            placement_epochs,
            key_guard: key_guard::Guard::new(db, bindings),
            governance_pins,
            catalog_pins,
        }))
    }

    // This connection has no placement lock. Only use with per-scope transaction
    // admission for background work or acquire a session guard via scoped().
    async fn control_db(&self) -> Result<Client> {
        let client = Self::open_database(&self.database).await?;
        self.key_guard.check(&client).await?;
        self.check_governance_connection(&client).await?;
        Ok(client)
    }

    async fn open_database(database: &str) -> Result<Client> {
        let (client, connection) = tokio_postgres::connect(database, NoTls).await?;
        tokio::spawn(async move {
            if connection.await.is_err() {
                eprintln!("ContextPlay lost its database connection")
            }
        });
        Ok(client)
    }

    fn manifest(&self, a: &Access, name: &str, channel: &Value) -> Result<Value> {
        let now = SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs();
        let mut expires = now + u64::from(self.settings.manifest_seconds);
        if name == "staging"
            && let Some((_, until)) = self.config.worker_pin()
        {
            expires = expires.min(until);
            ensure!(expires > now, "Staging worker review expired");
        }
        let payload = json!({"tenant":a.tenant,"project":self.config.project,"channel":name,
            "generation":channel["generation"],"revision":channel["revision"],"bundle":channel["bundle"],"expires_at":expires});
        self.signed_claims(payload, Some(now))
    }

    /// Separate slide indexes from platform receipts, retaining the original unkeyed wire format.
    fn signed_claims(&self, mut payload: Value, manifest_time: Option<u64>) -> Result<Value> {
        let message = if let Some(id) = &self.settings.signing_key_id {
            payload["format"] = json!(2);
            payload["key_id"] = json!(id);
            payload["epoch"] = json!(self.settings.signing_epoch);
            let mut bytes = if let Some(now) = manifest_time {
                payload["issued_at"] = json!(now);
                b"ContextPlay\0manifest\0v2\0".to_vec()
            } else {
                b"ContextPlay\0platform\0v2\0".to_vec()
            };
            bytes.extend(serde_json_canonicalizer::to_vec(&payload)?);
            bytes
        } else if manifest_time.is_some() {
            serde_json::to_vec(&payload)?
        } else {
            serde_json_canonicalizer::to_vec(&payload)?
        };
        let signature = self.signer.sign(&message);
        Ok(json!({"payload":payload,"signature":STANDARD.encode(signature.to_bytes())}))
    }
}

pub async fn router(cfg: Config, path: &Path, dedicated: bool) -> Result<Router> {
    let web = ServeDir::new(cfg.web_dir.clone());
    let team = Team::load(cfg, path, dedicated).await?;
    if !dedicated {
        team.refresh_static_review_epochs().await?;
    }
    objectives::start_maintenance(&team);
    eprintln!(
        "ContextPlay Ed25519 verification key {}",
        STANDARD.encode(team.signer.verifying_key().to_bytes())
    );
    if dedicated {
        return Ok(Router::new()
            .route(
                "/v1/projects/{project}/{*endpoint}",
                get(handle).post(handle),
            )
            .with_state(team));
    }
    Ok(Router::new()
        .route("/v1/auth/config",get(authorization::public))
        .route("/v1/auth/session",get(authorization::session))
        .route("/auth/callback",get(|| async {
            ([("referrer-policy","no-referrer"),("cache-control","no-store"),
              ("content-security-policy","default-src 'none'; script-src 'self'; base-uri 'none'; frame-ancestors 'none'")],
             axum::response::Html(r#"<!doctype html><html lang="en"><head><meta charset="utf-8"><title>ContextPlay sign-in</title><script src="/auth-callback.js" defer></script></head><body>Returning to ContextPlay…</body></html>"#))
        }))
        .route(
            "/v1/projects/{project}/{*endpoint}",
            get(handle).post(handle),
        )
        .fallback_service(web)
        .with_state(team))
}

fn error(status: StatusCode, code: &str, message: &str) -> Response {
    let mut response = (
        status,
        Json(json!({"code":code,"message":message,"trace_id":Uuid::new_v4()})),
    )
        .into_response();
    response
        .headers_mut()
        .insert("cache-control", "private, no-store".parse().unwrap());
    if status == StatusCode::UNAUTHORIZED {
        response.headers_mut().insert(
            "www-authenticate",
            r#"Bearer error="invalid_token""#.parse().unwrap(),
        );
    }
    response
}

const MOVE: &str = "channels/production/transitions";
const STAGE: &str = "channels/staging/manifest";
const PIN: &str = "channels/production/manifest";
const EVAL: &str = "evaluations";

async fn handle(
    State(t): State<Arc<Team>>,
    Route((project, path)): Route<(String, String)>,
    axum::extract::Query(page): axum::extract::Query<contextplay::HistoryQuery>,
    method: Method,
    headers: HeaderMap,
    body: Body,
) -> Response {
    let post = method == Method::POST;
    let contract = match kit::select(&headers, post, &path) {
        Ok(contract) => contract,
        Err(response) => return kit::finish(response).await,
    };
    let response = handle_project(t, project, path, page, post, headers, body, contract).await;
    if contract.is_some() {
        kit::finish(response).await
    } else {
        response
    }
}

#[allow(clippy::too_many_arguments)]
async fn handle_project(
    t: Arc<Team>,
    project: String,
    path: String,
    page: contextplay::HistoryQuery,
    post: bool,
    headers: HeaderMap,
    body: Body,
    contract: Option<kit::Operation>,
) -> Response {
    let started = std::time::Instant::now();
    if t.gate.dedicated != (t.settings.collector.split && collector::is_capture(post, &path)) {
        return error(
            StatusCode::NOT_FOUND,
            "NOT_FOUND",
            "Unknown route on this listener",
        );
    }
    let Some(ref a) = t.authenticate(&headers).await else {
        return error(
            StatusCode::UNAUTHORIZED,
            "UNAUTHORIZED",
            "A valid project credential is required",
        );
    };
    let epoch = t.placement_epochs[&a.scope];
    if !placement_guard::matches_epoch(&headers, epoch) {
        return placement_guard::unavailable();
    }
    let mut digests = headers.get_all("x-contextplay-placement-sha256").iter();
    let digest = digests.next().cloned();
    let invalid = match &digest {
        Some(expected) => {
            epoch == 0
                || !headers.contains_key("x-contextplay-placement-epoch")
                || digests.next().is_some()
                || t.confirm_route(&a.scope, expected).await.is_err()
        }
        None => epoch > 0 && t.check_destination(&a.scope).await.is_err(),
    };
    if invalid {
        return placement_guard::unavailable();
    }
    let measured = match contract {
        Some(kit::Operation::Channel) => PIN,
        Some(kit::Operation::Submit) => "jobs",
        _ => &path,
    };
    let sample = t.reporter.http(&a.scope, post, measured, started);
    let mut response =
        authenticated(&t, a, project, path, page, post, headers, body, contract).await;
    if epoch > 0
        && (response.status().is_success() || response.status() == StatusCode::NOT_MODIFIED)
    {
        if t.check_destination(&a.scope).await.is_err() {
            return placement_guard::unavailable();
        }
        response
            .headers_mut()
            .insert("x-contextplay-placement-epoch", epoch.into());
        if let Some(verified) = digest {
            response
                .headers_mut()
                .insert("x-contextplay-placement-sha256", verified);
        }
    }
    if let Some(sample) = sample {
        sample.finish(&response);
    }
    response
}

#[allow(clippy::too_many_arguments)]
async fn authenticated(
    t: &Arc<Team>,
    a: &Access,
    project: String,
    path: String,
    page: contextplay::HistoryQuery,
    post: bool,
    headers: HeaderMap,
    body: Body,
    contract: Option<kit::Operation>,
) -> Response {
    let path = match contract {
        Some(kit::Operation::Channel) => PIN.to_owned(),
        Some(kit::Operation::Cancel | kit::Operation::Events) => {
            path.replacen("experiments/", "jobs/", 1)
        }
        _ => path,
    };
    let acknowledgement = path
        .strip_prefix("runtime/")
        .and_then(|p| p.strip_suffix("/acknowledgements"))
        .filter(|id| post && !id.is_empty() && !id.contains('/'));
    let cancellation = path
        .strip_prefix("jobs/")
        .and_then(|suffix| suffix.strip_suffix("/cancel"))
        .filter(|id| !id.is_empty() && !id.contains('/'))
        .filter(|_| post);
    let allowed = match (post, path.as_str()) {
        (true, "plans") if contract.is_some() => a.can("replay") && a.can("payload"),
        (_, p) if p.starts_with("platform/") => platform::allowed(a, post, p),
        (false, PIN | STAGE) => a.can("runtime") || (a.can("viewer") && a.can("payload")),
        (false, "operations") => a.can("operator"),
        (_, p) if p.starts_with("runtime/") => {
            acknowledgement.is_some() && a.can("runtime") && t.settings.objectives.enabled
        }
        (false, p) if p.starts_with("invalidations/") => {
            a.can("runtime") || (a.can("viewer") && a.can("payload"))
        }
        (false, _) => a.can("viewer") && a.can("payload"),
        (true, MOVE) => a.can("publisher"),
        (true, "approvals") => a.can("reviewer"),
        (true, "events:batch") => a.can("collector") || a.can("editor"),
        (true, _) if cancellation.is_some() => a.can("replay") && a.can("payload"),
        (true, "replays:plan") => a.can("viewer") && a.can("payload"),
        (true, "experiments" | "evaluations" | "search" | "jobs") => {
            a.can("replay") && a.can("payload")
        }
        (true, "cases") => a.can("labeler") && a.can("payload"),
        _ => a.can("editor"),
    };
    if !allowed
        || project != t.config.project
        || !path
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || "-_:./@".contains(c))
        || path.split('/').any(|p| matches!(p, "" | "." | ".."))
    {
        t.denied(a, post, "FORBIDDEN").await;
        return error(
            StatusCode::FORBIDDEN,
            "FORBIDDEN",
            "No access to this operation",
        );
    }
    if authorization::sensitive(post, &path)
        && let Some(f) = &t.settings.federation
        && !t.current(a, true).await
    {
        t.denied(a, post, "STEP_UP_REQUIRED").await;
        let mut response = error(
            StatusCode::UNAUTHORIZED,
            "STEP_UP_REQUIRED",
            "Sign in again with a recent higher assurance authentication",
        );
        let challenge = format!(
            r#"Bearer error="insufficient_user_authentication", acr_values="{}", max_age="{}""#,
            f.step_up_acr, f.step_up_seconds
        );
        if let Ok(value) = challenge.parse() {
            response.headers_mut().insert("www-authenticate", value);
        }
        return response;
    }
    if !post
        && let Some(id) = path
            .strip_prefix("jobs/")
            .and_then(|s| s.strip_suffix("/events"))
    {
        let response = jobs::events(t.clone(), a, id, contract.is_some(), &headers).await;
        if !response.status().is_success() && response.status() != StatusCode::TOO_MANY_REQUESTS {
            t.denied(a, false, "JOB_ACCESS_DENIED").await;
        }
        return response;
    }
    let key = headers
        .get("idempotency-key")
        .and_then(|v| v.to_str().ok())
        .unwrap_or("");
    if post && cancellation.is_none() && !(1..=128).contains(&key.len()) {
        return error(
            StatusCode::BAD_REQUEST,
            "KEY_REQUIRED",
            "Supply an Idempotency-Key up to 128 characters",
        );
    }
    let capture = t.settings.collector.enabled && collector::is_capture(post, &path);
    let permit = if capture {
        let Some(slot) = t.gate.enter(&a.scope) else {
            let (code, info) = collector::busy();
            let mut response = error(
                code,
                "COLLECTOR_BUSY",
                info["message"].as_str().unwrap_or_default(),
            );
            response.headers_mut().insert("retry-after", 1u32.into());
            return response;
        };
        Some(slot)
    } else {
        None
    };
    let bytes = if capture {
        match collector::read(&t.settings.collector, &headers, body).await {
            Ok(b) => b,
            Err(response) => return response,
        }
    } else {
        match to_bytes(body, 2 * 1024 * 1024).await {
            Ok(b) => b,
            Err(_) => {
                return error(
                    StatusCode::PAYLOAD_TOO_LARGE,
                    "BODY_LIMIT",
                    "Request body exceeded the team limit",
                );
            }
        }
    };
    let wire_bytes = bytes.len();
    let component_revision = platform::component_revision(post, &path).is_some();
    let mut input = if post {
        if contract.is_some()
            || component_revision
            || path == "platform/workflows"
            || matches!(
                path.split('/').collect::<Vec<_>>().as_slice(),
                [
                    "platform",
                    "workflows",
                    _,
                    "binding-renames"
                        | "binding-archives"
                        | "revision-scan"
                        | "revision-collect"
                        | "binding-decisions"
                        | "plans"
                        | "experiments"
                        | "optimize"
                        | "jobs"
                ]
            )
        {
            match contextplay_plan::render::decode_unique(&bytes) {
                Ok(v) => v,
                Err(_) => {
                    return error(
                        StatusCode::BAD_REQUEST,
                        "INVALID_INPUT",
                        "Invalid or duplicate JSON",
                    );
                }
            }
        } else {
            match serde_json::from_slice::<Value>(&bytes) {
                Ok(v) => v,
                Err(_) => return error(StatusCode::BAD_REQUEST, "INVALID_INPUT", "Expected JSON"),
            }
        }
    } else if path.starts_with("platform/") || path.starts_with("invalidations/") {
        json!(&page)
    } else {
        Value::Null
    };
    drop(bytes);
    if component_revision {
        input = match contextplay::normalize_component_revision(input) {
            Ok(normalized) => normalized,
            Err(_) => {
                return error(
                    StatusCode::BAD_REQUEST,
                    "INVALID_INPUT",
                    "Supply one valid component replacement value or JSON text",
                );
            }
        };
    }
    if capture
        && input["events"].as_array().is_some_and(|events| {
            events.len()
                > t.settings
                    .collector
                    .batch_events
                    .min(if path == "events:batch" { 100 } else { 128 })
        })
    {
        return collector::oversized();
    }
    if contract == Some(kit::Operation::Transition) {
        input = match kit::transition(&headers, input) {
            Ok(v) => v,
            Err(response) => return response,
        };
    } else if (path == MOVE
        || (path.starts_with("platform/")
            && (path.ends_with("/transitions") || path.ends_with("/revoke"))))
        && post
    {
        let expected = headers
            .get("if-match")
            .and_then(|v| v.to_str().ok())
            .and_then(|s| s.trim_matches('"').parse::<u64>().ok());
        if expected.is_none() || expected != input["expected_generation"].as_u64() {
            return error(
                StatusCode::PRECONDITION_REQUIRED,
                "GENERATION_REQUIRED",
                "If-Match must equal expected_generation",
            );
        }
    }
    let result = if let Some(permit) = permit {
        // A disconnect during upload releases its slot. After a complete body,
        // keep both permits with the transaction through commit or rollback,
        // even if the client stops waiting for the response.
        let team = t.clone();
        let access = a.clone();
        let route = path.clone();
        let request_key = key.to_owned();
        let batch = std::mem::take(&mut input);
        tokio::spawn(async move {
            let _permit = permit;
            team.dispatch(&access, true, &route, &request_key, &batch, wire_bytes)
                .await
        })
        .await
        .map_err(anyhow::Error::from)
        .and_then(|reply| reply)
    } else if let Some(id) = cancellation {
        jobs::cancel(t, a, id, &input, contract.is_some()).await
    } else if let Some(workflow) = acknowledgement {
        if !t.permitted(a, workflow).await {
            Ok(grants::denied())
        } else {
            distribution::heartbeat(t, a, workflow, &input).await
        }
    } else if let Some(op) = contract {
        if key.starts_with("job-") {
            Ok(rejected("KEY_RESERVED", "Use a different idempotency key"))
        } else {
            t.execute(a, post, &path, key, &input, storage::Origin::Kit(op))
                .await
        }
    } else {
        t.dispatch(a, post, &path, key, &input, wire_bytes).await
    };
    if !t.current(a, authorization::sensitive(post, &path)).await {
        t.denied(a, post, "ACCESS_REVOKED").await;
        return error(
            StatusCode::UNAUTHORIZED,
            "ACCESS_REVOKED",
            "The current authorization is no longer valid",
        );
    }
    let retry = result
        .as_ref()
        .ok()
        .filter(|_| capture)
        .and_then(|(_, value)| value["retry_after_seconds"].as_u64())
        .and_then(|n| u32::try_from(n).ok())
        .unwrap_or(t.settings.queue.retry_seconds);
    let failure_class = objectives::failure_class(&result);
    let mut response = match result {
        Ok((code, mut value)) => {
            if !post && code.is_success() && path.starts_with("runs/") && path.ends_with("/calls") {
                value = match page.calls(value) {
                    Ok(calls) => calls,
                    Err(e) => return e.into_response(),
                };
            }
            if code == StatusCode::NOT_FOUND && path.starts_with("jobs/") {
                t.denied(a, post, "JOB_ACCESS_DENIED").await;
            }
            if code == StatusCode::FORBIDDEN {
                let reason = if value["code"] == "SOURCE_DENIED" {
                    "SOURCE_DENIED"
                } else {
                    "FORBIDDEN"
                };
                t.denied(a, post, reason).await;
            }
            if post && !code.is_success() {
                jobs::count_failure(t, &a.scope, &path, &input, &value).await;
            }
            if !code.is_success() && value.is_object() && value.get("trace_id").is_none() {
                value["trace_id"] = json!(Uuid::new_v4());
            }
            if code.is_success()
                && matches!(
                    contract,
                    Some(kit::Operation::Channel | kit::Operation::Transition)
                )
            {
                kit::channel(t, a, &headers, &value, post)
            } else if code.is_success() && !post && matches!(path.as_str(), PIN | STAGE) {
                // Hash the exact signed representation. A renewal changes the lease and the ETag.
                let tag = format!(r#""{:x}""#, Sha256::digest(value.to_string()));
                let matched = headers
                    .get("if-none-match")
                    .and_then(|v| v.to_str().ok())
                    .is_some_and(|v| v.split(',').any(|part| part.trim() == tag));
                let mut result = if matched {
                    StatusCode::NOT_MODIFIED.into_response()
                } else {
                    (code, Json(value)).into_response()
                };
                result
                    .headers_mut()
                    .insert("etag", tag.parse().expect("hexadecimal tag"));
                result
            } else {
                (code, Json(value)).into_response()
            }
        }
        Err(e) if e.is::<placement_guard::Unavailable>() => placement_guard::unavailable(),
        Err(e) => {
            t.denied(a, post, "STORAGE_ERROR").await;
            eprintln!("ContextPlay project operation failed: {e}");
            error(
                StatusCode::INTERNAL_SERVER_ERROR,
                "STORAGE_ERROR",
                "Unable to complete this operation",
            )
        }
    };
    if let Some(class) = failure_class {
        response.extensions_mut().insert(class);
    }
    if response.status() == StatusCode::TOO_MANY_REQUESTS {
        response.headers_mut().insert("retry-after", retry.into());
    }
    response
        .headers_mut()
        .insert("cache-control", "private, no-store".parse().unwrap());
    response
}

type Reply = (StatusCode, Value);
fn rejected(code: &str, message: &str) -> Reply {
    (StatusCode::CONFLICT, json!({"code":code,"message":message}))
}

async fn local(
    service: Service,
    project: &str,
    post: bool,
    path: &str,
    key: &str,
    input: &Value,
) -> Result<Reply> {
    let mut request = Request::builder().uri(format!("/v1/projects/{project}/{path}"));
    if let Some(n) = input["expected_generation"].as_u64() {
        request = request.header("if-match", n);
    }
    let req = if post {
        request
            .method("POST")
            .header("content-type", "application/json")
            .header("idempotency-key", key)
            .body(Body::from(input.to_string()))?
    } else {
        request.body(Body::empty())?
    };
    let res = contextplay::router(service).oneshot(req).await?;
    let status = res.status();
    let bytes = to_bytes(res.into_body(), 32 * 1024 * 1024)
        .await
        .map_err(|e| anyhow!("{e}"))?;
    Ok((status,serde_json::from_slice(&bytes).unwrap_or_else(|_|json!({"code":"UNSUPPORTED_ENDPOINT","message":"Unknown endpoint or malformed request"}))))
}

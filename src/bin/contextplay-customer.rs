//! One opt-in, single-writer customer control endpoint. No application credentials.
#![forbid(unsafe_code)]

#[path = "customer/control.rs"]
mod control;
#[path = "customer/wire.rs"]
mod wire;

use anyhow::{Result, ensure};
use axum::{
    Json, Router,
    body::{Body, to_bytes},
    extract::{Path, State},
    http::{HeaderMap, StatusCode},
    response::{IntoResponse, Response},
    routing::post,
};
use base64::{Engine, engine::general_purpose::STANDARD};
use clap::Parser;
use ed25519_dalek::{Signature, Signer, SigningKey, VerifyingKey};
use rusqlite::{Connection, OpenFlags, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeMap, BTreeSet},
    env, fs,
    net::SocketAddr,
    path::PathBuf,
    sync::{Arc, Mutex},
    time::{Duration, SystemTime, UNIX_EPOCH},
};
use tokio::{net::TcpListener, sync::Semaphore};
use wire::*;

const REQUEST: &[u8] = b"ContextPlay\0customer-request\0v1\0";
const RESPONSE: &[u8] = b"ContextPlay\0customer-response\0v1\0";
const SIGNATURE: &str = "x-contextplay-signature";
const WINDOW: i64 = 15;

#[derive(Parser)]
struct Args {
    /// Local operator configuration. No secrets in command arguments.
    #[arg(long)]
    config: PathBuf,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Member {
    public_key: String,
    inventory: Inventory,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Settings {
    listen: SocketAddr,
    database: PathBuf,
    signing_key_env: String,
    tenant: String,
    project: String,
    region: String,
    operators: BTreeMap<String, String>,
    workers: BTreeMap<String, Member>,
    tasks: Vec<Task>,
    heartbeat_seconds: u32,
    lease_seconds: u32,
    max_attempts: u32,
    max_running: u32,
    max_jobs: u32,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Request {
    control: String,
    tenant: String,
    region: String,
    project: String,
    actor: String,
    op: String,
    timestamp: i64,
    nonce: String,
    body: Value,
}

struct Service {
    policy: Policy,
    db: Mutex<Connection>,
    keys: BTreeMap<String, VerifyingKey>,
    signer: SigningKey,
    pending: Arc<Semaphore>,
}

fn label(s: &str) -> bool {
    (1..=64).contains(&s.len())
        && s.as_bytes()[0].is_ascii_alphanumeric()
        && s.bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"._-".contains(&b))
}

fn decode<const N: usize>(text: &str) -> Result<[u8; N]> {
    let bytes = STANDARD.decode(text)?;
    ensure!(STANDARD.encode(&bytes) == text && bytes.len() == N);
    Ok(bytes.try_into().expect("checked size"))
}

fn clock() -> Result<i64> {
    Ok(SystemTime::now()
        .duration_since(UNIX_EPOCH)?
        .as_secs()
        .try_into()?)
}

impl Service {
    fn open(path: &std::path::Path) -> Result<(SocketAddr, Self)> {
        ensure!(fs::metadata(path)?.len() <= 1_048_576);
        let cfg: Settings = serde_yaml::from_slice(&fs::read(path)?)?;
        ensure!(cfg.listen.ip().is_loopback());
        ensure!(label(&cfg.tenant) && label(&cfg.project) && label(&cfg.region));
        ensure!((2..=120).contains(&cfg.heartbeat_seconds));
        ensure!((cfg.heartbeat_seconds..=600).contains(&cfg.lease_seconds));
        ensure!((1..=5).contains(&cfg.max_attempts));
        ensure!((1..=128).contains(&cfg.max_running));
        ensure!((cfg.max_running..=10000).contains(&cfg.max_jobs));
        ensure!((1..=64).contains(&cfg.operators.len()));
        ensure!((1..=64).contains(&cfg.workers.len()));
        ensure!((1..=256).contains(&cfg.tasks.len()));
        let signer = SigningKey::from_bytes(&decode(&env::var(&cfg.signing_key_env)?)?);
        let pin = STANDARD.encode(signer.verifying_key().as_bytes());
        let mut roster = cfg.operators;
        let mut workers = BTreeMap::new();
        for (name, member) in cfg.workers {
            ensure!(roster.insert(name.clone(), member.public_key).is_none());
            let i = member.inventory;
            ensure!(is_digest(&i.application) && is_digest(&i.cli));
            ensure!(i.codec == "slides-v1" && i.framework == "contextplay-0.1.0");
            ensure!((1..=128).contains(&i.cpu) && (64..=1_048_576).contains(&i.memory_mb));
            ensure!((1..=16).contains(&i.slots));
            workers.insert(name, i);
        }
        let authority = digest(&(&pin, &roster))?;
        let mut used = BTreeSet::from([pin]);
        let mut keys = BTreeMap::new();
        for (actor, pk) in roster {
            let key = VerifyingKey::from_bytes(&decode(&pk)?)?;
            ensure!(label(&actor) && !key.is_weak() && used.insert(pk));
            keys.insert(actor, key);
        }
        for task in &cfg.tasks {
            ensure!(is_digest(&task.artifact) && is_digest(&task.policy));
            ensure!(task.cpu > 0 && task.memory_mb >= 64);
            ensure!((1..=9_007_199_254_740_991).contains(&task.policy_expires_at));
            ensure!(workers.values().any(|i| i.supports(task)));
            let calls = match task.scope.as_str() {
                "prompt" => 1,
                "workflow" => 2,
                _ => anyhow::bail!("unsupported scope"),
            };
            ensure!(task.max_calls == calls * if task.compare { 2 } else { 1 });
        }
        let policy = Policy {
            tenant: cfg.tenant,
            project: cfg.project,
            region: cfg.region,
            workers,
            tasks: cfg.tasks,
            heartbeat_seconds: cfg.heartbeat_seconds,
            lease_seconds: cfg.lease_seconds,
            max_attempts: cfg.max_attempts,
            max_running: cfg.max_running,
            max_jobs: cfg.max_jobs,
            authority,
        };
        // Accept a plain filename beside the operator settings, never a URI,
        // SQLite special name, link, device or shared parent directory.
        ensure!(cfg.database.to_str().is_some_and(label));
        let parent = path
            .canonicalize()?
            .parent()
            .expect("configuration file")
            .to_owned();
        #[cfg(unix)]
        {
            use std::os::unix::fs::MetadataExt;
            let metadata = parent.metadata()?;
            ensure!(
                metadata.uid() == rustix::process::geteuid().as_raw()
                    && metadata.mode() & 0o077 == 0
            );
        }
        let file = parent.join(cfg.database);
        ensure!(!file.is_symlink() && (!file.exists() || file.is_file()));
        let mut db = Connection::open_with_flags(
            &file,
            OpenFlags::SQLITE_OPEN_READ_WRITE
                | OpenFlags::SQLITE_OPEN_CREATE
                | OpenFlags::SQLITE_OPEN_NO_MUTEX
                | OpenFlags::SQLITE_OPEN_NOFOLLOW,
        )?;
        ensure!(file.is_file());
        db.busy_timeout(Duration::ZERO)?;
        // One connection retains the exclusive writer lock until shutdown.
        db.execute_batch(
            "PRAGMA locking_mode=EXCLUSIVE; PRAGMA synchronous=FULL; BEGIN EXCLUSIVE; COMMIT;",
        )?;
        let identity: i64 = db.query_row("PRAGMA application_id", [], |r| r.get(0))?;
        ensure!(
            identity == 0x43504331
                || (identity == 0
                    && db.query_row("SELECT count(*) FROM sqlite_master", [], |r| r
                        .get::<_, i64>(0))?
                        == 0)
        );
        db.execute_batch("PRAGMA application_id=0x43504331;
            CREATE TABLE IF NOT EXISTS customer_nonces (
                actor TEXT NOT NULL, nonce TEXT NOT NULL, expiry INTEGER NOT NULL,
                PRIMARY KEY(actor,nonce)
            ) WITHOUT ROWID;
            CREATE INDEX IF NOT EXISTS customer_expiry ON customer_nonces(expiry);
            CREATE TABLE IF NOT EXISTS customer_clock (id INTEGER PRIMARY KEY CHECK(id=1), last INTEGER NOT NULL);
            INSERT OR IGNORE INTO customer_clock VALUES(1,0);")?;
        control::initialize(&mut db, &policy)?;
        Ok((
            cfg.listen,
            Self {
                policy,
                db: Mutex::new(db),
                keys,
                signer,
                pending: Arc::new(Semaphore::new(32)),
            },
        ))
    }

    fn authenticate(&self, op: &str, raw: &[u8], signature: &str) -> Result<Request> {
        let req: Request = serde_json::from_slice(raw)?;
        ensure!(
            req.control == STANDARD.encode(self.signer.verifying_key().as_bytes())
                && req.tenant == self.policy.tenant
                && req.project == self.policy.project
                && req.region == self.policy.region
                && req.op == op
                && uuid::Uuid::parse_str(&req.nonce)?.to_string() == req.nonce
        );
        let key = self
            .keys
            .get(&req.actor)
            .ok_or_else(|| anyhow::anyhow!("unknown"))?;
        key.verify_strict(
            &[REQUEST, raw].concat(),
            &Signature::from_bytes(&decode(signature)?),
        )?;
        ensure!(serde_json_canonicalizer::to_vec(&req)? == raw);
        Ok(req)
    }

    fn handle(&self, req: &Request) -> Result<(u16, Value)> {
        let worker = self.policy.workers.contains_key(&req.actor);
        if !matches!(
            (worker, req.op.as_str()),
            (true, "enroll" | "pull" | "heartbeat" | "complete" | "fail")
                | (false, "submit" | "status" | "cancel")
        ) {
            return Ok((403, json!({"code":"FORBIDDEN"})));
        }
        let mut db = self.db.lock().map_err(|_| anyhow::anyhow!("unavailable"))?;
        let tx = db.transaction()?;
        let now = clock()?;
        if req.timestamp.abs_diff(now) > WINDOW as u64 {
            return Ok((401, json!({"code":"STALE_REQUEST"})));
        }
        if tx.execute(
            "UPDATE customer_clock SET last=?1 WHERE id=1 AND last<=?1",
            [now],
        )? != 1
        {
            return Ok((503, json!({"code":"CLOCK_UNAVAILABLE"})));
        }
        tx.execute("DELETE FROM customer_nonces WHERE expiry<?", [now])?;
        let n: i64 = tx.query_row(
            "SELECT count(*) FROM customer_nonces WHERE actor=?",
            [&req.actor],
            |r| r.get(0),
        )?;
        if n >= 2048 {
            return Ok((429, json!({"code":"TOO_MANY_REQUESTS"})));
        }
        if tx.execute(
            "INSERT OR IGNORE INTO customer_nonces VALUES(?,?,?)",
            params![req.actor, req.nonce, req.timestamp + WINDOW],
        )? != 1
        {
            return Ok((409, json!({"code":"REPLAY"})));
        }
        // A crash after this point spends the transport nonce. Retrying an operation
        // always uses a new nonce while preserving the submission or attempt key.
        tx.commit()?;
        let current = clock()?;
        if current < now || req.timestamp.abs_diff(current) > WINDOW as u64 {
            return Ok((409, json!({"code":"STALE_REQUEST"})));
        }
        control::apply(
            &mut db,
            &self.policy,
            &req.actor,
            &req.op,
            &req.body,
            current,
        )
    }

    fn respond(&self, raw: &[u8], (status, body): (u16, Value)) -> Result<Response> {
        let envelope = json!({"request_sha256":format!("{:x}",Sha256::digest(raw)),
                            "status":status,"timestamp":clock()?,"body":body});
        let bytes = serde_json_canonicalizer::to_vec(&envelope)?;
        let sig = STANDARD.encode(self.signer.sign(&[RESPONSE, &bytes].concat()).to_bytes());
        Ok((
            StatusCode::from_u16(status)?,
            [
                ("content-type", "application/json".to_owned()),
                ("cache-control", "no-store".to_owned()),
                (SIGNATURE, sig),
            ],
            bytes,
        )
            .into_response())
    }
}

async fn endpoint(
    State(service): State<Arc<Service>>,
    Path(op): Path<String>,
    headers: HeaderMap,
    body: Body,
) -> Response {
    let denied = || (StatusCode::UNAUTHORIZED, Json(json!({"code":"DENIED"}))).into_response();
    let Some(signature) = headers.get(SIGNATURE).and_then(|v| v.to_str().ok()) else {
        return denied();
    };
    if headers.get_all(SIGNATURE).iter().count() != 1 {
        return denied();
    }
    let Ok(permit) = service.pending.clone().try_acquire_owned() else {
        return StatusCode::TOO_MANY_REQUESTS.into_response();
    };
    let raw = match tokio::time::timeout(Duration::from_secs(2), to_bytes(body, 16384)).await {
        Ok(Ok(raw)) => raw,
        Ok(Err(_)) => return StatusCode::PAYLOAD_TOO_LARGE.into_response(),
        Err(_) => return StatusCode::REQUEST_TIMEOUT.into_response(),
    };
    let signature = signature.to_owned();
    tokio::task::spawn_blocking(move || {
        let _permit = permit;
        let Ok(request) = service.authenticate(&op, &raw, &signature) else {
            return denied();
        };
        let result = service
            .handle(&request)
            .unwrap_or_else(|_| (503, json!({"code":"UNAVAILABLE"})));
        service
            .respond(&raw, result)
            .unwrap_or_else(|_| StatusCode::SERVICE_UNAVAILABLE.into_response())
    })
    .await
    .unwrap_or_else(|_| StatusCode::SERVICE_UNAVAILABLE.into_response())
}

#[tokio::main]
async fn main() -> Result<()> {
    let args = Args::parse();
    let (addr, service) = Service::open(&args.config)
        .map_err(|_| anyhow::anyhow!("Customer control configuration or ledger rejected"))?;
    let app = Router::new()
        .route("/v1/customer/{op}", post(endpoint))
        .with_state(Arc::new(service));
    let listener = TcpListener::bind(addr).await?;
    eprintln!(
        "ContextPlay customer control at http://{}",
        listener.local_addr()?
    );
    axum::serve(listener, app).await?;
    Ok(())
}

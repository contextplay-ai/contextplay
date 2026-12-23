//! Bounded optional observations for authenticated project calls. No payloads,
//! untrusted labels or user identifiers enter the recorder.
use super::*;
use std::{
    sync::atomic::{AtomicU64, Ordering::Relaxed},
    time::{Duration, Instant},
};
use tokio::sync::mpsc;
mod report;
pub(super) use report::read;

#[derive(Deserialize)]
#[serde(default, deny_unknown_fields)]
pub(super) struct Policy {
    pub(super) enabled: bool,
    pub(super) queue_ms: i64,
    pub(super) distribution: distribution::Policy,
    cell: String,
    deployment: String,
    registry_success: f64,
    registry_ms: u32,
    plan_ms: u32,
    capture_ms: u32,
    capture_success: f64,
    plan_success: f64,
    short_minutes: i64,
    long_minutes: i64,
    min_requests: i64,
    burn_multiple: f64,
    buffer: usize,
}

impl Default for Policy {
    fn default() -> Self {
        Self {
            enabled: false,
            queue_ms: 10_000,
            distribution: Default::default(),
            cell: "local".into(),
            deployment: env!("CARGO_PKG_VERSION").into(),
            registry_success: 0.9995,
            registry_ms: 150,
            plan_ms: 500,
            capture_ms: 60000,
            capture_success: 0.999,
            plan_success: 0.95,
            short_minutes: 5,
            long_minutes: 60,
            min_requests: 20,
            burn_multiple: 14.4,
            buffer: 4096,
        }
    }
}

impl Policy {
    pub(super) fn validate(&self, region: &str) -> Result<()> {
        self.distribution.validate()?;
        let label = |s: &str| {
            (1..=48).contains(&s.len())
                && s.bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b"-_.".contains(&b))
        };
        ensure!(
            label(&self.cell)
                && label(&self.deployment)
                && (!self.enabled || region.is_empty() || label(region)),
            "Invalid objective labels"
        );
        ensure!(
            [
                self.registry_success,
                self.plan_success,
                self.capture_success
            ]
            .into_iter()
            .all(|p| p > 0.0 && p < 1.0)
                && (1..=86_400_000).contains(&self.queue_ms)
                && [self.registry_ms, self.plan_ms, self.capture_ms]
                    .into_iter()
                    .all(|v| (1..=86_400_000).contains(&v))
                && (1..=65536).contains(&self.buffer)
                && (1..=1440).contains(&self.short_minutes)
                && (self.short_minutes + 1..=43200).contains(&self.long_minutes)
                && (1..=1_000_000_000).contains(&self.min_requests)
                && (1.0..=100000.0).contains(&self.burn_multiple),
            "Invalid service objective thresholds"
        );
        Ok(())
    }

    fn target(&self, name: &str) -> u32 {
        match name {
            "summary" | "trace" | "observation" | "capture" => self.capture_ms,
            "plan" => self.plan_ms,
            _ => self.registry_ms,
        }
    }
}

fn labels(settings: &Settings) -> Value {
    let policy = &settings.objectives;
    let region = if settings.region.is_empty() {
        "local"
    } else {
        &settings.region
    };
    json!({"region":region,"cell":policy.cell,"deployment":policy.deployment,"service":"contextplay"})
}

fn profile(settings: &Settings) -> String {
    let p = &settings.objectives;
    let v = json!([
        "contextplay.objectives.v1",
        labels(settings),
        p.registry_ms,
        p.plan_ms,
        p.capture_ms
    ]);
    format!("{:x}", Sha256::digest(v.to_string()))
}

/// Only route templates designate surfaces. For example, a workflow named
/// 'plans' or a path suffix supplied by a caller never creates a metric.
fn surface(post: bool, path: &str) -> Option<&'static str> {
    if collector::is_capture(post, path) {
        return Some("capture");
    }
    let parts = path.split('/').collect::<Vec<_>>();
    match (post, parts.as_slice()) {
        (
            false,
            ["channels", "production" | "staging", "manifest"]
            | ["invalidations", _]
            | ["platform", "workflows"]
            | ["platform", "workflows", _]
            | [
                "platform",
                "workflows",
                _,
                "environments" | "branches" | "versions" | "reviews" | "audit",
                ..,
            ],
        )
        | (true, ["platform", "workflows", _, "resolve"]) => Some("registry_read"),
        (
            true,
            ["channels", "production", "transitions"]
            | ["approvals"]
            | ["platform", "workflows"]
            | [
                "platform",
                "workflows",
                _,
                "transitions"
                | "reviews"
                | "signoffs"
                | "followups"
                | "exceptions"
                | "exception-decisions"
                | "revoke"
                | "versions"
                | "merge"
                | "branches",
            ],
        ) => Some("registry_write"),
        (true, ["plans" | "replays:plan"] | ["platform", "workflows", _, "plans"]) => Some("plan"),
        (true, ["jobs"] | ["platform", "workflows", _, "jobs"]) => Some("queue"),
        _ => None,
    }
}

#[derive(Clone, Copy)]
pub(super) struct Failure(&'static str);

pub(super) fn failure_class(result: &Result<Reply>) -> Option<Failure> {
    let Ok((status, value)) = result else {
        return None;
    };
    if status.is_success() {
        return None;
    }
    match value["code"].as_str()? {
        "QUEUE_FULL" | "OVERLOADED" => Some(Failure("overloaded")),
        "TIMEOUT" | "WORKER_TIMEOUT" => Some(Failure("timeout")),
        "BUDGET_EXCEEDED"
            if matches!(
                value["message"].as_str(),
                Some(
                    "Workflow worker exceeded the configured runtime limit"
                        | "LangGraph worker exceeded the configured time budget"
                )
            ) =>
        {
            Some(Failure("timeout"))
        }
        "WORKER_UNTRUSTED" | "STORAGE_ERROR" | "WORKER_ERROR" => Some(Failure("error")),
        _ => None,
    }
}

fn outcome(code: StatusCode) -> &'static str {
    match code {
        StatusCode::NOT_MODIFIED => "ok",
        StatusCode::UNAUTHORIZED | StatusCode::FORBIDDEN => "denied",
        StatusCode::TOO_MANY_REQUESTS => "limited",
        StatusCode::CONFLICT | StatusCode::PRECONDITION_FAILED => "conflict",
        StatusCode::REQUEST_TIMEOUT | StatusCode::GATEWAY_TIMEOUT => "timeout",
        StatusCode::SERVICE_UNAVAILABLE => "overloaded",
        status if status.is_server_error() => "error",
        status if status.is_success() => "ok",
        _ => "invalid",
    }
}

#[derive(Default)]
struct Health {
    pending: AtomicU64,
    dropped: AtomicU64,
    unconfirmed: AtomicU64,
    gap: std::sync::atomic::AtomicBool,
    last_loss: AtomicU64,
}

impl Health {
    fn seconds() -> u64 {
        static ORIGIN: std::sync::OnceLock<Instant> = std::sync::OnceLock::new();
        1 + ORIGIN.get_or_init(Instant::now).elapsed().as_secs()
    }
    fn lost(&self) {
        self.last_loss.fetch_max(Self::seconds(), Relaxed);
        self.gap.store(true, Relaxed);
    }
    fn recent_loss(&self) -> bool {
        let last = self.last_loss.load(Relaxed);
        last > 0 && Self::seconds().saturating_sub(last) < 30 * 86400
    }
}

struct Sample {
    health: Arc<Health>,
    scope: String,
    surface: &'static str,
    outcome: &'static str,
    upper_ms: u32,
    count: u64,
    at: Instant,
}

pub(super) struct Reporter {
    sink: Option<mpsc::Sender<Sample>>,
    health: BTreeMap<String, Arc<Health>>,
    bins: Vec<u32>,
}

pub(super) struct Request<'a> {
    reporter: &'a Reporter,
    scope: &'a str,
    name: &'static str,
    start: Instant,
    recorded: bool,
}

impl Request<'_> {
    pub(super) fn finish(mut self, response: &Response) {
        let class = response
            .extensions()
            .get::<Failure>()
            .map_or_else(|| outcome(response.status()), |f| f.0);
        self.reporter
            .record(self.scope, self.name, class, self.start.elapsed(), 1);
        self.recorded = true;
    }
}
impl Drop for Request<'_> {
    fn drop(&mut self) {
        if !self.recorded {
            self.reporter.record(
                self.scope,
                self.name,
                "interrupted",
                self.start.elapsed(),
                1,
            );
        }
    }
}

impl Reporter {
    pub(super) fn new(
        settings: &Settings,
        members: &[Access],
        owner: std::sync::Weak<Team>,
    ) -> Self {
        let p = &settings.objectives;
        let mut reporter = Self {
            sink: None,
            health: Default::default(),
            bins: vec![],
        };
        if p.enabled {
            reporter.bins = vec![
                1,
                5,
                10,
                25,
                50,
                100,
                150,
                250,
                500,
                1000,
                2000,
                5000,
                10000,
                30000,
                60000,
                300000,
                p.registry_ms,
                p.plan_ms,
                p.capture_ms,
            ];
            reporter.bins.sort_unstable();
            reporter.bins.dedup();
            for member in members {
                reporter.health.entry(member.scope.clone()).or_default();
            }
            let (sender, receiver) = mpsc::channel(p.buffer);
            tokio::spawn(export(
                owner,
                profile(settings),
                reporter.health.clone(),
                receiver,
            ));
            reporter.sink = Some(sender);
        }
        reporter
    }

    pub(super) fn http<'a>(
        &'a self,
        scope: &'a str,
        post: bool,
        path: &str,
        start: Instant,
    ) -> Option<Request<'a>> {
        self.sink.as_ref()?;
        Some(Request {
            reporter: self,
            scope,
            name: surface(post, path)?,
            start,
            recorded: false,
        })
    }

    // Called only after project commit, never on a cached receipt. Weight
    // each batch by accepted records. Duplicates cannot boost freshness.
    pub(super) fn committed(&self, scope: &str, path: &str, value: &Value, elapsed: Duration) {
        let name = match path {
            "events:batch" => "summary",
            _ if path.ends_with("/events:batch") => "trace",
            _ if path.ends_with("/observations") => "observation",
            _ => return,
        };
        for (field, result) in [("accepted", "ok"), ("duplicate", "duplicate")] {
            if let Some(count) = value[field].as_u64().filter(|c| *c > 0) {
                self.record(scope, name, result, elapsed, count);
            }
        }
    }

    fn record(
        &self,
        scope: &str,
        name: &'static str,
        result: &'static str,
        elapsed: Duration,
        count: u64,
    ) {
        let Some(tx) = &self.sink else { return };
        let Some(health) = self.health.get(scope) else {
            return;
        };
        let upper_ms = self
            .bins
            .iter()
            .copied()
            .find(|v| elapsed <= Duration::from_millis((*v).into()))
            .unwrap_or(0);
        let sample = Sample {
            health: Arc::clone(health),
            scope: scope.into(),
            surface: name,
            outcome: result,
            upper_ms,
            count,
            at: Instant::now(),
        };
        health.pending.fetch_add(1, Relaxed);
        if tx.try_send(sample).is_err() {
            health.dropped.fetch_add(1, Relaxed);
            health.lost();
            health.pending.fetch_sub(1, Relaxed);
        }
    }
}

// Batch separately from the request and project transactions. Never retry an
// uncertain increment. Use the DB clock minus local time spent waiting to export.
async fn export(
    owner: std::sync::Weak<Team>,
    profile: String,
    health: BTreeMap<String, Arc<Health>>,
    mut rx: mpsc::Receiver<Sample>,
) {
    let mut batch = Vec::with_capacity(256);
    let mut connection = None;
    loop {
        match tokio::time::timeout(Duration::from_secs(5), rx.recv()).await {
            Ok(Some(first)) => batch.push(first),
            Ok(None) => break,
            Err(_) => {
                if let Some(service) = owner.upgrade() {
                    flush_gaps(&service, &profile, &health).await;
                }
                continue;
            }
        }
        tokio::time::sleep(Duration::from_millis(35)).await;
        while batch.len() < 256 {
            match rx.try_recv() {
                Ok(sample) => batch.push(sample),
                Err(_) => break,
            }
        }
        let Some(team) = owner.upgrade() else {
            break;
        };
        let write = async {
            if connection.as_ref().is_none_or(Client::is_closed) {
                let c = Team::open_database(&team.database).await?;
                c.batch_execute("SET lock_timeout='250ms'; SET statement_timeout='1s'")
                    .await?;
                connection = Some(c);
            }
            let tx = connection
                .as_mut()
                .context("Missing telemetry connection")?
                .transaction()
                .await?;
            let requested: std::collections::BTreeSet<_> =
                batch.iter().map(|sample| sample.scope.as_str()).collect();
            let mut permitted = std::collections::BTreeSet::new();
            for scope in requested {
                if placement::eligible(&team, &tx, scope).await? {
                    permitted.insert(scope);
                }
            }
            let body=Value::Array(batch.iter().filter(|s|permitted.contains(s.scope.as_str())).map(|s| json!({"scope":s.scope,"surface":s.surface,
                "outcome":s.outcome,"ms":s.upper_ms,"n":s.count,"age":s.at.elapsed().as_millis() as i64})).collect());
            tx.execute(include_str!("objectives/flush.sql"), &[&body, &profile])
                .await?;
            for scope in &permitted {
                team.check_placement(&tx, scope).await?;
            }
            tx.commit().await?;
            for sample in &batch {
                if !permitted.contains(sample.scope.as_str()) {
                    sample.health.unconfirmed.fetch_add(1, Relaxed);
                    sample.health.lost();
                }
            }
            Ok::<_, anyhow::Error>(())
        };
        let written = matches!(
            tokio::time::timeout(Duration::from_secs(2), write).await,
            Ok(Ok(()))
        );
        if !written {
            connection = None
        }
        if !written {
            for sample in &batch {
                sample.health.unconfirmed.fetch_add(1, Relaxed);
                sample.health.lost();
            }
        }
        if let Some(service) = owner.upgrade() {
            flush_gaps(&service, &profile, &health).await;
        }
        for sample in batch.drain(..) {
            sample.health.pending.fetch_sub(1, Relaxed);
        }
    }
}

// A saturated channel can drop every request for a quieter project. Sweep
// every configured scope, including those missing from this batch.
async fn flush_gaps(team: &Team, profile: &str, health: &BTreeMap<String, Arc<Health>>) {
    let losses: Vec<_> = health
        .iter()
        .filter_map(|(scope, h)| h.gap.swap(false, Relaxed).then_some(scope.as_str()))
        .collect();
    if losses.is_empty() {
        return;
    }
    let saved = tokio::time::timeout(
        Duration::from_millis(1500),
        persist_gap(team, &losses, profile),
    )
    .await;
    let saved = saved.ok().and_then(Result::ok).unwrap_or_default();
    // An ineligible scope is skipped, not saved. Keep its flag for the next sweep.
    for scope in losses.iter().filter(|scope| !saved.contains(scope)) {
        health[*scope].gap.store(true, Relaxed);
    }
}

/// Sweep even if a tenant stops sending signals. Keep optional work off the
/// publication path and drop the service reference while sleeping.
pub(super) fn start_maintenance(team: &Arc<Team>) {
    // Disabling new collection must not freeze earlier retention deadlines.
    let owner = Arc::downgrade(team);
    tokio::spawn(async move {
        while let Some(service) = owner.upgrade() {
            let _ = tokio::time::timeout(Duration::from_secs(4), maintain(&service)).await;
            drop(service);
            tokio::time::sleep(Duration::from_secs(60)).await;
        }
    });
}

async fn maintain(team: &Team) -> Result<()> {
    let mut connection = team.control_db().await?;
    let db = connection.transaction().await?;
    let mut scopes = Vec::new();
    for scope in team.placement_epochs.keys() {
        if placement::eligible(team, &db, scope).await? {
            scopes.push(scope);
        }
    }
    db.batch_execute("SET LOCAL lock_timeout='250ms'; SET LOCAL statement_timeout='1500ms'")
        .await?;
    db.execute(
        "DELETE FROM cp_distribution_signals WHERE ctid IN (
        SELECT ctid FROM cp_distribution_signals WHERE scope=ANY($1)
        AND observed_at <= statement_timestamp()-$2::int*interval '1 second'
        ORDER BY observed_at LIMIT 10000 FOR UPDATE SKIP LOCKED)",
        &[
            &scopes,
            &team.settings.objectives.distribution.retention_seconds,
        ],
    )
    .await?;
    db.execute(
        "DELETE FROM cp_objective_minutes WHERE ctid IN (
        SELECT ctid FROM cp_objective_minutes WHERE scope=ANY($1)
        AND minute<=floor(extract(epoch FROM statement_timestamp())/60)::bigint-43200
        ORDER BY minute LIMIT 10000 FOR UPDATE SKIP LOCKED)",
        &[&scopes],
    )
    .await?;
    db.execute(
        "DELETE FROM cp_objective_gaps WHERE scope=ANY($1)
        AND last_loss <= statement_timestamp()-interval '30 days'",
        &[&scopes],
    )
    .await?;
    for scope in scopes {
        team.check_placement(&db, scope).await?;
    }
    db.commit().await?;
    Ok(())
}

/// Return the scopes whose loss is now durable.
async fn persist_gap<'a>(
    team: &Team,
    requested: &[&'a str],
    profile: &str,
) -> Result<Vec<&'a str>> {
    let mut connection = Team::open_database(&team.database).await?;
    let db = connection.transaction().await?;
    let mut scopes = Vec::new();
    for scope in requested {
        if placement::eligible(team, &db, scope).await? {
            scopes.push(*scope);
        }
    }
    db.batch_execute("SET LOCAL lock_timeout='250ms'; SET LOCAL statement_timeout='1s'")
        .await?;
    db.execute(
        "INSERT INTO cp_objective_gaps(scope,profile,last_loss)
          SELECT unnest($1::text[]),$2,statement_timestamp() ON CONFLICT(scope,profile)
          DO UPDATE SET last_loss=greatest(cp_objective_gaps.last_loss,excluded.last_loss)",
        &[&scopes, &profile],
    )
    .await?;
    for scope in &scopes {
        team.check_placement(&db, scope).await?;
    }
    db.commit().await?;
    Ok(scopes)
}

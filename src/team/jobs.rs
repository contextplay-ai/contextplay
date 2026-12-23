//! The queue holds synthetic runs only. An expired attempt cannot publish a result.
use super::*;
use std::time::Duration;
use tokio::sync::Semaphore;

pub(super) struct Claim {
    pub id: String,
    pub fence: i64,
    pub payload: Value,
    pub charge: String,
}

fn workflow_for_job(
    team: &Team,
    a: &Access,
    id: &str,
    workflow: Option<String>,
    request: &[u8],
) -> Result<String> {
    if let Some(workflow) = workflow {
        return Ok(workflow);
    }
    if team.settings.source_grants.is_some() {
        let payload: Value = serde_json::from_slice(&a.open(&format!("job:{id}"), request)?)?;
        if let Some(workflow) = payload["path"]
            .as_str()
            .and_then(|path| path.strip_prefix("platform/workflows/"))
            .and_then(|path| path.split('/').next())
        {
            return Ok(workflow.to_owned());
        }
    }
    Ok(grants::SLIDES.to_owned())
}

fn unknown_job() -> Reply {
    (
        StatusCode::NOT_FOUND,
        json!({"code":"NOT_FOUND","message":"Unknown job"}),
    )
}

pub(super) async fn lookup(
    team: &Team,
    tx: &Transaction<'_>,
    a: &Access,
    id: &str,
) -> Result<Reply> {
    let Some(row) = tx
        .query_opt(
            "SELECT state,fence,result,platform_workflow,request,study_pages,reused_pages
             FROM cp_jobs WHERE scope=$1 AND id=$2",
            &[&a.scope, &id],
        )
        .await?
    else {
        return Ok(unknown_job());
    };
    if !team.current(a, false).await {
        return Ok(authorization::revoked());
    }
    let result: Option<Vec<u8>> = row.get(2);
    let workflow = workflow_for_job(team, a, id, row.get(3), row.get(4))?;
    if !team.permitted(a, &workflow).await {
        return Ok(grants::denied());
    }
    if result.is_some() && (workflow != grants::SLIDES || team.settings.source_grants.is_some()) {
        grants::record_read(tx, a, &workflow, grants::Read::Job).await?;
    }
    let value = match result {
        Some(data) => serde_json::from_slice(&a.open(&format!("result:{id}"), &data)?)?,
        None => Value::Null,
    };
    let mut body = json!({"id":id,"state":row.get::<_,String>(0),"attempt":row.get::<_,i64>(1),"result":value});
    if let Some(pages) = row.get::<_, Option<i64>>(5) {
        body["study_pages"] = json!(pages);
        body["reused_pages"] = json!(row.get::<_, i64>(6));
    }
    Ok((StatusCode::OK, body))
}

/// Cancel an owned job by locking its row independently of the project snapshot.
pub(super) async fn cancel(
    team: &Team,
    a: &Access,
    id: &str,
    input: &Value,
    kit_only: bool,
) -> Result<Reply> {
    if !input.as_object().is_some_and(|body| body.is_empty()) {
        return Ok((
            StatusCode::BAD_REQUEST,
            json!({"code":"INVALID_INPUT","message":"Supply an empty cancellation object"}),
        ));
    }
    let mut db = team.scoped(&a.scope).await?;
    let tx = db.transaction().await?;
    let Some(row) = tx
        .query_opt(
            "SELECT state,fence,platform_workflow,request,study_pages FROM cp_jobs
        WHERE scope=$1 AND id=$2 AND actor=$3 FOR UPDATE",
            &[&a.scope, &id, &a.actor],
        )
        .await?
    else {
        return Ok(unknown_job());
    };
    if kit_only && !kit::belongs(a, id, row.get(3))? {
        return Ok(unknown_job());
    }
    let workflow = workflow_for_job(team, a, id, row.get(2), row.get(3))?;
    if !team.permitted(a, &workflow).await {
        return Ok(grants::denied());
    }
    if !team.current(a, false).await {
        return Ok(authorization::revoked());
    }
    let state: String = row.get(0);
    match state.as_str() {
        "queued" | "running" => {
            tx.execute(
                "UPDATE cp_jobs SET state='cancelled',lease_until=NULL,result=NULL,
                    study_head=NULL,study_checkpoint_bytes=0
                WHERE scope=$1 AND id=$2",
                &[&a.scope, &id],
            )
            .await?;
            if row.get::<_, Option<i64>>(4).is_some() {
                study::cleanup(team, &tx, &a.scope, id).await?;
            }
        }
        "cancelled" => {}
        _ => return Ok(rejected("JOB_TERMINAL", "This job already finished")),
    }
    if !team.current(a, false).await {
        return Ok(authorization::revoked());
    }
    if !team.permitted(a, &workflow).await {
        return Ok(grants::denied());
    }
    team.commit_scoped(tx, &a.scope).await?;
    Ok((
        StatusCode::OK,
        if kit_only {
            json!({"id":id,"state":"cancelled"})
        } else {
            json!({"id":id,"state":"cancelled","attempt":row.get::<_, i64>(1)})
        },
    ))
}

pub(super) async fn live(tx: &Transaction<'_>, scope: &str, claim: &Claim) -> Result<bool> {
    Ok(tx.query_opt("SELECT 1 FROM cp_jobs
        WHERE scope=$1 AND id=$2 AND fence=$3 AND state='running' AND lease_until>clock_timestamp()",
        &[&scope, &claim.id, &claim.fence]).await?.is_some())
}

pub(super) async fn finish(
    team: &Team,
    tx: &Transaction<'_>,
    scope: &str,
    claim: &Claim,
    state: &str,
    bytes: &[u8],
) -> Result<bool> {
    // The page table can be locked independently of the queue. Erase only
    // for a study, then check the lease again in the final update. Callers
    // roll back the whole transaction if the fence is lost during cleanup.
    if claim.payload["path"]
        .as_str()
        .and_then(study::workflow)
        .is_some()
    {
        if tx
            .query_opt(
                "SELECT 1 FROM cp_jobs WHERE scope=$1 AND id=$2 AND fence=$3
             AND state='running' AND lease_until>clock_timestamp() FOR UPDATE",
                &[&scope, &claim.id, &claim.fence],
            )
            .await?
            .is_none()
        {
            return Ok(false);
        }
        study::cleanup(team, tx, scope, &claim.id).await?;
    }
    let updated = tx
        .execute(
            "UPDATE cp_jobs SET state=$4,result=$5,lease_until=NULL,
                study_head=NULL,study_checkpoint_bytes=0
      WHERE scope=$1 AND id=$2 AND fence=$3 AND state='running' AND lease_until>clock_timestamp()",
            &[&scope, &claim.id, &claim.fence, &state, &bytes],
        )
        .await?;
    Ok(updated == 1)
}

impl Team {
    /// A renewal spanning expiry must be visible before the scheduler counts free slots.
    /// Registered work must also serialize with authority rotation.
    async fn check_lease_policy(
        &self,
        tx: &Transaction<'_>,
        scope: &str,
        claim: &Claim,
    ) -> Result<()> {
        tx.query_one(
            "SELECT project FROM cp_queue_schedule WHERE project=$1 FOR SHARE",
            &[&self.config.project],
        )
        .await?;
        if queue::registered_job(&claim.payload) {
            self.check_governance(tx, scope).await?;
        }
        Ok(())
    }

    async fn renew(&self, db: &mut Client, scope: &str, claim: &Claim) -> Result<u64> {
        let tx = db.transaction().await?;
        self.check_lease_policy(&tx, scope, claim).await?;
        let updated = tx.execute(
            "UPDATE cp_jobs SET lease_until=clock_timestamp()+$4::int*interval '1 second'
             WHERE scope=$1 AND id=$2 AND fence=$3 AND state='running' AND lease_until>clock_timestamp()",
            &[&scope, &claim.id, &claim.fence, &self.settings.lease_seconds],
        ).await?;
        self.commit_scoped(tx, scope).await?;
        Ok(updated)
    }

    async fn work_once(self: &Arc<Self>, db: &mut Client) -> Result<bool> {
        let Some(reservation) = self.claim(db).await? else {
            return Ok(false);
        };
        self.run_claim(reservation).await?;
        Ok(true)
    }

    /// Use a dedicated scoped session for exactly one committed lease.
    pub(super) async fn run_claim(self: &Arc<Self>, reservation: queue::Reservation) -> Result<()> {
        let queue::Reservation {
            job: row,
            charge,
            over_limit,
        } = reservation;
        let scope: String = row.get(0);
        // Keep the selected scope guarded while its job runs. Other tenants can transfer.
        let mut session = self.scoped(&scope).await?;
        let db = &mut session;
        let id: String = row.get(1);
        let actor: String = row.get(2);
        let owner = self
            .members
            .iter()
            .find(|a| a.scope == scope)
            .context("Unknown tenant")?;
        let claim = Claim {
            payload: serde_json::from_slice(&owner.open(&format!("job:{id}"), row.get(3))?)?,
            id,
            fence: row.get(4),
            charge,
        };
        let cost: Option<i64> = row.get(5);
        let allowance = claim.payload.get("allowance");
        let attributes_match = match cost {
            None => {
                allowance.is_none()
                    && self.config.worker_pin().is_none()
                    && !(self.governance_enabled() && queue::registered_job(&claim.payload))
            }
            Some(calls) => {
                allowance == Some(&self.allowance(&scope, &claim.payload, calls, row.get(6)))
            }
        };
        let actor_access = self.resume_access(&scope, &actor, &claim.payload).await;
        let (code, value) = match actor_access.as_ref() {
            Some(_) if !attributes_match => rejected(
                "INVALID_JOB",
                "Queue allowance differs from the sealed request",
            ),
            Some(_) if over_limit => {
                rejected("BUDGET_EXCEEDED", "Job exceeds the current queue allowance")
            }
            Some(a) if claim.fence <= 3 => {
                let key = format!("job-{}", claim.id);
                let task = self.execute(
                    a,
                    true,
                    claim.payload["path"].as_str().unwrap_or("experiments"),
                    &key,
                    &claim.payload["input"],
                    storage::Origin::Worker(&claim),
                );
                tokio::pin!(task);
                let interval = Duration::from_millis(self.settings.lease_seconds as u64 * 1000 / 3);
                loop {
                    tokio::select! {
                        result=&mut task => break result?,
                        _=tokio::time::sleep(interval)=>{
                            let renewal=self.renew(db, &scope, &claim);
                            tokio::select! {
                                result=&mut task => break result?,
                                renewed=renewal => match renewed {
                                    Ok(0) => break task.await?,
                                    Ok(_) => {},
                                    // Dropping a future cannot cancel spawn_blocking.
                                    // Keep the slot through cleanup on every renewal error.
                                    // Execution still checks the fence before publication.
                                    Err(e) => {
                                        let _=task.await;
                                        return Err(e);
                                    }
                                }
                            }
                        }
                    }
                }
            }
            Some(_) => rejected("RETRY_LIMIT", "The experiment exhausted its lease attempts"),
            None => rejected("ACCESS_REVOKED", "Experiment access was revoked"),
        };
        if !code.is_success() {
            let tx = db.transaction().await?;
            self.check_lease_policy(&tx, &scope, &claim).await?;
            let bytes = owner.seal(
                &format!("result:{}", claim.id),
                &serde_json::to_vec(&value)?,
            )?;
            if finish(self, &tx, &scope, &claim, "failed", &bytes).await? {
                self.commit_scoped(tx, &scope).await?;
            } else {
                tx.rollback().await?;
            }
        }
        Ok(())
    }
}

/// Poll the configured tenant set or claim one experiment and exit.
pub async fn worker(cfg: Config, path: &Path, once: bool) -> Result<()> {
    let team = Team::load(cfg, path, false).await?;
    if team.settings.autoscaling.enabled && !once {
        return autoscaling::run(team).await;
    }
    let scopes: Vec<String> = team.placement_epochs.keys().cloned().collect();
    let mut db = team.worker_db().await?;
    loop {
        // No placement locks remain on this connection between queue polls.
        team.recover_snapshots(&mut db, &scopes).await;
        let worked = match team.work_once(&mut db).await {
            Err(e) if !once && e.is::<placement_guard::Unavailable>() => false,
            result => result?,
        };
        if once {
            return Ok(());
        }
        if !worked {
            tokio::time::sleep(Duration::from_millis(team.settings.poll_ms)).await;
        }
    }
}

const INCREMENT: &str = "INSERT INTO cp_counters(scope,metric,label,total) VALUES($1,$2,$3,$4)
    ON CONFLICT(scope,metric,label) DO UPDATE SET total=cp_counters.total+excluded.total";

/// Count committed outcomes once. Framework labels come from the validated observation enum.
pub(super) async fn count_success(
    tx: &Transaction<'_>,
    scope: &str,
    path: &str,
    input: &Value,
    result: &Value,
) -> Result<()> {
    if path.ends_with("/events:batch") {
        for (name, field) in [
            ("trace_events", "accepted"),
            ("trace_duplicates", "duplicate"),
        ] {
            let count = result[field].as_i64().context("Missing trace count")?;
            tx.execute(INCREMENT, &[&scope, &name, &"", &count]).await?;
        }
    }
    if path.ends_with("/observations")
        && let Some(coverage) = result["coverage"].as_object()
    {
        for (framework, pair) in coverage {
            for (i, name) in ["observed", "complete"].iter().enumerate() {
                let count = pair[i].as_i64().context("Missing coverage count")?;
                tx.execute(INCREMENT, &[&scope, name, framework, &count])
                    .await?;
            }
        }
    }
    if path.ends_with("/runs") {
        let prevented = ["candidate", "baseline"]
            .iter()
            .filter_map(|arm| result[*arm]["effects"].as_array())
            .flatten()
            .filter(|item| item["status"] == "staged")
            .count() as i64;
        tx.execute(INCREMENT, &[&scope, &"blocked_effects", &"", &prevented])
            .await?;
    }
    if (path.ends_with("/transitions") && input["action"] == "rollback")
        || (path.ends_with("/telemetry") && result["stopped"] == true)
    {
        tx.execute(INCREMENT, &[&scope, &"rollbacks", &"", &1_i64])
            .await?;
    }
    Ok(())
}

/// Count denied HTTP attempts after the failed operation has rolled back. Avoid raw error labels.
pub(super) async fn count_failure(
    team: &Team,
    scope: &str,
    path: &str,
    input: &Value,
    result: &Value,
) {
    let metric = match result["code"].as_str() {
        Some("STALE_PIN" | "VERSION_REVOKED") if path.ends_with("/resolve") => "stale_pins",
        Some(
            "INCOMPLETE_INPUT"
            | "INCOMPLETE_BOUNDARY"
            | "SOURCE_MISSING"
            | "BOUNDARY_REQUIRED"
            | "FIXTURE_MISS",
        ) => "missing_inputs",
        Some("RECONSTRUCTION_MISMATCH") => "reconstruction_mismatches",
        _ if path.ends_with("/transitions") && input["action"] == "promote" => "promotion_failures",
        _ => return,
    };
    if let Ok(db) = team.scoped(scope).await {
        let _ = db.execute(INCREMENT, &[&scope, &metric, &"", &1_i64]).await;
    }
}

/// Report project-specific throughput without exposing inputs or output text.
pub(super) async fn metrics(team: &Team, tx: &Transaction<'_>, scope: &str) -> Result<Reply> {
    let rows = tx
        .query(
            "SELECT state, count(*), coalesce(max(extract(epoch from (now()-created)))::bigint,0),
        coalesce(sum(greatest(fence-1,0)),0)::bigint FROM cp_jobs WHERE scope=$1 GROUP BY state",
            &[&scope],
        )
        .await?;
    let mut counts = json!({"queued":0,"running":0,"complete":0,"failed":0,"cancelled":0});
    let mut age = 0_i64;
    let mut recovered = 0_i64;
    for row in rows {
        let state: String = row.get(0);
        counts[&state] = json!(row.get::<_, i64>(1));
        if state == "queued" {
            age = row.get(2)
        }
        recovered += row.get::<_, i64>(3);
    }
    let row = tx.query_one("SELECT count(*) FILTER (WHERE event='events:batch' OR event LIKE '%/events:batch' OR event LIKE '%/observations'),
        count(*) FILTER (WHERE event LIKE '%/transitions'),count(*) FILTER(WHERE event LIKE '%/revoke')
        FROM cp_outbox WHERE scope=$1", &[&scope]).await?;
    let mut result = json!({"jobs":counts,"oldest_queued_seconds":age,"lease_recoveries":recovered,
        "capture_batches":row.get::<_,i64>(0),"transitions":row.get::<_,i64>(1),"revocations":row.get::<_,i64>(2),
        "rollbacks":0,"blocked_effects":0,"stale_pins":0,"reconstruction_mismatches":0,"promotion_failures":0,
        "trace_events":0,"trace_duplicates":0,"paid_retries":null,"rollback_propagation_ms":null,"missing_inputs":0});
    let mut frameworks = std::collections::BTreeMap::<String, [i64; 2]>::new();
    for row in tx
        .query(
            "SELECT metric,label,total FROM cp_counters WHERE scope=$1",
            &[&scope],
        )
        .await?
    {
        let name: String = row.get(0);
        let label: String = row.get(1);
        let total: i64 = row.get(2);
        if label.is_empty() {
            result[name] = json!(total);
        } else {
            frameworks.entry(label).or_default()[usize::from(name == "complete")] = total;
        }
    }
    if let Some(policy) = &team.settings.placement {
        result["placement"] = json!({"cell":policy.cell,"region":team.settings.region,"epoch":team.placement_epochs[scope]});
    }
    result["queue"] = team.queue_usage(tx, scope).await?;
    if team.settings.collector.enabled {
        result["collector"] = intake::report(team, tx, scope).await?;
        collector::storage(team, tx, scope, &mut result["collector"]).await?;
    }
    result["coverage"] = Value::Array(frameworks.into_iter().map(|(framework,[events,complete])|
        json!({"framework":framework,"events":events,"complete":complete,"incomplete":events-complete})).collect());
    if team.settings.objectives.enabled {
        // Optional reporting failures must not hide the original operational counters.
        result["objectives"] = objectives::read(team, tx, scope).await;
    }
    Ok((StatusCode::OK, result))
}

/// Open job streams by scope and actor. Members are fixed at startup.
pub(super) type Streams = BTreeMap<(String, String), Arc<Semaphore>>;

// shortcut: a fixed ceiling per process, equal to the default queue.outstanding_jobs. Make it a setting if one identity must follow more jobs.
const JOB_STREAMS: usize = 128;

pub(super) fn streams(members: &[Access]) -> Streams {
    members
        .iter()
        .map(|a| {
            (
                (a.scope.clone(), a.actor.clone()),
                Arc::new(Semaphore::new(JOB_STREAMS)),
            )
        })
        .collect()
}

/// Follow a single scoped job without waiting on the project mutation lock.
pub(super) async fn events(
    team: Arc<Team>,
    access: &Access,
    id: &str,
    kit_only: bool,
    headers: &HeaderMap,
) -> Response {
    use axum::response::sse::{Event, KeepAlive, Sse};
    use std::convert::Infallible;
    // Every poll opens a database session. The stream owns the slot, so ending
    // the response or losing the client releases it.
    let slots = &team.streams[&(access.scope.clone(), access.actor.clone())];
    let Ok(slot) = slots.clone().try_acquire_owned() else {
        let mut response = error(
            StatusCode::TOO_MANY_REQUESTS,
            "JOB_STREAM_LIMIT",
            "Too many open job streams for this member. Close one before opening another.",
        );
        response
            .headers_mut()
            .insert("retry-after", team.settings.queue.retry_seconds.into());
        return response;
    };
    let db = match team.scoped(&access.scope).await {
        Ok(db) => db,
        Err(e) if e.is::<placement_guard::Unavailable>() => return placement_guard::unavailable(),
        Err(_) => {
            return error(
                StatusCode::SERVICE_UNAVAILABLE,
                "QUEUE_ERROR",
                "Job events are temporarily unavailable",
            );
        }
    };
    let query = "SELECT state,fence FROM cp_jobs WHERE scope=$1 AND id=$2";
    let initial = "SELECT state,fence,platform_workflow,request,study_pages FROM cp_jobs WHERE scope=$1 AND id=$2";
    let Ok(first) = db.query_opt(initial, &[&access.scope, &id]).await else {
        return error(
            StatusCode::SERVICE_UNAVAILABLE,
            "QUEUE_ERROR",
            "Unable to read job progress",
        );
    };
    let Some(first) = first else {
        return error(StatusCode::NOT_FOUND, "NOT_FOUND", "Unknown job");
    };
    if kit_only && !matches!(kit::belongs(access, id, first.get(3)), Ok(true)) {
        return error(StatusCode::NOT_FOUND, "NOT_FOUND", "Unknown job");
    }
    // A cursor is scoped to one job. Each lease fence owns a monotonic pair
    // of sequence positions for running and terminal states. Polls may coalesce.
    let cursor = if let Some(raw) = headers.get("last-event-id") {
        let Some(n) = raw
            .to_str()
            .ok()
            .and_then(|s| s.split_once(':'))
            .filter(|(job, _)| *job == id)
            .and_then(|(_, s)| s.parse::<u64>().ok())
        else {
            return error(
                StatusCode::BAD_REQUEST,
                "INVALID_CURSOR",
                "Invalid event cursor",
            );
        };
        Some(n)
    } else {
        None
    };
    let Ok(workflow) = workflow_for_job(&team, access, id, first.get(2), first.get(3)) else {
        return error(
            StatusCode::SERVICE_UNAVAILABLE,
            "QUEUE_ERROR",
            "Unable to read job progress",
        );
    };
    if !team.permitted(access, &workflow).await {
        return error(
            StatusCode::FORBIDDEN,
            "SOURCE_DENIED",
            "A current workflow source grant in this region is required",
        );
    }
    if !team.current(access, false).await {
        return error(
            StatusCode::UNAUTHORIZED,
            "ACCESS_REVOKED",
            "The current authorization is no longer valid",
        );
    }
    // Drop the initial session so a subscribed client cannot stall a handoff.
    drop(db);
    let access = access.clone();
    let scope = access.scope.clone();
    let id = id.to_owned();
    let delay = Duration::from_millis(team.settings.poll_ms.max(100));
    let stream = futures_util::stream::unfold(
        (
            scope,
            id,
            Some(first),
            None,
            false,
            team,
            workflow,
            (access, slot),
        ),
        move |(scope, id, mut next, last, done, team, workflow, (access, slot))| async move {
            if done {
                return None;
            }
            loop {
                if next.is_none() {
                    tokio::time::sleep(delay).await;
                }
                let db = team.scoped(&scope).await.ok()?;
                let row = match next.take() {
                    Some(initial) => initial,
                    None => db.query_opt(query, &[&scope, &id]).await.ok()??,
                };
                let state: String = row.get(0);
                let attempt: i64 = row.get(1);
                let mark = (state.clone(), attempt);
                if !team.current(&access, false).await
                    || !team.permitted(&access, &workflow).await
                    || team.check_placement(&db, &scope).await.is_err()
                {
                    return None;
                }
                if Some(&mark) == last.as_ref() {
                    continue;
                }
                let done = matches!(state.as_str(), "failed" | "complete" | "cancelled");
                let seq = (attempt as u64)
                    .saturating_mul(2)
                    .saturating_add(u64::from(done));
                if cursor.is_some_and(|n| seq <= n) {
                    if done {
                        return None;
                    }
                    continue;
                }
                let state = if kit_only {
                    kit::state_name(&state)
                } else {
                    &state
                };
                let event = Event::default()
                    .id(format!("{id}:{seq}"))
                    .event("job")
                    .data(json!({"id":id,"state":state,"attempt":attempt}).to_string());
                return Some((
                    Ok::<_, Infallible>(event),
                    (
                        scope,
                        id,
                        None,
                        Some(mark),
                        done,
                        team,
                        workflow,
                        (access, slot),
                    ),
                ));
            }
        },
    );
    let mut response = Sse::new(stream)
        .keep_alive(KeepAlive::default())
        .into_response();
    response
        .headers_mut()
        .insert("cache-control", "private, no-store".parse().unwrap());
    response
}

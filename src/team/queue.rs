//! Durable admission and weighted scheduling of the offline pilot's two job classes.
use super::*;
use std::collections::BTreeMap;
use tokio_postgres::Row;

#[derive(Deserialize)]
#[serde(default, deny_unknown_fields)]
pub(super) struct Limits {
    outstanding_jobs: i64,
    outstanding_bytes: i64,
    outstanding_calls: i64,
    calls_per_minute: i64,
    running_per_tenant: i64,
    pub(super) running: i64,
    running_batch: i64,
    quantum_calls: i64,
    pub(super) retry_seconds: u32,
    pub(super) require_for_runs: bool,
}

pub(super) fn default_weight() -> u32 {
    1
}

impl Default for Limits {
    fn default() -> Self {
        Self {
            outstanding_jobs: 128,
            outstanding_bytes: 33_554_432,
            outstanding_calls: 8192,
            calls_per_minute: 2048,
            running_per_tenant: 1,
            running: 8,
            running_batch: 4,
            quantum_calls: 1,
            retry_seconds: 5,
            require_for_runs: false,
        }
    }
}

impl Limits {
    pub(super) fn validate(&self, tenants: &[Tenant]) -> Result<()> {
        ensure!(
            [
                self.outstanding_jobs,
                self.outstanding_bytes,
                self.outstanding_calls,
                self.calls_per_minute,
                self.running_per_tenant,
                self.running,
                self.running_batch,
                self.quantum_calls,
                i64::from(self.retry_seconds)
            ]
            .into_iter()
            .all(|n| (1..=i64::from(i32::MAX)).contains(&n))
                && self.running_batch <= self.running
                && self.running_per_tenant <= self.running
                && tenants
                    .iter()
                    .all(|tenant| (1..=100).contains(&tenant.queue_weight)),
            "Invalid queue capacities or weights"
        );
        Ok(())
    }
}

impl Team {
    // Consumers compare the entire sealed allowance, including the applicable governance policy.
    pub(super) fn allowance(&self, scope: &str, payload: &Value, calls: i64, batch: bool) -> Value {
        let mut allowed = json!({"calls":calls,"batch":batch});
        if registered_job(payload) {
            // A worker predating public names must refuse a named request, even
            // when its canonical target could be read from the approved plan.
            if payload.get("binding_resolution").is_some() {
                allowed["binding_protocol"] = json!(1);
            }
            if let Some((digest, _)) = self.config.worker_pin() {
                allowed["worker_digest"] = json!(digest);
            }
            if let Some(Some(digest)) = self.governance_pins.get(scope) {
                allowed["governance_digest"] = json!(digest);
            }
        }
        allowed
    }

    /// Called only under the locked project row, after receipt and source checks.
    pub(super) async fn enqueue(
        &self,
        tx: &Transaction<'_>,
        a: &Access,
        workflow: Option<&str>,
        mut payload: Value,
        calls: i64,
        batch: bool,
    ) -> Result<Reply> {
        let limits = &self.settings.queue;
        let id = Uuid::new_v4().to_string();
        // Bind the visible scheduler attributes to the encrypted job as well.
        payload["allowance"] = self.allowance(&a.scope, &payload, calls, batch);
        if let Some(session) = &a.session {
            payload["delegation"] = json!({"actor":a.actor,"session":session});
        }
        let bytes = a.seal(&format!("job:{id}"), &serde_json::to_vec(&payload)?)?;
        let size = i64::try_from(bytes.len())?;
        let max = i64::try_from(self.config.worker.max_inferences)?;
        if calls < 1
            || calls
                > max
                    .min(limits.outstanding_calls)
                    .min(limits.calls_per_minute)
            || size > limits.outstanding_bytes
        {
            return Ok((
                StatusCode::UNPROCESSABLE_ENTITY,
                json!({"code":"BUDGET_EXCEEDED",
                "message":"The job exceeds the configured per-request capacity","retryable":false}),
            ));
        }
        let usage = outstanding(tx, &a.scope, max).await?;
        if usage[0] >= limits.outstanding_jobs
            || usage[1] > limits.outstanding_bytes - size
            || usage[2] > limits.outstanding_calls - calls
        {
            return Ok((
                StatusCode::TOO_MANY_REQUESTS,
                json!({"code":"QUEUE_FULL","retryable":true,
                "message":"The project queue is at capacity. Retry with the same request key."}),
            ));
        }
        let study_pages = payload["path"]
            .as_str()
            .and_then(study::workflow)
            .map(|_| 0_i64);
        tx.execute(
            "INSERT INTO cp_jobs(scope,id,actor,request,platform_workflow,call_ceiling,batch,study_pages,sli_admitted_at)
            VALUES($1,$2,$3,$4,$5,$6,$7,$8,CASE WHEN $9 AND NOT $7 THEN clock_timestamp() END)",
            &[&a.scope, &id, &a.actor, &bytes, &workflow, &calls, &batch, &study_pages, &self.settings.objectives.enabled],
        )
        .await?;
        let mut response = json!({"id":id, "state":"queued"});
        if let Some(path) = payload["path"].as_str() {
            response["operation"] = json!(path.rsplit('/').next());
        } else {
            response["plan"] = payload["plan"].clone();
        }
        Ok((StatusCode::ACCEPTED, response))
    }
}

pub(super) fn registered_job(payload: &Value) -> bool {
    payload["path"]
        .as_str()
        .is_some_and(|path| path.starts_with("platform/"))
}

async fn outstanding(tx: &Transaction<'_>, scope: &str, max: i64) -> Result<[i64; 3]> {
    let row = tx
        .query_one(
            "SELECT count(*),coalesce(sum(octet_length(request)),0)::bigint,
        coalesce(sum(coalesce(call_ceiling,$2)),0)::bigint
        FROM cp_jobs WHERE scope=$1 AND state IN ('queued','running')",
            &[&scope, &max],
        )
        .await?;
    Ok([row.get(0), row.get(1), row.get(2)])
}

/// A lane is the ready head of one tenant in this project's worker pool.
#[derive(Debug)]
struct Lane {
    scope: String,
    id: String,
    cost: i64,
    quantum: i64,
}

type Credits = BTreeMap<String, i64>;

/// Deficit round robin. Jump over complete rounds where no head fits its quantum.
fn select(lanes: &mut [Lane], cursor: &str, credits: &mut Credits) -> Option<usize> {
    if lanes.is_empty() {
        return None;
    }
    lanes.sort_by(|a, b| a.scope.cmp(&b.scope));
    let start = lanes.partition_point(|lane| lane.scope.as_str() <= cursor);
    lanes.rotate_left(start);
    let previous = lanes.len() - 1;
    if lanes[previous].scope == cursor
        && let Some(left) = credits.get_mut(cursor)
        && *left >= lanes[previous].cost
    {
        *left -= lanes[previous].cost;
        return Some(previous);
    }
    let (rounds, index) = lanes
        .iter()
        .enumerate()
        .map(|(i, lane)| {
            let deficit = lane.cost - credits.get(&lane.scope).copied().unwrap_or(0);
            (1 + (deficit - 1).max(0) / lane.quantum, i)
        })
        .min()?;
    for (i, lane) in lanes.iter().enumerate() {
        let balance = credits.entry(lane.scope.clone()).or_default();
        *balance += (rounds - i64::from(i > index)) * lane.quantum;
        if i == index {
            *balance -= lane.cost;
        }
    }
    Some(index)
}

#[derive(Debug)]
pub(super) struct PolicyConflict;

impl std::fmt::Display for PolicyConflict {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("Conflicting queue limits. Drain project workers and outstanding leases before changing policy")
    }
}

impl std::error::Error for PolicyConflict {}

pub(super) struct Reservation {
    pub job: Row,
    pub charge: String,
    pub over_limit: bool,
}

impl Team {
    /// Pin compatible limits on every live scheduler session, including --once.
    /// The policy row serializes registration. The shared advisory lock lasts
    /// until disconnect, so a drained project can change limits without a reset.
    pub(super) async fn worker_db(&self) -> Result<Client> {
        let mut db = self.control_db().await?;
        let tx = db.transaction().await?;
        let project = &self.config.project;
        let limits = &self.settings.queue;
        let policy = json!({
            "running": limits.running, "running_batch": limits.running_batch,
            "running_per_tenant": limits.running_per_tenant,
            "calls_per_minute": limits.calls_per_minute, "quantum_calls": limits.quantum_calls,
            "outstanding_calls": limits.outstanding_calls, "max_inferences": self.config.worker.max_inferences,
        });
        tx.execute(
            "INSERT INTO cp_worker_policy(project,limits) VALUES ($1,$2)
                    ON CONFLICT DO NOTHING",
            &[project, &policy],
        )
        .await?;
        let matches: bool = tx
            .query_one(
                "SELECT limits=$2 FROM cp_worker_policy WHERE project=$1 FOR UPDATE",
                &[project, &policy],
            )
            .await?
            .get(0);
        if !matches {
            let drained: bool = tx.query_one(
                "SELECT pg_try_advisory_xact_lock(hashtextextended('contextplay.workers:' || $1::text,0))",
                &[project],
            ).await?.get(0);
            ensure!(drained, PolicyConflict);
            // A disconnected scheduler can leave independent job sessions
            // renewing. Serialize this check with renewals spanning expiry.
            tx.query_one(
                "SELECT project FROM cp_queue_schedule WHERE project=$1 FOR UPDATE",
                &[project],
            )
            .await?;
            let active: bool = tx
                .query_one(
                    "SELECT EXISTS(SELECT 1 FROM cp_jobs WHERE state='running'
                 AND lease_until>statement_timestamp() AND scope::jsonb->>1=$1)",
                    &[project],
                )
                .await?
                .get(0);
            ensure!(!active, PolicyConflict);
            tx.execute(
                "UPDATE cp_worker_policy SET limits=$2 WHERE project=$1",
                &[project, &policy],
            )
            .await?;
        }
        tx.query_one(
            "SELECT pg_advisory_lock_shared(hashtextextended('contextplay.workers:' || $1::text,0))",
            &[project],
        ).await?;
        tx.commit().await?;
        Ok(db)
    }

    pub(super) async fn claim(&self, db: &mut Client) -> Result<Option<Reservation>> {
        let (_guard, mut stop) = tokio::sync::watch::channel(false);
        self.claim_with_shutdown(db, &mut stop).await
    }

    /// The transaction can be dropped while waiting for locks. Once commit is
    /// sent we always await it and hand the reservation to a draining worker.
    pub(super) async fn claim_with_shutdown(
        &self,
        db: &mut Client,
        stop: &mut tokio::sync::watch::Receiver<bool>,
    ) -> Result<Option<Reservation>> {
        self.key_guard.ensure_live()?;
        let mut tx = db.transaction().await?;
        if *stop.borrow() {
            return Ok(None);
        }
        let reservation = tokio::select! {
            biased;
            _ = stop.changed() => return Ok(None),
            result = self.reserve(&mut tx) => result?,
        };
        if *stop.borrow() {
            return Ok(None);
        }
        self.key_guard.ensure_live()?;
        tx.commit().await?;
        Ok(reservation)
    }

    /// Lock the scheduler and at most one head per tenant. Release all before opening a project.
    async fn reserve(&self, tx: &mut Transaction<'_>) -> Result<Option<Reservation>> {
        let project = &self.config.project;
        let mut scopes = Vec::new();
        for scope in self.placement_epochs.keys() {
            if placement::eligible(self, tx, scope).await? {
                scopes.push(scope.clone());
            }
        }
        if scopes.is_empty() {
            return Ok(None);
        }
        let schedule = tx
            .query_one(
                "SELECT cursor_scope,credits FROM cp_queue_schedule
            WHERE project=$1 FOR UPDATE",
                &[project],
            )
            .await?;
        self.check_governance_connection(tx).await?;
        let limits = &self.settings.queue;
        let weights: BTreeMap<String, i64> = self
            .settings
            .tenants
            .iter()
            .filter(|tenant| !tenant.members.is_empty())
            .map(|tenant| {
                (
                    json!([tenant.name, project]).to_string(),
                    i64::from(tenant.queue_weight),
                )
            })
            .collect();
        let cap = i64::try_from(self.config.worker.max_inferences)?;
        let cursor: &str = schedule.get(0);
        let mut credits: Credits = serde_json::from_value(schedule.get(1))?;
        // Different home cells can draw from the same project. Keep the other
        // tenants' credit balances when this worker observes only a subset.
        // Separate statement after obtaining the lock, so concurrent claimants see committed leases.
        tx.execute(
            "DELETE FROM cp_queue_charges WHERE id IN (
                SELECT id FROM cp_queue_charges WHERE scope=ANY($1)
                AND created <= statement_timestamp()-interval '60 seconds'
                LIMIT 1024 FOR UPDATE SKIP LOCKED)",
            &[&scopes],
        )
        .await?;
        let rows=tx.query("WITH active AS (
            SELECT scope,count(*) AS n,count(*) FILTER(WHERE batch) AS batches
            FROM cp_jobs WHERE state='running' AND lease_until>statement_timestamp()
                AND scope::jsonb->>1=$7 GROUP BY scope
          ), charged AS (
            SELECT scope,sum(coalesce(actual,reserved)) AS n FROM cp_queue_charges
            WHERE scope=ANY($1) AND created>statement_timestamp()-interval '60 seconds' GROUP BY scope
          )
          SELECT t.scope,head.id,head.cost,
                 NOT (head.cost > $6::bigint OR coalesce(c.n,0)+head.cost<=$6::bigint) AS quota_blocked
          FROM unnest($1::text[]) t(scope) LEFT JOIN active a USING(scope) LEFT JOIN charged c USING(scope)
          CROSS JOIN LATERAL (
             SELECT j.id,coalesce(j.call_ceiling,$2) AS cost FROM cp_jobs j
             WHERE j.scope=t.scope AND (j.state='queued' OR (j.state='running' AND j.lease_until<=statement_timestamp()))
               AND (NOT j.batch OR (SELECT coalesce(sum(batches),0) FROM active)<$5::bigint)
             ORDER BY j.created,j.id LIMIT 1 FOR UPDATE OF j SKIP LOCKED
          ) head
          WHERE coalesce(a.n,0)<$3 AND (SELECT coalesce(sum(n),0) FROM active)<$4::bigint
            ",
          &[&scopes,&cap,&limits.running_per_tenant,&limits.running,&limits.running_batch,&limits.calls_per_minute,project]).await?;
        if self.settings.objectives.enabled {
            let blocked = rows
                .iter()
                .filter(|row| row.get::<_, bool>(3))
                .map(|row| row.get::<_, &str>(1))
                .collect::<Vec<_>>();
            queue_sli::observe_quota(tx, &scopes, &blocked, self.settings.poll_ms).await?;
        }
        let mut lanes = rows
            .into_iter()
            .filter(|row| !row.get::<_, bool>(3))
            .map(|row| {
                let scope: String = row.get(0);
                Lane {
                    quantum: limits.quantum_calls * weights[&scope],
                    scope,
                    id: row.get(1),
                    cost: row.get(2),
                }
            })
            .collect::<Vec<_>>();
        let Some(index) = select(&mut lanes, cursor, &mut credits) else {
            for scope in &scopes {
                self.check_placement(tx, scope).await?;
            }
            return Ok(None);
        };
        let lane = &lanes[index];
        let row = tx
            .query_opt(
                "WITH chosen AS (
            SELECT scope,id FROM cp_jobs WHERE scope=$1 AND id=$2 AND (state='queued'
                OR (state='running' AND lease_until<=clock_timestamp())) FOR UPDATE SKIP LOCKED
            ) UPDATE cp_jobs j SET state='running',fence=fence+1,last_claimed=clock_timestamp(),reused_pages=0,
                first_claimed=CASE WHEN fence=0 AND sli_admitted_at IS NOT NULL
                    THEN clock_timestamp() ELSE first_claimed END,
                lease_until=clock_timestamp()+$3::int*interval '1 second'
              FROM chosen c WHERE j.scope=c.scope AND j.id=c.id
              RETURNING j.scope,j.id,j.actor,j.request,j.fence,j.call_ceiling,j.batch",
                &[&lane.scope, &lane.id, &self.settings.lease_seconds],
            )
            .await?;
        let Some(job) = row else { return Ok(None) };
        // An operator may lower a limit while work is queued. Fail the old job instead
        // of leaving it permanently at the head of its tenant's queue.
        let over_limit = lane.cost
            > limits
                .calls_per_minute
                .min(limits.outstanding_calls)
                .min(cap);
        let charge = Uuid::new_v4().to_string();
        if !over_limit {
            tx.execute(
                "INSERT INTO cp_queue_charges(id,scope,reserved) VALUES($1,$2,$3)",
                &[&charge, &lane.scope, &lane.cost],
            )
            .await?;
        }
        tx.execute(
            "UPDATE cp_queue_schedule SET cursor_scope=$2,credits=$3 WHERE project=$1",
            &[project, &lane.scope, &json!(credits)],
        )
        .await?;
        for scope in &scopes {
            self.check_placement(tx, scope).await?;
        }
        Ok(Some(Reservation {
            job,
            charge,
            over_limit,
        }))
    }

    pub(super) async fn queue_usage(&self, tx: &Transaction<'_>, scope: &str) -> Result<Value> {
        let limits = &self.settings.queue;
        let [jobs, bytes, calls] =
            outstanding(tx, scope, i64::try_from(self.config.worker.max_inferences)?).await?;
        let usage = tx
            .query_one(
                "SELECT coalesce(sum(reserved),0)::bigint,
            coalesce(sum(coalesce(actual,reserved)),0)::bigint FROM cp_queue_charges
            WHERE scope=$1 AND created>statement_timestamp()-interval '60 seconds'",
                &[&scope],
            )
            .await?;
        let mut result = json!({"outstanding_jobs":jobs,"outstanding_bytes":bytes,"outstanding_calls":calls,
            "reserved_calls_60s":usage.get::<_,i64>(0),"charged_calls_60s":usage.get::<_,i64>(1),
            "require_for_runs":limits.require_for_runs,
            "limits":{"outstanding_jobs":limits.outstanding_jobs,"outstanding_bytes":limits.outstanding_bytes,
            "outstanding_calls":limits.outstanding_calls,"calls_per_minute":limits.calls_per_minute,
            "running_per_tenant":limits.running_per_tenant}});
        if self.settings.autoscaling.enabled {
            // Never reveal the load or placement of other tenants.
            let activity = tx
                .query_one(
                    "SELECT count(*) FILTER (WHERE lease_until>statement_timestamp()),
                        count(*) FILTER (WHERE lease_until>statement_timestamp() AND batch),
                        count(*) FILTER (WHERE lease_until<=statement_timestamp())
                 FROM cp_jobs WHERE scope=$1 AND state='running'",
                    &[&scope],
                )
                .await?;
            result["autoscaling"] = self.settings.autoscaling.public(limits.running);
            result["leases"] = json!({"active":activity.get::<_,i64>(0),
                "active_batch":activity.get::<_,i64>(1),"expired":activity.get::<_,i64>(2)});
        }
        Ok(result)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn weighted_deficits_charge_work_and_preserve_expensive_head() {
        let mut lanes = [
            Lane {
                scope: "heavy".into(),
                id: "1".into(),
                cost: 7,
                quantum: 2,
            },
            Lane {
                scope: "light".into(),
                id: "2".into(),
                cost: 1,
                quantum: 1,
            },
        ];
        let mut cursor = String::new();
        let mut balances = Credits::new();
        let mut costs = BTreeMap::<String, i64>::new();
        for _ in 0..900 {
            let selected = select(&mut lanes, &cursor, &mut balances).unwrap();
            let lane = &lanes[selected];
            cursor.clone_from(&lane.scope);
            *costs.entry(cursor.clone()).or_default() += lane.cost;
        }
        assert_eq!(costs["heavy"], 1400);
        assert_eq!(costs["light"], 700);
        assert!(balances.values().all(|credit| *credit >= 0));
    }

    #[test]
    fn bounded_queue_settings_reject_disabled_or_impossible_limits() {
        let tenants = Vec::new();
        assert!(Limits::default().validate(&tenants).is_ok());
        for config in [
            "running: 0",
            "running_batch: 9",
            "running_per_tenant: 12",
            "quantum_calls: 0",
            "outstanding_bytes: -1",
            "outstanding_jobs: 0",
            "calls_per_minute: 0",
            "retry_seconds: 0",
        ] {
            assert!(
                serde_yaml::from_str::<Limits>(config)
                    .unwrap()
                    .validate(&tenants)
                    .is_err()
            );
        }
        assert!(serde_yaml::from_str::<Limits>("bypass_admission: true").is_err());
        let tenants: Vec<Tenant> =
            serde_yaml::from_str("- {name: test, queue_weight: 0, key_env: KEY, members: []}")
                .unwrap();
        assert!(Limits::default().validate(&tenants).is_err());
    }
}

//! PostgreSQL campaign accounting over an operator-controlled Unix socket.

use crate::protocol::{
    Budget, Ceiling, Checked, Code, MAX_INTEGER, Policy, Postgres, Proof, Request, Reservation,
    Response, Status, add, hash, new_permit,
};
use crate::witness::Witness;
use serde_json::{Value, json};
use std::time::Duration;
use tokio::time::timeout;
use tokio_postgres::{Client, IsolationLevel, NoTls, Row, Transaction};
use uuid::Uuid;

impl From<tokio_postgres::Error> for Code {
    fn from(_: tokio_postgres::Error) -> Self {
        Self::StorageError
    }
}

const CONNECT_TIMEOUT: Duration = Duration::from_secs(2);
const OPERATION_TIMEOUT: Duration = Duration::from_secs(8);
const SCHEMA_VERSION: i32 = 2;
const MICROS_PER_SECOND: i64 = 1_000_000;
const QUOTA_WINDOW_US: i64 = 60 * MICROS_PER_SECOND;

pub(crate) fn connection_config(pg: &Postgres) -> tokio_postgres::Config {
    let mut config = tokio_postgres::Config::new();
    config
        .host_path(&pg.socket_dir)
        .port(pg.port)
        .dbname(&pg.dbname)
        .user(&pg.user)
        .connect_timeout(CONNECT_TIMEOUT)
        .ssl_mode(tokio_postgres::config::SslMode::Disable)
        .application_name("contextplay-dispatch")
        .options(
            "-c search_path=pg_catalog -c lock_timeout=2000 \
             -c statement_timeout=5000 -c idle_in_transaction_session_timeout=6000 \
             -c synchronous_commit=on",
        );
    config
}

pub(crate) fn apply(policy: &Policy, pg: &Postgres, request: Request) -> Response {
    let mut witness = Witness::open(policy, pg, matches!(request, Request::Init {}))?;
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .map_err(|_| Code::StorageError)?;
    runtime.block_on(async {
        let config = connection_config(pg);
        let (mut client, connection) = timeout(CONNECT_TIMEOUT, config.connect(NoTls))
            .await
            .map_err(|_| Code::StorageError)??;
        let connection = tokio::spawn(connection);
        let response = timeout(
            OPERATION_TIMEOUT,
            transact(&mut client, policy, pg, request, &mut witness),
        )
        .await;
        connection.abort();
        response.map_err(|_| Code::StorageError)?
    })
}

pub(crate) async fn validate_authority(tx: &Transaction<'_>, pg: &Postgres) -> Checked<()> {
    let settings = tx
        .query_one(
            "SELECT current_setting('fsync') = 'on' AND NOT pg_is_in_recovery()
                    AND current_user = session_user
                    AND (SELECT NOT (rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls)
                         FROM pg_catalog.pg_roles WHERE rolname = session_user)
                    AND NOT (SELECT pg_has_role(session_user, nspowner, 'MEMBER')
                             FROM pg_catalog.pg_namespace WHERE nspname = 'contextplay_dispatch')
                    AND NOT has_schema_privilege(session_user, 'contextplay_dispatch', 'CREATE')",
            &[],
        )
        .await?;
    if settings.try_get::<_, Option<bool>>(0)? != Some(true) {
        return Err(Code::StorageError);
    }
    let authority = tx
        .query_one(
            "SELECT authority_id::text, schema_version,
                    database_oid = (SELECT oid FROM pg_catalog.pg_database WHERE datname = current_database())
             FROM contextplay_dispatch.authority WHERE singleton",
            &[],
        )
        .await?;
    if authority.try_get::<_, i32>(1)? != SCHEMA_VERSION {
        return Err(Code::StorageError);
    }
    if authority.try_get::<_, String>(0)? != pg.authority_id || !authority.try_get::<_, bool>(2)? {
        return Err(Code::PolicyMismatch);
    }
    // Prevent quota installation between pin verification and quota assessment.
    tx.execute("SELECT id FROM contextplay_dispatch.quotas LIMIT 0", &[])
        .await?;
    crate::quota_pin::verify(tx, pg).await?;
    Ok(())
}

async fn database_time(tx: &Transaction<'_>) -> Checked<i64> {
    let row = tx
        .query_one(
            "SELECT floor(extract(epoch FROM clock_timestamp()))::bigint",
            &[],
        )
        .await?;
    let epoch = row.try_get(0)?;
    if (0..=MAX_INTEGER).contains(&epoch) {
        Ok(epoch)
    } else {
        Err(Code::StorageError)
    }
}

async fn transact(
    client: &mut Client,
    policy: &Policy,
    pg: &Postgres,
    request: Request,
    witness: &mut Witness,
) -> Response {
    let tx = client
        .build_transaction()
        .isolation_level(IsolationLevel::ReadCommitted)
        .start()
        .await?;
    validate_authority(&tx, pg).await?;
    let fields = &policy.fields;
    if matches!(request, Request::Init {}) {
        let now = database_time(&tx).await?;
        let inserted = tx
            .query_opt(
                "INSERT INTO contextplay_dispatch.campaigns
                 (tenant, project, workflow, campaign, fingerprint, latest_time, quota_sha256)
                 VALUES ($1, $2, $3, $4, $5, $6, $7)
                 ON CONFLICT (tenant, project, workflow, campaign) DO NOTHING RETURNING id",
                &[
                    &fields.tenant,
                    &fields.project,
                    &fields.workflow,
                    &fields.campaign,
                    &policy.fingerprint,
                    &now,
                    &pg.quota_sha256,
                ],
            )
            .await?;
        let campaign_id = inserted.ok_or(Code::LedgerExists)?.try_get(0)?;
        commit(tx, witness, campaign_id).await?;
        return Ok(json!({"ok": true, "state": "initialized"}));
    }
    let campaign = tx
        .query_opt(
            "SELECT id, fingerprint, latest_time, calls, admitted_tokens, admitted_units,
                    committed_tokens, committed_units
             FROM contextplay_dispatch.campaigns
             WHERE tenant = $1 AND project = $2 AND workflow = $3 AND campaign = $4 FOR UPDATE",
            &[
                &fields.tenant,
                &fields.project,
                &fields.workflow,
                &fields.campaign,
            ],
        )
        .await?
        .ok_or(Code::LedgerMissing)?;
    if campaign.try_get::<_, String>(1)? != policy.fingerprint {
        return Err(Code::PolicyMismatch);
    }
    let campaign_id: i64 = campaign.try_get(0)?;
    verify_checkpoint(&tx, witness, campaign_id).await?;
    let latest_time: i64 = campaign.try_get(2)?;
    // A transaction timestamp could predate a wait on the campaign lock.
    let now = database_time(&tx).await?;
    if now < latest_time {
        return fence_clock_regression(tx, witness, campaign_id).await;
    }
    if now != latest_time {
        tx.execute(
            "UPDATE contextplay_dispatch.campaigns SET latest_time = $2 WHERE id = $1",
            &[&campaign_id, &now],
        )
        .await?;
    }
    tx.execute(
        "UPDATE contextplay_dispatch.attempts SET state = 'uncertain'
         WHERE campaign_id = $1 AND state = 'pending' AND expires_at <= $2",
        &[&campaign_id, &now],
    )
    .await?;
    let mut ledger = Ledger {
        tx: &tx,
        policy,
        campaign_id,
        now,
        clock_reversed: false,
    };
    let response = match request {
        Request::Init {} => unreachable!(),
        Request::Reserve(reservation) => {
            let budget = Budget {
                calls: campaign.try_get(3)?,
                admitted_tokens: campaign.try_get(4)?,
                admitted_units: campaign.try_get(5)?,
                committed_tokens: campaign.try_get(6)?,
                committed_units: campaign.try_get(7)?,
            };
            ledger.reserve(budget, &reservation).await
        }
        Request::Status(query) => ledger.status(&query).await,
        Request::Complete {
            intent,
            fence,
            input_tokens,
            output_tokens,
        } => {
            ledger
                .complete(&intent, &fence, (input_tokens, output_tokens))
                .await
        }
        Request::Uncertain { intent, fence } => match ledger.live_attempt(&intent, &fence).await {
            Ok(_) => ledger.mark_uncertain(&intent).await,
            Err(code) => Err(code),
        },
        Request::Reconcile { proof, signature } => ledger.reconcile(&proof, &signature).await,
    };
    if ledger.clock_reversed {
        return fence_clock_regression(tx, witness, campaign_id).await;
    }
    // Semantic refusals can still be observing expiry or fencing invalid usage.
    // A storage error instead rolls back the entire transaction.
    if response == Err(Code::StorageError) {
        return response;
    }
    commit(tx, witness, campaign_id).await?;
    response
}

async fn fence_clock_regression(
    tx: Transaction<'_>,
    witness: &mut Witness,
    campaign_id: i64,
) -> Response {
    tx.execute(
        "UPDATE contextplay_dispatch.attempts SET state = 'uncertain'
         WHERE campaign_id = $1 AND state = 'pending'",
        &[&campaign_id],
    )
    .await?;
    commit(tx, witness, campaign_id).await?;
    Err(Code::StorageError)
}

pub(crate) async fn verify_checkpoint(
    tx: &Transaction<'_>,
    witness: &Witness,
    campaign_id: i64,
) -> Checked<()> {
    if !witness.enabled() {
        return Ok(());
    }
    let (generation, nonce) = witness.current().ok_or(Code::StorageError)?;
    if !(1..=MAX_INTEGER).contains(&generation) {
        return Err(Code::StorageError);
    }
    let row = tx.query_opt(
        "SELECT nonce FROM contextplay_dispatch.checkpoints WHERE campaign_id = $1 AND generation = $2",
        &[&campaign_id, &generation],
    ).await?.ok_or(Code::StorageError)?;
    if row.try_get::<_, String>(0)? != nonce {
        return Err(Code::StorageError);
    }
    Ok(())
}

async fn commit(tx: Transaction<'_>, witness: &mut Witness, campaign_id: i64) -> Checked<()> {
    if !witness.enabled() {
        tx.commit().await?;
        return Ok(());
    }
    let row = tx
        .query_opt(
            "SELECT generation FROM contextplay_dispatch.checkpoints WHERE campaign_id = $1
         ORDER BY generation DESC LIMIT 1",
            &[&campaign_id],
        )
        .await?;
    let generation = row.map(|value| value.try_get(0)).transpose()?.unwrap_or(0);
    let generation = add(generation, 1).map_err(|_| Code::StorageError)?;
    let nonce = Uuid::new_v4().to_string();
    tx.execute(
        "INSERT INTO contextplay_dispatch.checkpoints (campaign_id, generation, nonce) VALUES ($1, $2, $3)",
        &[&campaign_id, &generation, &nonce],
    ).await?;
    tx.commit().await?;
    witness.advance(generation, &nonce)?;
    Ok(())
}

struct Ledger<'a, 'client> {
    tx: &'a Transaction<'client>,
    policy: &'a Policy,
    campaign_id: i64,
    now: i64,
    clock_reversed: bool,
}

struct QuotaAdmission {
    ids: Vec<i64>,
    time_us: i64,
    max_tokens: i64,
}

impl Ledger<'_, '_> {
    async fn current_time(&mut self) -> Checked<i64> {
        let now = database_time(self.tx).await?;
        self.observe_time(now).await
    }

    async fn observe_time(&mut self, now: i64) -> Checked<i64> {
        if now < self.now {
            self.clock_reversed = true;
            return Err(Code::StorageError);
        }
        if now != self.now {
            self.tx
                .execute(
                    "UPDATE contextplay_dispatch.campaigns SET latest_time = $2 WHERE id = $1",
                    &[&self.campaign_id, &now],
                )
                .await?;
        }
        Ok(now)
    }

    async fn reserve(&mut self, budget: Budget, request: &Reservation) -> Response {
        if request.provider != self.policy.fields.provider
            || request.model != self.policy.fields.model
            || request.endpoint != self.policy.fields.endpoint
        {
            return Err(Code::PolicyMismatch);
        }
        let scope = request.scope.as_str();
        let arm = request.arm.as_str();
        if let Some(row) = self
            .tx
            .query_opt(
                "SELECT scope, run_digest FROM contextplay_dispatch.runs
             WHERE campaign_id = $1 AND run_id = $2",
                &[&self.campaign_id, &request.run_id],
            )
            .await?
            && (row.try_get::<_, String>(0)? != scope
                || row.try_get::<_, String>(1)? != request.run_digest)
        {
            return Err(Code::RunMismatch);
        }
        if let Some(row) = self.tx.query_opt(
            "SELECT request_digest, max_input, max_output, state, request_bytes FROM contextplay_dispatch.attempts
             WHERE campaign_id = $1 AND run_id = $2 AND arm = $3 AND step = $4 AND visit = $5
             ORDER BY sequence DESC LIMIT 1",
            &[&self.campaign_id, &request.run_id, &arm, &request.step, &request.visit],
        ).await? {
            if row.try_get::<_, String>(0)? != request.request_digest
                || row.try_get::<_, i64>(1)? != request.max_input_tokens
                || row.try_get::<_, i64>(2)? != request.max_output_tokens
                || row.try_get::<_, Option<i64>>(4)?
                    .is_some_and(|bytes| Some(bytes) != request.request_bytes)
            {
                return Err(Code::RequestMismatch);
            }
            if row.try_get::<_, String>(3)? != "absent" {
                return Err(Code::DispatchBlocked);
            }
        }

        let (budget, units) = budget.reserve(self.policy, request)?;
        let quotas = self.assess_quotas(request).await?;
        let now = match &quotas {
            Some(admission) => {
                self.observe_time(admission.time_us / MICROS_PER_SECOND)
                    .await?
            }
            None => self.current_time().await?,
        };
        let (intent, fence, expires_at) = new_permit(now, self.policy)?;
        self.tx
            .execute(
                "INSERT INTO contextplay_dispatch.runs (campaign_id, run_id, scope, run_digest)
             VALUES ($1, $2, $3, $4) ON CONFLICT (campaign_id, run_id) DO NOTHING",
                &[
                    &self.campaign_id,
                    &request.run_id,
                    &scope,
                    &request.run_digest,
                ],
            )
            .await?;
        self.tx
            .execute(
                "INSERT INTO contextplay_dispatch.attempts
             (campaign_id, sequence, intent, fence_hash, run_id, arm, step, visit,
              request_digest, max_input, max_output, units, expires_at, state, request_bytes)
             VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, 'pending', $14)",
                &[
                    &self.campaign_id,
                    &budget.calls,
                    &intent,
                    &hash(&fence),
                    &request.run_id,
                    &arm,
                    &request.step,
                    &request.visit,
                    &request.request_digest,
                    &request.max_input_tokens,
                    &request.max_output_tokens,
                    &units,
                    &expires_at,
                    &quotas.as_ref().and(request.request_bytes),
                ],
            )
            .await?;
        if let Some(admission) = quotas {
            self.tx
                .execute(
                    "INSERT INTO contextplay_dispatch.quota_admissions
                 (quota_id, campaign_id, sequence, admitted_at, max_tokens, request_bytes)
                 SELECT quota_id, $2, $3, $4, $5, $6 FROM unnest($1::bigint[]) AS quota_id",
                    &[
                        &admission.ids,
                        &self.campaign_id,
                        &budget.calls,
                        &admission.time_us,
                        &admission.max_tokens,
                        &request.request_bytes,
                    ],
                )
                .await?;
        }
        self.tx
            .execute(
                "UPDATE contextplay_dispatch.campaigns
             SET calls = $2, admitted_tokens = $3, admitted_units = $4,
                 committed_tokens = $5, committed_units = $6 WHERE id = $1",
                &[
                    &self.campaign_id,
                    &budget.calls,
                    &budget.admitted_tokens,
                    &budget.admitted_units,
                    &budget.committed_tokens,
                    &budget.committed_units,
                ],
            )
            .await?;
        Ok(json!({"ok": true, "intent": intent, "fence": fence, "expires_at": expires_at}))
    }

    async fn assess_quotas(&mut self, request: &Reservation) -> Checked<Option<QuotaAdmission>> {
        let fields = &self.policy.fields;
        let matches = self
            .tx
            .query(
                "SELECT q.id, q.bytes_per_minute IS NOT NULL
             FROM contextplay_dispatch.quotas q CROSS JOIN contextplay_dispatch.authority a
             WHERE a.singleton
               AND (q.provider IS NULL OR q.provider = $1)
               AND (q.model IS NULL OR q.model = $2)
               AND (q.region IS NULL OR q.region = a.region)
               AND (q.tenant IS NULL OR q.tenant = $3)
               AND (q.project IS NULL OR q.project = $4)
               AND (q.workflow IS NULL OR q.workflow = $5)
               AND (q.campaign IS NULL OR q.campaign = $6)",
                &[
                    &fields.provider,
                    &fields.model,
                    &fields.tenant,
                    &fields.project,
                    &fields.workflow,
                    &fields.campaign,
                ],
            )
            .await?;
        if matches.is_empty() {
            return Ok(None);
        }
        let mut ids = Vec::with_capacity(matches.len());
        for row in &matches {
            if request.request_bytes.is_none() && row.try_get::<_, bool>(1)? {
                return Err(Code::InvalidRequest);
            }
            ids.push(row.try_get::<_, i64>(0)?);
        }
        // Take quota locks after the campaign lock and in the same order across campaigns.
        // A separate statement below reads usage after every overlapping admission commits.
        let clocks = self
            .tx
            .query(
                "SELECT latest_time_us FROM contextplay_dispatch.quota_clocks
             WHERE quota_id = ANY($1) ORDER BY quota_id FOR NO KEY UPDATE",
                &[&ids],
            )
            .await?;
        if clocks.len() != ids.len() {
            return Err(Code::StorageError);
        }
        let time_us: i64 = self
            .tx
            .query_one(
                "SELECT (extract(epoch FROM clock_timestamp()) * 1000000)::bigint",
                &[],
            )
            .await?
            .try_get(0)?;
        if time_us < 0 || time_us / MICROS_PER_SECOND < self.now {
            self.clock_reversed = true;
            return Err(Code::StorageError);
        }
        for clock in clocks {
            if time_us < clock.try_get::<_, i64>(0)? {
                self.clock_reversed = true;
                return Err(Code::StorageError);
            }
        }

        let max_tokens = add(request.max_input_tokens, request.max_output_tokens)?;
        let window_start = time_us - QUOTA_WINDOW_US;
        let allowed: bool = self
            .tx
            .query_one(
                "SELECT NOT EXISTS (
                 SELECT 1 FROM contextplay_dispatch.quotas q
                 WHERE q.id = ANY($1)
                   AND (q.max_concurrency <= (
                            SELECT count(*) FROM contextplay_dispatch.quota_admissions
                            WHERE quota_id = q.id AND active
                        )
                        OR EXISTS (
                            SELECT 1 FROM contextplay_dispatch.quota_admissions
                            WHERE quota_id = q.id AND admitted_at > $2
                            HAVING count(*) >= q.requests_per_minute
                                OR COALESCE(sum(max_tokens), 0) + $3::bigint > q.tokens_per_minute
                                OR COALESCE(sum(request_bytes), 0) + $4::bigint > q.bytes_per_minute
                        ))
             )",
                &[&ids, &window_start, &max_tokens, &request.request_bytes],
            )
            .await?
            .try_get(0)?;
        self.tx.execute(
            "UPDATE contextplay_dispatch.quota_clocks SET latest_time_us = $2 WHERE quota_id = ANY($1)",
            &[&ids, &time_us],
        ).await?;
        if !allowed {
            return Err(Code::RateLimited);
        }
        Ok(Some(QuotaAdmission {
            ids,
            time_us,
            max_tokens,
        }))
    }

    async fn live_attempt(&mut self, intent: &str, fence: &str) -> Checked<Ceiling> {
        let row = self
            .tx
            .query_opt(
                "SELECT max_input, max_output, units, expires_at FROM contextplay_dispatch.attempts
             WHERE campaign_id = $1 AND intent = $2 AND fence_hash = $3 AND state = 'pending' FOR UPDATE",
                &[&self.campaign_id, &intent, &hash(fence)],
            )
            .await?
            .ok_or(Code::StaleFence)?;
        if self.current_time().await? >= row.try_get::<_, i64>(3)? {
            self.mark_uncertain(intent).await?;
            return Err(Code::StaleFence);
        }
        ceiling(&row)
    }

    async fn mark_uncertain(&self, intent: &str) -> Response {
        self.tx
            .execute(
                "UPDATE contextplay_dispatch.attempts SET state = 'uncertain'
             WHERE campaign_id = $1 AND intent = $2",
                &[&self.campaign_id, &intent],
            )
            .await?;
        Ok(json!({"ok": true, "state": "uncertain"}))
    }

    async fn complete(&mut self, intent: &str, fence: &str, usage: (i64, i64)) -> Response {
        let ceiling = self.live_attempt(intent, fence).await?;
        if !ceiling.contains(usage) {
            self.mark_uncertain(intent).await?;
            return Err(Code::UsageMismatch);
        }
        self.settle(intent, &ceiling, usage, "completed", None)
            .await
    }

    async fn reconcile(&self, proof: &Proof, signature: &str) -> Response {
        let evidence = self.policy.verify(proof, signature)?;
        if self.tx.query_opt(
            "SELECT 1 FROM contextplay_dispatch.attempts WHERE campaign_id = $1 AND evidence_digest = $2",
            &[&self.campaign_id, &evidence],
        ).await?.is_some() {
            return Err(Code::EvidenceReused);
        }
        let row = self
            .tx
            .query_opt(
                "SELECT max_input, max_output, units FROM contextplay_dispatch.attempts
             WHERE campaign_id = $1 AND intent = $2 AND state = 'uncertain'",
                &[&self.campaign_id, &proof.intent],
            )
            .await?
            .ok_or(Code::InvalidProof)?;
        let ceiling = ceiling(&row)?;
        let usage = (proof.input_tokens, proof.output_tokens);
        if !ceiling.contains(usage) {
            return Err(Code::UsageMismatch);
        }
        self.settle(
            &proof.intent,
            &ceiling,
            usage,
            proof.outcome.as_str(),
            Some(&evidence),
        )
        .await
    }

    async fn settle(
        &self,
        intent: &str,
        ceiling: &Ceiling,
        (input, output): (i64, i64),
        state: &str,
        evidence: Option<&str>,
    ) -> Response {
        let (units, released_tokens, released_units) =
            ceiling.settlement(self.policy, (input, output))?;
        self.tx.execute(
            "UPDATE contextplay_dispatch.attempts
             SET state = $3, actual_input = $4, actual_output = $5, actual_units = $6, evidence_digest = $7
             WHERE campaign_id = $1 AND intent = $2",
            &[&self.campaign_id, &intent, &state, &input, &output, &units, &evidence],
        ).await?;
        self.tx
            .execute(
                "UPDATE contextplay_dispatch.quota_admissions q SET active = false
             FROM contextplay_dispatch.attempts a
             WHERE a.campaign_id = $1 AND a.intent = $2
               AND q.campaign_id = a.campaign_id AND q.sequence = a.sequence AND q.active",
                &[&self.campaign_id, &intent],
            )
            .await?;
        self.tx.execute(
            "UPDATE contextplay_dispatch.campaigns
             SET committed_tokens = committed_tokens - $2, committed_units = committed_units - $3 WHERE id = $1",
            &[&self.campaign_id, &released_tokens, &released_units],
        ).await?;
        Ok(json!({"ok": true, "state": state}))
    }

    async fn status(&self, query: &Status) -> Response {
        let totals = self
            .tx
            .query_one(
                "SELECT COUNT(*),
             COALESCE(SUM(max_input+max_output) FILTER (WHERE state = 'pending'),0)::bigint,
             COALESCE(SUM(units) FILTER (WHERE state = 'pending'),0)::bigint,
             COALESCE(SUM(actual_input+actual_output),0)::bigint,
             COALESCE(SUM(actual_units),0)::bigint,
             COALESCE(SUM(max_input+max_output) FILTER (WHERE state = 'uncertain'),0)::bigint,
             COALESCE(SUM(units) FILTER (WHERE state = 'uncertain'),0)::bigint,
             COALESCE(SUM(max_input+max_output-actual_input-actual_output),0)::bigint,
             COALESCE(SUM(units-actual_units),0)::bigint
             FROM contextplay_dispatch.attempts WHERE campaign_id = $1",
                &[&self.campaign_id],
            )
            .await?;
        let totals = json!({
            "attempts": totals.try_get::<_, i64>(0)?,
            "reserved_tokens": totals.try_get::<_, i64>(1)?,
            "reserved_units": totals.try_get::<_, i64>(2)?,
            "consumed_tokens": totals.try_get::<_, i64>(3)?,
            "consumed_units": totals.try_get::<_, i64>(4)?,
            "pending_tokens": totals.try_get::<_, i64>(5)?,
            "pending_units": totals.try_get::<_, i64>(6)?,
            "released_tokens": totals.try_get::<_, i64>(7)?,
            "released_units": totals.try_get::<_, i64>(8)?,
        });
        let limit = query.limit.unwrap_or(50);
        let rows = self
            .tx
            .query(
                "SELECT a.sequence, a.run_id, a.intent, r.scope, a.arm, a.step, a.visit, a.state,
                    a.expires_at, a.max_input, a.max_output, a.actual_input, a.actual_output,
                    a.units, a.request_digest, r.run_digest
             FROM contextplay_dispatch.attempts a
             JOIN contextplay_dispatch.runs r USING (campaign_id, run_id)
             WHERE a.campaign_id = $1 AND a.sequence > $2
                   AND ($3::text IS NULL OR a.run_id = $3)
                   AND ($4::text IS NULL OR a.state = $4)
             ORDER BY a.sequence LIMIT $5",
                &[
                    &self.campaign_id,
                    &query.after.unwrap_or_default(),
                    &query.run_id,
                    &query.state,
                    &(limit + 1),
                ],
            )
            .await?;
        let mut attempts = Vec::<Value>::new();
        let mut next = None;
        for row in &rows {
            if attempts.len() == limit as usize {
                return Ok(
                    json!({"ok": true, "totals": totals, "attempts": attempts, "next": next}),
                );
            }
            next = Some(row.try_get::<_, i64>(0)?);
            attempts.push(json!({
                "run_id": row.try_get::<_, String>(1)?,
                "intent": row.try_get::<_, String>(2)?,
                "scope": row.try_get::<_, String>(3)?,
                "arm": row.try_get::<_, String>(4)?,
                "step": row.try_get::<_, String>(5)?,
                "visit": row.try_get::<_, i64>(6)?,
                "state": row.try_get::<_, String>(7)?,
                "expires_at": row.try_get::<_, i64>(8)?,
                "max_input_tokens": row.try_get::<_, i64>(9)?,
                "max_output_tokens": row.try_get::<_, i64>(10)?,
                "input_tokens": row.try_get::<_, Option<i64>>(11)?,
                "output_tokens": row.try_get::<_, Option<i64>>(12)?,
                "units": row.try_get::<_, i64>(13)?,
                "request_digest": row.try_get::<_, String>(14)?,
                "run_digest": row.try_get::<_, String>(15)?,
            }));
        }
        Ok(json!({"ok": true, "totals": totals, "attempts": attempts, "next": null}))
    }
}

fn ceiling(row: &Row) -> Checked<Ceiling> {
    Ok(Ceiling {
        input: row.try_get(0)?,
        output: row.try_get(1)?,
        units: row.try_get(2)?,
    })
}

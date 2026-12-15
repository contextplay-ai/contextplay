//! Optional distribution measurements anchored to verified resolve attestations.
use super::*;
use ed25519_dalek::Signature;

#[derive(Deserialize)]
#[serde(default, deny_unknown_fields)]
pub(super) struct Policy {
    pub(super) health_seconds: i32,
    pub(super) ack_seconds: i32,
    heartbeat_seconds: i32,
    pub(super) retention_seconds: i32,
    max_processes: i64,
    max_signals: i64,
    report_limit: i64,
}

impl Default for Policy {
    fn default() -> Self {
        Self {
            health_seconds: 120,
            ack_seconds: 60,
            heartbeat_seconds: 10,
            retention_seconds: 3600,
            max_processes: 128,
            max_signals: 10000,
            report_limit: 30,
        }
    }
}

impl Policy {
    pub(super) fn validate(&self) -> Result<()> {
        ensure!(
            (1..=3600).contains(&self.health_seconds)
                && (1..=3600).contains(&self.ack_seconds)
                && (1..=self.health_seconds).contains(&self.heartbeat_seconds)
                && (60..=604800).contains(&self.retention_seconds)
                && self.retention_seconds > self.health_seconds + self.ack_seconds
                && (1..=1024).contains(&self.max_processes)
                && (self.max_processes..=100000).contains(&self.max_signals)
                && (1..=100).contains(&self.report_limit),
            "Invalid release distribution measurement bounds"
        );
        Ok(())
    }
}

struct Proof<'a> {
    environment: &'a str,
    pin: &'a str,
    generation: i64,
    issued: i64,
    expires: i64,
}

fn label(value: &Value) -> Option<&str> {
    value.as_str().filter(|s| {
        (1..=100).contains(&s.len())
            && !matches!(*s, "." | "..")
            && s.bytes()
                .all(|c| c.is_ascii_alphanumeric() || b"-_.".contains(&c))
    })
}

const PROOF_FORMAT: &str = "contextplay-distribution-ack-v1";
const PROOF_DOMAIN: &[u8] = b"ContextPlay\0distribution-ack\0v1\0";

fn message(payload: &Value) -> Result<Vec<u8>> {
    let mut message = PROOF_DOMAIN.to_vec();
    message.extend(serde_json_canonicalizer::to_vec(payload)?);
    Ok(message)
}

/// Sign only the identity and generation fields needed for optional distribution measurement.
pub(super) fn issue(
    team: &Team,
    a: &Access,
    workflow: &str,
    record: &Value,
    issued_at: u64,
    expires_at: u64,
) -> Result<Value> {
    let environment = label(&record["environment"]).context("Missing pin environment")?;
    let pin = label(&record["pin_id"]).context("Missing pin identifier")?;
    let generation = record["generation"]
        .as_u64()
        .context("Missing pin generation")?;
    let payload = json!({
        "format":PROOF_FORMAT, "tenant":a.tenant, "project":team.config.project,
        "workflow":workflow, "actor":a.actor, "environment":environment,
        "generation":generation, "pin_id":pin, "issued_at":issued_at, "expires_at":expires_at,
        "key_id":team.settings.signing_key_id, "epoch":team.settings.signing_epoch,
    });
    Ok(
        json!({"payload":payload,"signature":STANDARD.encode(team.signer.sign(&message(&payload)?).to_bytes())}),
    )
}

fn proof<'a>(team: &Team, a: &Access, workflow: &str, input: &'a Value) -> Option<Proof<'a>> {
    if input.as_object()?.len() != 1 {
        return None;
    }
    let envelope = input.get("acknowledgement")?.as_object()?;
    if envelope.len() != 2 {
        return None;
    }
    let payload = envelope.get("payload")?;
    if payload.as_object()?.len() != 12
        || payload["format"] != PROOF_FORMAT
        || payload["tenant"] != a.tenant
        || payload["project"] != team.config.project
        || payload["workflow"] != workflow
        || payload["actor"] != a.actor
        || payload.get("key_id")? != &json!(team.settings.signing_key_id)
        || payload.get("epoch")? != &json!(team.settings.signing_epoch)
    {
        return None;
    }
    let signature =
        Signature::from_slice(&STANDARD.decode(envelope.get("signature")?.as_str()?).ok()?).ok()?;
    team.signer
        .verifying_key()
        .verify_strict(&message(payload).ok()?, &signature)
        .ok()?;
    let generation = payload["generation"]
        .as_i64()
        .filter(|v| (0..=9_007_199_254_740_991).contains(v))?;
    let issued = payload["issued_at"].as_i64()?;
    let expires = payload["expires_at"].as_i64()?;
    (issued > 0 && expires > issued).then_some(Proof {
        environment: label(&payload["environment"])?,
        pin: label(&payload["pin_id"])?,
        generation,
        issued,
        expires,
    })
}

fn region(team: &Team) -> &str {
    if team.settings.region.is_empty() {
        "local"
    } else {
        &team.settings.region
    }
}

// Try once so racing optional signal writers cannot queue behind a project lock.
async fn try_lock_scope(tx: &Transaction<'_>, scope: &str) -> Result<bool> {
    Ok(tx.query_one(
        "SELECT pg_try_advisory_xact_lock(hashtextextended('contextplay.distribution:' || $1::text, 0))",
        &[&scope],
    ).await?.get(0))
}

fn stale() -> Reply {
    rejected(
        "STALE_ACKNOWLEDGEMENT",
        "Resolve a fresh release pin for this workflow",
    )
}

fn busy() -> Reply {
    (
        StatusCode::SERVICE_UNAVAILABLE,
        json!({"code":"DISTRIBUTION_BUSY","message":"Release measurement is temporarily busy"}),
    )
}

/// Accept one proof-bearing signal for the authenticated runtime process.
pub(super) async fn heartbeat(
    team: &Team,
    a: &Access,
    workflow: &str,
    input: &Value,
) -> Result<Reply> {
    if !team.settings.objectives.enabled {
        return Ok((
            StatusCode::NOT_FOUND,
            json!({"code":"NOT_FOUND","message":"Distribution measurements are disabled"}),
        ));
    }
    if !a.can("runtime") {
        return Ok((
            StatusCode::FORBIDDEN,
            json!({"code":"FORBIDDEN","message":"A runtime credential is required"}),
        ));
    }
    let Some(proof) = proof(team, a, workflow, input) else {
        return Ok((
            StatusCode::BAD_REQUEST,
            json!({"code":"INVALID_ACKNOWLEDGEMENT","message":"Supply a valid acknowledgement proof for this runtime and workflow"}),
        ));
    };
    if !team.current(a, false).await {
        return Ok(authorization::revoked());
    }
    if !team.permitted(a, workflow).await {
        return Ok(grants::denied());
    }
    let mut db = team.scoped(&a.scope).await?;
    let tx = db.transaction().await?;
    tx.batch_execute("SET LOCAL lock_timeout='300ms'; SET LOCAL statement_timeout='1500ms'")
        .await?;
    if let Err(error) = tx
        .query_one(
            "SELECT scope FROM cp_projects WHERE scope=$1 FOR KEY SHARE NOWAIT",
            &[&a.scope],
        )
        .await
    {
        if error.code() == Some(&tokio_postgres::error::SqlState::LOCK_NOT_AVAILABLE) {
            return Ok(busy());
        }
        return Err(error.into());
    }
    team.check_governance(&tx, &a.scope).await?;
    if !try_lock_scope(&tx, &a.scope).await? {
        return Ok(busy());
    }
    if tx
        .query_opt(
            "SELECT 1 FROM cp_platform_tombstones WHERE scope=$1 AND workflow=$2",
            &[&a.scope, &workflow],
        )
        .await?
        .is_some()
    {
        return Ok((
            StatusCode::GONE,
            json!({"code":"WORKFLOW_ERASED","message":"This workflow was permanently erased"}),
        ));
    }
    let policy = &team.settings.objectives.distribution;
    let current = tx
        .query_one(
            "WITH mark AS (SELECT clock_timestamp() AS observed)
         SELECT observed, floor(extract(epoch FROM observed))::bigint,
            coalesce((SELECT generation FROM cp_outbox WHERE scope=$1
                AND notice->>'workflow'=$2 AND notice->>'environment'=$3
                AND notice->>'kind' IN ('transitions','revoke','telemetry')
                ORDER BY id DESC LIMIT 1), 0)
         FROM mark",
            &[&a.scope, &workflow, &proof.environment],
        )
        .await?;
    let observed: SystemTime = current.get(0);
    let now: i64 = current.get(1);
    if proof.generation != current.get::<_, i64>(2)
        || proof.issued > now
        || proof.expires <= now
        || proof.issued <= now - i64::from(policy.health_seconds)
    {
        return Ok(stale());
    }
    let process = Sha256::digest(serde_json_canonicalizer::to_vec(&(
        a.scope.as_str(),
        a.actor.as_str(),
    ))?)
    .to_vec();
    let pin = Sha256::digest(proof.pin.as_bytes()).to_vec();
    tx.execute(
        "DELETE FROM cp_distribution_signals WHERE ctid IN (
            SELECT ctid FROM cp_distribution_signals WHERE scope=$1
                AND observed_at <= $2::timestamptz - $3::int * interval '1 second'
            ORDER BY observed_at LIMIT 512 FOR UPDATE SKIP LOCKED)",
        &[&a.scope, &observed, &policy.retention_seconds],
    )
    .await?;
    let duplicate = tx
        .query_opt(
            "SELECT 1 FROM cp_distribution_signals WHERE scope=$1 AND workflow=$2
         AND environment=$3 AND process=$4 AND pin=$5",
            &[&a.scope, &workflow, &proof.environment, &process, &pin],
        )
        .await?
        .is_some();
    if duplicate {
        team.commit_scoped(tx, &a.scope).await?;
        return Ok((StatusCode::OK, json!({"recorded":false})));
    }
    let limits = tx.query_one(
        "SELECT count(*), count(DISTINCT process) FILTER (WHERE workflow=$2 AND environment=$3),
            count(*) FILTER (WHERE workflow=$2 AND environment=$3 AND process=$4) > 0
         FROM cp_distribution_signals WHERE scope=$1",
        &[&a.scope, &workflow, &proof.environment, &process],
    ).await?;
    if limits.get::<_, i64>(0) >= policy.max_signals
        || (limits.get::<_, i64>(1) >= policy.max_processes && !limits.get::<_, bool>(2))
    {
        tx.execute(
            "INSERT INTO cp_distribution_pressure(scope, observed_at) VALUES ($1,$2)
             ON CONFLICT(scope) DO UPDATE SET observed_at=excluded.observed_at",
            &[&a.scope, &observed],
        )
        .await?;
        team.commit_scoped(tx, &a.scope).await?;
        return Ok((
            StatusCode::TOO_MANY_REQUESTS,
            json!({"code":"DISTRIBUTION_CAPACITY","message":"Distribution measurement capacity is temporarily exhausted"}),
        ));
    }
    let latest = tx.query_opt(
        "SELECT generation, issued_at
         FROM cp_distribution_signals WHERE scope=$1 AND workflow=$2 AND environment=$3 AND process=$4
         ORDER BY observed_at DESC LIMIT 1",
        &[&a.scope, &workflow, &proof.environment, &process],
    ).await?;
    if let Some(latest) = latest
        && (proof.issued < latest.get::<_, i64>(1)
            || (proof.generation == latest.get::<_, i64>(0)
                && proof.issued - latest.get::<_, i64>(1) < i64::from(policy.heartbeat_seconds)))
    {
        team.commit_scoped(tx, &a.scope).await?;
        return Ok((StatusCode::OK, json!({"recorded":false})));
    }
    tx.execute(
        "INSERT INTO cp_distribution_signals(scope,workflow,environment,region,process,pin,generation,issued_at,observed_at)
         VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)",
        &[&a.scope, &workflow, &proof.environment, &region(team), &process, &pin, &proof.generation, &proof.issued, &observed],
    ).await?;
    let final_access = async {
        if !team.current(a, false).await {
            return Some(authorization::revoked());
        }
        if !team.permitted(a, workflow).await {
            return Some(grants::denied());
        }
        None
    };
    match tokio::time::timeout(std::time::Duration::from_millis(300), final_access).await {
        Ok(None) => team.commit_scoped(tx, &a.scope).await?,
        Ok(Some(denied)) => return Ok(denied),
        Err(_) => {
            return Ok((
                StatusCode::SERVICE_UNAVAILABLE,
                json!({
                    "code":"DISTRIBUTION_BUSY","message":"Runtime authorization is temporarily unavailable"
                }),
            ));
        }
    }
    Ok((StatusCode::OK, json!({"recorded":true})))
}

/// Return bounded region and generation aggregates. Workflow, environment, and process IDs stay internal.
pub(super) async fn report(team: &Team, tx: &Transaction<'_>, scope: &str) -> Result<Value> {
    let settings = &team.settings.objectives;
    if !settings.enabled {
        return Ok(json!({"enabled":false,"updates":[]}));
    }
    let policy = &settings.distribution;
    let rows = tx.query(
        "WITH clock AS (SELECT statement_timestamp() AS now),
          candidates AS (
            SELECT id, generation, created, notice->>'workflow' AS workflow,
                notice->>'environment' AS environment,
                coalesce((notice->>'distribution_health_seconds')::int, $2::int) AS health,
                coalesce((notice->>'distribution_ack_seconds')::int, $3::int) AS window
            FROM cp_outbox o, clock c
            WHERE scope=$1 AND notice @> '{\"distribution\":true}'::jsonb
                AND notice->>'kind'='transitions' AND o.generation IS NOT NULL
                AND o.created <= c.now AND o.created > c.now - $4::int * interval '1 second'
                AND NOT EXISTS (SELECT 1 FROM cp_platform_tombstones t
                    WHERE t.scope=o.scope AND t.workflow=o.notice->>'workflow')
            ORDER BY id DESC LIMIT $5::bigint
          ), updates AS (
            SELECT u.*, c.now, u.created + u.window * interval '1 second' AS deadline,
                (SELECT n.created FROM cp_outbox n
                 WHERE n.scope=$1 AND n.created <= c.now AND n.id>u.id AND n.notice->>'workflow'=u.workflow
                   AND (n.notice->>'kind'='erase' OR (n.notice->>'environment'=u.environment
                        AND n.notice->>'kind' IN ('transitions','revoke','telemetry')))
                 ORDER BY n.id LIMIT 1) AS superseded
            FROM candidates u CROSS JOIN clock c
            WHERE u.created > c.now - ($4::int - u.health) * interval '1 second'
          )
          SELECT u.generation, u.workflow, u.environment,
                 extract(epoch FROM u.created)::float8, extract(epoch FROM u.deadline)::float8,
                 coalesce(aggregate.region, $6::text), coalesce(aggregate.eligible, 0),
                 coalesce(aggregate.acknowledged, 0), coalesce(aggregate.pending, 0),
                 coalesce(aggregate.late, 0), coalesce(aggregate.unconfirmed, 0)
          FROM updates u LEFT JOIN LATERAL (
            SELECT healthy.region, count(*) AS eligible,
                   count(*) FILTER (WHERE ack.observed <= u.deadline) AS acknowledged,
                   count(*) FILTER (WHERE ack.observed IS NULL AND u.superseded IS NULL AND u.now < u.deadline) AS pending,
                   count(*) FILTER (WHERE ack.observed > u.deadline) AS late,
                   count(*) FILTER (WHERE ack.observed IS NULL AND (u.superseded IS NOT NULL OR u.now >= u.deadline)) AS unconfirmed
            FROM (
                SELECT DISTINCT ON (s.process) s.region,s.process FROM cp_distribution_signals s
                WHERE s.scope=$1 AND s.workflow=u.workflow AND s.environment=u.environment
                  AND s.observed_at < u.created
                  AND s.observed_at >= u.created - u.health * interval '1 second'
                ORDER BY s.process, s.observed_at DESC, s.region COLLATE \"C\"
            ) healthy LEFT JOIN LATERAL (
                SELECT min(s.observed_at) AS observed FROM cp_distribution_signals s
                WHERE s.scope=$1 AND s.workflow=u.workflow AND s.environment=u.environment
                  AND s.region=healthy.region AND s.process=healthy.process AND s.generation=u.generation
                  AND s.observed_at <= u.now AND s.observed_at >= u.created AND (u.superseded IS NULL OR s.observed_at < u.superseded)
            ) ack ON true
            GROUP BY healthy.region
          ) aggregate ON true
          ORDER BY u.id DESC, aggregate.region COLLATE \"C\"",
        &[&scope, &policy.health_seconds, &policy.ack_seconds, &policy.retention_seconds, &policy.report_limit, &region(team)],
    ).await?;
    let updates = rows
        .into_iter()
        .map(|row| {
            let record = serde_json_canonicalizer::to_vec(&[
                scope,
                row.get::<_, &str>(1),
                row.get::<_, &str>(2),
            ])?;
            let mut bytes = b"ContextPlay\0distribution-series\0v1\0".to_vec();
            bytes.extend(record);
            let digest = Sha256::digest(team.signer.sign(&bytes).to_bytes());
            Ok(json!({
                "release_ref": format!("{digest:x}")[..32],
                "generation": row.get::<_, i64>(0),
                "published_at": row.get::<_, f64>(3),
                "deadline_at": row.get::<_, f64>(4),
                "region": row.get::<_, &str>(5),
                "eligible": row.get::<_, i64>(6),
                "acknowledged": row.get::<_, i64>(7),
                "pending": row.get::<_, i64>(8),
                "late": row.get::<_, i64>(9),
                "unconfirmed": row.get::<_, i64>(10),
            }))
        })
        .collect::<Result<Vec<_>>>()?;
    let partial: bool = tx
        .query_one(
            "SELECT EXISTS (SELECT 1 FROM cp_distribution_pressure WHERE scope=$1
            AND observed_at > statement_timestamp() - $2::int * interval '1 second')",
            &[&scope, &policy.retention_seconds],
        )
        .await?
        .get(0);
    Ok(
        json!({"enabled":true,"target_percent":99,"cohort_may_be_partial":partial,"updates":updates}),
    )
}
